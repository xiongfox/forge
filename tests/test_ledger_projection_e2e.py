"""投影注入端到端：锁住模板占位符顺序 + render_interaction_ledger 真实输出。

覆盖任务书规格第 5 点「占位块位置在 {multi_codebase_guidance} 注入块之后」以及投影的
过滤 / 截断 / 尾注 / 空串规则。不依赖 LLM（直接调用 _render 与 ledger 渲染函数）。
"""

from pathlib import Path

import pytest

from forge.stage_orchestrator import StageOrchestrator
from forge.stage_ledger import (
    STATUS_CONFIRMED,
    STATUS_DRAFT,
    render_ledger_projection,
)
from forge.stage_config import resolve_sdlc_config

REQ = "requirements:utreq"
CB_ORDER = "requirement_codebases:aa"
CB_PAY = "requirement_codebases:bb"

ROOT = Path(__file__).resolve().parents[1]
# 提示词正文已外置到 config/stage_content/*.md，须经加载器注入后才能拿到模板。
_STAGES = resolve_sdlc_config(ROOT / "config" / "sdlc.yaml")["stages"]


def _stage_prompts(stage: dict):
    """单 prompt 阶段取顶层 prompt；multi_doc 阶段取每个子阶段 prompt。"""
    if "prompt" in stage:
        return [stage["prompt"]]
    return [p["prompt"] for p in (stage.get("phases") or [])]


def test_multi_placeholder_before_ledger_in_all_templates():
    """规格：{interaction_ledger} 必须出现在 {multi_codebase_guidance} 之后。

    之前 plan / design / build 模板只有 ledger 占位符、缺 multi 占位符，导致多代码库指引
    在这些阶段被静默丢弃。本条把顺序锁死：只校验「消费台账」的 prompt（含 interaction_ledger），
    不消费台账的子阶段（如 design 的 frontend_prototype）不在校验范围。
    """
    for sid in ("plan", "design", "build"):
        for tpl in _stage_prompts(_STAGES[sid]):
            rendered = StageOrchestrator._render(
                tpl, multi_codebase_guidance="__MULTI__", interaction_ledger="__LEDGER__")
            i_multi = rendered.find("__MULTI__")
            i_ledger = rendered.find("__LEDGER__")
            if i_ledger == -1:
                continue  # 该子阶段不消费台账，无需校验顺序
            assert i_multi != -1, f"{sid} 消费台账的模板缺 {{multi_codebase_guidance}}"
            assert i_multi < i_ledger, f"{sid}：multi 应在 ledger 之前"


def test_review_and_test_templates_include_ledger_projection():
    """review / test 阶段也要消费台账投影（让各自的跨系统契约验收条款有据可依）。

    review 的业务逻辑审查子阶段、test 的测试架构子阶段都已补 {interaction_ledger} 占位符；
    由于 _run_multi_doc 已对所有子阶段传 interaction_ledger kwarg，补占位符即可正确渲染
    （单代码库 / 无已确认条目时渲染空串，零回归）。
    """
    for sid in ("review", "test"):
        prompts = _stage_prompts(_STAGES[sid])
        assert any("{interaction_ledger}" in tpl for tpl in prompts), \
            f"{sid} 模板未含 {{interaction_ledger}} 占位符，跨系统契约验收条款无数据支撑"
        # 占位符能被正确替换（不残留字面量）
        for tpl in prompts:
            rendered = StageOrchestrator._render(tpl, interaction_ledger="__LEDGER__")
            assert "__LEDGER__" in rendered or "{interaction_ledger}" not in tpl, \
                f"{sid} 的 {{interaction_ledger}} 未被 _render 替换（残留字面量）"


def _entry(eid, systems, status, detail, iface="POST /api/pay/deduct", peer="订单系统"):
    return {"id": eid, "iface": iface, "peer": peer, "detail": detail,
            "status": status, "version": 2, "systems": systems,
            "caller": "订单系统", "caller_id": CB_ORDER,
            "callee": "支付系统", "callee_id": CB_PAY}


def test_projection_filters_confirmed_and_truncates_in_plan():
    """render_ledger_projection：只投 confirmed 且含本系统；plan 阶段 detail 截断到 120。"""
    long_detail = ("入参 orderNo/amount，超时 3s，失败需冲正，且需要记录调用日志用于对账，"
                   "支持幂等重试与补偿，消费端需保证至少一次投递的语义。" * 3)
    entries = [
        _entry("C-1", [CB_ORDER, CB_PAY], STATUS_CONFIRMED, long_detail),
        _entry("C-2", [CB_ORDER, CB_PAY], STATUS_DRAFT, "草稿条目不投影"),
    ]
    out = render_ledger_projection(entries, codebase_id=CB_PAY, stage_id="plan")
    assert "[C-1]" in out
    assert "C-2" not in out                      # 未确认 → 排除
    assert "直接采用，不得自行偏离" in out         # 固定尾注
    assert "方向：订单系统 → 支付系统" in out      # 方向按调用方 → 被调方
    assert long_detail[:100] in out               # 截断后前 100 字仍在
    assert long_detail not in out                 # 全文被截断，不应出现


def test_projection_full_detail_in_design():
    """design 阶段给全文（不截断），要照此施工。"""
    detail = ("入参 orderNo/amount，超时 3s，失败需冲正，且需要记录调用日志用于对账，"
              "支持幂等重试与补偿，消费端需保证至少一次投递的语义。" * 3)
    entries = [_entry("C-1", [CB_ORDER, CB_PAY], STATUS_CONFIRMED, detail)]
    out = render_ledger_projection(entries, codebase_id=CB_PAY, stage_id="design")
    assert detail in out                          # 全文不截断


def test_projection_empty_when_no_match():
    """无命中（本系统不在条目 systems 内）/ 空 entries / 无 codebase_id → 空串。"""
    entries = [_entry("C-1", [CB_ORDER], STATUS_CONFIRMED, "只涉及订单系统")]
    assert render_ledger_projection(entries, codebase_id=CB_PAY, stage_id="plan") == ""
    assert render_ledger_projection([], codebase_id=CB_PAY, stage_id="plan") == ""
    assert render_ledger_projection(entries, codebase_id=None, stage_id="plan") == ""


async def test_render_interaction_ledger_reads_state(orch):
    """完整链路：写 ledger state（confirmed 且含本系统）→ render 返回投影。"""
    detail = "入参 orderNo/amount，超时 3s，失败需冲正"
    entries = [_entry("C-1", [CB_ORDER, CB_PAY], STATUS_CONFIRMED, detail)]
    await orch.state._persist(REQ, "interaction_ledger",
                               {"entries": entries, "next_serial": 2, "meta": {}}, None)
    out = await orch.render_interaction_ledger(REQ, codebase_id=CB_PAY, stage_id="plan")
    assert "[C-1]" in out
    assert "直接采用，不得自行偏离" in out
