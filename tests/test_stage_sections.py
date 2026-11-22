"""章节契约的纯函数测试（`forge/stage_sections.py`）。

与 `test_research_section_contract.py` 的分工：那个文件验证「research 阶段在 sdlc.yaml
声明的必备章节确实被拦住」（业务＋门禁集成）；本文件只测两个纯函数的边界，不需要
编排器、不需要 sdlc.yaml。

重点是 `extract_section_block`——它此前**零测试覆盖**，却是「缺章自愈环」的唯一入口
（补写产出 → 只抽新增章节 → 锚回原文，绝不改动其余内容）。抽错了会静默污染整份产出。
"""

from forge.stage_sections import (
    _section_status,
    extract_section_block,
    validate_required_sections,
)

CONTENT = """## 1. 可行性结论
判定：已实现（主体已实现）

## 2. 业务影响
- 影响面：支付链路

### 2.1 子项
细分说明

## 3. 对照表
| 功能点 | 判定 |
| --- | --- |
| 支付 | 直接复用 |
"""


# ----------------------- 三态判定 -----------------------

def test_status_ok_when_heading_and_shape_match():
    sec = {"id": "conclusion", "match": "可行性结论", "must_contain": "判定"}
    assert _section_status(CONTENT, sec) == "ok"


def test_status_missing_when_no_heading_at_all():
    sec = {"id": "x", "match": "不存在的章节"}
    assert _section_status(CONTENT, sec) == "missing"


def test_status_malformed_when_heading_without_required_table():
    """有标题但没表格 = 形态不符（转人工），与「标题都不存在」（可自愈）必须区分开。"""
    sec = {"id": "impact", "match": "业务影响", "table_required": True}
    assert _section_status(CONTENT, sec) == "malformed"


def test_status_ok_ignores_empty_content_section_without_match():
    """没声明 match 视为不做标题约束，直接放行。"""
    assert _section_status(CONTENT, {"id": "x"}) == "ok"


def test_status_missing_for_empty_content():
    assert _section_status("", {"id": "x", "match": "任何"}) == "missing"


def test_status_ok_when_regex_is_invalid():
    """配置里写了非法正则时放行，不能因为配置错误就拦住确认。"""
    assert _section_status(CONTENT, {"id": "x", "match": "([unclosed"}) == "ok"


def test_status_tolerates_heading_prefix_variants():
    """标题写法有编号 / 装饰前缀时仍应命中（关键词级匹配，非全文等值）。"""
    sec = {"id": "x", "match": "可行性结论"}
    assert _section_status("## 一、可行性结论\n判定：可实现\n", sec) == "ok"


# ----------------------- 章节抽取（缺章自愈环） -----------------------

def test_extract_returns_heading_and_body_up_to_same_level():
    """子标题属于本章（保留），同级标题是边界（截断）。"""
    out = extract_section_block(CONTENT, "业务影响")
    assert out is not None
    assert out.startswith("## 2. 业务影响")
    assert "### 2.1 子项" in out and "细分说明" in out
    assert "对照表" not in out, "同级标题之后的内容不该被带进本章"


def test_extract_heading_only_when_section_is_last():
    out = extract_section_block("## 结论\n", "结论")
    assert out == "## 结论"


def test_extract_none_when_no_match():
    assert extract_section_block(CONTENT, "不存在的章节") is None


def test_extract_none_for_empty_inputs():
    assert extract_section_block("", "结论") is None
    assert extract_section_block(CONTENT, "") is None


def test_extract_none_for_invalid_regex():
    assert extract_section_block(CONTENT, "([unclosed") is None


def test_extract_picks_first_match_only():
    text = "## 结论\n第一处\n\n## 结论\n第二处\n"
    out = extract_section_block(text, "结论")
    assert "第一处" in out and "第二处" not in out


# ----------------------- 汇总校验 -----------------------

def test_validate_returns_empty_without_declaration():
    assert validate_required_sections({}, CONTENT) == []
    assert validate_required_sections({"required_sections": []}, CONTENT) == []


def test_validate_skips_entries_without_id():
    stage = {"required_sections": [{"match": "可行性结论"}, {"id": "ok", "match": "业务影响"}]}
    out = validate_required_sections(stage, CONTENT)
    assert [r["id"] for r in out] == ["ok"]


def test_validate_carries_kind_and_guidance():
    stage = {"required_sections": [
        {"id": "a", "match": "可行性结论", "guidance": "写清楚判定"},
        {"id": "b", "match": "不存在的章节", "guidance": "补这一章"},
    ]}
    out = validate_required_sections(stage, CONTENT)
    by_id = {r["id"]: r for r in out}
    assert by_id["a"]["ok"] is True and by_id["a"]["kind"] == "ok"
    assert by_id["a"]["guidance"] == "写清楚判定"
    assert by_id["b"]["ok"] is False and by_id["b"]["kind"] == "missing"
