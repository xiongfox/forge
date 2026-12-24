"""代码事实清单 · 纯数据层（无编排器依赖，可独立测试）。

这里只放「与仓库/存储无关」的东西：事实的字段口径、归并键、从正文里抽取引用的
正则、投影块的标题与收尾锚点。判定与读写在 `service.py` / `store.py` / `render.py`。

与 `forge/ledger/` 的区别（为什么不是一个子模块）：
  - ledger 是**跨系统契约**——两侧系统、需人工闭环、有确认面（文档勾选清单）；
  - facts 是**单系统代码事实**——文件/行号/符号是否存在，无需人工确认、无确认面。
两者共用 `ledger/evidence.py` 的核验原语（不另写一套存在性判定），但生命周期与
门禁语义完全不同，混在一起会让「台账 provisional」与「事实清单过期」互相污染。
"""

import hashlib
import re
from datetime import datetime
from typing import Any, Dict, List, Optional, Set, Tuple

# ---------------------------------------------------------------------------
# 事实的分层（决定它能被下游怎么用）
# ---------------------------------------------------------------------------
# ① citable   ：路径 + 真实行号 + 符号都核到了 —— 下游可以直接写「证据：path:line(符号)」。
# ② exists    ：只核到文件存在（没有可靠行号锚点）—— 下游可提该文件，引用前须自行 grep 取行号。
# ③ contract  ：来自契约台账的接口锚点（C-x）—— 是「已确认的约定」，不是仓库里读到的事实。
# ④ new       ：产出里声明为「新增」的类/接口——仓库里本就不该有，给模板避免下游瞎猜包名。
# 顺序即预算优先级：① 占大头，④ 只留极少量。任何一层为空都不影响其余层。
TIER_CITABLE = "citable"
TIER_EXISTS = "exists"
TIER_CONTRACT = "contract"
TIER_NEW = "declared_new"
TIER_ORDER = (TIER_CITABLE, TIER_EXISTS, TIER_CONTRACT, TIER_NEW)
TIER_LABELS = {
    TIER_CITABLE: "可直接引用（路径 + 行号 + 符号已核验）",
    TIER_EXISTS: "仅证明文件存在（引用前需自行取行号）",
    TIER_CONTRACT: "跨系统契约锚点（已确认约定，非代码现状）",
    TIER_NEW: "声明为新增（仓库中本不存在）",
}

# 事实自身状态：P0 只会产出 `verified`；`gone` 为 P2（构建后重扫）预留。
# 「核不到」的事实**不进清单**（而不是进清单再标假）——清单是白名单，白名单里的都必须真。
STATE_VERIFIED = "verified"
STATE_GONE = "gone"

# 来源（留痕：这条事实凭什么进清单）
SRC_RESEARCH = "research"      # 来源阶段产出里的代码证据，已通过存在性 + 行号核验
SRC_GAP = "gap"                # 《能力缺口对照表》的来源路径列（需求↔代码的显式对齐）
SRC_LEDGER = "ledger"          # 契约台账条目上的证据
SRC_MANUAL = "manual"          # 人工 pin
SRC_BUILD = "build_new"        # 构建后新增（P2）

# 投影块标题 / 收尾锚点（`render.py` 写、`strip_facts_projection` 按此整块摘除）
FACTS_HEADING = "# 代码事实清单（系统已核验，代码引用只能从这里取）"
FACTS_TAIL_ANCHOR = "以上条目由系统逐条在绑定的代码库中核验"
FACTS_TAIL = (
    f"{FACTS_TAIL_ANCHOR}，不是模型自述。引用本清单时**整行照抄**「证据：<相对路径>:<行号>(<符号>)」"
    "的形态：路径与行号都必须来自本清单，不得改写包名、不得自己估行号。"
    "清单里没有的本仓库文件/类/方法，只有两种合法写法：① 写明「新增」并给出完整目标路径；"
    "② 在《待确认事项》里声明「需代码核对：<说明>」；各语言标准库 / 第三方依赖里的符号"
    "（如 Collections、JSON、requests、BaseModel、useState、fmt）正常引用即可，不在此列。"
    "把清单外的本仓库名字当作既有代码引用，会被系统判为臆造并打回本阶段。"
)

_FACTS_HEADING_RE = re.compile(r"^#\s*代码事实清单（系统已核验")

# 引用某个事实的写法（正文里回指清单条目）：`[F-12]` / `（F-12）` / `F12`
FACT_REF_RE = re.compile(r"\bF-(\d{1,4})\b")

# ---------------------------------------------------------------------------
# 从阶段正文里抽取「代码引用」的正交口径
# ---------------------------------------------------------------------------
# 与 `ledger/common.py` 同源：证据段的引导词（「证据：」「代码依据：」…）
# 捕获段**不吃换行**：`[^；;。|]+` 会让 `证据：A.java:1` 后面没有句号时一路吞到文末，
# 于是同一段里第一条路径会认领后面几条的符号（实测把 `RiskGateService.java:8` 的
# symbol 标成上一行的 `PayFeignClient.java`，一次臆造被计成两条）。
_EVIDENCE_SEG_RE = re.compile(r"(?:代码证据|代码依据|证据|依据|来源)\s*[:：]\s*([^；;。|\n]+)")
# 认得的源码扩展名（**唯一源**）：`_PATH_LINE_RE` 按它认路径，`verify.py` 按它区分
# 「`X.java` 是文件名引用」还是「`X.method` 是成员引用」——两处口径必须一致，否则
# 正文里的真文件名会被当作类名去查成员，反被判假。
SOURCE_EXTS = ("java", "kt", "kts", "scala", "py", "ts", "tsx", "js", "jsx", "go", "rb",
               "php", "cs", "xml", "yaml", "yml", "sql", "properties")
_EXT_ALT = "|".join(SOURCE_EXTS)
# 带源码扩展名的路径，可带 `:行号` / `:起-止行`
_PATH_LINE_RE = re.compile(
    r"(?P<path>[\w./\\-]+\.(?:%s))"
    r"(?:\s*[:：]\s*(?P<line>\d{1,6})(?:\s*[-–~至]\s*(?P<end>\d{1,6}))?)?" % _EXT_ALT,
    re.I)
# 光类名也可带行号：`AfterSaleNotifyReqDto:42`
_SYMBOL_LINE_RE = re.compile(
    r"\b(?P<sym>[A-Z][A-Za-z0-9_]{2,})\s*[:：]\s*(?P<line>\d{1,6})")
# 紧跟路径/类名的括号符号：`PayClient.java:create()`、`PayFeignClient（pay）`
_PAREN_SYMBOL_RE = re.compile(r"[（(]\s*([A-Za-z_][\w.]{0,60})\s*[）)]")
# 驼峰 + 常见后缀：与 ledger 的 `_CODE_SYMBOL_RE` 同一意图（识别接口 / DTO / 组件类名）
_SYMBOL_RE = re.compile(
    r"\b[A-Z][A-Za-z0-9_]*(?:Controller|FeignClient|Client|ServiceImpl|Service|Listener|Consumer|"
    r"Producer|Handler|Mapper|Repository|Scheduler|Job|Task|Request|Response|Req|Resp|DTO|Dto|"
    r"VO|Vo|Entity|Model|Message|Event|Enum)\b")
# `Class.method(` 形态：给出类锚点与方法锚点
_MEMBER_RE = re.compile(r"\b([A-Z]\w*)\.([a-z_]\w*)\s*[(:（]?")
# 声明为新增的写法（与 ledger/endpoints 的 NEW_IFACE_HINT_RE 同口径，独立匹配正文）
_NEW_DECL_RE = re.compile(
    r"(?:新增|新建|待创建|待新增|新写)\s*[「\"'`]?([\w./$-]+\.(?:java|kt|kts|scala|py|ts|tsx|js|jsx|go|rb|php|cs))"
    r"[」\"'`]?", re.I)
# 包名形态的类全限定名（`com.x.order.dto.OrderCreateReq`）——只在「新增」语境里取，
# 避免把仓库里读不到的包名当成既有事实。
_NEW_FQN_RE = re.compile(
    r"(?:新增|新建|待创建|待新增|新写)[^。\n]{0,40}?\b((?:[a-z][\w]*\.){2,}[A-Z]\w*)")


def now_iso() -> str:
    return datetime.now().replace(microsecond=0).isoformat()


def facts_stamp_of(projection: str) -> Dict[str, Any]:
    """运行期注入水位线：记下「本次产出确实拿到了这一份清单」。

    确认门的**存量豁免**靠它：没有水位线的产出，是模型在「没有真引用可抄」的条件下写的，
    事后判它臆造等于追责。`sig` 只是投影内容的短哈希，用于区分「同一次注入」与「清单后来
    又刷新了」——它不参与判假，判假永远只以仓库为准。
    """
    body = projection or ""
    return {"sig": hashlib.sha1(body.encode("utf-8", "replace")).hexdigest()[:12],
            "chars": len(body), "at": now_iso()}


def stamp_facts_injection(host: Any, projection: str, codebase_id: str = None) -> None:
    """把水位线记到当前 run 的槽位（`host` = 编排器或裸 runner mixin）。

    拿不到 `ctx`（测试里直接实例化的裸 Mixin，没有 `StageContextMixin`）就静默跳过：
    水位线只决定「判不判」，缺它最多是不判，绝不会误杀。
    """
    if not projection:
        return
    run = getattr(getattr(host, "ctx", None), "run", None)
    if run is None:
        return
    run.facts_stamp[codebase_id or ""] = facts_stamp_of(projection)


def fact_key(system: str, path: str, line: Optional[int], symbol: str) -> str:
    """事实的稳定归并键（重跑 / 重扫靠它认人，不靠序号）。

    大小写与分隔归一：同一文件在清单里只应有一条。`line` 缺省记 0（= 无行号锚点），
    这样「research 只给路径」与「research 给了 path:42」是两条不同事实——前者只证明存在，
    后者才可引用，不能因为路径相同就互相顶替（顶替会把「仅存在」升级成「可引用」）。
    """
    norm = (path or "").strip().strip("`'\" ").replace("\\", "/").lstrip("./").lower()
    return f"{system or ''}|{norm}|{int(line) if line else 0}|{(symbol or '').strip()}"


def fact_identity(key: str) -> str:
    """行号无关的事实同一性键（失效判定 / 跨轮认人用）。

    有行号锚点的可引用事实：同一「system+path+symbol」挪了行号仍是同一条——
    构建合入后代码位置移动是常态，按含行号的 `fact_key` 判「失效」会把
    「符号还在、只是挪了位置」误报成失去可引用条目并向下游标脏（2026-12-22 实测：
    签名不变、可引用数不变，仅 4 个符号行号漂移却标脏 plan/design/build 三个阶段）。
    无行号锚点的条目（line=0）只证明存在，不参与行号无关匹配——避免与可引用条目
    互相顶替（见 `fact_key` 的同级约束）。

    返回形态：有锚点 → `system|path|*|symbol`；无锚点 → `!<原 key>`（前缀隔离，杜绝撞键）。
    """
    parts = key.split("|", 3)
    if len(parts) == 4 and parts[2] not in ("", "0"):
        return f"{parts[0]}|{parts[1]}|*|{parts[3]}"
    return "!" + key


def ref_token(path: str, line: Optional[int], symbol: str) -> str:
    """把一条事实折成「证据：<path>:<line>(<symbol>)」的可抄写形态（缺项即省略）。"""
    out = path or ""
    if line:
        out += f":{int(line)}"
    if symbol:
        out += f"({symbol})" if line else f" {symbol}"
    return out


def clip(text: str, n: int) -> str:
    s = re.sub(r"\s+", " ", (text or "")).strip()
    return s if len(s) <= n else s[: max(1, n - 1)].rstrip() + "…"


def binding_short_name(b: Dict[str, Any]) -> str:
    """绑定系统的展示名（优先 name，回落 id）——投影里用它说明「这条事实在哪个库」。"""
    return str((b or {}).get("name") or (b or {}).get("id") or "").strip()


def normalize_binding_id(b: Dict[str, Any]) -> str:
    return str((b or {}).get("id") or "").strip()


def extract_refs(text: str, limit: int = 240) -> List[Dict[str, Any]]:
    """从阶段正文抽出候选代码引用，保序去重。

    每条 `{token, path, line, end, symbol, seg}`：`seg=True` 表示来自显式「证据：」段
    （它是模型自己声明的「我读过这段代码」，优先级高于顺带提到的路径）。

    只抽「看起来像代码引用」的形态（带源码扩展名的路径 / 类名后缀 / `Class.method`），
    不抽中文业务词——抽多了会把预算吃光，且业务词根本核不了。
    """
    src = text or ""
    out: List[Dict[str, Any]] = []
    seen: set = set()

    def _add(token: str, path: str = "", line: Optional[int] = None,
             end: Optional[int] = None, symbol: str = "", seg: bool = False) -> None:
        token = (token or "").strip().strip("`'\" ")
        if not token or len(out) >= limit:
            return
        key = (path or "").lower() + "|" + (line and str(line) or "") + "|" + symbol
        if key in seen:
            return
        seen.add(key)
        out.append({"token": token, "path": path, "line": line, "end": end,
                    "symbol": symbol, "seg": seg})

    # 1) 显式证据段（含路径与括号符号）
    for m in _EVIDENCE_SEG_RE.finditer(src):
        seg = m.group(1).strip(" `")
        for pm in _PATH_LINE_RE.finditer(seg):
            rel, name = _path_and_name(pm.group("path"))
            sym = _symbol_after(seg, pm.end()) or name or _member_symbol(pm.group("path"))
            _add(pm.group(0), rel, _int(pm.group("line")),
                 _int(pm.group("end")), sym, seg=True)
        if not any(_PATH_LINE_RE.finditer(seg)):
            for sm in _SYMBOL_LINE_RE.finditer(seg):
                _add(sm.group(0), "", None, None, sm.group("sym"), seg=True)
            for mm in _MEMBER_RE.finditer(seg):
                _add(mm.group(0), "", None, None, f"{mm.group(1)}.{mm.group(2)}", seg=True)
            for sm in _SYMBOL_RE.finditer(seg):
                _add(sm.group(0), "", None, None, sm.group(0), seg=True)

    # 2) 正文里其余带路径的引用（plan / design 常用「改造 XxxService.java:88」这类行文）
    for pm in _PATH_LINE_RE.finditer(src):
        rel, name = _path_and_name(pm.group("path"))
        sym = _symbol_after(src, pm.end()) or name or _member_symbol(pm.group("path"))
        _add(pm.group(0), rel, _int(pm.group("line")), _int(pm.group("end")), sym)

    # 2.5) 正文里的「光类名:行号」（无路径）——设计稿常写 `OrderService:88`。
    # 只认带类名后缀的那个形态：`_SYMBOL_LINE_RE` 单独用会把 `API:8080`、`HTTP:80`
    # 这类端口号抽成代码引用，物化时白占预算、判定时白造假阳性。
    for sm in _SYMBOL_LINE_RE.finditer(src):
        if _SYMBOL_RE.fullmatch(sm.group("sym") or ""):
            _add(sm.group(0), "", _int(sm.group("line")), None, sm.group("sym"))

    # 3) 纯类名符号（无路径）——只有能按文件名核到的才有价值，交给 service 层判定
    for sm in _SYMBOL_RE.finditer(src):
        _add(sm.group(0), "", None, None, sm.group(0))
    for mm in _MEMBER_RE.finditer(src):
        _add(mm.group(0), "", None, None, f"{mm.group(1)}.{mm.group(2)}")
    return out


# 「规划新增」设计稿写法（P0：设计阶段要对规划新增的类做豁免）：
# 只认「新增」紧跟路径还不够——设计稿按章节契约会把新增文件写成
#   1. `**新增响应 VO**：`path`（新增）…`        → 新增词在前 24 字内
#   2. `` `path` —— 新增响应 VO（新增）``          → 路径后紧跟「—— 新增」/「（新增）」
#   3. `` 文件：`path` → 改动：`[新建独立文件]` `` → 章节契约规定的改动方式标记（与
#      design.system_architect.prompt.md 一致，是逐文件改动点的规范写法）
#      以上都被旧 `_NEW_DECL_RE`（要求新增与路径紧邻）漏掉，于是 2026-12-20 实测设计稿
#      的 `TripleMchParamPageVO.java` 被真伪层判「路径不存在」、形态层判「缺行号」。
_NEW_PATH_TOKEN_RE = re.compile(
    r"(?P<path>[\w./$-]+\.(?:%s))" % "|".join(SOURCE_EXTS), re.I)
# 路径后面跟的是「新增 <新成员>」而不是「（新增）/新增响应 VO」——`Foo.java 新增 `bar()` 方法`
# 是在既有文件里加方法，不能把 Foo.java 本身豁免成新建文件。
_NEW_AFTER_LABELS = (
    r"(?:响应|请求|返回|入参|出参|分页|列表|查询|业务|领域|独立|文件|类|接口|模型|实体|枚举|"
    r"VO|DTO|Dto|Vo|BO|PO|DO|Entity|Model|Enum|Req|Resp|Request|Response|Param)")
_NEW_AFTER_RE = re.compile(
    r"^\s*[`'\"）)\]]*\s*(?:(?:[—\-–~～]{1,2}|[（(])\s*)?(?:新增|新建|待创建|待新增|新写)"
    r"(?:\s*" + _NEW_AFTER_LABELS + r")*"
    r"\s*(?=$|[，,。；;、）)（(])")
_NEW_BEFORE_RE = re.compile(r"(?:新增|新建|待创建|待新增|新写)([^\n。；;，,、]{0,24})$")
# 新增词与路径之间若夹着「方法 / 字段 / 签名」等，是在说新增成员而不是新增文件
_NEW_NOT_FILE_RE = re.compile(r"方法|字段|签名|参数|属性|成员|接口|方案|步骤|说明|配置项")
_NEW_FILE_MARKS = ("新建独立文件", "新增独立文件")
# 只写类名的「新增」（如 `新增响应 VO `TripleMchParamPageVO`（新增）`）：类名 token 进
# 声明集合后，同文档任意处只写类名 / 该类对应文件名路径都按新增豁免。
# 要求类名带反引号（设计稿惯例）或带类名后缀——否则「新增 DAO/Mapper 占位」「新增 SQL
# 脚本」这类短语会把 DAO / SQL 误当新类，反而豁免仓库里同名的既有文件。
_NEW_CLASS_LABEL = (
    r"(?:(?:响应|请求|返回|入参|出参|分页|列表|查询|业务|领域|数据)?\s*"
    r"(?:VO|DTO|Dto|Vo|BO|PO|DO|Entity|Model|Enum|Req|Resp|Request|Response|Param|"
    r"类|接口|模型|实体|枚举))?")
_NEW_CLASS_TICK_RE = re.compile(
    r"(?:新增|新建|待创建|待新增|新写)\s*" + _NEW_CLASS_LABEL +
    r"\s*`(?P<cls>[A-Z][A-Za-z0-9_]{2,})`")
_NEW_CLASS_SUFFIX_RE = re.compile(
    r"(?:新增|新建|待创建|待新增|新写)\s*" + _NEW_CLASS_LABEL + r"\s*"
    r"(?P<cls>[A-Z][A-Za-z0-9_]*(?:Controller|FeignClient|Client|ServiceImpl|Service|"
    r"Listener|Consumer|Producer|Handler|Mapper|Repository|Dao|DAO|Scheduler|Job|Task|"
    r"Request|Response|Req|Resp|DTO|Dto|VO|Vo|Entity|Model|Message|Event|Enum))\b")
_NEW_CLASS_RES = (_NEW_CLASS_TICK_RE, _NEW_CLASS_SUFFIX_RE)


def _new_paths_in_line(line: str) -> List[str]:
    """一行里被「新增」语境修饰的目标路径（带行号 / 证据段里的既有引用不算）。"""
    out: List[str] = []
    marker = max(line.find(m) for m in _NEW_FILE_MARKS)
    for m in _NEW_PATH_TOKEN_RE.finditer(line):
        path = m.group("path")
        s, e = m.span("path")
        tail = line[e:e + 20]
        head = line[max(0, s - 30):s]
        if re.match(r"\s*[:：]\s*\d", tail):
            continue        # `path:42` 是可核的既有引用，不是新增声明
        if re.search(r"(?:证据|依据|来源)\s*[:：][^；;。|\n]*$", head):
            continue        # 证据段里的路径照常按既有代码核
        if _NEW_AFTER_RE.match(tail):
            out.append(path)
        else:
            mb = _NEW_BEFORE_RE.search(head)
            if mb and not _NEW_NOT_FILE_RE.search(mb.group(1)):
                out.append(path)
            elif marker >= 0 and s < marker:
                out.append(path)
    return out


def extract_new_decls(text: str, limit: int = 40) -> List[str]:
    """抽出「声明为新增」的目标文件 / 全限定类名 / 类名（④ 层原料 + 门禁豁免集合）。"""
    src = text or ""
    out: List[str] = []

    def add(tok: str) -> None:
        tok = (tok or "").strip().strip("`'\"「」 ")
        if tok and tok not in out and len(out) < limit:
            out.append(tok)

    for rx in (_NEW_DECL_RE, _NEW_FQN_RE):
        for m in rx.finditer(src):
            add(m.group(1) or "")
    for line in src.splitlines():
        for path in _new_paths_in_line(line):
            add(path)
        for rx in _NEW_CLASS_RES:
            for m in rx.finditer(line):
                cls = m.group("cls")
                if line[m.end():m.end() + 1] in ("<", ":"):
                    continue    # `新增 Map<K,V>` / `新增 Foo:xxx` 不是新类声明
                add(cls)
    return out


def new_decl_sets(text: str) -> Tuple[Set[str], Set[str]]:
    """`extract_new_decls` → `(声明新增的相对路径集合, 声明新增的类名集合)`，均小写归一。

    真伪层（`verify.py`）与形态层（`cites.py`）共用这一份集合，保证「新增豁免」两层
    边界同源：声明为新增的文件/类，路径不存在与无行号都不再判，正文其它引用照旧判。
    """
    paths: Set[str] = set()
    names: Set[str] = set()
    for tok in extract_new_decls(text):
        raw = str(tok or "").strip().strip("`'\"「」 ").replace("\\", "/")
        raw = raw.lstrip("./").lower().rstrip("）)]】，,。;；")
        if not raw:
            continue
        last = raw.rsplit("/", 1)[-1]
        stem, _dot, ext = last.rpartition(".")
        if ext in SOURCE_EXTS:
            paths.add(raw)
            if stem:
                names.add(stem)
        elif "/" in raw:
            paths.add(raw)
            names.add(last)
        else:
            name = raw.rsplit(".", 1)[-1]
            if name:
                names.add(name)
    return paths, names


# 《能力缺口对照表》（research 章节契约 `capability_gap`）：需求功能点 ↔ 现有实现 /
# 参考借鉴实现 + 状态 + 来源路径。它是产出里**唯一由模型主动把「需求」对到「代码」**的表，
# 所以值得单独成源：通用正则也扫得到这些路径，但 `max_facts` 一截断，被挤掉的往往正是它，
# 而 design 挑改造点最需要的就是这张表。这里显式解析、打 `src="gap"` 并在物化时优先保留。
_GAP_HEADING_RE = re.compile(r"^#{1,6}\s*[^\n]*?(能力缺口|缺口对照|对照表)")
_HEADING_ANY_RE = re.compile(r"^#{1,6}\s")
_GAP_ROW_RE = re.compile(r"^\s*[-*+]?\s*\|(.+)\|\s*$")
_GAP_SEP_CELL_RE = re.compile(r"^:?-{2,}:?$")
# 状态判定从严到宽：缺口行**没有**既有实现，若把它当复用来源，等于把规划塞进白名单。
_GAP_STATUS = (("gap", re.compile(r"缺口|缺失|未实现|不具备|不存在|^无$")),
               ("rework", re.compile(r"需改造|改造|需扩展|扩展|部分实现")),
               ("reuse", re.compile(r"直接复用|复用|已有|现成")))
_GAP_STATUS_CELL_MAX = 16       # 状态列是短单元格；长句一律当描述，不参与判状态


def extract_gap_rows(text: str, limit: int = 60) -> List[Dict[str, Any]]:
    """解析能力缺口对照表 → `[{feature, status, cand}]`。

    `status` ∈ `reuse` / `rework` / `gap` / `""`（没标）；`cand` 是该行的引用候选
    （`extract_refs` 的形状，可能为 `None`）。只认表内行：表外正文仍由 `extract_refs`
    统一负责，避免同一引用被两处各算一次。
    """
    out: List[Dict[str, Any]] = []
    in_table = False
    for raw in (text or "").split("\n"):
        line = raw.strip()
        if not line:
            continue
        if _GAP_HEADING_RE.match(line):
            in_table = True
            continue
        if _HEADING_ANY_RE.match(line):
            in_table = False        # 出了这一章就不再算表行
            continue
        if not in_table:
            continue
        m = _GAP_ROW_RE.match(line)
        if not m:
            continue
        cells = [c.strip() for c in m.group(1).split("|")]
        if len(cells) < 2 or all(_GAP_SEP_CELL_RE.match(c or "-") for c in cells):
            continue
        if any(("需求功能点" in c or "来源路径" in c or "状态" == c) for c in cells):
            continue                # 表头行
        status = ""
        for c in cells:
            if len(c) > _GAP_STATUS_CELL_MAX:
                continue
            for key, rx in _GAP_STATUS:
                if rx.search(c):
                    status = key
                    break
            if status:
                break
        cand = None
        for c in reversed(cells):   # 来源路径按提示词约定在末列
            got = extract_refs(c, limit=1)
            if got and got[0].get("path"):
                cand = got[0]
                break
        if cand is None:            # 没写路径：退而取「现有实现」列的类名 / 方法名
            for c in cells[1:]:
                got = extract_refs(c, limit=1)
                if got:
                    cand = got[0]
                    break
        if cand is None and not status:
            continue
        out.append({"feature": re.sub(r"[`*_]", "", cells[0])[:120],
                    "status": status, "cand": cand})
        if len(out) >= limit:
            break
    return out


_CONTEXT_HEADING_RE = re.compile(
    r"^#{1,6}\s*[^\n]*?(上下文文件引用|文件引用清单|引用文件清单)")
# 绝对路径（`/Users/.../X.java`、`D:\repo\X.java`）：提示词要的就是这个形态，
# 相对路径交给 `extract_refs` 的 `_PATH_LINE_RE` 兜住，两种写法都得能吃下。
# 前视断言：少了它，`order-core/src/main/X.java` 会从中间的 `/src` 起被认成绝对路径，
# 于是仓库内相对写法（架构师最常用的形态）全部核错位置、一律判失效。
_CONTEXT_ABS_RE = re.compile(
    r"(?<![A-Za-z0-9_.])(?P<p>(?:/|[A-Za-z]:[\\/])[\w./\\-]+\.(?:%s))" % _EXT_ALT, re.I)
# 上面那条的字符类吃不下空格：仓库目录名带空格是常态（`~/My Projects/repo`），
# 路径会在最后一个空格处被截断，绝对路径降级成相对写法，整份清单逐条误判「不存在」。
# 这三条只在严格匹配**没有**结果时启用，所以既有解析结果一个字都不变。
_ABS_START_RE = re.compile(r"(?<![A-Za-z0-9_.])(?:/|[A-Za-z]:[\\/])")
_EXT_TAIL_RE = re.compile(r"\.(?:%s)\b" % _EXT_ALT, re.I)
# 一行里挤了两条路径时的断点：空白后紧跟新的盘符/根，说明这里是下一条
_PATH_BREAK_RE = re.compile(r"\s+(?=(?:/|[A-Za-z]:[\\/]))")


def _abs_path_with_spaces(body: str) -> str:
    """取一行里**可能含空格**的绝对路径；取不到返回空串。

    只在 `_CONTEXT_ABS_RE` 匹配不到时兜底：容错不该以改动既有判定为代价。
    末尾按「最后一个源码扩展名」收边，因此 `…/X.java 用于校验` 这种带尾巴的写法照样只取路径；
    中间若出现「空白 + 新根」，按断点截断，避免把一行的两条路径粘成一条假路径。
    """
    m = _ABS_START_RE.search(body)
    if not m:
        return ""
    tails = list(_EXT_TAIL_RE.finditer(body, m.end()))
    if not tails:
        return ""
    cand = body[m.start():tails[-1].end()]
    brk = _PATH_BREAK_RE.search(cand)
    return (cand[:brk.start()] if brk else cand).strip()


def _file_like(token: str) -> bool:
    """`OrderService.java` 算文件名，`OrderService.create` 不算（那是成员引用）。"""
    t = (token or "").strip().strip("`'\"")
    return "." in t and t.lower().rsplit(".", 1)[-1] in SOURCE_EXTS


def extract_context_files(text: str, limit: int = 120) -> List[str]:
    """设计《上下文文件引用清单》章节里的文件路径（原样、保序、去重）。

    只认该章节内的行：整篇正文的路由 `extract_refs` 管，这里只取「构建要加载哪些文件」
    这一份明确清单。绝对路径与仓库相对路径混写是常态（代码分析师写绝对路径、架构师照抄），
    所以两种都收，归属与归一化留给调用方按绑定库判定。
    """
    out: List[str] = []
    seen: set = set()
    in_section = False
    for raw in (text or "").split("\n"):
        line = raw.strip()
        if not line:
            continue
        if _CONTEXT_HEADING_RE.match(line):
            in_section = True
            continue
        if _HEADING_ANY_RE.match(line):
            in_section = False
            continue
        if not in_section:
            continue
        body = re.sub(r"^\s*[-*+]\s+|^\s*\d+[.)]\s+", "", line).strip().strip("`'\"")
        m = _CONTEXT_ABS_RE.search(body)
        if m:
            path = m.group("p")
        else:
            # 兜底：允许路径里带空格（严格正则匹配不到才走这里）
            path = _abs_path_with_spaces(body)
        if not path:
            got = extract_refs(body, limit=1)
            # 只写文件名（`OrderService.java`）也算这一章的一条：它按「同名唯一」核，
            # 核不出唯一就不报——清单里本来也不该出现含糊的加载目标。
            token = (got[0].get("path") or got[0].get("token") or "") if got else ""
            path = token if ("/" in token or _file_like(token)) else ""
        key = path.lower().rstrip("/")
        if not path or key in seen:
            continue
        seen.add(key)
        out.append(path)
        if len(out) >= limit:
            break
    return out


def _int(v: Optional[str]) -> Optional[int]:
    try:
        n = int(str(v))
        return n if n > 0 else None
    except (TypeError, ValueError):
        return None


def _path_and_name(path: str) -> Tuple[str, str]:
    """带目录分隔的才算路径；光文件名（`OrderService.java`）退回类名口径。

    否则正文里提一句真存在的文件名会被当作**根路径**去查，明明仓库里有这个文件，
    却因写法不完整被判臆造——这是最典型的误杀，而且模型无从辩解（它写的就是真文件）。
    退回类名后由 `verify.py` 按 basename 在清单与仓库里核，口径与 `OrderService` 一致。
    返回 `(路径, 无路径时的类名干)`；有路径时类名干为空串。
    """
    raw = (path or "").strip().strip("`'\" ").replace("\\", "/")
    if "/" in raw:
        return raw, ""
    stem = raw.rsplit(".", 1)[0] if "." in raw else raw
    return "", stem


def _symbol_after(src: str, pos: int) -> str:
    """路径后面紧跟的括号符号：`PayClient.java:create()` → `create`。"""
    tail = src[pos:pos + 40]
    m = re.match(r"\s*[:：]?\s*[（(]\s*([A-Za-z_][\w.]{0,60})\s*[）)]", tail)
    return m.group(1) if m else ""


def _member_symbol(seg: str) -> str:
    m = _MEMBER_RE.search(seg or "")
    return f"{m.group(1)}.{m.group(2)}" if m else ""


__all__ = [
    "TIER_CITABLE", "TIER_EXISTS", "TIER_CONTRACT", "TIER_NEW", "TIER_ORDER",
    "TIER_LABELS", "STATE_VERIFIED", "STATE_GONE",
    "SRC_RESEARCH", "SRC_GAP", "SRC_LEDGER", "SRC_MANUAL", "SRC_BUILD",
    "FACTS_HEADING", "FACTS_TAIL", "FACTS_TAIL_ANCHOR", "_FACTS_HEADING_RE",
    "FACT_REF_RE", "now_iso", "fact_key", "fact_identity", "ref_token", "clip",
    "facts_stamp_of",
    "SOURCE_EXTS",
    "binding_short_name", "normalize_binding_id", "extract_refs", "extract_new_decls",
    "new_decl_sets",
    "extract_gap_rows", "extract_context_files",
]
