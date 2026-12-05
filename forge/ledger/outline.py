"""源码大纲：文件内 类 / 接口 / 方法 / 常量的**声明行号**。

为什么需要（2026-12-02 用户要求「运行环节凡是涉及代码引用，都要把行号算出来」）：
模型写 `证据：<相对路径>:<行号>` 时，行号过去只能抄「关键源码」片段里的 `L<n>:`。
但片段受预算约束，只覆盖少数几个文件——凡是引用到片段之外的文件，模型就没有行号
可抄，只能省略（被「缺行号」拦）或编一个（被「行号越界 / 该行无此符号」拦）。
事后在驳回里补定位表能救，但那是「打回一次才修」，不是「一次就写对」。

这里给注入侧提供「符号 → 声明行」索引：白名单里的每个文件都带自己的关键符号行号，
模型边写边抄，从源头消掉「缺行号」这一类拦截。

判据刻意保守：只认语法上能确定的声明（class / interface / enum / record 声明行、
形如 `name(` 的方法签名行、`static final X =` 的常量行）。认不准就不给行号——
给错行号比不给更糟（模型会照抄，然后被判「该行无此符号」）。
"""

import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple

# 进程级缓存：相对/绝对路径 + mtime → 大纲。build 阶段会改文件，mtime 变化即失效。
_OUTLINE_CACHE: Dict[Tuple[str, float], Dict[str, object]] = {}

_CLASS_RE = re.compile(
    r"^\s*(?:@\w+(?:\([^)]*\))?\s+)*"
    r"(?:public\s+|protected\s+|private\s+|abstract\s+|final\s+|static\s+|sealed\s+|partial\s+)*"
    r"(class|interface|enum|record|@interface)\s+(\w+)")
# 方法签名：`... name(...)`；允许泛型、数组、注解、throws 等在行内
_METHOD_RE = re.compile(
    r"^\s*(?:@\w+(?:\([^)]*\))?\s+)*"
    r"(?:(?:public|protected|private|static|final|abstract|synchronized|default|native)\s+)*"
    r"(?:[\w$.<>\[\],\s?]+?\s+)?(\w+)\s*\(")
# 常量：`static final String TOPIC_X = "..."` / `public static final int CODE = 1`
_CONST_RE = re.compile(
    r"^\s*(?:(?:public|protected|private)\s+)?(?:static\s+)?final\s+"
    r"(?:[\w$.<>\[\],\s?]+?\s+)([A-Z][A-Z0-9_]*)\s*=")

# 不是方法的调用/控制流关键字（`_METHOD_RE` 会误命中它们）
_NOT_METHOD = {
    "if", "for", "while", "switch", "catch", "return", "new", "else", "do",
    "try", "throw", "throws", "synchronized", "super", "this", "assert", "case",
    "package", "import", "class", "interface", "enum", "record", "instanceof",
}

_COMMENT_RE = re.compile(r"^\s*(?://|/\*|\*|#)")


def _clean(line: str) -> str:
    return line.split("//", 1)[0]


def parse_outline(text: str) -> Dict[str, object]:
    """从源码文本解析大纲：`{class: (name, line), methods: [(name, line)], consts: [...]}`。"""
    cls: Optional[Tuple[str, int]] = None
    methods: List[Tuple[str, int]] = []
    consts: List[Tuple[str, int]] = []
    for i, raw in enumerate(text.splitlines(), 1):
        if not raw.strip() or _COMMENT_RE.match(raw):
            continue
        line = _clean(raw)
        if not line.strip():
            continue
        # 注解行（@Override / @RequestMapping 等）本身不是声明行
        if line.lstrip().startswith("@"):
            continue
        m = _CLASS_RE.match(line)
        if m and cls is None:
            cls = (m.group(2), i)
            continue
        m = _CONST_RE.match(line)
        if m:
            consts.append((m.group(1), i))
            continue
        m = _METHOD_RE.match(line)
        if m:
            name = m.group(1)
            if name in _NOT_METHOD or name == (cls[0] if cls else ""):
                continue
            # 只收「像声明」的行：以 `(` 之后必须还有 `)`，且行尾是 `{` / `;` / `throws...`
            tail = line[m.end() - 1:]
            if ")" not in tail:
                continue
            stripped = line.rstrip()
            if not (stripped.endswith("{") or stripped.endswith(";")
                    or re.search(r"\)\s*(?:throws\s+[\w.,\s]+)?[{;]?\s*$", stripped)):
                continue
            methods.append((name, i))
    return {"class": cls, "methods": methods, "consts": consts}


def file_outline(path: Path, mtime: float = None) -> Dict[str, object]:
    """读文件并解析大纲（带缓存）。读不到返回空大纲，不抛异常。"""
    try:
        mt = path.stat().st_mtime if mtime is None else mtime
    except Exception:
        return {"class": None, "methods": [], "consts": []}
    key = (str(path), mt)
    hit = _OUTLINE_CACHE.get(key)
    if hit is not None:
        return hit
    try:
        text = path.read_text(encoding="utf-8", errors="replace")[:400_000]
    except Exception:
        return {"class": None, "methods": [], "consts": []}
    out = parse_outline(text)
    # 缓存上限：长驻进程 + 大仓，避免无界增长
    if len(_OUTLINE_CACHE) > 4000:
        _OUTLINE_CACHE.clear()
    _OUTLINE_CACHE[key] = out
    return out


def _is_accessor(name: str) -> bool:
    """getter / setter / isXxx：对写契约没有价值，却是 DTO 里最多的方法。"""
    return re.match(r"^(?:get|set|is)[A-Z]", name or "") is not None


def compact(outline: Dict[str, object], max_methods: int = 12,
            max_consts: int = 3) -> str:
    """把大纲压成一行注入文案：`类 Foo:12 | 方法 a:34,b:56 | 常量 TOPIC_X:9`。

    方法清单的两条取舍（都是为「模型要引用的那个方法必须在清单里」）：
    - **不截前 N 个**：`IAssTaskRpcService.taskCallBack` 排在接口第 9 个，
      只列前 3 个等于把最该被引用的方法藏起来；
    - **纯数据类不列方法**：DTO 里 38 个 getter/setter 对一个类声明行毫无增量，
      只留类声明，省下的预算去列真正会被引用的接口方法。
    """
    parts: List[str] = []
    cls = outline.get("class")
    if isinstance(cls, tuple) and len(cls) == 2:
        parts.append(f"类 {cls[0]}:{cls[1]}")
    methods = list(outline.get("methods") or [])
    if methods and max_methods > 0:
        non_acc = [(n, ln) for n, ln in methods if not _is_accessor(n)]
        # accessor 占八成以上 = 纯数据载体，方法清单没有参考价值
        show = [] if (not non_acc and len(methods) > 3) else (non_acc or methods)
        if show:
            picked = "、".join(f"{n}:{ln}" for n, ln in show[:max_methods])
            more = f" 等 {len(show)} 个" if len(show) > max_methods else ""
            parts.append(f"方法 {picked}{more}")
    consts = list(outline.get("consts") or [])
    if consts:
        picked = "、".join(f"{n}:{ln}" for n, ln in consts[:max_consts])
        more = f" 等 {len(consts)} 个" if len(consts) > max_consts else ""
        parts.append(f"常量 {picked}{more}")
    return " | ".join(parts)


# 值得给出「方法级」行号的文件：接口 / Controller / Client / RPC / MQ / DTO。
# 其余（ServiceImpl、Util、Config、常量表）只给类声明行——方法清单对写契约没有价值，
# 却会成倍吃掉注入预算。
_CONTRACT_HINTS = (
    "controller", "client", "rpc", "facade", "service", "listener", "producer",
    "consumer", "handler", "api", "feign", "dto", "req", "request", "resp",
    "response", "message", "event", "constant",
)


def wants_methods(rel: str) -> bool:
    low = (rel or "").lower()
    return any(h in low for h in _CONTRACT_HINTS)


def reset_outline_cache() -> None:
    """清空大纲缓存（构建改码 / 绑定变更后调用）。"""
    _OUTLINE_CACHE.clear()
