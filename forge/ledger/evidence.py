"""证据可核实性：research 产出里的代码路径是否真实存在于绑定代码库。

为什么需要：`parse_code_evidence` 只判断「有没有写证据」，不判断证据是否真实。实测
（2026-11-15，单系统调研支付系统）模型给出了 `order-api/src/main/java/com/x/order/dto/
OrderCreateReq.java`、`order-core/.../OrderRefundListener.java` 这类**仓库里根本不存在的
路径**——`com/x/order` 是编造出来的占位包名。这些假证据会被归并进「跨系统交互契约台账」，
下游 Plan / Design 照着假契约施工，比没有证据更危险。

设计原则：**宁可不判，不可误杀**，但「写了引用就要核」。
  - 校验两类引用：带源码扩展名的相对路径 + 纯类名 / 接口符号（按文件 basename 核对，
    2026-11-24 收紧「引用的代码要先验证存在性」——此前纯类名完全不验）；
  - 路径命中：完整相对路径 / 尾部 2 段；刻意不用「全仓唯一同名文件」兜底（假路径的典型
    形态就是文件名真实、目录编造）；
  - 已被路径 token 覆盖的符号不重复核（`PayClient` 已在 `.../PayClient.java` 里）；
  - 绑定库没有本地目录（未 clone）时整体跳过，返回 checked=False；
  - 仓库文件数超上限时不建索引（避免大仓拖慢），同样跳过。
  - 判定不再依赖 found>0：写了核不到的引用即臆造，同条另有真路径不构成豁免。
"""

import json
import logging
import os
import re
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from .common import _CODE_SYMBOL_RE

logger = logging.getLogger(__name__)

# 只认「带源码/配置扩展名」的路径，避免把 `pay/service` 这类普通词组当路径
_PATH_RE = re.compile(
    r"[\w./\\-]+\.(?:java|kt|kts|scala|py|ts|tsx|js|jsx|go|rb|php|cs|xml|yaml|yml|sql|properties)",
    re.I)

# 单仓库建索引的文件数上限：超了宁可不校验，也不要为了一次门禁把大仓 walk 一遍
_MAX_INDEX_FILES = 20_000

# root(绝对路径) → 相对路径集合（小写、`/` 分隔）。同一进程内多次校验复用。
_INDEX_CACHE: Dict[str, Set[str]] = {}


def _normalize(p: str) -> str:
    return p.strip().strip("`'\" ").replace("\\", "/").lstrip("./")


def _index(root: Path) -> Optional[Set[str]]:
    """仓库内全部文件的相对路径（小写）。无法建索引时返回 None（= 放弃校验）。"""
    key = str(root)
    if key in _INDEX_CACHE:
        return _INDEX_CACHE[key]
    out: Set[str] = set()
    try:
        for dirpath, dirnames, filenames in os.walk(root):
            # 只跳过明显无关的产物目录；这里不追求精确，索引只是「存在性」白名单
            dirnames[:] = [d for d in dirnames
                           if d not in (".git", "node_modules", "target", "build", "dist", ".idea")]
            for f in filenames:
                rel = os.path.relpath(os.path.join(dirpath, f), root)
                out.add(rel.replace("\\", "/").lower())
                if len(out) > _MAX_INDEX_FILES:
                    logger.info(f"[ledger] 仓库 {root} 文件数超 {_MAX_INDEX_FILES}，"
                                f"跳过证据路径校验")
                    _INDEX_CACHE[key] = None  # type: ignore[assignment]
                    return None
    except Exception:
        _INDEX_CACHE[key] = None  # type: ignore[assignment]
        return None
    _INDEX_CACHE[key] = out
    return out


def _roots(bindings: List[Dict[str, Any]]) -> List[Path]:
    roots: List[Path] = []
    for b in bindings or []:
        lp = (b or {}).get("local_path") or ""
        if not lp:
            continue
        p = Path(lp)
        if p.is_dir():
            roots.append(p)
    return roots


def _exists(rel: str, roots: List[Path], indexes: List[Set[str]]) -> bool:
    """一个候选路径是否在任一绑定仓库中存在。

    命中规则（从严到宽，都为「整段路径后缀」匹配，不做文件名模糊匹配）：
      1) 完整相对路径；
      2) 尾部 2 段（`目录/文件名`）——容忍模型漏写模块前缀（`src/main/java/...` 少一层）。
    刻意**不**用「全仓唯一同名文件」兜底：假路径的典型形态就是「文件名真实、目录编造」
    （`order/mq/OrderRefundListener.java` 而真实在 `mq/listener/` 下），按文件名放宽
    等于把编造路径全部放行（实测 3 条假证据里会漏掉 1 条）。

    唯一的例外是**作者自己写了省略号段**（`.../PayAuditHandler.java`）：那是「中间我省了」
    的显式声明，不是「目录长这样」的断言，按**全仓唯一同名**兜底不算放宽造假口径；同名
    文件多于一个仍判不命中（宁缺毋滥，绝不替作者挑一个）。见 `_ellipsis_parts`。
    """
    low = rel.lower()
    # 绝对路径：直接看文件系统（模型偶尔会把 local_path 写进去）
    if rel.startswith("/") and os.path.isfile(rel):
        return True
    for idx in indexes:
        if low in idx:
            return True
    parts = [p for p in low.split("/") if p]
    keep = _ellipsis_parts(low)
    if keep is not None:
        parts = keep
    if len(parts) >= 2:
        tail = "/".join(parts[-2:])
        for idx in indexes:
            if any(p.endswith(tail) for p in idx):
                return True
    if keep is not None and parts:
        if _unique_basename(parts[-1], indexes) is not None:
            return True
    return False


# 省略号段（模型主动声明「中间路径省略」的三种写法）
_ELLIPSIS_SEGS = ("...", "…", "..")


def _ellipsis_parts(low: str) -> Optional[List[str]]:
    """路径含省略号段时返回**去掉省略号后**的分段；不含则返回 `None`（口径不变严）。

    尾部 2 段规则会被省略号打穿：`.../X.java` 的第二倒数段就是 `...` 本身，
    于是 `pay/.../PayAuditHandler.java` 明明仓库里有、却整条查不到（实测）。
    """
    parts = [p for p in (low or "").split("/") if p]
    if not any(p in _ELLIPSIS_SEGS for p in parts):
        return None
    return [p for p in parts if p not in _ELLIPSIS_SEGS]


def _unique_basename(base: str, indexes: List[Set[str]]) -> Optional[str]:
    """全绑定集里按文件名唯一命中时返回该相对路径，否则 None。"""
    hits = {p for idx in indexes for p in idx if p == base or p.endswith("/" + base)}
    return hits.pop() if len(hits) == 1 else None


# ---------------------------------------------------------------------------
# 代码引用「行号」核验（2026-11-23，用户拍板「所有代码引用必须带行号 + 精确核验」）
#
# 为什么需要：只核路径 / 类名存在性挡不住「真类 + 假方法」（lackCommit / commitAfterSale）。
# 行号把引用钉到文件的具体一行——模型只能用它在注入上下文里**亲眼看到**的行号（注入侧
# 已给源码片段加 L<n>:，见 stage_repo._repo_summary），编一个行号很容易被「越界 / 该行无
# 此符号」当场戳穿。三态与既有判据一致：checked=False（库未 clone）不判，宁可不判不可误杀。
# ---------------------------------------------------------------------------

# 路径可带 :行号 / :起止行（支持 `-` `~` `至`）。没有行号也算命中，由调用方记「缺行号」。
_PATH_LINE_RE = re.compile(
    r"(?P<path>[\w./\\-]+\.(?:java|kt|kts|scala|py|ts|tsx|js|jsx|go|rb|php|cs|xml|yaml|yml|sql|properties))"
    r"(?:\s*[:：]\s*(?P<line>\d{1,6})(?:\s*[-–~至]\s*(?P<end>\d{1,6}))?)?",
    re.I)
# 光类名符号也可带行号：`AfterSaleNotifyRpcDto:42`
_SYMBOL_LINE_RE = re.compile(
    r"\b(?P<sym>[A-Z][A-Za-z0-9_]{2,})\s*[:：]\s*(?P<line>\d{1,6})"
    r"(?:\s*[-–~至]\s*(?P<end>\d{1,6}))?")
# 该行是否像真实代码（非纯注释 / 空行）——无显式符号时的兜底判据
_CODE_LINE_RE = re.compile(
    r"\b(?:public|private|protected|static|final|class|interface|enum|return|new|package|import|@\w+)\b"
    r"|\b[A-Za-z_]\w*\s*\(")

# root → {小写相对路径: 真实文件绝对路径}，与 _index 同缓存生命周期
_FILE_MAP_CACHE: Dict[str, Dict[str, Path]] = {}


def _file_map(root: Path) -> Dict[str, Path]:
    key = str(root)
    if key in _FILE_MAP_CACHE:
        return _FILE_MAP_CACHE[key]
    out: Dict[str, Path] = {}
    try:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames
                           if d not in (".git", "node_modules", "target", "build", "dist", ".idea")]
            for f in filenames:
                full = Path(dirpath) / f
                out.setdefault(
                    os.path.relpath(str(full), str(root)).replace("\\", "/").lower(), full)
    except Exception:
        pass
    _FILE_MAP_CACHE[key] = out
    return out


def _resolve_file(rel: str, roots: List[Path]) -> Optional[Path]:
    """候选相对路径 → 绑定库里的真实文件。命中规则与 `_exists` 同源（完整 / 尾部 2 段 /
    省略号后唯一同名）。"""
    low = _normalize(rel).lower()
    # 省略号要在 `_normalize` 之前判：它的 `lstrip("./")` 会把 `.../X.java` 直接削成
    # `x.java`，放宽信号随之消失（实测：`_exists` 认、`_resolve_file` 不认）。
    keep = _ellipsis_parts(str(rel or "").lower().replace("\\", "/"))
    for root in roots:
        fmap = _file_map(root)
        if low in fmap:
            return fmap[low]
        parts = keep or [p for p in low.split("/") if p]
        if len(parts) >= 2:
            tail = "/".join(parts[-2:])
            for k, v in fmap.items():
                if k.endswith(tail):
                    return v
        if keep is not None and parts:
            base = parts[-1]
            hits = [v for k, v in fmap.items() if k == base or k.endswith("/" + base)]
            if len(hits) == 1:
                return hits[0]
    return None


# ---------------------------------------------------------------------------
# 外部类（JDK / 第三方依赖 jar）：本地仓库里本就没有定义，不能按「类名不存在」判臆造
# ---------------------------------------------------------------------------
# 两层判据（唯一入口 `is_external_class`）：
#   1) `_EXTERNAL_CLASS_NAMES`：JDK 与工程常见第三方库的类名（小写简单名）——评审 / 设计稿
#      第一次提到 `Collections.emptyList()` / `StrUtil.isBlank()` 时仓库里未必用过，仍不能算编造；
#   2) 源码 import 里出现过该简单名：类定义在依赖 jar / 内部框架里（`com.jy.framework.*`），
#      本地没有同名 .java 文件是常态（`BeanCopyUtil` / `InjectNameUtil` 就是这种）。
# 边界：只豁免「按类名提及、无仓库内路径」的引用；若给外部类编了仓库内路径 / 行号，
# 路径与行号层仍按假路径处理——那才是真正可证伪的编造。
_EXTERNAL_CLASS_NAMES = frozenset("""
    # java.lang
    string object integer long short byte boolean character double float number math system
    thread runnable exception runtimeexception throwable error class enum void stringbuilder
    stringbuffer charsequence iterable comparable cloneable process processbuilder override
    deprecated suppresswarnings functionalinterface safevarargs nullpointerexception
    illegalargumentexception illegalstateexception unsupportedoperationexception
    classcastexception numberformatexception indexoutofboundsexception
    arrayindexoutofboundsexception interruptedexception securityexception stacktraceelement
    # java.util
    collections arrays objects optional optionalint optionallong optionaldouble list arraylist
    linkedlist vector stack map hashmap linkedhashmap treemap concurrenthashmap
    concurrenthashset weakhashmap identityhashmap enummap set hashset linkedhashset treeset
    sortedset navigableset queue deque arraydeque priorityqueue collection iterator
    listiterator comparator uuid date calendar gregoriancalendar locale timezone currency timer
    timertask random scanner properties stringtokenizer bitset base64
    # java.util.concurrent / function / stream / regex
    executorservice executors scheduledexecutorservice completablefuture future callable
    countdownlatch cyclicbarrier semaphore timeunit blockingqueue arrayblockingqueue
    linkedblockingqueue concurrentmap copyonwritearraylist copyonwritearrayset
    threadlocalrandom atomicinteger atomiclong atomicboolean atomicreference reentrantlock lock
    readwritelock condition function supplier consumer biconsumer predicate bipredicate
    bifunction unaryoperator binaryoperator intfunction longfunction tointfunction
    tolongfunction collectors stream intstream longstream doublestream pattern matcher
    matchresult
    # java.time / java.math
    localdate localdatetime localtime instant duration period zoneid zoneoffset zoneddatetime
    datetimeformatter dayofweek month bigdecimal biginteger roundingmode mathcontext
    # java.io / java.nio / java.net / java.text / java.security / java.lang.reflect
    path paths files standardopenoption bytebuffer charbuffer file inputstream outputstream
    reader writer bufferedreader bufferedwriter inputstreamreader outputstreamwriter
    fileinputstream fileoutputstream filereader filewriter printwriter printstream
    bytearrayinputstream bytearrayoutputstream stringreader stringwriter ioexception
    filenotfoundexception eofexception unsupportedencodingexception closeable serializable
    charset standardcharsets url uri urisyntaxexception malformedurlexception urlencoder
    urldecoder inetaddress httpurlconnection urlconnection socket serversocket socketexception
    urls httpclient httprequest httpresponse simpledateformat dateformat decimalformat
    numberformat parseexception messageformat collator messagedigest securerandom
    nosuchalgorithmexception key keypair keyfactory privatekey publickey signature
    invalidkeyexception signatureexception method field constructor
    invocationtargetexception illegalaccessexception parameter modifier proxy invocationhandler
    # javax / servlet / validation
    httpservletrequest httpservletresponse servletrequest servletresponse servletcontext
    notnull notblank notempty size min max valid validated email length range decimalmin
    decimalmax asserttrue assertfalse positive positiveorzero negative negativeorzero future
    past constraint constraintvalidator
    # fastjson / jackson / gson
    json jsonobject jsonarray serializerfeature typereference jsonfield objectmapper jsonnode
    objectnode arraynode jsonserializer jsondeserializer jsonproperty jsonignore jsonformat
    jsoninclude gson jsonelement jsonparser gsonbuilder jsonprimitive
    # hutool
    strutil beanutil collutil maputil listutil setutil dateutil objectutil jsonutil convert
    idutil randomutil reflectutil classutil asserts validator numberutil fileutil ioutil
    digestutil xmlutil regexutil urlutil htmlutil secureutil hexutil arrayutil iteratorutil
    annotationutil fieldutil methodutil localdatetimeutil datepattern
    # apache commons / guava
    stringutils collectionutils objectutils numberutils arrayutils dateutils fileutils ioutils
    randomstringutils digestutils pair triple stringescapeutils systemutils classutils
    methodutils fieldutils constructorutils typeutils lists maps sets preconditions strings
    joiner splitter charmatcher stopwatch moreobjects comparisonchain caseformat immutablelist
    immutablemap immutableset
    # spring / lombok / mybatis / logging / common web & mq
    filecopyutils streamutils reflectionutils assertion antpathmatcher pathmatcher
    applicationcontext autowired service component controller restcontroller repository
    configuration bean value qualifier primary scope lazy requestmapping getmapping postmapping
    putmapping deletemapping patchmapping requestbody responsebody requestparam pathvariable
    requestheader cookievalue modelattribute transactional async enableasync scheduled
    enablescheduling cacheable cacheevict cacheput enablecaching resttemplate webclient
    httpheaders httpentity httpmethod httpstatus responseentity mediatype multivaluemap
    linkedmultivaluemap uricomponentsbuilder feignclient requestline feignexception
    requestinterceptor slf4j logger loggerfactory log logfactory log4j log4j2
    getter setter data builder noargsconstructor allargsconstructor requiredargsconstructor
    equalsandhashcode tostring accessors
    sqlsession sqlsessionfactory sqlsessiontemplate basemapper ipage pages querywrapper
    updatewrapper wrappers lambdaquerywrapper lambdaupdatewrapper idtype fieldfill tableschema
    tableid tablefield tablename
    rabbitTemplate amqptemplate queue exchange binding kafkatemplate kafkalistener
    producerrecord consumerrecord consumerconfig producerconfig
""".split())
# 其他语言的 stdlib / 常见第三方库导出名（按原大小写书写，下面统一 lower 查表）。
# 判据不按「当前仓库是什么语言」分库——同一份设计/审查稿可能同时提到 Python、TS、Go 的
# 依赖（微服务仓库常见多语言），只要名字不是本仓库里真实存在的定义就按外部依赖放行。
_OTHER_EXTERNAL_NAMES = frozenset("""
    # python builtins / typing / exceptions
    str int float bool bytes bytearray complex list dict set tuple frozenset object type range slice
    property classmethod staticmethod super repr hash id len iter next abs all any sum min max sorted
    reversed round pow divmod enumerate zip map filter callable isinstance issubclass hasattr getattr
    setattr delattr format eval exec vars dir globals locals
    exception baseexception valueerror typeerror keyerror indexerror runtimeerror attributeerror
    importerror modulenotfounderror oserror ioerror filenotfounderror stopiteration zerodivisionerror
    notimplementederror notimplemented assertionerror permissionerror timeouterror connectionerror
    lookuperror nameerror unboundlocalerror memoryerror recursionerror overflowerror exceptiongroup
    optional union any literal final classvar sequence mapping iterable iterator generator awaitable
    coroutine asynciterator asyncgenerator
    # python stdlib modules / classes
    os sys re json math random datetime time collections itertools functools pathlib logging typing
    dataclasses enum abc copy uuid hashlib base64 io string textwrap struct subprocess threading
    multiprocessing asyncio queue socket ssl http urllib email smtplib csv configparser argparse
    shutil tempfile glob fnmatch stat platform warnings traceback inspect importlib contextlib
    operator decimal fractions statistics secrets hmac html xml unittest sqlite3
    timedelta date timezone defaultdict counter ordereddict deque namedtuple partial lru_cache
    stringio bytesio fileinput elementtree
    # python common third-party packages
    requests httpx aiohttp flask blueprint django fastapi starlette uvicorn pydantic sqlalchemy
    sqlmodel sessionmaker declarativebase pymysql psycopg2 asyncpg pymongo redis celery kafka
    confluent_kafka pika aio_pika grpc protobuf marshmallow tornado pytest pandas numpy scipy
    matplotlib pyplot torch tensorflow keras sklearn cv2 pil image bs4 lxml openpyxl xlsxwriter
    docx pptx jwt jose yaml ruamel pyyaml loguru dotenv attrs jinja2 werkzeug gunicorn gevent
    eventlet websockets socketio openai anthropic langchain transformers faker
    # python common exported classes / symbols
    response jsonresponse request apirouter depends httpexception basemodel field fieldinfo
    configdict rootmodel validator modelvalidator mapped relationship column integer boolean text
    func select insert update delete and_ or_ dataframe series ndarray tensor dataset dataloader
    optimizer layer
    # js / ts globals & node builtins
    console window document navigator location history screen alert confirm prompt settimeout
    setinterval cleartimeout clearinterval requestanimationframe cancelanimationframe fetch
    xmlhttprequest websocket eventsource localstorage sessionstorage indexeddb url urlsearchparams
    headers request response formdata blob file filereader abortcontroller abortsignal textencoder
    textdecoder crypto performance process global buffer promise object array string number boolean
    symbol map set weakmap weakset regexp error typeerror rangeerror syntaxerror function proxy
    reflect json math date intl bigint parseint parsefloat isnan isfinite eval require module exports
    __dirname __filename fs path util events stream zlib child_process net tls dns assert querystring
    readline worker_threads cluster vm repl timers
    # js / ts common frameworks & libraries
    react reactdom next vue vuxt reactrouter pinia redux zustand mobx axios lodash dayjs moment antd
    element_plus elementui express koa fastify nestjs vitest jest mocha chai sinon webpack vite
    rollup esbuild babel typescript eslint prettier tailwindcss classnames qs uuid nanoid bcrypt
    jsonwebtoken cors helmet morgan body_parser cookie_parser socketio ws graphql apollo prisma
    prismaclient mongoose sequelize typeorm rxjs immer zod yup chalk commander inquirer ora globby
    cheerio puppeteer playwright jsdom tslib
    # js / ts hooks & framework symbols
    usestate useeffect usememo usecallback useref usecontext usereducer uselayouteffect
    useimperativehandle usedebugvalue useid usetransition usedeferredvalue usesyncexternalstore
    userouter useparams usesearchparams usepathname usenavigate uselocation usedispatch
    useselector usestore useform usequery usemutation usetranslation usetheme usewindowsize
    uselocalstorage nextrequest nextresponse nextconfig nextrouter nextlink nextimage ref computed
    watch reactive readonly provide inject defineprops defineemits defineexpose onmounted onunmounted
    # go builtins & stdlib packages
    len cap make new append copy delete panic recover print println close complex real imag int int8
    int16 int32 int64 uint uint8 uint16 uint32 uint64 uintptr float32 float64 complex64 complex128
    byte rune iota nil fmt strings strconv errors io ioutil bufio bytes context sync atomic http
    https csv sql driver database filepath regexp sort rand reflect runtime testing log slog flag
    encoding hex sha1 sha256 md5 tls x509 rpc exec signal syscall unsafe embed slices maps cmp iter
    # go common third-party packages / symbols
    gin echo fiber mux chi gorm sqlx viper cobra pflag zap logrus zerolog testify squirrel sarama
    confluent pulsar rabbitmq amqp gorilla casbin validator
    # c# / .net
    system task dictionary ienumerable iqueryable linq stringbuilder timespan guid int32 double
    decimal nullable action httpclient httprequest httprequestmessage httpresponsemessage ilogger
    iloggerfactory iconfiguration iserviceprovider cancellationtoken jsonconvert jobject jtoken
    jsonproperty jsonignore jsonnamingpolicy jsonserializer jsonserializeroptions newtonsoft
    datatable dataset sqlconnection sqlcommand entityframework dbcontext dbset concurrent generic
    collections aspnetcore mvc
    # rust std / common crates
    std core alloc vec hashmap hashset option result box rc arc refcell cell mutex rwlock iterator
    clone debug default partialeq eq hash ord send from into asref display macro println writeln
    tokio serde serialize deserialize anyhow thiserror async_trait lazy_static chrono reqwest
    # php / ruby / c / c++
    pdo stdclass generator closure arrayobject splobjectstorage illuminate laravel carbon symfony
    yaml logger kernel rails activerecord vector unordered_map unordered_set queue stack pair shared_ptr
    unique_ptr weak_ptr ostream istream cout cerr endl printf malloc free memcpy memset strlen strcpy
    strcmp size_t uint32_t int32_t int64_t uint64_t
""".split())
_EXTERNAL_CLASS_NAMES = frozenset(
    x.lower() for x in (set(_EXTERNAL_CLASS_NAMES) | set(_OTHER_EXTERNAL_NAMES)))

# ---------------------------------------------------------------------------
# 依赖证据扫描：语言无关的「这个标识符是不是外部依赖」
#
# 只读绑定库自己的源码与包清单，不扫正文 / 注释里的猜测：
#   - Java/Kotlin/Scala/Groovy：import a.b.C → 外部类名 C（static import 取大写段）；
#   - Python：import a.b as c / from a.b import X as Y → 模块名 a、全模块路径、别名 c、
#     X / Y；相对导入（.x）与仓库里已有同名模块的导入算本地，不进外部集合；
#   - JS/TS：import X, { a as b } from 'pkg' / require / 动态 import → 包名、默认/命名/命名
#     空间别名；相对路径与 @/ ~/ # 别名算本地；另读 package.json 依赖；
#   - Go：import alias "path" → 包别名 / 路径末段；go.mod module 前缀下的导入算本地；
#     go.mod require 的依赖也计入；
#   - Rust：use std::collections::{HashMap, HashSet} → 根 crate / 别名；crate/self/super 算本地；
#   - C#：using System.Text / using static ... → 命名空间段；PHP / Ruby / C/C++ 同理；
#   - requirements*.txt / pyproject.toml / Cargo.toml → 声明过的依赖包名。
# 同时收集 `defined`：仓库源码里真实定义的类型 / 函数名（Python 类埋在 snake_case 文件里、
# TS 一个文件多个类、Go 一个包多个文件——只按文件名词干匹配会把这些本地符号误判成臆造）。
# 缓存 root → {names, defined}，与 `_INDEX_CACHE` 同生命周期（`invalidate_bindings` 清理）。
# ---------------------------------------------------------------------------
_DEP_SKIP_DIRS = frozenset({
    ".git", "node_modules", "bower_components", "vendor", "target", "build", "dist", "out",
    ".idea", ".vscode", ".venv", "venv", "env", "__pycache__", ".mypy_cache", ".pytest_cache",
    ".next", ".nuxt", ".tox", "site-packages", ".gradle", ".yarn", "coverage", ".cache", "obj",
    "pods", ".eggs",
})
_DEP_SRC_EXTS = frozenset({
    "java", "kt", "kts", "scala", "groovy",
    "py", "pyi",
    "ts", "tsx", "js", "jsx", "mjs", "cjs", "vue", "svelte",
    "go", "rs", "cs", "php", "rb",
    "c", "cc", "cpp", "cxx", "h", "hpp",
})
_MAX_DEP_SCAN_BYTES = 1_048_576

_JAVA_IMPORT_RE = re.compile(
    r"^[ \t]*import[ \t]+(?:static[ \t]+)?([\w.*]+)(?:[ \t]+as[ \t]+(\w+))?", re.M)
_JAVA_DEF_RE = re.compile(
    r"\b(?:class|interface|enum|record|object|trait|typealias)[ \t]+([A-Za-z_]\w*)")
_PY_FROM_RE = re.compile(
    r"^[ \t]*from[ \t]+(\.*[\w.]*)[ \t]+import[ \t]*(?:\(([^)]*)\)|([^\n#]+))", re.M | re.S)
_PY_IMPORT_RE = re.compile(r"^[ \t]*import[ \t]+([^\n#]+)", re.M)
# 只收 class 定义进 defined：方法名（def create）不是「类/类型存在」的证据，否则虚构的
# `Create` 类会被同名方法误放行；Python 函数名是 snake_case，本来也不会按类名引用。
_PY_DEF_RE = re.compile(r"^[ \t]*class[ \t]+([A-Za-z_]\w*)", re.M)
_JS_IMPORT_FROM_RE = re.compile(
    r"\bimport[ \t]+(?:type[ \t]+)?([^;'\"()]{0,400}?)[ \t]+from[ \t]*['\"]([^'\"]+)['\"]",
    re.S)
_JS_IMPORT_BARE_RE = re.compile(r"\bimport[ \t]*['\"]([^'\"]+)['\"]")
_JS_EXPORT_FROM_RE = re.compile(
    r"\bexport[ \t]+(?:type[ \t]+)?(\{[^}]{0,400}\}|\*)[ \t]+from[ \t]*['\"]([^'\"]+)['\"]")
_JS_REQUIRE_ASSIGN_RE = re.compile(
    r"\b(?:const|let|var)[ \t]+([A-Za-z_$][\w$]*|\{[^}]{0,300}\})[ \t]*=[ \t]*"
    r"require\([ \t]*['\"]([^'\"]+)['\"][ \t]*\)")
_JS_REQUIRE_BARE_RE = re.compile(r"\brequire\([ \t]*['\"]([^'\"]+)['\"][ \t]*\)")
_JS_DYN_IMPORT_RE = re.compile(r"\bimport\([ \t]*['\"]([^'\"]+)['\"][ \t]*\)")
_JS_DEF_RE = re.compile(
    r"\b(?:export[ \t]+)?(?:default[ \t]+)?(?:declare[ \t]+)?(?:abstract[ \t]+)?"
    r"(?:class|interface|enum|namespace|type)[ \t]+([A-Za-z_$][\w$]*)"
    r"|\b(?:export[ \t]+)?(?:async[ \t]+)?function[ \t]*\*?[ \t]*([A-Za-z_$][\w$]*)"
    r"|\b(?:export[ \t]+)?(?:const|let|var)[ \t]+([A-Za-z_$][\w$]*)[ \t]*=")
_GO_IMPORT_SINGLE_RE = re.compile(
    r'^[ \t]*import[ \t]+(?:(?:[A-Za-z_]\w*|\.|_)[ \t]+)?"([^"]+)"', re.M)
_GO_IMPORT_BLOCK_RE = re.compile(r"^[ \t]*import[ \t]*\(([^)]*)\)", re.M | re.S)
_GO_IMPORT_SPEC_RE = re.compile(r'(?:([A-Za-z_]\w*|\.|_)[ \t]+)?"([^"]+)"')
_GO_MODULE_RE = re.compile(r"^[ \t]*module[ \t]+(\S+)", re.M)
_GO_DEF_RE = re.compile(r"^[ \t]*type[ \t]+([A-Za-z_]\w*)(?:[ \t]|$)", re.M)
_RS_USE_RE = re.compile(r"^[ \t]*(?:pub(?:\([^)]*\))?[ \t]+)?use[ \t]+([^;]+);", re.M)
_RS_EXTERN_RE = re.compile(r"^[ \t]*(?:pub[ \t]+)?extern[ \t]+crate[ \t]+(\w+)[ \t]*;", re.M)
_RS_DEF_RE = re.compile(
    r"^[ \t]*(?:pub(?:\([^)]*\))?[ \t]+)?(?:struct|enum|trait|union|type|fn|mod|const|static)"
    r"[ \t]+([A-Za-z_]\w*)", re.M)
_CS_USING_RE = re.compile(
    r"^[ \t]*(?:global[ \t]+)?using[ \t]+(?:static[ \t]+)?(?:([A-Za-z_]\w*)[ \t]*=[ \t]*)?"
    r"([\w.]+)[ \t]*;", re.M)
_CS_DEF_RE = re.compile(r"\b(?:class|interface|struct|enum|record)[ \t]+([A-Za-z_]\w*)")
_PHP_USE_RE = re.compile(
    r"^[ \t]*use[ \t]+(?:function[ \t]+|const[ \t]+)?([\w\\]+)[ \t]*(?:as[ \t]+(\w+))?[ \t]*;",
    re.M)
_PHP_DEF_RE = re.compile(
    r"\b(?:class|interface|trait|enum|function)[ \t]+([A-Za-z_]\w*)")
_RB_REQUIRE_RE = re.compile(
    r"^[ \t]*require(?:_relative)?[ \t]*\(?[ \t]*['\"]([^'\"]+)['\"]", re.M)
_RB_DEF_RE = re.compile(r"^[ \t]*(?:class|module|def)[ \t]+([A-Za-z_]\w*)", re.M)
_C_INCLUDE_RE = re.compile(r'^[ \t]*#[ \t]*include[ \t]*[<"]([^>"]+)[>"]', re.M)
_C_DEF_RE = re.compile(r"\b(?:class|struct|enum|namespace|union)[ \t]+([A-Za-z_]\w*)")
# 仓库源码里实际「按名使用」过的符号（`XxxUtil.doIt` / `new XxxHandler()`）：即使没有 import
# （同包类、通配符导入、框架全局注入、Lombok 等），也证明这个名字在本仓库语境里是真实存在
# 的依赖，不是产出模型编造的。用户代码里只存在于注释/字符串时命中概率很低。
_REPO_QUALIFIED_HEAD_RE = re.compile(r"\b([A-Z][A-Za-z0-9_]*)\s*(?:\.|::)")
_REPO_NEW_RE = re.compile(r"\bnew[ \t]+([A-Z][A-Za-z0-9_]*)")

# root(绝对路径) → {"names": 外部依赖名集合, "defined": 仓库内定义名集合}。与 `_INDEX_CACHE`
# 同生命周期；`repo_imported_classes` / `repo_defined_names` 都从这里取。
_IMPORT_CACHE: Dict[str, Dict[str, Set[str]]] = {}


def _js_spec_root(spec: str) -> str:
    """JS 模块说明符 → 外部包根名；相对路径 / `@/` 等本地别名返回空串。"""
    s = (spec or "").strip()
    if not s or s.startswith((".", "/", "@/", "~/", "#")):
        return ""
    if s.startswith("node:"):
        s = s[5:]
    # 子路径导入（lodash/get、next/server）只取包根；scoped 包保留 @scope/name
    parts = s.split("/")
    if s.startswith("@") and len(parts) >= 2:
        return "/".join(parts[:2]).lower()
    return parts[0].lower()


def _js_clause_names(clause: str) -> Set[str]:
    """`import X, { a as b } from` / `const { a } = require()` 的导入子句 → 本地别名。"""
    out: Set[str] = set()
    c = clause or ""
    for m in re.finditer(r"\*\s+as\s+([A-Za-z_$][\w$]*)", c):
        out.add(m.group(1).lower())
    for m in re.finditer(r"\{([^}]*)\}", c):
        for item in m.group(1).split(","):
            item = item.strip()
            if item.startswith("type "):
                item = item[5:].strip()
            mm = re.match(r"([A-Za-z_$][\w$]*)(?:\s+as\s+([A-Za-z_$][\w$]*))?", item)
            if mm:
                out.add(mm.group(1).lower())
                if mm.group(2):
                    out.add(mm.group(2).lower())
    head = re.sub(r"\{[^}]*\}|\*\s+as\s+[\w$]+", " ", c)
    for m in re.finditer(r"\b([A-Za-z_$][\w$]*)\b", head):
        if m.group(1) not in ("type", "from", "as", "default"):
            out.add(m.group(1).lower())
    return out


def _scan_python(text: str, py_local: Set[str]) -> Tuple[Set[str], Set[str]]:
    names: Set[str] = set()
    defined = {m.group(1).lower() for m in _PY_DEF_RE.finditer(text)}
    for m in _PY_FROM_RE.finditer(text):
        raw_mod = (m.group(1) or "").strip()
        body = m.group(2) if m.group(2) is not None else (m.group(3) or "")
        if not raw_mod or raw_mod.startswith(".") or raw_mod == "__future__":
            continue        # 相对导入 / future：仓库内语义，不算外部依赖
        root = raw_mod.split(".", 1)[0]
        if root in py_local:
            continue        # 仓库里已有同名模块/包：本地导入
        names.add(root.lower())
        names.add(raw_mod.lower())
        body = re.sub(r"\\\s*\n", " ", body)
        for raw in body.split(","):
            raw = raw.split("#", 1)[0].strip().strip("()")
            if not raw or raw == "*":
                continue
            mm = re.match(r"([A-Za-z_]\w*)(?:\s+as\s+([A-Za-z_]\w*))?", raw)
            if mm:
                names.add(mm.group(1).lower())
                if mm.group(2):
                    names.add(mm.group(2).lower())
    for m in _PY_IMPORT_RE.finditer(text):
        body = re.sub(r"\\\s*\n", " ", m.group(1) or "").split("#", 1)[0]
        for raw in body.split(","):
            raw = raw.strip()
            if not raw:
                continue
            mm = re.match(r"([A-Za-z_][\w.]*)(?:\s+as\s+([A-Za-z_]\w*))?", raw)
            if not mm:
                continue
            mod = mm.group(1)
            if mod.split(".", 1)[0] in py_local:
                continue
            names.add(mod.lower())
            names.add(mod.split(".", 1)[0].lower())
            if mm.group(2):
                names.add(mm.group(2).lower())
    return names, defined


def _scan_js(text: str) -> Tuple[Set[str], Set[str]]:
    names: Set[str] = set()
    defined: Set[str] = set()
    for m in _JS_DEF_RE.finditer(text):
        for g in m.groups():
            if g:
                defined.add(g.lower())
    for m in _JS_IMPORT_FROM_RE.finditer(text):
        pkg = _js_spec_root(m.group(2) or "")
        if not pkg:
            continue
        names.add(pkg)
        names |= _js_clause_names(m.group(1) or "")
    for m in _JS_IMPORT_BARE_RE.finditer(text):
        pkg = _js_spec_root(m.group(1) or "")
        if pkg:
            names.add(pkg)
    for m in _JS_EXPORT_FROM_RE.finditer(text):
        pkg = _js_spec_root(m.group(2) or "")
        if not pkg:
            continue
        names.add(pkg)
        if (m.group(1) or "").startswith("{"):
            names |= _js_clause_names(m.group(1) or "")
    for m in _JS_REQUIRE_ASSIGN_RE.finditer(text):
        pkg = _js_spec_root(m.group(2) or "")
        if not pkg:
            continue
        names.add(pkg)
        lhs = (m.group(1) or "").strip()
        if lhs.startswith("{"):
            names |= _js_clause_names(lhs)
        elif re.fullmatch(r"[A-Za-z_$][\w$]*", lhs):
            names.add(lhs.lower())
    for rx in (_JS_REQUIRE_BARE_RE, _JS_DYN_IMPORT_RE):
        for m in rx.finditer(text):
            pkg = _js_spec_root(m.group(1) or "")
            if pkg:
                names.add(pkg)
    return names, defined


def _go_pkg_ident(path: str) -> str:
    seg = (path or "").rstrip("/").rsplit("/", 1)[-1]
    seg = re.sub(r"\.v\d+$", "", seg)
    return seg.lower()


def _scan_go(text: str, module: str) -> Tuple[Set[str], Set[str]]:
    names: Set[str] = set()
    defined: Set[str] = set()
    for m in _GO_DEF_RE.finditer(text):
        for g in m.groups():
            if g:
                defined.add(g.lower())
    specs = [(None, m.group(1)) for m in _GO_IMPORT_SINGLE_RE.finditer(text)]
    for blk in _GO_IMPORT_BLOCK_RE.finditer(text):
        specs += [(m.group(1), m.group(2))
                  for m in _GO_IMPORT_SPEC_RE.finditer(blk.group(1) or "")]
    for alias, path in specs:
        if not path or path.startswith("."):
            continue
        if module and (path == module or path.startswith(module + "/")):
            continue        # 本模块内的包：本地代码
        names.add(path.lower())
        if alias and alias not in (".", "_"):
            names.add(alias.lower())
        else:
            ident = _go_pkg_ident(path)
            if ident:
                names.add(ident)
        seg = path.rsplit("/", 1)[-1]
        if seg:
            names.add(seg.lower())
    return names, defined


def _scan_rust(text: str) -> Tuple[Set[str], Set[str]]:
    names: Set[str] = set()
    defined = {m.group(1).lower() for m in _RS_DEF_RE.finditer(text)}
    for m in _RS_EXTERN_RE.finditer(text):
        names.add(m.group(1).lower())
    for m in _RS_USE_RE.finditer(text):
        node = (m.group(1) or "").strip()
        if not node or node.startswith(("crate::", "self::", "super::")):
            continue
        alias = ""
        ma = re.search(r"\s+as\s+([A-Za-z_]\w*)$", node)
        if ma:
            alias = ma.group(1)
            node = node[:ma.start()]
        root = re.split(r"::|\{", node, 1)[0].strip()
        if root:
            names.add(root.lower())
        for tok in re.findall(r"\b([A-Za-z_]\w*)\b", node):
            if tok not in ("as", "crate", "self", "super", "use", "pub", "type"):
                names.add(tok.lower())
        if alias:
            names.add(alias.lower())
    return names, defined


def _scan_csharp(text: str) -> Tuple[Set[str], Set[str]]:
    names: Set[str] = set()
    defined = {m.group(1).lower() for m in _CS_DEF_RE.finditer(text)}
    for m in _CS_USING_RE.finditer(text):
        alias, target = (m.group(1) or "").strip(), (m.group(2) or "").strip()
        if not target:
            continue
        names.add(target.lower())
        for seg in target.split("."):
            names.add(seg.lower())
        if alias:
            names.add(alias.lower())
    return names, defined


def _scan_php(text: str) -> Tuple[Set[str], Set[str]]:
    names: Set[str] = set()
    defined = {m.group(1).lower() for m in _PHP_DEF_RE.finditer(text)}
    for m in _PHP_USE_RE.finditer(text):
        target = (m.group(1) or "").strip().replace("\\", ".")
        if not target:
            continue
        names.add(target.lower())
        names.add(target.rsplit(".", 1)[-1].lower())
        if m.group(2):
            names.add(m.group(2).lower())
    return names, defined


def _scan_ruby(text: str) -> Tuple[Set[str], Set[str]]:
    names: Set[str] = set()
    defined = {m.group(1).lower() for m in _RB_DEF_RE.finditer(text)}
    for m in _RB_REQUIRE_RE.finditer(text):
        path = (m.group(1) or "").strip()
        if not path or path.startswith((".", "/")):
            continue
        names.add(path.lower())
        names.add(path.rsplit("/", 1)[-1].lower())
    return names, defined


def _scan_cpp(text: str) -> Tuple[Set[str], Set[str]]:
    names: Set[str] = set()
    defined = {m.group(1).lower() for m in _C_DEF_RE.finditer(text)}
    for m in _C_INCLUDE_RE.finditer(text):
        inc = (m.group(1) or "").strip()
        if not inc or inc.startswith((".", "/")):
            continue
        base = inc.rsplit("/", 1)[-1].rsplit(".", 1)[0]
        if base:
            names.add(base.lower())
    return names, defined


def _py_local_modules(files: List[Tuple[str, Path, str]]) -> Set[str]:
    """仓库里已有的 Python 模块 / 包名（小写）：用来区分本地导入与外部依赖。"""
    out: Set[str] = set()
    for low_rel, _fp, ext in files:
        if ext not in ("py", "pyi"):
            continue
        parts = low_rel.split("/")
        for p in parts[:-1]:
            out.add(p)
        stem = parts[-1].rsplit(".", 1)[0]
        out.add(stem)
    return out


def _manifest_names(files: List[Tuple[str, Path, str]], go_module: str) -> Set[str]:
    """解析包清单（package.json / requirements*.txt / pyproject.toml / go.mod / Cargo.toml）。"""
    out: Set[str] = set()

    def add_pkg(raw: str) -> None:
        pkg = (raw or "").strip().strip("',\"").split(";", 1)[0].split("[", 1)[0].strip().lower()
        if not pkg or pkg.startswith(("-", ".", "#", "http:", "https:", "git+", "file:",
                                      "workspace:", "node_modules/")):
            return
        out.add(pkg)
        out.add(pkg.replace("-", "_"))
        base = pkg.rsplit("/", 1)[-1]
        if base and base != pkg:
            out.add(base)

    for low_rel, fp, ext in files:
        base = low_rel.rsplit("/", 1)[-1]
        if base == "package.json":
            try:
                data = json.loads(fp.read_text(encoding="utf-8", errors="replace"))
            except Exception:
                continue
            if not isinstance(data, dict):
                continue
            for sec in ("dependencies", "devDependencies", "peerDependencies",
                        "optionalDependencies"):
                deps = data.get(sec)
                if isinstance(deps, dict):
                    for k in deps:
                        pkg = _js_spec_root(str(k))
                        if pkg:
                            out.add(pkg)
                            out.add(pkg.rsplit("/", 1)[-1])
                            out.add(pkg.replace("-", "_"))
        elif base.startswith("requirements") and base.endswith(".txt"):
            try:
                text = fp.read_text(encoding="utf-8", errors="replace")
            except Exception:
                continue
            for raw in text.splitlines():
                line = raw.strip()
                if not line or line.startswith(("-", "#", ".")):
                    continue
                mm = re.match(r"([A-Za-z0-9][A-Za-z0-9_.\-]*)", line)
                if mm:
                    add_pkg(mm.group(1))
        elif base == "pyproject.toml":
            try:
                text = fp.read_text(encoding="utf-8", errors="replace")
            except Exception:
                continue
            for m in re.finditer(
                    r'^\s*["\']([A-Za-z][\w.-]*)(?:\[[^\]]*\])?'
                    r'(?:[<>=!~;\s][^"\']*)?["\']', text, re.M):
                add_pkg(m.group(1))
            cur = ""
            for raw in text.splitlines():
                s = raw.strip()
                if s.startswith("[") and s.endswith("]"):
                    cur = s.strip("[]")
                    continue
                if "dependencies" in cur:
                    mm = re.match(r"([A-Za-z][\w.-]*)\s*=", s)
                    if mm:
                        add_pkg(mm.group(1))
        elif base == "go.mod":
            try:
                text = fp.read_text(encoding="utf-8", errors="replace")
            except Exception:
                continue
            in_block = False
            for raw in text.splitlines():
                s = raw.strip()
                if s.startswith("require ("):
                    in_block = True
                    continue
                if in_block and s == ")":
                    in_block = False
                    continue
                mm = None
                if in_block:
                    mm = re.match(r"(\S+)\s+v[\w.\-+]+", s)
                elif s.startswith("require "):
                    mm = re.match(r"require\s+(\S+)\s+v[\w.\-+]+", s)
                if mm:
                    pkg = mm.group(1)
                    if go_module and (pkg == go_module or pkg.startswith(go_module + "/")):
                        continue
                    out.add(pkg.lower())
                    out.add(_go_pkg_ident(pkg))
        elif base == "Cargo.toml":
            try:
                text = fp.read_text(encoding="utf-8", errors="replace")
            except Exception:
                continue
            cur = ""
            for raw in text.splitlines():
                s = raw.strip()
                if s.startswith("[") and s.endswith("]"):
                    cur = s.strip("[]").strip()
                    continue
                if cur.endswith("dependencies"):
                    mm = re.match(r"([A-Za-z0-9_-]+)\s*=", s)
                    if mm and mm.group(1) not in ("version", "features", "default-features",
                                                  "optional", "path", "git", "package"):
                        add_pkg(mm.group(1))
    return out


def _build_external_index(root: Path) -> Dict[str, Set[str]]:
    """扫一个绑定库：返回 `{"names": 外部依赖名, "defined": 仓库内定义的类型/函数名}`。"""
    names: Set[str] = set()
    defined: Set[str] = set()
    fmap = _file_map(root)
    files: List[Tuple[str, Path, str]] = []
    for low_rel, fp in fmap.items():
        parts = low_rel.split("/")
        if any(p in _DEP_SKIP_DIRS for p in parts[:-1]):
            continue
        ext = parts[-1].rsplit(".", 1)[-1] if "." in parts[-1] else ""
        files.append((low_rel, fp, ext))

    py_local = _py_local_modules(files)
    go_module = ""
    gomod_fp = fmap.get("go.mod")
    if gomod_fp is not None:
        try:
            m = _GO_MODULE_RE.search(gomod_fp.read_text(encoding="utf-8", errors="replace"))
            if m:
                go_module = m.group(1).strip()
        except Exception:
            go_module = ""
    names |= _manifest_names(files, go_module)

    for _low_rel, fp, ext in files:
        if ext not in _DEP_SRC_EXTS:
            continue
        try:
            if fp.stat().st_size > _MAX_DEP_SCAN_BYTES:
                continue
            text = fp.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        for m in _REPO_QUALIFIED_HEAD_RE.finditer(text):
            names.add(m.group(1).lower())
        for m in _REPO_NEW_RE.finditer(text):
            names.add(m.group(1).lower())
        if ext in ("java", "kt", "kts", "scala", "groovy"):
            for m in _JAVA_IMPORT_RE.finditer(text):
                target = (m.group(1) or "").strip()
                if not target or target.endswith(".*"):
                    continue
                for seg in target.split("."):
                    if seg[:1].isupper():
                        names.add(seg.lower())
                if m.group(2):
                    names.add(m.group(2).lower())     # `import a.b.C as D`（Kotlin）
            defined |= {m.group(1).lower() for m in _JAVA_DEF_RE.finditer(text)}
        elif ext in ("py", "pyi"):
            n, d = _scan_python(text, py_local)
            names |= n
            defined |= d
        elif ext in ("ts", "tsx", "js", "jsx", "mjs", "cjs", "vue", "svelte"):
            n, d = _scan_js(text)
            names |= n
            defined |= d
        elif ext == "go":
            n, d = _scan_go(text, go_module)
            names |= n
            defined |= d
        elif ext == "rs":
            n, d = _scan_rust(text)
            names |= n
            defined |= d
        elif ext == "cs":
            n, d = _scan_csharp(text)
            names |= n
            defined |= d
        elif ext == "php":
            n, d = _scan_php(text)
            names |= n
            defined |= d
        elif ext == "rb":
            n, d = _scan_ruby(text)
            names |= n
            defined |= d
        else:
            n, d = _scan_cpp(text)
            names |= n
            defined |= d
    return {"names": names, "defined": defined}


def _external_index_for_roots(roots: Optional[List[Any]]) -> Tuple[Set[str], Set[str]]:
    names: Set[str] = set()
    defined: Set[str] = set()
    for raw in roots or []:
        # 兼容调用方直接传 bindings（形如 {"local_path": ...}）而不是 Path 列表
        if isinstance(raw, dict):
            raw = raw.get("local_path") or ""
        if not raw:
            continue
        root = Path(str(raw))
        key = str(root)
        cached = _IMPORT_CACHE.get(key)
        if cached is None:
            try:
                cached = _build_external_index(root)
            except Exception:
                cached = {"names": set(), "defined": set()}
            _IMPORT_CACHE[key] = cached
        names |= cached.get("names") or set()
        defined |= cached.get("defined") or set()
    return names, defined


def repo_imported_classes(roots: Optional[List[Any]]) -> Set[str]:
    """绑定库里 import / require / 包清单声明过的外部依赖名并集（兼容旧名）。

    小写归一；含类名、模块名、别名、包名。按 root 缓存，随 `invalidate_bindings` 失效。
    """
    return _external_index_for_roots(roots)[0]


def repo_defined_names(roots: Optional[List[Any]]) -> Set[str]:
    """绑定库源码里真实定义的类型 / 函数名并集（小写），按 root 缓存。"""
    return _external_index_for_roots(roots)[1]


def _symbol_keys(symbol: str) -> List[str]:
    """`Class.method` / `pkg.module.func` / `a->b` → 依次取前缀做查表键（小写）。

    `os.path.join` → `["os", "os.path", "os.path.join"]`；`np.array` → `["np", "np.array"]`。
    前缀都查，是因为依赖名可能是顶层包（`import os`）、子模块（`import os.path`）或别名
    （`import numpy as np`）任意一种形态对应上的。
    """
    raw = str(symbol or "").strip().strip("`'\"()（）")
    if not raw:
        return []
    raw = raw.replace("::", ".").replace("->", ".")
    raw = re.sub(r"<[^>]*>", "", raw)
    raw = re.sub(r"\(.*$", "", raw).strip()
    parts = [p for p in re.split(r"[./\\#]+", raw) if p and p not in ("*",)]
    keys: List[str] = []
    for i in range(1, min(len(parts), 4) + 1):
        k = ".".join(p.lower() for p in parts[:i])
        if k not in keys:
            keys.append(k)
    return keys


def is_external_symbol(symbol: str, roots: Optional[List[Path]] = None) -> bool:
    """符号是否属于外部依赖（任意语言的 stdlib / 第三方包 / 内部框架 jar）。

    唯一判据入口：
      ① 内置表 `_EXTERNAL_CLASS_NAMES`（各语言常见 stdlib / 第三方导出名）；
      ② 绑定库源码的依赖证据（import/require/using/use/包清单里的外部包名、模块名、别名）。
    只用于「符号在本地仓库里找不到定义」时的免责；本地已有定义时调用方不会走到这里。
    """
    keys = _symbol_keys(symbol)
    if not keys:
        return False
    if any(k in _EXTERNAL_CLASS_NAMES for k in keys):
        return True
    if not roots:
        return False
    names, _defined = _external_index_for_roots(roots)
    return any(k in names for k in keys)


def is_external_class(name: str, roots: Optional[List[Path]] = None) -> bool:
    """兼容旧名：`is_external_symbol` 的别名（参数可以是类名 / `Class.method` / 模块函数）。"""
    return is_external_symbol(name, roots)


def verify_code_lines(evidence: List[str], bindings: List[Dict[str, Any]],
                      iface: str = "", require_lines: bool = True) -> Dict[str, Any]:
    """精确核验每条代码引用：`{checked, bad: [{token, reason}]}`。

    `bad` 的 reason 取三类：`缺行号` / `行号越界（文件共 N 行）` / `行 N 附近无引用符号…`。
    - 路径引用 `path:line`：文件须存在（不存在交给 `verify_evidence` 报，避免双报）、
      行号在 [1, 文件行数]、行 ±2 窗口须含 `iface` 里的方法名或 token 里写的 `:方法()` 符号；
      无显式符号时退回「该行是真实代码行」。
    - 光类名符号 `Class:line`：按 stem 找文件，其余同上。
    `checked=False`（任一库未 clone / 无本地目录）时不判，返回空 bad。
    """
    if not require_lines:
        return {"checked": False, "bad": []}
    binds = [b for b in (bindings or []) if b]
    if any(not (b.get("local_path") or "") for b in binds):
        return {"checked": False, "bad": []}
    roots = _roots(binds)
    if not roots:
        return {"checked": False, "bad": []}

    # 接口列里的 `Class.method` → 方法名，作为「该行须含此符号」的硬锚点。
    # 只认 Java 类名风格（大写开头的标识符）：topic: order.paid 的 `paid` 不是方法，
    # 拿它当符号锚点会把合法 MQ 契约误杀（实测 RESEARCH_ORDER 的 order.paid）。
    iface_method = ""
    m = re.search(r"\b[A-Z]\w*\.(\w+)\b", iface or "")
    if m:
        iface_method = m.group(1)

    bad: List[Dict[str, str]] = []

    def _add(token: str, reason: str) -> None:
        if not any(x["token"] == token and x["reason"] == reason for x in bad):
            bad.append({"token": token, "reason": reason})

    def _check_resolved(fp: Optional[Path], token: str, line_s: str,
                        end_s: Optional[str], symbols: Set[str]) -> None:
        if fp is None:
            return                       # 文件不存在由路径判据报，避免同一条出两条提示
        try:
            lines = fp.read_text(encoding="utf-8", errors="replace").splitlines()
        except Exception:
            return
        start = int(line_s)
        end = int(end_s) if end_s else start
        if start < 1 or start > len(lines) or end > len(lines) or start > end:
            _add(token, f"行号越界（文件共 {len(lines)} 行）")
            return
        window = "\n".join(lines[max(0, start - 3): min(len(lines), end + 2)])
        if symbols:
            if not any(re.search(r"\b" + re.escape(s) + r"\b", window) for s in symbols):
                _add(token, f"行 {start} 附近无引用符号（{'/'.join(sorted(symbols))}）")
        elif not any(x.strip() for x in window.splitlines()):
            # 无显式符号可交叉核对时，只要求该行非空行——真正的强制力在「有符号必须对得上」
            # 与「行号不得越界」两处；这里再苛求关键字只会误杀注释行 / 纯数据文件。
            _add(token, f"行 {start} 是空行")

    for raw in evidence or []:
        text = raw or ""
        for m in _PATH_LINE_RE.finditer(text):
            token = m.group(0)
            rel, line_s = m.group("path"), m.group("line")
            if not line_s:
                _add(token, "缺行号")
                continue
            # token 里显式写的 :方法()（如 Foo.java:42(doPre)）也算锚点
            syms: Set[str] = set()
            after = text[m.end():m.end() + 60]
            meth = re.match(r"\s*[（(]\s*(\w+)\s*(?:\(\s*\))?\s*[）)]", after)
            if meth:
                syms.add(meth.group(1))
            if iface_method:
                syms.add(iface_method)
            _check_resolved(_resolve_file(rel, roots), token, line_s, m.group("end"), syms)
        for m in _SYMBOL_LINE_RE.finditer(text):
            token = m.group(0)
            syms = {m.group("sym")}
            if iface_method:
                syms.add(iface_method)
            fp = None
            for root in roots:
                for k, v in _file_map(root).items():
                    if k.rsplit("/", 1)[-1].rsplit(".", 1)[0] == m.group("sym").lower():
                        fp = v
                        break
                if fp is not None:
                    break
            _check_resolved(fp, token, m.group("line"), m.group("end"), syms)
    return {"checked": True, "bad": bad}


# ---------------------------------------------------------------------------
# 「真实行号定位」（2026-12-02，用户报「重跑后依然没有改正」）
#
# 问题不是模型不知道该写行号——驳回意见已经反复要求了；问题是它**拿不到行号**：
# 行号只能抄注入上下文里的 `L<n>:`，而驳回点名的文件（如 IAssTaskRpcService.java）
# 常常没被选进「关键源码」片段，模型看不到源码，就只能省略行号、再被同样的门禁拦下，
# 形成「重跑→同样报错」的死循环。
#
# 所以闭环里要补一环：门禁既然能核出行号不对，也就能算出正确行号。这里按驳回意见里的
# `<文件路径>` + `<接口类.方法>` 在绑定库定位真实行，供反馈注入块直接给出「定位表」——
# 模型只需抄，不必自己读仓库、也不必猜。
# ---------------------------------------------------------------------------

# 驳回意见里的分组形态：`「IAssTaskRpcService.taskCallBack」→ path1（缺行号）、path2（缺行号）`
_FB_GROUP_RE = re.compile(r"「(?P<iface>[^」]+)」\s*(?:→|->)\s*(?P<paths>[^；;。]+)")
# 注释行不算符号命中（接口文件常有示例代码放在注释里）
_COMMENT_LINE_RE = re.compile(r"^\s*(?://|/\*|\*|#)")


def _resolve_with_root(rel: str, roots: List[Path]) -> Tuple[Optional[Path], Optional[Path]]:
    """`_resolve_file` 的变体：同时返回命中的 root，便于给出**仓库内真实相对路径**。"""
    for root in roots:
        fp = _resolve_file(rel, [root])
        if fp is not None:
            return fp, root
    return None, None


def _find_decl_line(lines: List[str], symbol: str) -> Optional[int]:
    """在源码里定位符号声明行：优先 `Class.method(` / `class|interface|enum X`，退化为首次出现。"""
    if not symbol:
        return None
    decl = re.compile(
        r"\b(?:class|interface|enum|record)\s+" + re.escape(symbol) + r"\b"
        r"|\b" + re.escape(symbol) + r"\s*\(")
    loose = re.compile(r"\b" + re.escape(symbol) + r"\b")
    fallback: Optional[int] = None
    for i, raw in enumerate(lines, 1):
        if _COMMENT_LINE_RE.match(raw):
            continue
        if decl.search(raw):
            return i
        if fallback is None and loose.search(raw):
            fallback = i
    return fallback


_JAVA_NON_SYMBOL = {
    "package", "import", "public", "private", "protected", "static", "final",
    "class", "interface", "enum", "record", "extends", "implements", "return",
    "new", "if", "else", "for", "while", "switch", "case", "break", "continue",
    "try", "catch", "finally", "throw", "throws", "void", "int", "long",
    "boolean", "double", "float", "byte", "short", "char", "String", "List",
    "Map", "Set", "Object", "Integer", "Long", "Boolean", "true", "false", "null",
    "super", "this",
}


def symbol_on_line(raw_line: str) -> str:
    """从一行真实源码里取出**该行自己的**声明符号（字段 / 变量 / 方法名）。

    用途：当候选引用的符号与行号对不上时（`TripleMchParamConfig.java:30(TripleMchParamConfig)`
    而第 30 行是 `private String tripleMchId;`），把证据改写成该行真正有的符号，
    而不是硬让模型去抄一个门禁必判「该行附近无此符号」的行号。只做确定性语法形态识别，
    不猜业务语义；识别不到返回空串，调用方再回落到声明行定位。
    """
    code = str(raw_line or "").strip()
    if not code or _COMMENT_LINE_RE.match(code):
        return ""
    # 去掉行尾注释（不碰字符串里的 // 就先粗切，够用于声明行识别）
    code = re.split(r"//", code, 1)[0].strip().rstrip(";")
    if not code:
        return ""
    # 类型声明：class / interface / enum / record Foo
    m = re.search(r"\b(?:class|interface|enum|record)\s+([A-Za-z_]\w*)", code)
    if m:
        return m.group(1)
    # 字段 / 局部变量：`private String tripleMchId`、`List<X> list = ...`、
    # `ResponseModel taskCallBack(...)` 之类取「类型后、等号/分号前」的标识符。
    decl = re.match(
        r"^(?:(?:public|private|protected|static|final|transient|volatile|synchronized|abstract|native)\s+)*"
        r"[\w$.<>\[\],\s?]+?\s+([A-Za-z_]\w*)\s*(?:=|;|,|$)", code)
    if decl and decl.group(1) not in _JAVA_NON_SYMBOL:
        return decl.group(1)
    # 方法声明：`public ResponseModel taskCallBack(OrderCallBackDto dto)`
    meth = re.match(
        r"^(?:(?:public|private|protected|static|final|synchronized|abstract|native)\s+)*"
        r"[\w$.<>\[\],\s?]+?\s+([A-Za-z_]\w*)\s*\(", code)
    if meth and meth.group(1) not in _JAVA_NON_SYMBOL:
        return meth.group(1)
    # 变量赋值：`merchantParamConfigList = ...` / `params = ...`
    assign = re.match(r"^(?:[\w$.<>\[\],\s?]+?\s+)?([a-z_][A-Za-z0-9_]*)\s*=", code)
    if assign and assign.group(1) not in _JAVA_NON_SYMBOL:
        return assign.group(1)
    return ""


def evidence_line(path: str, symbol: str, line: int) -> str:
    """把「定位到的真实行」渲染成**整行可复制**的证据串。

    为什么不再让模型自己拼：定位表原先给的是 `Xxx.java（Sym → :14）`，模型要自己
    还原完整相对路径、再把符号挪进括号——两处格式推断，任一步错就又写回「缺行号」。
    这里直接产出最终形态 `证据：<相对路径>:<行号>(<符号>)`，模型只需整行替换。
    """
    return f"证据：{path}:{int(line)}({symbol})"


def ref_snippet(path: str, line: int, bindings: List[Dict[str, Any]],
                ctx: int = 1) -> List[str]:
    """返回定位行前后的源码行（`L<n>: 原文`），供注入块展示。

    只给行号、不给源码时，模型常因为「这段源码没出现在我的上下文里」而不敢照抄，
    又退回不写行号——同一拦截第三轮复现。把真实源码行摆出来，等于让模型亲眼看到，
    与「行号只能抄注入片段」的规则自洽。
    """
    roots = _roots([b for b in (bindings or []) if b and b.get("local_path")])
    if not roots:
        return []
    fp, _root = _resolve_with_root(path, roots)
    if fp is None:
        return []
    try:
        src = fp.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception:
        return []
    if not (1 <= line <= len(src)):
        return []
    lo = max(1, line - ctx)
    hi = min(len(src), line + ctx)
    return [f"L{i}: {src[i - 1]}" for i in range(lo, hi + 1)]


def locate_ref_lines(text: str, bindings: List[Dict[str, Any]],
                     max_files: int = 12) -> List[Dict[str, Any]]:
    """从门禁驳回文本里抽取代码引用，并在绑定库定位真实行号。

    返回 `[{"file": 仓库内相对路径, "refs": [{"symbol": 方法/类名, "line": 行号}]}]`；
    定位不到（未 clone / 文件不存在 / 符号找不到）一律不返回该条——宁可少给，
    也不给一个可能错的行号（给错行号比不给更糟：模型会照抄，然后被判「该行无此符号」）。
    """
    binds = [b for b in (bindings or []) if b]
    if not binds or any(not (b.get("local_path") or "") for b in binds):
        return []
    roots = _roots(binds)
    if not roots:
        return []

    out: Dict[str, Dict[str, Any]] = {}
    for grp in _FB_GROUP_RE.finditer(text or ""):
        iface = grp.group("iface") or ""
        # `Class.method` → 方法名；REST 路径 / topic 形态没有方法锚点，只按类声明定位
        mm = re.search(r"\b([A-Z]\w*)\.(\w+)\b", iface)
        iface_cls = mm.group(1) if mm else ""
        method = mm.group(2) if mm else ""
        for rel in dict.fromkeys(_PATH_RE.findall(grp.group("paths") or "")):
            if len(out) >= max_files:
                break
            fp, root = _resolve_with_root(rel, roots)
            if fp is None or root is None:
                continue
            try:
                lines = fp.read_text(encoding="utf-8", errors="replace").splitlines()
            except Exception:
                continue
            real_rel = os.path.relpath(str(fp), str(root)).replace("\\", "/")
            # 接口文件用它自己的方法名定位；DTO / 实体等非接口文件用**类名**定位（类声明行）。
            # 这里必须区分：门禁核的是「该行 ±2 行内有没有引用的符号」，DTO 里根本没有
            # 接口方法名，给个方法名会让模型写出「行号对、符号对不上」的引用，照样被拦。
            stem = Path(fp).stem
            is_iface_file = bool(iface_cls) and stem == iface_cls
            symbol = method if (is_iface_file and method) else stem
            line = _find_decl_line(lines, symbol) or _find_decl_line(lines, stem)
            if not line:
                continue
            slot = out.setdefault(real_rel, {"file": real_rel, "refs": []})
            if not any(r["symbol"] == symbol and r["line"] == line for r in slot["refs"]):
                slot["refs"].append({"symbol": symbol, "line": line,
                                     "kind": "method" if symbol == method and is_iface_file
                                     else "class"})
    return list(out.values())


# 成员名在仓库里是否出现（P1-④）：按 (root, member) 缓存，随索引缓存同一生命周期。
_MEMBER_SCAN_CACHE: Dict[str, bool] = {}
_MEMBER_SRC_EXTS = frozenset({"java", "kt", "kts", "scala", "py", "ts", "tsx", "js",
                              "jsx", "go", "rb", "php", "cs"})
# 通用方法名：常由 Lombok / 框架代理 / 反射生成，或作为提示词动作词出现在注释/调用点；
# 搜不到不硬判为臆造（P1-④ 误杀保护），仍只记 suspect。
_GENERIC_MEMBERS = frozenset({
    "get", "set", "is", "has", "handle", "process", "execute", "run", "call",
    "create", "update", "delete", "save", "find", "list", "query", "select",
    "insert", "build", "init", "main", "tostring", "equals", "hashcode",
    "close", "open", "send", "receive", "start", "stop", "add", "remove",
    "before", "after", "apply", "accept", "test", "accept",
})
_GENERIC_MEMBER_PREFIX_RE = re.compile(r"^(?:get|set|is|has|handle|on|do)[A-Z_:]")


def is_generic_member(member: str) -> bool:
    """通用方法名（get/set/handle 等）→ 成员级存在性判定放宽松，只记 suspect。"""
    m = (member or "").strip()
    if not m:
        return True
    return m.lower() in _GENERIC_MEMBERS or bool(_GENERIC_MEMBER_PREFIX_RE.match(m))


# Lombok / 注解处理器会在编译期凭空生成成员（getter/setter/builder/构造器），
# 或把接口方法映射到生成的 Impl——源码里 grep 不到不代表成员是臆造的（P1-④ 误杀保护）。
_ANN_GENERATED_RE = re.compile(
    r"@(?:Data|Getter|Setter|Builder|SuperBuilder|Value|Accessors|With|Wither|"
    r"AllArgsConstructor|NoArgsConstructor|RequiredArgsConstructor|Delegate|Mapper)\b")
_OWNER_OPEN_CACHE: Dict[str, str] = {}


def member_owner_open(cls: str, roots: List[Path]) -> str:
    """owner 类是否「成员归属开放」——返回原因文案，空串表示封闭（可证伪）。

    两种情形下「源码里搜不到该成员」不能证明它是臆造，只能降级 suspect 并提示补行号：
    1. 类/文件用了 Lombok 等注解处理器（@Data/@Builder/@Getter…），成员编译期才生成；
    2. 类声明了继承（extends / implements / 隐式继承列表），父类或依赖 jar 里的成员在
       本仓库源码中不可见。
    只读 owner 同名文件（最多 4 个），按 `(root, cls)` 缓存，随索引缓存同一生命周期失效。
    """
    name = (cls or "").strip()
    if not name:
        return ""
    pts = [Path(str(r)) for r in (roots or []) if r and Path(str(r)).is_dir()]
    if not pts:
        return ""
    low = name.lower()
    todo: List[Path] = []
    for root in pts:
        key = f"{root}|{low}"
        if key in _OWNER_OPEN_CACHE:
            if _OWNER_OPEN_CACHE[key]:
                return _OWNER_OPEN_CACHE[key]
            continue
        todo.append(root)
    if not todo:
        return ""
    esc = re.escape(name)
    inh_re = re.compile(
        r"\b(?:class|interface|record|enum)\s+" + esc + r"\b[^\n;{]*\b(?:extends|implements)\b"
        r"|\bclass\s+" + esc + r"\s*\(", re.I)
    kt_re = re.compile(r"\bclass\s+" + esc + r"\b[^\n{]*\s:\s*\w", re.I)
    for root in todo:
        reason = ""
        fmap = _file_map(root)
        cands = [fp for rel, fp in fmap.items()
                 if rel.rsplit("/", 1)[-1].split(".", 1)[0] == low
                 and rel.rsplit(".", 1)[-1] in _MEMBER_SRC_EXTS]
        for fp in cands[:4]:
            try:
                text = fp.read_text(encoding="utf-8", errors="replace")
            except Exception:
                continue
            if _ANN_GENERATED_RE.search(text):
                reason = "类使用了注解处理器（Lombok/MapStruct 等），成员可能由编译期生成"
                break
            if inh_re.search(text) or kt_re.search(text):
                reason = "类声明了继承/实现，成员可能来自父类或依赖包（源码不可见）"
                break
        _OWNER_OPEN_CACHE[f"{root}|{low}"] = reason
        if reason:
            return reason
    return ""


def member_declared_in_repo(member: str, roots: List[Path],
                            owner: str = "") -> bool:
    """仓库源码里能否找到该成员名（回仓库 grep 的唯一入口，复用 `_find_decl_line`）。

    只用于「类已核到、成员未在清单/行号上核验且无行号」的兜底判定（P1-④）：
    真类 + 假方法（`OrderService.lackCommit()`）是最典型的杜撰形态，但无行号时旧实现
    一律只记 suspect 放行。现在搜不到且不是通用词就计入 fabricated；搜到则照常放行。
    先扫 owner 同名文件再扫其余源码，快速子串预筛后再交给 `_find_decl_line` 确认。
    """
    m = (member or "").strip()
    if not m:
        return False
    pts = [Path(str(r)) for r in (roots or []) if r and Path(str(r)).is_dir()]
    if not pts:
        return False
    low = m.lower()
    todo: List[Path] = []
    for root in pts:
        key = f"{root}|{low}"
        if key in _MEMBER_SCAN_CACHE:
            if _MEMBER_SCAN_CACHE[key]:
                return True
            continue
        todo.append(root)
    if not todo:
        return False
    owner_stem = (owner or "").strip().lower()
    for root in todo:
        fmap = _file_map(root)
        files = [(k, v) for k, v in fmap.items()
                 if k.rsplit(".", 1)[-1] in _MEMBER_SRC_EXTS]
        files.sort(key=lambda kv: 0 if (owner_stem and
                                        Path(kv[0]).stem.lower() == owner_stem) else 1)
        found = False
        for _low_rel, fp in files:
            try:
                text = fp.read_text(encoding="utf-8", errors="replace")
            except Exception:
                continue
            if m not in text:
                continue
            if _find_decl_line(text.splitlines(), m) is not None:
                found = True
                break
        _MEMBER_SCAN_CACHE[f"{root}|{low}"] = found
        if found:
            return True
    return False


def reset_index_cache() -> None:
    """清空全部索引缓存（测试用）。生产路径请用 `invalidate_bindings`。"""
    _INDEX_CACHE.clear()
    _FILE_MAP_CACHE.clear()
    _MEMBER_SCAN_CACHE.clear()
    _OWNER_OPEN_CACHE.clear()
    _IMPORT_CACHE.clear()


def invalidate_bindings(bindings: Optional[List[Dict[str, Any]]] = None) -> int:
    """让索引缓存失效（构建改码 / 绑定路径变更后调用），返回清掉的 root 数。

    为什么必须显式失效：`_index` / `_file_map` 是**进程级**缓存，缓存的是「仓库里有哪些
    文件」。forge 后端是长驻进程，而 build 阶段会新增文件——不失效的话，这时再跑 research
    或台账准入核验，新建的真实文件会被当成「臆造路径」而拦下，直到重启 8011。这类误判
    只发生在「先构建、后核验」的顺序里，很难复现，但每次发生都是把人真的东西判成假的。

    传 `bindings` 时只清这些绑定库的 root（其它仓库的缓存不受影响，省一次 walk）；
    不传则全清（绑定增删 / 路径未知时用，宁多清一次也不留错）。
    """
    if not bindings:
        reset_index_cache()
        _reset_code_fact_caches()
        return -1
    roots: List[Path] = []
    for b in bindings:
        lp = (b or {}).get("local_path") or ""
        if lp:
            roots.append(Path(lp))
    if not roots:
        # 绑定都还没 clone：无从定位具体 root，保守全清（下次核验自然会重新判「不可核验」）
        reset_index_cache()
        _reset_code_fact_caches()
        return 0
    n = 0
    for root in roots:
        key = str(root)
        for cache in (_INDEX_CACHE, _FILE_MAP_CACHE, _IMPORT_CACHE):
            if cache.pop(key, None) is not None:
                n += 1
        prefix = f"{key}|"
        for cache in (_MEMBER_SCAN_CACHE, _OWNER_OPEN_CACHE):
            for mk in [k for k in cache if k.startswith(prefix)]:
                cache.pop(mk, None)
    _reset_code_fact_caches(roots)
    return n


def _reset_code_fact_caches(roots: Optional[List[Path]] = None) -> None:
    """清「接口索引」与「漏写反查」的进程级缓存（构建改码 / 绑定变更后调用）。

    这两处缓存都带 TTL（600s），不清也会自愈；但「构建刚加完接口 → 立刻打开台账」
    这 10 分钟里会显示「接口不存在 / 交互漏写」，正是最容易被当成真问题去排查的时刻。
    与证据索引同一个失效入口（本函数），避免出现「一处清了、另一处还挂着旧事实」。

    延迟导入：`endpoints` / `discover` 都依赖 `flow`，模块顶层互相 import 会绕成环。
    """
    from . import discover, endpoints
    if roots is None:
        endpoints._INDEX_CACHE.clear()
        discover.clear_cache()
        return
    for root in roots:
        key = str(root)
        endpoints._INDEX_CACHE.pop(key, None)
        discover._FACT_CACHE.pop(key, None)


def verify_evidence(evidence: List[str],
                    bindings: List[Dict[str, Any]]) -> Dict[str, Any]:
    """校验一条证据里引用的代码，返回 `{checked, missing, found}`。

    两类引用都核（2026-11-24「引用的代码要先验证存在性」）：
      1. 带源码扩展名的相对路径 → `_exists`（完整路径 / 尾部 2 段）；
      2. 纯类名 / 接口符号（Dto/Listener/Controller…）→ 在索引里按**文件名 stem** 核对，
         大小写不敏感。此前纯类名不产生缺失项，于是 `AfterSaleNotifyReqDto` 这种凭空写的
         类名畅通无阻——这正是截图臆造条目里「路径核不到但类名照样写」的口子。

    覆盖去重：某符号若已被同条里一条**核到的真实路径**包含（路径里的文件名就是该类名），
    不再单独核——否则 `.../YeshangCardPayService.java:doPre()` 会被正确地判为已核实路径，
    却因符号名恰好等于文件名而被重复计一次缺失。路径本身核不到时，符号照常独立核。

    库缺失语义：任一绑定库没 clone 时放弃判定（checked=False），避免把属于那个库的真实
    路径/符号误判为不存在。「调研阶段做规划」由 planning_in_research 独立承担。
    `found`（可核实引用数）保留做诊断，但判定不再依赖它（见 fabricated_evidence）。
    """
    binds = [b for b in (bindings or []) if b]
    # 有绑定库没给本地目录（未 clone）：无法排除「这条路径属于那个库」，硬判会误杀真实
    # 证据（实测：只给对端 local_path、本系统没给时，本系统真实存在的 Java 文件被判「找不到」）。
    if any(not (b.get("local_path") or "") for b in binds):
        return {"checked": False, "missing": [], "found": 0}
    roots = _roots(binds)
    if not roots:
        return {"checked": False, "missing": [], "found": 0}
    indexes = [ix for ix in (_index(r) for r in roots) if ix is not None]
    if not indexes:
        return {"checked": False, "missing": [], "found": 0}

    # 文件名 stem 集合（小写）：纯类名符号按它核对。索引里的路径都是小写 / 分隔。
    stems: Set[str] = set()
    for idx in indexes:
        for p in idx:
            base = p.rsplit("/", 1)[-1]
            stem = base.rsplit(".", 1)[0] if "." in base else base
            if stem:
                stems.add(stem)

    # 仓库源码里真实定义的类型 / 函数名（任意语言）：Python 类埋在 snake_case 文件、
    # TS 一个文件多个类，只按文件名 stem 核会把它们误判成缺失。
    defined = repo_defined_names(roots)

    missing: List[str] = []
    found = 0
    for ev in evidence or []:
        raw = ev or ""
        # 先把本条里能核到的路径记下来，用于判断符号是否已被真实路径覆盖
        verified_path_stems: Set[str] = set()
        for cand in {_normalize(m.group(0)) for m in _PATH_RE.finditer(raw)}:
            if not cand:
                continue
            if _exists(cand, roots, indexes):
                found += 1
                base = cand.rsplit("/", 1)[-1].lower()
                verified_path_stems.add(base.rsplit(".", 1)[0] if "." in base else base)
            elif cand not in missing:
                missing.append(cand)
        # 纯类名符号：未被本条已核实路径覆盖的，按 stem 核对
        for m in _CODE_SYMBOL_RE.finditer(raw):
            sym = m.group(0)
            sym_low = sym.lower()
            if sym_low in verified_path_stems:
                continue
            if sym_low in stems or sym_low in defined:
                found += 1
            elif is_external_symbol(sym, roots):
                pass                 # 外部类 / 依赖 jar 中的类：本地没有定义，不判缺失
            elif sym not in missing:
                missing.append(sym)
    return {"checked": True, "missing": missing, "found": found}


def unverifiable_evidence(evidence: List[str],
                          bindings: List[Dict[str, Any]]) -> Tuple[bool, List[str]]:
    """`verify_evidence` 的二元组薄封装：`(checked, missing)`。"""
    res = verify_evidence(evidence, bindings)
    return bool(res["checked"]), list(res["missing"])


# 「证据臆造」判据的唯一来源。research 门禁（research.py）与台账入账准入（endpoints.py）
# 必须都调它——曾经两处各写一套「checked + found==0 + 无豁免」，迟早漂移。
# 语义与既有 verify_evidence 一致：checked=False（库没 clone）不判；一条可核实
# 路径都没有才判。
#
# 「引用的代码要先验证存在性」（2026-11-24 二次收紧）：
#   - 过去「未验证」标注是免检令牌（已反转：peer_unresearched 不再改变判定）；
#   - 再过去只要 found>0（有一条真路径）就整体放过——于是本侧真路径 + 对端假路径 / 假类名
#     混在一条里照样入账，截图臆造三连正是这种形态。
#   现在逐条核：任一引用（路径或纯类名符号）核不到即判臆造，与同条里有没有真路径无关。
#   合法写法靠「根本不写核不到的引用」来满足——对端未调研就只写「待对端调研确认」文字，
#   不填具体类名/路径；这类文字不产生引用 token，自然不会被判。
# 保留的两处保护（在调用方，不在这里）：external 准入免降级（外调调用点可能落未注入库）、
# iface_verified=True 免降级（接口本体已双侧命中，证据写歪不改契约事实）。
def fabricated_evidence(evidence: List[str], bindings: List[Dict[str, Any]],
                        peer_unresearched: bool = False) -> List[str]:
    """返回核不到的代码引用（路径或类名符号）列表；不该判时返回空列表。

    - `evidence` 为空（无任何引用）→ 不判，交给「缺少真实代码依据」那道门禁；
    - `checked=False`（有绑定库未 clone）→ 不判，物理上无法核实；
    - 任一引用核不到（missing 非空）→ 判臆造，**与 found 多少、是否标注未调研无关**。
    """
    if not evidence:
        return []
    rec = verify_evidence(evidence, bindings)
    if not rec["checked"]:
        return []
    if rec["missing"]:
        return list(rec["missing"])
    return []


# 行号臆造判据（2026-11-23）：与路径存在性正交的一道独立门禁。
# 调用方把 verify_code_lines 的 bad 列表转成人话；本函数只做单一判定，便于测试与复用。
def fabricated_code_lines(evidence: List[str], bindings: List[Dict[str, Any]],
                          iface: str = "", require_lines: bool = True) -> List[str]:
    """返回行号不合规的引用描述（缺行号 / 越界 / 该行无符号）；不该判返回空列表。"""
    if not evidence or not require_lines:
        return []
    rec = verify_code_lines(evidence, bindings, iface=iface, require_lines=require_lines)
    if not rec["checked"]:
        return []
    return [f"{x['token']}（{x['reason']}）" for x in rec["bad"]]


# 「调研阶段做规划」判据（2026-11-20 反转）。
# 原则：**需求调研阶段只记录现状事实，规划由单独的 Plan / Design 阶段完成**。
# 因此交互表里出现「需新建 / 需改造 / 新增（代码中尚无，待实现）」这类规划性内容，
# 本身就是不合规——不管它写的路径是真是假、是否挂了「待对端调研确认」豁免。
# 这与 fabricated_evidence 正交：后者判「证据路径是编的」，本判据判「这里根本不该谈规划」。
# 纯文本检测，不依赖代码库、不看对端豁免——规划内容无论落在哪一侧、证据是否可核实，
# 都不属于调研产出。
_PLANNING_RE = re.compile(
    r"需新建|需改造|待新建|待改造|计划新建|计划改造|待新增"
    r"|新增接口|新建接口|新写接口"
    r"|新增（代码中尚无|改造（代码中尚无|新增\(代码中尚无|改造\(代码中尚无"
)


def planning_in_research(evidence: List[str]) -> List[str]:
    """返回交互证据里属于「规划」的标记词列表；无规划内容返回空列表。

    判据：evidence 原文命中 `_PLANNING_RE`（需新建 / 需改造 / 新增接口 /
    新增（代码中尚无，待实现）等）即返回命中的标记词，供报错文案回显。

    - 不依赖代码库：规划内容不是「证据真假」问题，而是「阶段职责」问题；
    - 不看 peer_unresearched：对端未调研的合法标注是「待对端调研确认」，本身不含
      规划标记；一旦写了「需新建 XxxClient.java」就是本侧规划，不该蹭对端豁免。
    """
    out: List[str] = []
    for ev in evidence or []:
        for m in _PLANNING_RE.finditer(ev or ""):
            if m.group(0) not in out:
                out.append(m.group(0))
    return out


def suggest_paths(missing: List[str], bindings: List[Dict[str, Any]],
                  limit: int = 2) -> Dict[str, List[str]]:
    """为每个找不到的路径给出仓库内最可能的真实相对路径（仅供报错提示，绝不自动改写）。

    复用 `_index` 的真实路径白名单，按 basename 相似度排序（SequenceMatcher），
    只在有明确相近候选时返回——宁可不给建议，也不给误导性的假路径。判据与
    `_exists` 同源：候选本身必须是仓库里真实存在的相对路径。
    """
    if not missing:
        return {}
    # 仅供报错展示（research.py 只取 miss[:2]），限制处理数量避免 miss 很多时
    # 对全仓路径反复跑 SequenceMatcher 拖慢门禁。
    missing = missing[:6]
    roots = _roots(bindings)
    indexes = [ix for ix in (_index(r) for r in roots) if ix is not None]
    if not indexes:
        return {}
    # 所有真实路径（原始大小写，转成小写 key 供匹配、原值回显）
    real: Dict[str, str] = {}
    for root in roots:
        try:
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [d for d in dirnames
                               if d not in (".git", "node_modules", "target", "build", "dist", ".idea")]
                for f in filenames:
                    rel = os.path.relpath(os.path.join(dirpath, f), root).replace("\\", "/")
                    real.setdefault(rel.lower(), rel)
        except Exception:
            continue
    if not real:
        return {}
    out: Dict[str, List[str]] = {}
    for miss in missing:
        norm = _normalize(miss)
        base = norm.rsplit("/", 1)[-1].lower()
        # basename 完全相同或高度相似的候选；相似度阈值避免给出误导建议
        scored = []
        for low, orig in real.items():
            cand_base = low.rsplit("/", 1)[-1]
            if cand_base == base:
                score = 1.0
            elif base and (base in cand_base or cand_base in base):
                score = 0.85
            else:
                score = SequenceMatcher(None, base, cand_base).ratio()
                if score < 0.6:
                    continue
            # 目录后缀也近似时加分（同名文件很多时靠目录消歧）
            miss_dirs = norm.lower().split("/")[:-1]
            cand_dirs = low.split("/")[:-1]
            dir_bonus = 0.1 if miss_dirs and cand_dirs[-1:] == miss_dirs[-1:] else 0.0
            scored.append((score + dir_bonus, orig))
        scored.sort(key=lambda x: (-x[0], x[1]))
        picks = []
        for _, orig in scored:
            if orig not in picks:
                picks.append(orig)
            if len(picks) >= limit:
                break
        if picks:
            out[miss] = picks
    return out


def evidence_by_system(evidence: List[str],
                       bindings: List[Dict[str, Any]]) -> Dict[str, List[str]]:
    """把每条证据归到「它真实存在于哪个绑定代码库」。

    返回 `{系统 id: [证据原文…]}`，只含**至少有一条可核实路径**的系统。

    为什么需要「按系统归属」而不是「整体有没有证据」：跨系统契约的确认必须是
    **双方代码都能佐证**——只凭产出方一侧的路径就把契约标成「已确认」，等于让下游
    按「一半事实」施工（真实事故：C-3/C-4/C-5 三条已确认契约，正文都写着对端未验证）。
    归属判定用仓库级索引：路径在 A 仓存在即属 A 侧，不做跨仓模糊匹配。
    """
    out: Dict[str, List[str]] = {}
    scoped: List[Tuple[str, Path, Set[str]]] = []
    for b in bindings or []:
        sid = (b or {}).get("id") or ""
        lp = (b or {}).get("local_path") or ""
        if not sid or not lp:
            continue
        root = Path(lp)
        if not root.is_dir():
            continue
        idx = _index(root)
        if idx is not None:
            scoped.append((sid, root, idx))
    if not scoped:
        return out
    for ev in evidence or []:
        for cand in {_normalize(m.group(0)) for m in _PATH_RE.finditer(ev or "")}:
            if not cand:
                continue
            for sid, root, idx in scoped:
                if _exists(cand, [root], [idx]):
                    bucket = out.setdefault(sid, [])
                    if ev not in bucket:
                        bucket.append(ev)
                    break
    return out


def sides_covered(evidence_sides: Optional[Dict[str, Any]],
                  *system_ids: str) -> bool:
    """这些系统是否**每一方**都有可核实的代码证据。"""
    if not evidence_sides:
        return False
    for sid in system_ids:
        if not sid:
            return False
        if not (evidence_sides.get(sid) or []):
            return False
    return True
