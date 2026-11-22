"""forge · 章节契约（section contract）：阶段产出的确定性结构校验。

设计意图（对应优化方案「章节契约」）：
- 验收标准混了两类检查：结构项（章节存在性 / 表格形态 / 关键判定词，确定性可查）
  与实质项（结论对不对、对照全不全，需 LLM 判断）。过去结构项也丢给 LLM 反思，
  模型漏写某章节时反思只能模糊判「未满足」，给不出「缺哪个章节、怎么补」。
- 本模块把结构项抽成**确定性校验**：按 sdlc.yaml 各阶段声明的 `required_sections`，
  逐项检查产出是否含必备章节（标题正则命中 + 可选 `table_required` 表格形态 +
  可选 `must_contain` 关键判定词），返回 `{id, ok, guidance}`，供确认门禁拦截、
  并作为证据注入 LLM 反思。
- 只查「存在性 + 形态」，绝不判内容质量（那是反思的领地）；无声明 / 解析异常一律
  降级为空结果，绝不阻断主流程（与 `research_interaction_format` 门禁同纪律）。

标题解析复用 `stage_constants._PENDING_SECTION_RE`（与待确认事项解析同一范式）。
"""

import logging
import re
from typing import Dict, Any, List, Optional

from .stage_constants import _PENDING_SECTION_RE

logger = logging.getLogger(__name__)

# 章节块抽取：从命中标题行起，取到「同级或更高级」标题为止（更深的子标题属本块，须保留）。
def _extract_section_block(lines: List[str], start_idx: int, level: int) -> str:
    block: List[str] = []
    for ln in lines[start_idx + 1:]:
        hm = _PENDING_SECTION_RE.match(ln)
        if hm and len(hm.group(1)) <= level:
            break
        block.append(ln)
    return "\n".join(block)


def _has_markdown_table(block: str) -> bool:
    """形态检测：区块内存在 Markdown 表格——至少一个「分隔行」（`| --- | --- |` 形，
    含 `--` 且含 `|`）。不校验列数 / 内容，只确认「有表格」这一形态。"""
    for ln in block.splitlines():
        if re.match(r"^\s*\|.*\|\s*$", ln) and re.search(r"-{2,}", ln):
            return True
    return False


def _section_present(content: str, sec: Dict[str, Any]) -> bool:
    """单条章节契约判定（布尔版，供向后兼容）。详见 `_section_status`。"""
    return _section_status(content, sec) == "ok"


def _section_status(content: str, sec: Dict[str, Any]) -> str:
    """单条章节契约判定，返回三种状态：

    - `"ok"`：标题命中（match 正则）且（若声明）表格形态 / 关键判定词齐全；
    - `"missing"`：全文**无任何**匹配 `match` 的标题 → 纯缺章节（标题都不存在），
      属「结构缺失」可自愈；
    - `"malformed"`：标题命中但 `table_required` 缺表格 / `must_contain` 缺关键判定词
      → 已有章节但形态不符，属内容质量问题，不自动补写（转人工）。

    只做形态检查，不判内容对错。标题命中用 `sec["match"]` 在标题文本上 `re.search`
    （关键词级，非全文等值，容忍「可行性结论」写成「一、可行性结论」这类变体）。
    """
    if not content:
        return "missing"
    match = sec.get("match")
    if not match:
        # 没声明 match 等于「不做标题约束」：不拦（此前写成
        # `return "ok" if not sec else "ok"`，两个分支相同，是拆分时留下的废写法）
        return "ok"
    try:
        mre = re.compile(match, re.IGNORECASE)
    except re.error:
        logger.warning(f"章节契约 match 正则非法（跳过该条）: {match!r}")
        return "ok"  # 正则非法时放行，不误拦
    table_required = bool(sec.get("table_required"))
    must_contain = sec.get("must_contain")
    mc_re = None
    if must_contain:
        try:
            mc_re = re.compile(must_contain)
        except re.error:
            logger.warning(f"章节契约 must_contain 正则非法（忽略该约束）: {must_contain!r}")
            mc_re = None

    lines = content.splitlines()
    seen_header = False
    for i, ln in enumerate(lines):
        hm = _PENDING_SECTION_RE.match(ln)
        if not hm:
            continue
        if not mre.search(hm.group(2)):
            continue
        # 命中标题：标记存在，并做区块形态检查
        seen_header = True
        level = len(hm.group(1))
        block = _extract_section_block(lines, i, level)
        if table_required and not _has_markdown_table(block):
            continue  # 有标题但无表格 → 形态不符
        if mc_re and not mc_re.search(block):
            continue  # 有标题但缺关键判定词 → 形态不符
        return "ok"
    # 循环结束：要么没有任何匹配标题，要么所有命中标题都因形态不符被跳过
    return "missing" if not seen_header else "malformed"


def extract_section_block(content: str, match: str) -> Optional[str]:
    """按 `match` 正则抽取首个命中标题下的章节区块（含标题行与子标题），供缺章自愈环

    按锚点合并（从补写产出中只抽取新增章节，锚定回原文，绝不改动其余内容）。
    无匹配标题返回 None。
    """
    if not content or not match:
        return None
    try:
        mre = re.compile(match, re.IGNORECASE)
    except re.error:
        logger.warning(f"extract_section_block match 正则非法: {match!r}")
        return None
    lines = content.splitlines()
    for i, ln in enumerate(lines):
        hm = _PENDING_SECTION_RE.match(ln)
        if hm and mre.search(hm.group(2)):
            # 区块只抽一次：此前把 `_extract_section_block(...)` 在同一行里调了两遍
            # （一遍判空、一遍拼接），既浪费又容易在改成有副作用的实现时出岔子。
            body = _extract_section_block(lines, i, len(hm.group(1)))
            return lines[i] + ("\n" + body if body else "")
    return None


def validate_required_sections(stage: Dict[str, Any], content: str) -> List[Dict[str, Any]]:
    """对阶段产出做确定性章节结构校验。

    参数：
      - stage: sdlc.yaml 载入的阶段定义（含 `required_sections`）。
      - content: 阶段产出文本（draft / confirmed）。
    返回：[{id, ok, guidance}]；无声明或解析异常时返回空列表（不阻断主流程）。
    """
    sections = (stage or {}).get("required_sections") or []
    if not sections:
        return []
    results: List[Dict[str, Any]] = []
    try:
        for sec in sections:
            if not isinstance(sec, dict) or not sec.get("id"):
                continue
            status = _section_status(content, sec)
            results.append({
                "id": sec.get("id"),
                "ok": status == "ok",
                # kind：ok / missing（纯缺章，可自愈）/ malformed（有标题但形态不符，转人工）
                "kind": status,
                "guidance": sec.get("guidance", ""),
            })
    except Exception as e:  # 任何意外都不应阻断确认主流程
        logger.warning(f"章节契约校验异常（非致命，放行）: {e}", exc_info=True)
        return []
    return results
