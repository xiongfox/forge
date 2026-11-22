"""research 产出格式门禁（验收标准可执行化）测试。

覆盖三类行为：
1) 体检函数 `inspect_research_interaction`：合规 / 缺专章 / 表头不合规（数据流|方向|影响）/
   对端名匹配不上；
2) `confirm_stage` 在 research 阶段对不合规产出拦截（`UpstreamPendingError`，pending 带
   `research_interaction_format` 键与 issues），合规产出正常放行；
3) 开关与单库豁免，以及提示词口径一致性（不允许再出现 `接口 / 消息` 旧表头）。
"""

import asyncio

import pytest

from forge.stage_config import LEDGER_RESEARCH_FORMAT_KEY
from forge.stage_gate import UpstreamPendingError
from forge.stage_ledger import has_ledger_table_header, inspect_research_interaction

from conftest import (
    BINDINGS,
    CB_ORDER,
    CB_PAY,
    REQ,
    RESEARCH_ORDER,
    SECTION_CONTRACT_TAIL,
    make_orchestrator,
)

# 合法表头，但「对端系统」写成泛指 → 解析不出条目（正是线上被打回的那类产出）
RESEARCH_VAGUE_PEER = """# 需求调研报告

## 一、可行性结论

结论：可实现。

## 二、跨代码库数据交互

| 接口/事件 | 对端系统 | 契约要点 |
| --- | --- | --- |
| POST /api/pay/deduct | 上游系统 | 入参 orderNo/amount |
"""

# 模型自创表头（线上真实失真）：三列语义完全变了，缺「对端系统」与「契约要点」
RESEARCH_DATAFLOW_HEADER = """# 需求调研报告

## 一、可行性结论

结论：可实现。

## 二、数据流分析

| 数据流 | 方向 | 影响 |
| --- | --- | --- |
| 订单创建后调用支付扣款 POST /api/pay/deduct | 订单 → 支付 | 影响下单成功率 |
"""

# 干脆没有交互专章（只有影响面评估）
RESEARCH_NO_CHAPTER = """# 需求调研报告

## 一、可行性结论

结论：可实现。

## 二、业务影响范围

| 数据流 | 方向 | 影响 |
| --- | --- | --- |
| 支付回调 | 支付 → 订单 | 影响订单状态 |
"""


# ---------------------------------------------------------------------------
# 1. 体检函数
# ---------------------------------------------------------------------------
def test_compliant_research_passes(orch):
    """合规产出：有专章 + 三列表头 + 对端写库名原文 → 通过且解析出 3 条。"""
    src = BINDINGS[0]
    res = inspect_research_interaction(RESEARCH_ORDER, src, BINDINGS)
    assert res["ok"] is True, res["issues"]
    assert res["chapter"] is True and res["header"] is True
    assert res["entries"] == 4
    assert res["issues"] == []


def test_missing_chapter_blocks(orch):
    """没有交互专章 → 拦下，且 only 报「缺专章 + 缺表头」两类问题。"""
    res = inspect_research_interaction(RESEARCH_NO_CHAPTER, BINDINGS[0], BINDINGS)
    assert res["ok"] is False
    assert res["chapter"] is False
    assert any("缺少「跨代码库数据交互」专章" in s for s in res["issues"])
    assert any("表头" in s for s in res["issues"])


def test_dataflow_direction_impact_header_blocks(orch):
    """`数据流 | 方向 | 影响` 表头不算合规（缺对端系统 / 契约要点）——线上被打回的形态。"""
    assert has_ledger_table_header(RESEARCH_DATAFLOW_HEADER) is False
    res = inspect_research_interaction(RESEARCH_DATAFLOW_HEADER, BINDINGS[0], BINDINGS)
    assert res["ok"] is False
    # 「数据流分析」既不是合规表头，也**不算**「跨代码库数据交互」专章：
    # 体检走严格判定（只认标题明确指向跨代码库/跨系统的交互章节），否则报告里
    # 常规的「3.1 影响模块与数据流」会被误当专章，门禁形同虚设。
    assert res["chapter"] is False
    assert res["header"] is False          # 但表头语义不齐
    assert any("未提供系统要求的表格表头" in s for s in res["issues"])
    assert any("数据流 | 方向 | 影响" in s for s in res["issues"])


def test_impact_datamap_subsection_is_not_chapter(orch):
    """线上真实形态：报告里必有「3.1 影响模块与数据流」子章节，它不得被当作交互专章。

    锁住「体检严格 / 入账宽松」的双口径：`_iter_interaction_lines` 仍用它做入账解析，
    但 `inspect_research_interaction` 的 chapter 必须为 False。
    """
    report = """# 需求调研报告

## 一、可行性结论

结论：可实现。

## 三、业务影响范围

### 3.1 影响模块与数据流

| 数据流 | 方向 | 影响 |
| --- | --- | --- |
| 支付回调 | 支付 → 订单 | 影响订单状态 |
"""
    res = inspect_research_interaction(report, BINDINGS[0], BINDINGS)
    assert res["chapter"] is False
    assert res["ok"] is False
    # 错误信息要回显「现有相关章节」，让用户知道该改哪个标题
    assert any("影响模块与数据流" in i for i in res["issues"])


def test_vague_peer_blocks_when_peer_ambiguous():
    """表头合规但对端写「上游系统」且系统数 ≥3 → 无法唯一推断，解析 0 条并报错。"""
    binds = BINDINGS + [{"id": "requirement_codebases:cc", "name": "库存系统",
                         "git_url": "git@example.com:stock.git", "branch": "main",
                         "local_path": "/tmp/stock", "owner": "王五"}]
    res = inspect_research_interaction(RESEARCH_VAGUE_PEER, binds[0], binds)
    assert res["header"] is True
    assert res["entries"] == 0
    assert res["ok"] is False
    assert any("对端系统" in s and "代码库名称" in s for s in res["issues"])


def test_vague_peer_tolerated_with_two_systems():
    """两系统时「唯一的另一个」可无歧义推断 → 泛指对端仍能入账（既有容错，勿误改）。"""
    res = inspect_research_interaction(RESEARCH_VAGUE_PEER, BINDINGS[0], BINDINGS)
    assert res["header"] is True
    assert res["entries"] == 1
    assert res["ok"] is True


# ---------------------------------------------------------------------------
# 2. confirm_stage 门禁
# ---------------------------------------------------------------------------
def test_confirm_stage_blocks_noncompliant_research(orch):
    """research 确认被拦：pending 里带格式键与 issues（服务端据此返回 409）。"""
    orch.state.put("research", CB_ORDER, RESEARCH_DATAFLOW_HEADER, status="draft")
    with pytest.raises(UpstreamPendingError) as ei:
        asyncio.run(orch.confirm_stage(REQ, "research", codebase_id=CB_ORDER))
    pending = ei.value.pending
    assert LEDGER_RESEARCH_FORMAT_KEY in pending
    info = pending[LEDGER_RESEARCH_FORMAT_KEY]
    assert info["issues"], "必须给出「缺什么」的具体说明"
    assert info["items"], "items 供前端门禁弹窗计数"
    # research 自身不能被置为 confirmed（拦在确认之前）
    assert orch.state.records[("research", CB_ORDER)]["status"] == "draft"


def test_confirm_stage_passes_compliant_research(orch):
    """合规产出正常确认，并触发入账（条目进入台账）。

    注意：research 现受章节契约门禁约束（必备四章节），故样例补齐对照表 / 冲突识别。
    """
    compliant = RESEARCH_ORDER + SECTION_CONTRACT_TAIL
    orch.state.put("research", CB_ORDER, compliant, status="draft")
    res = asyncio.run(orch.confirm_stage(REQ, "research", codebase_id=CB_ORDER))
    assert res["status"] == "confirmed"
    entries = asyncio.run(orch.get_ledger_entries(REQ))
    # 订单系统 3 条出向契约（deduct / cancel / refund）；order.paid 是入向，等支付侧申报
    assert len(entries) == 3


def test_switch_off_skips_format_gate(orch):
    """关闭 require_research_table → 交互格式门禁不再拦（应急开关）。

    章节契约门禁是独立的硬要求（不随此开关关闭），故样例仍须补齐四章节。
    """
    orch.ledger_config = dict(orch.ledger_config or {}, require_research_table=False)
    compliant_sections = RESEARCH_DATAFLOW_HEADER + SECTION_CONTRACT_TAIL
    orch.state.put("research", CB_ORDER, compliant_sections, status="draft")
    res = asyncio.run(orch.confirm_stage(REQ, "research", codebase_id=CB_ORDER))
    assert res["status"] == "confirmed"


def test_single_codebase_skips_format_gate(single_orch):
    """单代码库需求全程零感知：交互格式门禁不检查。

    但仍须满足章节契约（与代码库数量无关），故样例补齐四章节。
    """
    compliant_sections = RESEARCH_DATAFLOW_HEADER + SECTION_CONTRACT_TAIL
    single_orch.state.put("research", CB_ORDER, compliant_sections, status="draft")
    fmt = asyncio.run(single_orch.check_research_interaction_format(REQ, CB_ORDER))
    assert fmt["ok"] is True and fmt["issues"] == []
    res = asyncio.run(single_orch.confirm_stage(REQ, "research", codebase_id=CB_ORDER))
    assert res["status"] == "confirmed"


# ---------------------------------------------------------------------------
# 3. 提示词口径一致性（防止「文案说一套、校验卡另一套」）
# ---------------------------------------------------------------------------
def test_prompt_and_guidance_share_same_header(orch):
    """sdlc.yaml 与多代码库专项指引必须给同一个三列表头，且显式禁止数据流表头。"""
    research_prompt = orch.stages["research"]["prompt"]
    guidance = asyncio.run(orch._multi_codebase_guidance(REQ, [CB_ORDER]))

    for text, tag in ((research_prompt, "sdlc.yaml"), (guidance, "multi_guidance")):
        assert "接口/事件" in text, f"{tag} 未使用统一表头「接口/事件」"
        assert "对端系统" in text, f"{tag} 未要求「对端系统」列"
        assert "契约要点" in text, f"{tag} 未要求「契约要点」列"
        assert "接口 / 消息" not in text, f"{tag} 仍在用旧表头「接口 / 消息」"
        assert "数据流 | 方向 | 影响" in text, f"{tag} 未显式点名禁止该表头"
    # 同一份内容，两处都应把「跨代码库数据交互」作为章节名
    assert "跨代码库数据交互" in research_prompt
    assert "跨代码库数据交互" in guidance


def test_all_acceptance_are_plain_strings(orch):
    """验收条款必须全为字符串（YAML 里写 `xxx: yyy` 这种「冒号+空格」会被解析成 mapping）。

    实际踩过一次：条款里写 `blocked_by: research_interaction_format` 导致该条变成 dict，
    前端渲染 acceptance 会直接崩。
    """
    for sid, stage in orch.stages.items():
        acc = stage.get("acceptance") or []
        bad = [a for a in acc if not isinstance(a, str)]
        assert not bad, f"{sid} 的 acceptance 含非字符串条目（检查 YAML 冒号+空格）: {bad}"
