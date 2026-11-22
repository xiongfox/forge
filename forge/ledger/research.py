"""research 产出中的交互章节检测与初判。"""

import logging
import re

from typing import (
    Any,
    Dict,
    Iterable,
    List,
    Optional,
)
from ..stage_constants import _PENDING_SECTION_RE

from .common import (
    _EXCLUDE_HEADING_RE,
    _INTERACTION_HEADING_RE,
    _REQUIRED_COLS,
    _STRICT_INTERACTION_HEADING_RE,
    _is_separator_row,
    _split_row,
)
from .direction import (
    _ledger_lookup,
    _ledger_satisfies,
    direction_complete,
)
from .entries import (
    _map_columns,
    iface_check_required_of,
    parse_interaction_entries,
)
from .endpoints import NEW_IFACE_HINT_RE, iface_shape_issue
from .evidence import fabricated_evidence, planning_in_research, suggest_paths

logger = logging.getLogger(__name__)

def _iter_table_headers(text: str) -> Iterable[List[str]]:
    """产出文档里每张 Markdown 表格的表头单元格（靠「下一行是分隔行」识别）。"""
    lines = (text or "").splitlines()
    for i in range(len(lines) - 1):
        if not lines[i].strip().startswith("|"):
            continue
        nxt = lines[i + 1].strip()
        if not nxt.startswith("|"):
            continue
        if _is_separator_row(_split_row(nxt)):
            yield _split_row(lines[i])

def has_ledger_table_header(text: str) -> bool:
    """文档里是否存在「三列语义齐备」（对端系统 / 接口事件 / 契约要点）的表格。

    刻意**不**放宽到「数据流 / 方向 / 影响」这类表头：那类表缺对端系统与契约要点，
    放行它等于让不合规产出悄悄过关（正是要拦的情况）。
    """
    for cells in _iter_table_headers(text):
        col = _map_columns(cells)
        if all(k in col for k in _REQUIRED_COLS):
            return True
    return False

def _chapter_titles(text: str) -> List[str]:
    """列出被识别为「交互章节」的标题（用于错误信息回显，便于用户知道现有章节名）。"""
    out: List[str] = []
    for line in (text or "").splitlines():
        m = _PENDING_SECTION_RE.match(line)
        if not m:
            continue
        title = m.group(2).strip()
        if (_INTERACTION_HEADING_RE.search(title) and not _EXCLUDE_HEADING_RE.search(title)
                and title not in out):
            out.append(title)
    return out

# 「未调研系统不得判缺口」用的判定词与豁免词。
# 缺口词：出现即说明模型对某系统下了「要做事」的判断；
# 豁免词：出现即说明它已经按新规则标注过（未验证 / 待对端确认 / 待确认事项），不算违规。
_GAP_VERDICT_WORDS = ("缺口", "缺失", "未实现", "需新增", "需新建", "需扩展", "待新增", "待新建")
# 否定式表述不算违规：「（当前无缺口）」「不存在缺失」说的正是「没问题」，按关键词一刀切会误伤。
_NEGATED_GAP_RE = re.compile(r"(无|不存在|没有|零)[^，。;；、]{0,4}(缺口|缺失)")
_SCOPE_ESCAPE_WORDS = ("未验证", "待对端调研确认", "待确认")

# 这些章节里提对端系统 + 缺口词是合理的：交互章必须写对端交互，待确认/已确认章是对既往
# 结论的镜像，不参与「越界判定」扫描。
_SCOPE_SKIP_HEADING_RE = re.compile(
    _STRICT_INTERACTION_HEADING_RE.pattern + r"|跨系统交互清单|待确认事项|已确认事项")


def _snippet(line: str, peers: List[str], width: int = 56) -> str:
    """截取「对端系统名附近」的片段作为问题回显。

    整行常常很长（一句话里先讲本系统、后半句才对对端下结论），按行首截断会把
    「支付系统中已存在…」这类无害前缀顶到前面，用户看不出问题在哪。
    """
    idx = min((line.find(p) for p in peers if p in line), default=0)
    start = max(0, idx - 18)
    frag = line[start:start + width]
    return ("…" if start > 0 else "") + frag + ("…" if start + width < len(line) else "")


def _scope_verdict_lines(text: str,
                         source: Optional[Dict[str, Any]],
                         bindings: Optional[List[Dict[str, Any]]]) -> List[str]:
    """找出「对本次未调研系统下缺口结论」的行。

    前提：本函数只在「按系统推进」的 research 门禁里被调用——此时上下文只注入了 source
    这一个系统的代码（`_codebase_str(filter_ids=[codebase_id])`）。因此 bindings 中除
    source 外的系统 = 本次完全没看到代码的系统，对它们下「缺口 / 需新增」属无依据推测。

    实测事故：只扫支付系统，结论写「缺口主要集中在订单系统侧的支付方式字段扩展」，
    并在业务影响里写「订单系统：需扩展支付方式字段（PaymentWayEnum.YESHANG_CARD_PAY(56)）」
    ——它列出的正是订单系统里已存在的枚举，纯粹因为没看到代码而把「已实现」当「待扩展」。
    """
    if not source or not bindings:
        return []
    peers = [b.get("name") for b in bindings
             if b.get("id") != source.get("id") and b.get("name")]
    if not peers:
        return []
    hits: List[str] = []
    skip = False
    for line in (text or "").splitlines():
        m = _PENDING_SECTION_RE.match(line)
        if m:
            title = m.group(2).strip()
            # 只用「交互章 + 待确认/已确认章」做豁免。**不能**复用 _EXCLUDE_HEADING_RE：
            # 它含「可行性|结论|影响范围」等词，会把最需要检查的「可行性结论」「业务影响
            # 范围」两章整体跳过（实测漏检：结论句里的「缺口主要集中在订单系统侧」没被报）。
            skip = bool(_SCOPE_SKIP_HEADING_RE.search(title))
            continue
        if skip:
            continue
        s = line.strip()
        if not s:
            continue
        if not any(p in s for p in peers):
            continue
        if not any(w in s for w in _GAP_VERDICT_WORDS):
            continue
        if any(e in s for e in _SCOPE_ESCAPE_WORDS):
            continue
        if _NEGATED_GAP_RE.search(s):
            continue
        hits.append(s)
    return hits


def _has_strict_interaction_chapter(text: str) -> bool:
    """严格判定：是否存在标题明确为「跨代码库 / 跨系统 数据交互」的专章。

    与 `_iter_interaction_lines`（宽松，供入账解析用）分开：入账宁可多认几个章节，
    体检必须精确——否则「3.1 影响模块与数据流」会被当成专章，门禁形同虚设。
    """
    for line in (text or "").splitlines():
        m = _PENDING_SECTION_RE.match(line)
        if not m:
            continue
        title = m.group(2).strip()
        if (_STRICT_INTERACTION_HEADING_RE.search(title)
                and not _EXCLUDE_HEADING_RE.search(title)):
            return True
    return False

def inspect_research_interaction(text: str,
                                 source: Optional[Dict[str, Any]] = None,
                                 bindings: Optional[List[Dict[str, Any]]] = None,
                                 require_evidence: bool = False,
                                 require_direction: bool = False,
                                 ledger_entries: Optional[List[Dict[str, Any]]] = None
                                 ) -> Dict[str, Any]:
    """体检一份 research 产出是否满足「跨代码库数据交互」专章 + 指定表头要求。

    返回 `{ok, chapter, header, entries, issues}`：
      - `chapter`：是否存在**标题明确**的交互专章（严格判定，见 `_has_strict_interaction_chapter`）；
      - `header`：全文是否存在三列语义齐备的表格表头；
      - `entries`：按列语义实际解析出的条目数（0 说明表头对了但对端名匹配不上）；
      - `issues`：逐条人话说明缺什么（直接用于 409 提示）。

    额外两项（开关见 sdlc.yaml → interaction_ledger）：
      - `require_direction`：每条必须在契约要点里写清 `方向：调用方 → 被调方`，
        否则下游可能照着反方向施工（产出方 ≠ 调用方）；
      - `require_evidence`：每条必须给出真实代码依据（路径 / 接口或 DTO 类名），
        契约字段要能落到 DTO 定义与校验逻辑上，不接受凭需求文档推测。
    """
    content = text or ""
    chapter = _has_strict_interaction_chapter(content)
    header = has_ledger_table_header(content)
    parsed = parse_interaction_entries(content, source or {}, bindings or [])
    entries = len(parsed)
    issues: List[str] = []
    titles = _chapter_titles(content)
    want = "`接口/事件 | 对端系统 | 契约要点`"
    if not chapter:
        hint = f"（现有相关章节：{ '、'.join('「' + t + '」' for t in titles) }）" if titles else ""
        issues.append(
            "缺少「跨代码库数据交互」专章：需独立成章（标题可用「跨代码库数据交互」/"
            f"「跨系统交互清单」），章节内给出跨系统业务流说明 + 交互清单表格{hint}")
    if not header:
        issues.append(
            f"未提供系统要求的表格表头：需为 {want} 三列（`数据流 | 方向 | 影响` 这类"
            "表头缺对端系统与契约要点，不算合规）")
    elif entries == 0:
        issues.append(
            "表格「对端系统」列未能匹配到任何绑定的代码库名称：请写需求里绑定的代码库名原文，"
            "不要写「上游 / 下游 / 外部系统 / 其它系统」")

    def _brief(items: List[Dict[str, Any]]) -> str:
        return "、".join(f"「{e.get('iface')}」" for e in items[:5]) + ("等" if len(items) > 5 else "")

    bad_dir = [e for e in parsed if not direction_complete(e)] if require_direction else []
    if bad_dir:
        # 与台账对账：方向已在台账条目确认环节补齐的，视为已满足（不再按 research 原文重判）。
        if ledger_entries:
            lut = _ledger_lookup(ledger_entries)
            bad_dir = [e for e in bad_dir
                       if not _ledger_satisfies(e, lut, need_direction=True, need_evidence=False)]
        if bad_dir:
            issues.append(f"以下交互未写明可用的调用方向：{_brief(bad_dir)}。须在「契约要点」写 "
                          "`方向：调用方 → 被调方`（以接口定义所在侧、MQ producer 与 consumer 为准），"
                          "方向不能按「谁做的调研」推断（若方向已在「跨系统契约台账」中确认补齐，"
                          "则视为已满足）")
    bad_ev = [e for e in parsed if not (e.get("evidence") or [])] if require_evidence else []
    if bad_ev:
        if ledger_entries:
            lut = _ledger_lookup(ledger_entries)
            bad_ev = [e for e in bad_ev
                      if not _ledger_satisfies(e, lut, need_direction=False, need_evidence=True)]
        if bad_ev:
            issues.append(f"以下交互缺少真实代码依据：{_brief(bad_ev)}。须在「契约要点」给出 "
                          "`证据：<相对路径>:<类名/方法>`，字段必须取自 DTO / 请求体定义或校验逻辑，"
                          "不得凭需求文档推测（若证据已在台账中确认补齐，则视为已满足）")

    # 【职责边界】调研阶段不做规划（2026-11-20）：交互表里出现「需新建 / 需改造 /
    # 新增（代码中尚无，待实现）」等规划内容，本身就是阶段错位——规划由 Plan / Design
    # 完成，不属调研产出。纯文本判据（planning_in_research），不依赖代码库、不看对端豁免。
    planning = []
    for e in parsed:
        marks = planning_in_research(e.get("evidence") or [])
        if marks:
            planning.append((e, marks))
    if planning:
        sample = "；".join(
            f"「{e.get('iface')}」→ {'、'.join(m[:3])}" for e, m in planning[:3])
        issues.append(
            "以下交互在需求调研阶段写了规划内容（需新建 / 需改造 / 新增待实现等），"
            "不符合「调研只记录现状事实」的要求：" + sample + ("等" if len(planning) > 3 else "")
            + "。请删除这些规划性交互及具体类名 / 路径；要新建 / 改造什么接口、类、路径"
              "属于规划，由 Plan / Design 阶段完成。对端未调研系统只标「待对端调研确认」，"
              "不写具体接口与路径")

    # 证据「真实性」校验：写了证据 ≠ 证据真实。实测模型会给出仓库里根本不存在的路径
    # （2026-11-15：`com/x/order/...` 这种编造包名），假契约入账比无证据更危险——
    # 下游会照着不存在的接口施工。对端侧证据允许无法核实，但必须显式标注待对端调研确认。
    # 臆造判据走 evidence.fabricated_evidence 唯一来源（台账入账准入也调它，避免口径漂移）；
    # 报错时附带 suggest_paths 给出的真实路径候选，让人工能直接对照改，而不是只被告知「错」。
    if require_evidence and parsed and bindings:
        fake = []
        for e in parsed:
            ev = e.get("evidence") or []
            if not ev:
                continue
            # 已判「阶段错位·规划内容」的条目不再重复报臆造，避免一条交互出两条提示。
            if planning_in_research(ev):
                continue
            exempt = ("待对端调研确认" in (e.get("detail") or "")
                      or bool(e.get("peer_unresearched")))
            missing = fabricated_evidence(ev, bindings, peer_unresearched=exempt)
            if missing:
                fake.append((e, missing))
        if fake:
            sample_parts = []
            for e, miss in fake[:3]:
                sugg = suggest_paths(miss, bindings)
                brief = "、".join(
                    m + (f"（疑似：{sugg[m][0]}）" if m in sugg else "") for m in miss[:2])
                sample_parts.append(f"「{e.get('iface')}」→ {brief}")
            issues.append(
                f"以下交互的代码证据在绑定代码库中找不到，无法核实（疑似臆造）："
                + "；".join(sample_parts)
                + ("等" if len(fake) > 3 else "")
                + "。请改为仓库内真实存在的相对路径（括号内为代码库中最接近的路径，仅供参考核对）；"
                  "若该证据属于本次未调研的对端系统，"
                  "请在「契约要点」写明「待对端调研确认」，并从证据中删掉具体路径")

    # 接口「形态一致性」规约（2026-11-20）：阶段产出写的接口，形态必须与写法自洽——
    # REST = 请求路径 + 提供该路径的被调方 Controller 类（或本侧调用点 Client）；
    # RPC = 接口类.方法（不套 HTTP 路径）；MQ = topic + 生产/消费类。纯文本判据
    # （endpoints.iface_shape_issue），与存在性校验互补：存在性管「查不查得到」，形态管
    # 「写法对不对」。已判形态混搭的条目不再重复报「疑似杜撰」。
    # 适用范围与被调方可核性绑定：接口由外部系统提供时，本侧只有调用代码，写不出对方的
    # Controller 类——与存在性校验同一判据（`iface_check_required_of`），不另立口径。
    shape_bad = []
    bound_ids = {(b.get("id") or "") for b in (bindings or [])}
    for e in parsed:
        if not iface_check_required_of(e, bound_ids):
            continue
        reason = iface_shape_issue(e.get("iface") or "")
        if reason:
            shape_bad.append((e, reason))
    if shape_bad:
        sample = "；".join(f"「{e.get('iface')}」" for e, _ in shape_bad[:3])
        issues.append(
            "以下接口写法形态不一致（请求路径括号里注了 RPC 服务类）：" + sample
            + ("等" if len(shape_bad) > 3 else "")
            + "。接口/事件列须按真实形态写：REST 接口写「请求路径 + 提供该路径的被调方 "
              "Controller 类」（如 `POST /api/order/detail（OrderDetailController）`），"
              "也可写本侧调用点（如 `（OrderClient.detail）`）；"
              "RPC 接口写「接口类.方法」（如 `IOrderBackendRpcService.queryOrderDetails()`），"
              "不得套 HTTP 路径；MQ 写 `topic: TOPIC（Producer/Consumer 类）`。"
              "不得按类名推测一个像样的 URL，类名与方法须在绑定代码库中真实存在"
        )
    shape_bad_ifaces = {id(e) for e, _ in shape_bad}

    # 接口「存在性」校验：证据真 ≠ 接口真（实测 C-3 声明 `POST /notify/yeshang`，证据类
    # `AbstractNotifyHandler` 真实存在，但支付系统里根本没有这个映射——那是按 channelId
    # 分发的内部处理器，全仓唯一 /notify 路由是 `/web/tPay/notify/tool`）。
    # 这类虚构 URL 一旦进台账，下游会照着不存在的端点写客户端。
    if parsed:
        fake_iface = [e for e in parsed
                      if e.get("iface_verified") is False
                      and iface_check_required_of(e)
                      and not NEW_IFACE_HINT_RE.search(e.get("detail") or "")
                      and id(e) not in shape_bad_ifaces]
        if fake_iface:
            sample = "；".join(f"「{e.get('iface')}」" for e in fake_iface[:3])
            issues.append(
                f"以下接口在绑定代码库中找不到（疑似杜撰）：{sample}"
                + ("等" if len(fake_iface) > 3 else "")
                + "。接口/事件列必须写代码里真实存在的映射——注意类级 `@RequestMapping` 前缀要与"
                  "方法级路径**拼接**（`@RequestMapping(\"/pos\")` + `@RequestMapping(\"/pay\")`"
                  " 的真路径是 `/pos/pay`，不是 `/pay/pos`）、topic 名要取自 "
                  "`@KafkaListener` / 配置项，或给真实的方法签名；不得按类名推测一个像样的 URL。"
                  "本表只记录现状真实存在的交互；本次要新增 / 改造的接口不属调研产出，"
                  "不要写进本表（由 Plan / Design 阶段定义）")

    # 未调研系统不得判缺口：本门禁只在「按系统推进」时调用，上下文只注入了 source 一个系统，
    # 因此 bindings 里除 source 外的系统都是「本次没看到代码」的。对它们下缺口结论属无依据推测。
    scope_hits = _scope_verdict_lines(content, source, bindings)
    if scope_hits:
        _peer_names = [b.get("name") or "" for b in (bindings or [])
                       if b.get("id") != (source or {}).get("id")]
        issues.append(
            "以下结论对**本次未调研的系统**下了缺口判断（其代码没有注入本阶段，属无依据推测）："
            + "；".join(f"「{_snippet(h, _peer_names)}」" for h in scope_hits[:3])
            + ("等" if len(scope_hits) > 3 else "")
            + "。请改为「⚠️ 未验证（本次未调研该系统的代码）」或移入「待确认事项」，"
              "不得写成「缺口 / 缺失 / 需新增 / 需扩展」")

    return {
        "ok": not issues,
        "chapter": chapter,
        "header": header,
        "entries": entries,
        "issues": issues,
        "chapters": titles,
        "direction_ok": not bad_dir,
        "evidence_ok": not bad_ev,
        "scope_ok": not scope_hits,
    }
