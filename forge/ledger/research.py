"""research 产出中的交互章节检测与初判。"""

import logging
import re
from typing import (
    Any,
    Dict,
    Iterable,
    List,
    Optional,
    Tuple,
)
from ..stage_constants import (
    _PENDING_SECTION_RE,
    is_confirmed_heading,
    is_pending_heading,
)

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
    is_fabricated_ref,
    parse_interaction_entries,
)
from .endpoints import iface_shape_issue
from .evidence import (
    evidence_line, fabricated_code_lines, fabricated_evidence, locate_ref_lines,
    planning_in_research, suggest_paths,
)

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
# 结论的镜像，不参与「越界判定」扫描。确认类章节走 is_pending_heading / is_confirmed_heading
# （剥括注 + 整名比对），不再把关键词拼进正则——否则正文小节括注里带「待确认事项」会被整章跳过。
_SCOPE_SKIP_HEADING_RE = re.compile(
    _STRICT_INTERACTION_HEADING_RE.pattern + r"|跨系统交互清单")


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
            skip = (bool(_SCOPE_SKIP_HEADING_RE.search(title))
                    or is_pending_heading(title) or is_confirmed_heading(title))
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


# 单条门禁意见里「逐条列举」的上限。超过就显式写出剩余条数，**不写模糊的「等」**：
# 模糊收尾会让读的人（以及重跑时读反馈的模型）以为「就这些」，改完前几条就以为收工，
# 而门禁下一轮仍报同一类问题——表现为「每次重跑只带上了第一条」。
_MAX_LISTED = 15


def _listed(rows: List[Any], render, what: str = "同类问题") -> str:
    """逐条列举到上限，超限时显式说明还有几条没列出来。"""
    parts = [render(r) for r in rows[:_MAX_LISTED]]
    if len(rows) > _MAX_LISTED:
        parts.append(f"另有 {len(rows) - _MAX_LISTED} 条{what}未逐条列出，须按同一规则一并修正")
    return "；".join(parts)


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
                                 ledger_entries: Optional[List[Dict[str, Any]]] = None,
                                 require_code_lines: bool = True,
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
    # 剔除计数提前读出（2026-11-23 第二轮）：混合真假条目的报告里，假条目被前置关卡
    # 静默剔除后 entries>0，门禁若只看存活条目就会放行——用户看到的报告正文里假引用
    # 原样保留（截图事故「重启后重跑没有任何改善」的根因）。只要有杜撰剔除，本报告就
    # 不予通过，与行号核验（fabricated_code_lines）同一态度。
    skipped_fake = getattr(parsed, "skipped_fabricated", 0)
    fake_names_all = getattr(parsed, "fabricated_ifaces", [])
    if not header:
        issues.append(
            f"未提供系统要求的表格表头：需为 {want} 三列（`数据流 | 方向 | 影响` 这类"
            "表头缺对端系统与契约要点，不算合规）")
    elif entries == 0 and not skipped_fake:
        issues.append(
            "表格「对端系统」列未能匹配到任何绑定的代码库名称：请写需求里绑定的代码库名原文，"
            "不要写「上游 / 下游 / 外部系统 / 其它系统」")
    if skipped_fake:
        name_hint = "（" + "、".join(f"「{n}」" for n in fake_names_all[:3]) + "）" if fake_names_all else ""
        issues.append(
            f"交互表里 {skipped_fake} 条接口引用的类/方法在绑定代码库中核不到（疑似杜撰）"
            f"{name_hint}，已整条剔除、本报告不予通过：接口/事件列须写代码里真实存在的映射"
            "（REST 类级路径与方法级路径拼接后的真路径 / MQ 真实 topic 与真实 Producer/Consumer 类 / "
            "RPC 真实「接口类.方法」），读不到方法签名就只写接口类名并标「方法签名待代码核对」，"
            "不得按语义编造；也不得照抄提示词示例里的占位名")

    def _brief(items: List[Dict[str, Any]]) -> str:
        return _listed(items, lambda e: f"「{e.get('iface')}」")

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
        sample = _listed(
            planning, lambda x: f"「{x[0].get('iface')}」→ {'、'.join(x[1][:3])}")
        issues.append(
            "以下交互在需求调研阶段写了规划内容（需新建 / 需改造 / 新增待实现等），"
            "不符合「调研只记录现状事实」的要求：" + sample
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
            # 对端未调研标注不再豁免（2026-11-24）；同行真路径也不替假引用背书（二次收紧）：
            # 合法写法是根本不写核不到的引用（对端标「待对端调研确认」文字），标了
            # 「未验证」却填不存在的路径 / 类名，或真路径里混假引用，都必须打回。
            missing = fabricated_evidence(ev, bindings)
            if missing:
                fake.append((e, missing))
        if fake:
            def _fake_line(x) -> str:
                e, miss = x
                sugg = suggest_paths(miss, bindings)
                brief = "、".join(
                    m + (f"（疑似：{sugg[m][0]}）" if m in sugg else "") for m in miss)
                return f"「{e.get('iface')}」→ {brief}"
            issues.append(
                "以下交互的代码证据在绑定代码库中找不到，无法核实（疑似臆造）："
                + _listed(fake, _fake_line, "疑似臆造引用")
                + "。请改为仓库内真实存在的相对路径（括号内为代码库中最接近的路径，仅供参考核对）。"
                  "注意：「本次未调研 / 待对端调研确认」的标注**不构成编造路径的豁免**——"
                  "对端系统没读过代码，就把该行的对端细节（字段名 / DTO 类名 / 路径 / topic / "
                  "幂等键 / 补偿策略）删掉、统一标「待对端调研确认」，只保留能从本侧代码核实的"
                  "关系骨架（对端系统名 / 方向 / 时机 / 本侧真实证据）。"
                  "「疑似 / 可能 / 推测」前缀也不构成豁免：写出具体标识就按真实代码核验，"
                  "核不到就整项删掉或标待确认，不要只加一个推测前缀。宁可少写，不可臆造")

    # 代码引用「行号」精确核验（2026-11-23，用户拍板「必须带行号」）：
    # 路径真 ≠ 引用真——真类假方法（lackCommit / commitAfterSale）就是证据文件真实、
    # 方法名编造。要求每条引用写成 `相对路径:行号`，且该行及其近邻确有接口列声明的方法，
    # 逼模型只能用注入上下文里亲眼看到的行号。与路径存在性判据正交、两者都跑。
    if require_code_lines and require_evidence and parsed and bindings:
        line_bad: List[Tuple[str, List[str]]] = []
        for e in parsed:
            ev = e.get("evidence") or []
            if not ev or planning_in_research(ev):
                continue
            bad = fabricated_code_lines(ev, bindings, iface=e.get("iface") or "",
                                        require_lines=True)
            if bad:
                line_bad.append((e, bad))
        if line_bad:
            def _line_bad_str(x) -> str:
                e, bad = x
                return f"「{e.get('iface')}」→ {'、'.join(bad)}"
            issue = (
                "以下交互的代码引用缺行号或行号对不上（须写 `证据：<相对路径>:<行号>`，"
                "行号是上方「关键源码」片段里 L<n>: 的真实行号，且该行附近须有接口列的方法）："
                + _listed(line_bad, _line_bad_str, "缺行号 / 行号对不上的交互")
                + "。行号越界 / 该行无此符号一律判臆造；读不到方法签名就只写接口类名并标"
                  "「方法签名待代码核对」，不得按语义编造。未调研对端的细节统一标"
                  "「待对端调研确认」，不写具体类名 / 路径 / 行号")
            # 光说「要写行号」不解决问题：报错点名的文件常常没进注入的源码片段，
            # 模型无处抄行号、只能再省略一次，重跑必然复现同一个拦截。这里把正确行号
            # 直接算出来附在报错里（也随 gate_feedback 落库，重跑时一并注入）。
            # 定位结果不截断条数：被点名几条就要给几条，少给一条 = 那一条改不动。
            located = locate_ref_lines(issue, bindings or [])
            if located:
                picks = []
                for item in located:
                    for r in item["refs"]:
                        picks.append(evidence_line(item["file"], r["symbol"], r["line"]))
                issue += ("。下面的证据行由系统直接从绑定代码库读源码算出行号（等同于你亲眼"
                          "看到），请把你上一轮写的那条路径**整行替换**为它，路径 / 行号 / "
                          "括号里的符号一个字符都不要改；**上面点名的每一条都要替换，"
                          "只改其中一条等于没改**：" + "；".join(picks))
            issues.append(issue)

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
        sample = _listed(shape_bad, lambda x: f"「{x[0].get('iface')}」", "形态不一致的接口")
        issues.append(
            "以下接口写法形态不一致（请求路径括号里注了 RPC 服务类）：" + sample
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
        # 判据同源：解析阶段 already 用 is_fabricated_ref 把杜撰条目整条剔除了，
        # 这里保留一层防御（条目可能绕过 parse 直接进入，如存量/外部注入），口径必须一致。
        bound_ids = {(b.get("id") or "") for b in (bindings or [])}
        fake_iface = [e for e in parsed
                      if is_fabricated_ref(e, bound_ids)
                      and id(e) not in shape_bad_ifaces]
        if fake_iface:
            sample = _listed(fake_iface, lambda e: f"「{e.get('iface')}」", "疑似杜撰接口")
            issues.append(
                f"以下接口在绑定代码库中找不到（疑似杜撰）：{sample}"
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
            + _listed(scope_hits, lambda h: f"「{_snippet(h, _peer_names)}」", "越界结论")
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
