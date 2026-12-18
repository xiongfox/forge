"""代码事实反查：代码里真实存在的跨系统交互，台账记了没有。

为什么需要（2026-11-30，P2）

现有核验全是单向的——「产出写了什么 → 核它真不真」（证据是否存在、接口是否存在、
方向是否成立）。漏写的交互没有任何机制发现：`system_pair_coverage` 只能看到
「某个方向一条契约都没有」，而一个方向里漏掉 1 条、写了 3 条时它是绿的。

这里从代码侧反向列事实，只认两类有**确定对端**的证据：

  - REST：`@FeignClient(name = "xxx")` 接口里的映射方法 → 「本系统 → xxx 对应系统」的调用；
  - MQ：`@KafkaListener / @RocketMQMessageListener / @RabbitListener` 声明的 topic
        与 `XxxTemplate.send("topic", …)` 的 topic 按**同名跨系统配对**
        （生产者所在系统 → 消费者所在系统）。

然后与台账已记条目比对（`same_iface` 严格判据），把「代码里有、台账没有」的列出来。

纪律（与 `endpoints.py` 同一条）：**宁可不判，不可误杀**。
  - Feign 的 `name` 落不到**另一个绑定系统**（对不上仓库名 / 别名）→ 不报；
  - MQ 只有一侧出现（找不到对端消费者 / 生产者）→ 不报；
  - 对端就是本系统 → 不报（内部调用不是跨系统契约）；
  - 只提示、不拦门禁、不自动补条目——补录必须经过人的确认。

代价是漏报（少提示一条），换来的是不会让人去补一条根本不存在的契约。
"""

import logging
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from .common import binding_aliases, binding_display_name
from .endpoints import (
    _MAPPING_RE,
    _MAX_FILE_BYTES,
    _MAX_SCAN_BYTES,
    _REQUEST_METHOD_RE,
    _SCAN_EXTS,
    _SKIP_DIRS,
    _STR_LIT_RE,
    _VERBS,
    _join,
    _read_text,
)
from .flow import same_iface

logger = logging.getLogger(__name__)

# 反查结果按仓库缓存：面板每次打开 / 点刷新都会调，全量 walk 一遍太贵。
# 与 endpoints 的索引同寿命（600s）；构建改码后由 `evidence.invalidate_bindings` 主动清。
_CACHE_TTL_SECONDS = 600
_FACT_CACHE: Dict[str, Tuple[float, List[Dict[str, Any]]]] = {}

# Feign 声明：`@FeignClient(name = "order-service", path = "/order")`
_FEIGN_RE = re.compile(r"@FeignClient\s*\(([^()]*)\)", re.S)

# 消息消费者：注解 → 承载 topic / queue 的属性名
_LISTENERS: Tuple[Tuple[re.Pattern, Tuple[str, ...]], ...] = (
    (re.compile(r"@KafkaListener\s*\(([^()]*)\)", re.S), ("topics", "topic")),
    (re.compile(r"@RocketMQMessageListener\s*\(([^()]*)\)", re.S), ("topic",)),
    (re.compile(r"@RabbitListener\s*\(([^()]*)\)", re.S), ("queues", "value")),
    (re.compile(r"@JmsListener\s*\(([^()]*)\)", re.S), ("destination",)),
)

# 消息生产者：`kafkaTemplate.send("topic", …)` / `rocketMQTemplate.syncSend("topic:tag", …)`
# 只取**第一个实参**（就是 topic / exchange）：容许跳过 `(topicVar, …)` 里的变量会让
# `send(id, "payload")` 把 payload 当 topic，那是彻头彻尾的误报。
_PRODUCER_RE = re.compile(
    r"\b(\w*(?:Template|Producer))\s*\.\s*"
    r"(?:send|convertAndSend|syncSend|asyncSend|sendOneWay|sendMessage)"
    r"\s*\(\s*\"([^\"]{3,})\"", re.I)

_NAME_STRIP_RE = re.compile(r"[^a-z0-9\u4e00-\u9fa5]")


def clear_cache() -> int:
    """清空反查缓存（构建改码 / 绑定变更后调用），返回清掉的仓库数。"""
    n = len(_FACT_CACHE)
    _FACT_CACHE.clear()
    return n


def _norm_name(raw: str) -> str:
    return _NAME_STRIP_RE.sub("", (raw or "").lower())


def _line_of(text: str, pos: int) -> int:
    return text.count("\n", 0, max(pos, 0)) + 1


def _real_name(value: str) -> bool:
    """topic / 服务名是否是一个「真的名字」——跳过 `${kafka.topic}` 这类占位符。"""
    v = (value or "").strip()
    return bool(v) and len(v) >= 4 and not any(ch in v for ch in "${}")


def _attr_values(args: str, key: str) -> List[str]:
    """注解参数里某个属性的字符串值（支持 `key = "x"` 与 `key = {"x", "y"}`）。"""
    m = re.search(rf"\b{key}\s*=\s*", args or "")
    if not m:
        return []
    rest = (args or "")[m.end():]
    if rest.startswith("{"):
        end = rest.find("}")
        return _STR_LIT_RE.findall(rest[: end + 1] if end >= 0 else rest)
    mm = re.match(r'"([^"]*)"', rest)
    return [mm.group(1)] if mm else []


def _host_of(url: str) -> str:
    """`http://order-service:8080/api` → `order-service`（Feign 的 url 属性）。"""
    m = re.match(r"^[a-zA-Z][\w+.-]*://([^/:]+)", (url or "").strip())
    return m.group(1) if m else ""


def _scan_rest(text: str, rel: str) -> List[Dict[str, Any]]:
    """一个文件里的 Feign 调用事实（每个映射方法一条）。"""
    out: List[Dict[str, Any]] = []
    for fm in _FEIGN_RE.finditer(text):
        args = fm.group(1)
        names = _attr_values(args, "name") or _attr_values(args, "value")
        hint = (names[0] if names else "") or _host_of((_attr_values(args, "url") or [""])[0])
        if not _real_name(hint):
            continue
        base = (_attr_values(args, "path") or [""])[0]
        body = text[fm.end():]
        # Feign 接口也可能用类级 `@RequestMapping("/pay")` 声明前缀：它没有动词，
        # 若当成端点会凭空多出一条「/pay」漏写。因此「出现在第一个真端点之前、
        # 且没有 method=」的无动词映射只作前缀，不算交互。
        prefix = ""
        for mm in _MAPPING_RE.finditer(body):
            anno = mm.group(1)
            margs = mm.group(2) or ""
            verb = _VERBS.get(anno, "")
            if not verb:
                verb_m = _REQUEST_METHOD_RE.search(margs)
                verb = verb_m.group(1) if verb_m else ""
            subs = _STR_LIT_RE.findall(margs)
            if not verb and subs:
                if not out:
                    prefix = _join(base, subs[0])
                    continue
                # 端点之后又出现无动词映射：判不出是哪一级，跳过而不是猜一条交互
                continue
            root = prefix or base
            paths = [_join(root, s) for s in subs] if subs else ([root] if root else [])
            for path in paths:
                if not path or len(path.strip("/")) < 2:
                    continue
                out.append({
                    "kind": "rest",
                    "role": "client",
                    "iface": (verb + " " + path).strip(),
                    "peer_hint": hint,
                    "file": f"{rel}:{_line_of(text, fm.start())}",
                })
    return out


def _scan_mq(text: str, rel: str) -> List[Dict[str, Any]]:
    """一个文件里的消息事实（消费者 / 生产者各记一条）。"""
    out: List[Dict[str, Any]] = []
    for rx, keys in _LISTENERS:
        for m in rx.finditer(text):
            args = m.group(1)
            for key in keys:
                for topic in _attr_values(args, key):
                    if not _real_name(topic):
                        continue
                    out.append({
                        "kind": "mq",
                        "role": "consumer",
                        "iface": f"topic: {topic}",
                        "topic": topic,
                        "file": f"{rel}:{_line_of(text, m.start())}",
                    })
    for m in _PRODUCER_RE.finditer(text):
        topic = m.group(2)
        if not _real_name(topic):
            continue
        out.append({
            "kind": "mq",
            "role": "producer",
            "iface": f"topic: {topic}",
            "topic": topic,
            "file": f"{rel}:{_line_of(text, m.start())}",
        })
    return out


def _scan_repo(root: Path) -> Optional[List[Dict[str, Any]]]:
    """扫一个仓库，返回全部交互事实；仓库不可读 / 过大返回 None（= 查不了）。"""
    facts: List[Dict[str, Any]] = []
    spent = 0
    try:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
            for name in filenames:
                if not name.lower().endswith(_SCAN_EXTS):
                    continue
                full = Path(dirpath) / name
                try:
                    size = full.stat().st_size
                except OSError:
                    continue
                if size > _MAX_FILE_BYTES:
                    continue
                spent += size
                if spent > _MAX_SCAN_BYTES:
                    # 截断扫描会漏掉真实调用，漏掉的事实会被误报成「台账漏写」——整体放弃
                    logger.info(f"[ledger] 仓库 {root} 源码累计超扫描上限，跳过漏写反查")
                    return None
                text = _read_text(full)
                if not text:
                    continue
                rel = os.path.relpath(str(full), str(root)).replace("\\", "/")
                facts.extend(_scan_rest(text, rel))
                facts.extend(_scan_mq(text, rel))
    except Exception as ex:      # 遍历异常一律当作「查不了」，不当作「没有交互」
        logger.info(f"[ledger] 漏写反查扫描失败（{root}）：{ex}")
        return None
    return facts


def _facts_of(binding: Dict[str, Any], force: bool = False) -> Optional[List[Dict[str, Any]]]:
    lp = (binding or {}).get("local_path") or ""
    if not lp:
        return None
    root = Path(lp)
    if not root.is_dir():
        return None
    key = str(root)
    hit = _FACT_CACHE.get(key)
    if hit and not force and (time.time() - hit[0]) < _CACHE_TTL_SECONDS:
        return hit[1]
    facts = _scan_repo(root)
    _FACT_CACHE[key] = (time.time(), facts)
    return facts


def _resolve_bound_system(hint: str, bindings: List[Dict[str, Any]],
                          self_id: str) -> Optional[Dict[str, Any]]:
    """Feign 的服务名 → 绑定记录；落不到唯一一个**他系统**时返回 None（宁可不报）。"""
    h = _norm_name(hint)
    if not h:
        return None
    hits: List[Dict[str, Any]] = []
    for b in bindings:
        bid = (b.get("id") or "")
        if not bid or bid == self_id:
            continue
        for alias in binding_aliases(b):
            a = _norm_name(alias)
            if not a:
                continue
            # 精确 / 互相包含（`order` ⊂ `order-service`）；太短的别名不参与包含匹配
            if a == h or (len(a) >= 4 and (a in h or h in a)):
                hits.append(b)
                break
    return hits[0] if len(hits) == 1 else None


def _covered(entries: List[Dict[str, Any]], caller_id: str, callee_id: str,
             iface: str) -> Tuple[str, str]:
    """台账里是否已有这条交互：返回 `(同向条目 id, 反向条目 id)`。"""
    reverse = ""
    for e in entries or []:
        if not same_iface(e.get("iface") or "", iface):
            continue
        ec = e.get("caller_id") or ""
        ee = e.get("callee_id") or ""
        if ec == caller_id and ee == callee_id:
            return (e.get("id") or "", "")
        if ec == callee_id and ee == caller_id and not reverse:
            reverse = e.get("id") or ""
    return ("", reverse)


def item_key(kind: str, caller_id: str, callee_id: str, iface: str) -> str:
    """漏写清单条目的稳定键（前台采纳 / 忽略留痕与后端决定表共用）。

    不含 `file`：同一个调用的证据文件可能因重构改名，键必须跟「谁调谁、哪个接口」走，
    否则改个文件名就让人做出的「忽略」失效，同一条误报会反复出现。
    """
    return "|".join([(kind or ""), (caller_id or ""), (callee_id or ""),
                     (iface or "").lower()])


def unregistered_interactions(bindings: List[Dict[str, Any]],
                              entries: List[Dict[str, Any]],
                              *, force: bool = False,
                              limit: int = 50,
                              decisions: Dict[str, Any] = None) -> Dict[str, Any]:
    """代码里有、台账里没有的跨系统交互。

    返回值直接给 API 下发：`items` 最多 `limit` 条（超出部分只报数量，不静默丢弃），
    另附扫描统计——「扫了几个库、几个库没有本地目录」必须让人看见，
    否则 0 条会被读成「代码里也没有交互」，而真实原因可能是库根本没 clone。

    `decisions`（人工决定）：`{item_key: {decision: adopted|ignored, at, by}}`。
    `ignored` 的条目不再出现在清单里（但计入 `ignored` 数，不静默消失）；
    `adopted` 的条目保留并标 `decision=adopted`（等 research 补写后自然消失）。
    没有这一步，`discover_adopt_rate` 永远没有分母——「提示对不对」也就永远无法回答。
    """
    decisions = decisions or {}
    names = {b.get("id") or "": binding_display_name(b) for b in bindings or []}
    by_system: Dict[str, List[Dict[str, Any]]] = {}
    scanned: List[str] = []
    skipped: List[str] = []
    for b in bindings or []:
        bid = b.get("id") or ""
        if not bid:
            continue
        facts = _facts_of(b, force=force)
        if facts is None:
            skipped.append(names.get(bid) or bid)
            continue
        scanned.append(names.get(bid) or bid)
        if facts:
            by_system[bid] = facts

    candidates: List[Dict[str, Any]] = []
    unresolved = 0
    unresolved_items: List[Dict[str, Any]] = []

    # ---- REST：Feign 服务名 → 绑定系统 ----
    for bid, facts in by_system.items():
        for f in facts:
            if f.get("kind") != "rest":
                continue
            peer = _resolve_bound_system(f.get("peer_hint") or "", bindings, bid)
            if peer is None:
                unresolved += 1
                # 只累加一个整数，用户永远看不到「哪几条落不到绑定」——而这正是最大的
                # 漏报源（Feign 服务名是注册中心名，对不上仓库名）。明细随结果下发。
                if len(unresolved_items) < limit:
                    unresolved_items.append({
                        "caller": names.get(bid) or bid, "caller_id": bid,
                        "peer_hint": f.get("peer_hint") or "",
                        "iface": f.get("iface") or "", "file": f.get("file"),
                        "reason": "Feign 服务名落不到唯一的另一个绑定系统",
                    })
                continue
            candidates.append({
                **f,
                "caller": names.get(bid) or bid, "caller_id": bid,
                "callee": names.get(peer.get("id") or "") or peer.get("id") or "",
                "callee_id": peer.get("id") or "",
                "evidence": (f"`{f.get('file')}` 的 @FeignClient("
                             f"name=\"{f.get('peer_hint')}\") 声明了 {f.get('iface')}"),
            })

    # ---- MQ：同名 topic 的生产者 / 消费者跨系统配对 ----
    producers: Dict[str, List[Tuple[str, Dict[str, Any]]]] = {}
    consumers: Dict[str, List[Tuple[str, Dict[str, Any]]]] = {}
    for bid, facts in by_system.items():
        for f in facts:
            if f.get("kind") != "mq":
                continue
            topic = (f.get("topic") or "").strip().lower()
            if not topic:
                continue
            bucket = producers if f.get("role") == "producer" else consumers
            bucket.setdefault(topic, []).append((bid, f))
    for topic, prods in producers.items():
        for p_bid, p_f in prods:
            for c_bid, c_f in consumers.get(topic) or []:
                if p_bid == c_bid:
                    continue        # 自产自消不是跨系统契约
                candidates.append({
                    "kind": "mq", "role": "producer",
                    "iface": p_f.get("iface") or f"topic: {topic}",
                    "topic": p_f.get("topic") or topic,
                    "file": p_f.get("file"),
                    "caller": names.get(p_bid) or p_bid, "caller_id": p_bid,
                    "callee": names.get(c_bid) or c_bid, "callee_id": c_bid,
                    "evidence": (f"`{p_f.get('file')}` 生产 `{p_f.get('topic')}`，"
                                 f"`{c_f.get('file')}` 消费同一 topic"),
                })

    # ---- 去重 + 覆盖判定 ----
    seen: Set[Tuple[str, str, str, str]] = set()
    items: List[Dict[str, Any]] = []
    ignored = 0
    for c in candidates:
        key = (c.get("kind") or "", (c.get("iface") or "").lower(),
               c.get("caller_id") or "", c.get("callee_id") or "")
        if key in seen:
            continue
        seen.add(key)
        hit, reverse = _covered(entries, c.get("caller_id") or "",
                                c.get("callee_id") or "", c.get("iface") or "")
        if hit:
            continue
        c["status"] = "reversed" if reverse else "missing"
        c["reverse_entry"] = reverse
        ikey = item_key(c.get("kind") or "", c.get("caller_id") or "",
                        c.get("callee_id") or "", c.get("iface") or "")
        c["key"] = ikey
        dec = decisions.get(ikey) or {}
        if dec.get("decision") == "ignored":
            ignored += 1
            continue
        c["decision"] = dec.get("decision") or ""
        c["decision_at"] = dec.get("at") or ""
        items.append(c)

    items.sort(key=lambda x: (x.get("caller") or "", x.get("callee") or "",
                              x.get("iface") or ""))
    truncated = max(len(items) - limit, 0)
    return {
        "items": items[:limit],
        "total": len(items),
        "truncated": truncated,
        "scanned": scanned,
        "skipped": skipped,
        "unresolved_peer": unresolved,
        # 明细而不是一个整数：用户要能判断「这条落不到绑定」是真漏写还是服务名对不上
        "unresolved_detail": unresolved_items,
        "ignored": ignored,
        "decisions_total": len(decisions),
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
