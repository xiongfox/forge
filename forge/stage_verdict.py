"""阶段结论值门禁：读「评审结论 / 执行通过率」的**值**，而不只是看章节在不在。

## 为什么需要

`required_sections` 只校形态。review 的结论章节声明了

    must_contain: 通过率|未执行|失败|不通过|有条件通过|\b通过\b

这条正则对「**不通过**」同样成立——一份写着「结论：不通过」的评审报告能顺利通过
章节契约，再被人点一下「确认」，下游就拿着「已通过的评审」开工。形态合法不等于
结论合格，中间缺的正是「读出结论值并据此裁决」这一步。

## 判据只有一处

本模块是唯一判据源，由 `gate_service.evaluate_confirm_gate` 消费（服务端确认门与
执行节点上报共用同一次计算），阻塞经 `pending[VERDICT_GATE_KEY]` 转成 409，
带责放行经 `accept_verdict` 留痕。**不按阶段 id 硬编码**：策略来自阶段定义里的
`verdict_policy` 字段，自定义阶段同样可声明，内置阶段也没写死 `review` / `test`。

    verdict_policy:
      section: 综合评审结论|评审结论   # 从哪个章节读结论（正则，写法与 required_sections 一致）
      fail_values: [不通过]            # 读到的结论等于其中之一即判不合格
      warn_values: [有条件通过]        # 不阻塞，作为告警随门禁结论回传
      min_pass_rate: 90               # 产出中「通过率 N%」低于该值即不合格（多处取最低）
      rate_absent_fail_text: 未执行    # 要求通过率却全篇没有数字、只写了这句 → 视为无证据
      require_objective_evidence: true # 无真实执行记录却自述达标通过率 → 拦（默认 false 仅告警）

## 判定尺度（宁漏不误杀的方向说明）

结论句只从**命中标题的章节块**里读，且优先读带「结论 / 判定」标签的句子；未标注的
散句只在足够短（`_SHORT_LINE`）时才认，避免把「若测试不通过则回滚」这类条件描述当成
结论。「不通过项：无」这类**否定式罗列**先剔除再分类。读不到结论时不阻塞（章节契约
已保证章节存在），只有明确读到 fail 值才拦——误杀一份合格的评审比漏拦更伤，漏拦的
部分由人工确认这一层兜底。
"""

import logging
import re
from typing import Any, Dict, List, Optional

from .stage_sections import extract_section_block

logger = logging.getLogger(__name__)

# 未标注「结论 / 判定」的散句，只有短句才当作结论（长句里出现「不通过」多是条件描述）
_SHORT_LINE = 100

# 结论标签：命中这些词的句子优先作为结论句（表格行里的「| 判定 | 不通过 |」同样适用）
_LABEL_RE = re.compile(r"(综合评审结论|评审结论|最终结论|结论|判定)\s*[:：]?\s*")

# 「通过率 92%」在结论句里是附带信息，不参与结论分类（通过率另有判据）
_RATE_INLINE_RE = re.compile(r"通过率\s*[:：]?\s*[\d.]+\s*%")

# 「不通过项：无 / 未通过项 0」是**否定式罗列**，不是结论；先摘掉再分类
_NEGATIVE_LIST_RE = re.compile(r"(不通过|未通过)项\s*[:：]?\s*(无|0|零|没有|不存在)")

_RATE_RE = re.compile(r"通过率\s*[:：]?[^\d%\n]{0,8}?(\d+(?:\.\d+)?)\s*%")


def verdict_policy(stage: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """归一化阶段定义里的 `verdict_policy`；未声明 / 不完整时返回 None（= 本阶段不判值）。

    只做一次归一：调用方拿到的就是最终形态（section 必有，值都转成 list / float），
    避免各消费点各自解释一遍配置。
    """
    raw = (stage or {}).get("verdict_policy")
    if not isinstance(raw, dict):
        return None
    section = str(raw.get("section") or "").strip()
    if not section:
        logger.warning("verdict_policy 缺 section，忽略该阶段结论值门禁")
        return None

    def _values(key: str) -> List[str]:
        v = raw.get(key)
        if isinstance(v, str):
            v = [v]
        return [str(x).strip() for x in (v or []) if str(x or "").strip()]

    min_rate = raw.get("min_pass_rate")
    try:
        min_rate = float(min_rate) if min_rate is not None and str(min_rate) != "" else None
    except (TypeError, ValueError):
        logger.warning("verdict_policy.min_pass_rate 非法（忽略该约束）: %r", min_rate)
        min_rate = None
    if min_rate is not None and not 0 <= min_rate <= 100:
        logger.warning("verdict_policy.min_pass_rate 越界（忽略该约束）: %r", min_rate)
        min_rate = None

    pol = {
        "section": section,
        "fail_values": _values("fail_values"),
        "warn_values": _values("warn_values"),
        "min_pass_rate": min_rate,
        "rate_absent_fail_text": str(raw.get("rate_absent_fail_text") or "").strip(),
        "require_objective_evidence": bool(raw.get("require_objective_evidence")),
    }
    if not (pol["fail_values"] or pol["warn_values"] or min_rate is not None):
        logger.warning("verdict_policy 未声明任何判据（fail_values / warn_values / "
                       "min_pass_rate 全空），忽略该阶段结论值门禁")
        return None
    return pol


def _clean_line(line: str) -> str:
    """去掉 Markdown 装饰（列表符号 / 加粗 / 反引号 / 表格竖线），保留文字。"""
    s = line.strip()
    s = s.replace("**", "").replace("__", "").replace("`", "")
    s = re.sub(r"^[>\-\*\+\s]+", "", s)
    s = s.strip("|").strip()
    return s


def _classify(text: str, fail_values: List[str], warn_values: List[str]) -> Optional[str]:
    """把一句话归成 `fail` / `warn` / `pass` / None（无法判定）。

    顺序：先摘掉「通过率 N%」与「不通过项：无」，再按 fail 值 → warn 值 → 「通过」判定。
    fail 值优先于 warn 值，warn 值优先于 pass：`有条件通过` 里含「通过」，顺序反了会误判为通过。
    """
    t = _RATE_INLINE_RE.sub("", text)
    t = _NEGATIVE_LIST_RE.sub("", t)
    for v in fail_values:
        if v and v in t:
            return "fail"
    for v in warn_values:
        if v and v in t:
            return "warn"
    # 兜底认「通过」：排除「不通过 / 未通过」与「通过率」残句
    rest = t.replace("不通过", "").replace("未通过", "")
    if "通过" in rest:
        return "pass"
    return None


def _classify_prefixed(text: str, fail_values: List[str],
                       warn_values: List[str]) -> Optional[str]:
    """按**句首**判结论：`判定：通过（另有 2 项不通过）` 的结论是「通过」。

    与 `_classify`（整句搜索）的分工：标签句用本函数优先——结论词几乎总在标签之后
    的头几个字，先锚定句首就不会被后文的「不通过项 2 条」「有条件修复」带偏。
    """
    t = _RATE_INLINE_RE.sub("", text).lstrip(" :：|【[（(《“‘「”’")
    for v in fail_values:
        if v and t.startswith(v):
            return "fail"
    for v in warn_values:
        if v and t.startswith(v):
            return "warn"
    if t.startswith(("通过", "已通过")):
        return "pass"
    return None


def extract_conclusion(block: str, policy: Dict[str, Any]) -> Optional[str]:
    """从章节块里读结论：优先标签句，其次短散句。返回 `fail` / `warn` / `pass` / None。"""
    if not block:
        return None
    fail_values = policy.get("fail_values") or []
    warn_values = policy.get("warn_values") or []
    lines = [ln for ln in block.splitlines() if ln.strip()]

    # 第一轮：带「结论 / 判定」标签的句子（含表格行「| 判定 | 不通过 |」）
    for ln in lines:
        text = _clean_line(ln)
        m = _LABEL_RE.search(text)
        if not m:
            continue
        tail = text[m.end():].strip(" :：|")
        kind = (_classify_prefixed(tail, fail_values, warn_values)
                or _classify(tail or text, fail_values, warn_values))
        if kind:
            return kind

    # 第二轮：短散句。表格行只在第一轮（带标签）里认——需求一致性核查表逐行写「通过」
    # 是逐项判定，不是本阶段的总结论，拿它当结论会让真正的「不通过」被前面的行掩盖。
    for ln in lines:
        if ln.strip().startswith("|"):
            continue
        text = _clean_line(ln)
        if not text or len(text) > _SHORT_LINE:
            continue
        if re.match(r"^[-=:\s]+$", text):
            continue
        kind = _classify(text, fail_values, warn_values)
        if kind:
            return kind
    return None


def extract_pass_rates(content: str) -> List[float]:
    """产出里出现的全部「通过率 N%」（保留原顺序，供最低值判定与提示引用）。"""
    out: List[float] = []
    for m in _RATE_RE.finditer(content or ""):
        try:
            out.append(float(m.group(1)))
        except (TypeError, ValueError):
            continue
    return out


def _objective_summary(test_check: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """把 `stage_state.test_check`（系统在真实代码库跑出的客观记录）归成可判定的摘要。

    口径与 `runners_verify.format_test_evidence` / 前端 `test_check` 面板一致：
      - `skipped`（未识别测试命令）与 `inconclusive`（缺工具 / 缺依赖，验不了）**都不是**
        通过或未通过，不进 passed / failed，只在 counts 里计数；
      - 只有 `passed is True / False` 才算真实执行结论。
    没有任何真实执行记录（无绑定库 / 全部跳过 / 全部验不了）时返回 None——
    「零判定」不是结论（红线 6）。
    """
    if not isinstance(test_check, dict):
        return None
    rows = test_check.get("per_repo") or []
    passed: List[Dict[str, Any]] = []
    failed: List[Dict[str, Any]] = []
    inconclusive: List[str] = []
    skipped: List[str] = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        repo = str(r.get("repo") or "未知仓库")
        if r.get("skipped"):
            skipped.append(repo)
            continue
        if r.get("inconclusive") or r.get("passed") is None:
            inconclusive.append(repo)
            continue
        item = {"repo": repo, "command": r.get("command"),
                "exit_code": r.get("exit_code")}
        if r.get("passed") is True:
            passed.append(item)
        else:
            failed.append(item)
    if not (passed or failed):
        return None
    # 用例级计数（pytest / surefire / JUnit XML 等结构化输出）：供门禁 409 与人工核对，
    # 不拿单命令计数直接判报告自述数字冲突（多命令汇总口径不同，会误杀）。
    c_pass = c_fail = c_skip = 0
    c_sources: List[str] = []
    for r in rows:
        c = r.get("counts") if isinstance(r, dict) else None
        if isinstance(c, dict) and c.get("total"):
            c_pass += int(c.get("passed") or 0)
            c_fail += int(c.get("failed") or 0)
            c_skip += int(c.get("skipped") or 0)
            src = str(c.get("source") or "")
            if src and src not in c_sources:
                c_sources.append(src)
    return {
        "checked": bool(test_check.get("checked")),
        "passed": passed,
        "failed": failed,
        "inconclusive": inconclusive,
        "skipped": skipped,
        "case_counts": ({"passed": c_pass, "failed": c_fail, "skipped": c_skip,
                         "total": c_pass + c_fail + c_skip, "sources": c_sources}
                        if (c_pass or c_fail or c_skip) else None),
    }


def _repo_brief(rows: List[Dict[str, Any]]) -> str:
    """「仓库（命令，退出码 N）」的可读摘要，供阻塞文案回指。"""
    parts = []
    for r in rows:
        cmd = f"，命令 `{r['command']}`" if r.get("command") else ""
        code = r.get("exit_code")
        code_s = f"，退出码 {code}" if code is not None else ""
        parts.append(f"{r['repo']}{cmd}{code_s}")
    return "；".join(parts)


def evaluate_verdict(stage: Dict[str, Any], content: str,
                     test_check: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """按阶段 `verdict_policy` 判定结论值。

    参数：
      - `stage`：阶段定义（策略取自 `verdict_policy`，不按阶段 id 硬编码）；
      - `content`：本阶段产出正文；
      - `test_check`：本阶段的客观测试记录（`stage_state.test_check`）。可选——
        有它时按证据校正两条判定（见下），没有时行为与历史完全一致。

    证据校正（建议 2「门禁改读证据」）：
      1) **报告说「未执行」但系统有真实通过记录**（`passed=True` 且无失败仓库）：
         不再因 `not_executed` 拦——真跑通了却被「未写通过率」拦是假阴性；
      2) **报告通过率达标、但客观记录有仓库未通过**（如记录失败却写 100%）：
         直接拦，原因码 `evidence_conflict`——文字自述不能盖过系统实跑结果。
      `skipped` / `inconclusive` 不算证据（既不证明通过也不证明失败），不参与校正。

    返回：
      - applicable：本阶段是否声明了结论值判据；
      - blocking：是否需要拦确认（True 时调用方必须给出「改产出」或「带责放行」两条路）；
      - conclusion：`fail` / `warn` / `pass` / None；
      - pass_rate：读到的最低通过率（无则 None）；
      - min_pass_rate：策略阈值；
      - items：给人看的阻塞理由（可直接进 409 清单）；
      - codes：机器可读原因码（`verdict_reject` / `pass_rate_low` / `not_executed` /
        `evidence_conflict` / `unverified_claim`）；
      - warnings：不阻塞的告警文案（如 `unverified_claim` 在默认档位下的提示）；
      - evidence：客观测试记录摘要（无真实记录时为 None）。
    """
    pol = verdict_policy(stage)
    out: Dict[str, Any] = {
        "applicable": bool(pol), "blocking": False, "conclusion": None,
        "pass_rate": None, "min_pass_rate": (pol or {}).get("min_pass_rate"),
        "items": [], "codes": [], "warnings": [], "evidence": None,
    }
    if not pol:
        return out

    block = extract_section_block(content or "", pol["section"]) or ""
    conclusion = extract_conclusion(block, pol)
    out["conclusion"] = conclusion
    if conclusion == "fail":
        out["blocking"] = True
        out["codes"].append("verdict_reject")
        out["items"].append(
            f"结论为「不合格」：{pol['section']} 章节的判定命中 "
            f"{'/'.join(pol['fail_values']) or '不合格值'}，不能按「已通过」确认。"
            "请修复问题后重跑本阶段，或带责放行并写明理由。")

    evidence = _objective_summary(test_check)
    out["evidence"] = evidence
    # 通过率只从结论章节读：全篇扫会把「计划」里的示例数字（如「目标通过率 90%」）
    # 一起取最低，用计划把执行结果拦下来（建议 5）。
    rates = extract_pass_rates(block)
    if pol["min_pass_rate"] is not None:
        if rates:
            low = min(rates)
            out["pass_rate"] = low
            if low < pol["min_pass_rate"]:
                out["blocking"] = True
                out["codes"].append("pass_rate_low")
                out["items"].append(
                    f"通过率 {low:g}% 低于阈值 {pol['min_pass_rate']:g}%"
                    f"（{pol['section']} 章节中出现的通过率：{'、'.join(f'{r:g}%' for r in rates)}）；"
                    "多值取最低，避免各维度取高值掩盖短板。")
        elif pol["rate_absent_fail_text"] and pol["rate_absent_fail_text"] in (block or content or ""):
            if evidence and evidence["passed"] and not evidence["failed"]:
                # 报告写「未执行」，但系统在真实代码库跑过测试且全部通过：证据优先，
                # 不因「没写通过率」拦（假阴性）。
                pass
            else:
                # 要求通过率却全篇没有数字、只写了「未执行」：没有证据就是没有证据，
                # 不能因为「没写 0%」就当成达标。
                out["blocking"] = True
                out["codes"].append("not_executed")
                out["items"].append(
                    f"未读到通过率，产出标注「{pol['rate_absent_fail_text']}」："
                    "没有执行结果即无达标依据。请补充真实执行记录后重跑，或带责放行并写明理由。")

    # 自述不是证据（红线 19）：无任何真实执行记录（skipped / inconclusive 不算证据），
    # 报告却自述达标通过率 → 记 `unverified_claim`。默认仅告警，阶段声明
    # `require_objective_evidence: true` 时升为阻塞（机器验收口径）。
    if evidence is None and pol["min_pass_rate"] is not None and rates \
            and min(rates) >= pol["min_pass_rate"]:
        msg = (
            f"报告给出通过率 {'、'.join(f'{r:g}%' for r in rates)}，但系统没有真实执行记录"
            "（跳过 / 验不了均不算证据）：自述通过率不能作为达标依据。"
            + ("请补充真实执行记录后重跑本阶段，或带责放行并写明理由。"
               if pol["require_objective_evidence"] else
               "该结论仅作告警，请人工复核执行证据。")
        )
        out["codes"].append("unverified_claim")
        out["warnings"].append(msg)
        if pol["require_objective_evidence"]:
            out["blocking"] = True
            out["items"].append(msg)

    # 报告与客观记录冲突：记录有仓库未通过，报告却给出达标（或更高）的通过率
    if evidence and evidence["failed"]:
        reported_ok = bool(rates) and (
            pol["min_pass_rate"] is None or min(rates) >= pol["min_pass_rate"])
        if reported_ok:
            out["blocking"] = True
            out["codes"].append("evidence_conflict")
            out["items"].append(
                "报告与客观测试记录冲突：系统实跑记录显示测试未通过"
                f"（{_repo_brief(evidence['failed'])}），"
                f"但报告给出通过率 {'、'.join(f'{r:g}%' for r in rates)}"
                f"{'（已达到阈值 ' + format(pol['min_pass_rate'], 'g') + '%）' if pol['min_pass_rate'] is not None else ''}。"
                "报告结论不能覆盖系统实跑结果：请如实列出失败项并修复后重跑，或带责放行并写明理由。")
    return out
