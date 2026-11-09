"""章节契约（section contract）测试：research 必备章节的确定性结构校验。

覆盖：
1) 纯函数 validate_required_sections：齐全放行 / 缺章节 / 有标题无表格 / 判定词缺失 / 无声明零干扰；
2) 确认门禁集成：缺必备章节时 confirm_stage 抛 UpstreamPendingError，pending 带
   RESEARCH_SECTIONS_KEY 与 entries=[{section_id, guidance}]，服务端据此返回 409
   blocked_by=research_sections；齐全时正常放行（与现状一致）。
"""

import asyncio
import pytest

from forge.stage_config import RESEARCH_SECTIONS_KEY
from forge.stage_gate import UpstreamPendingError
from forge.stage_sections import validate_required_sections

from conftest import BINDINGS, REQ, make_orchestrator


def _single_orch():
    """单代码库编排器：交互格式门禁（跨代码库专章）全程零感知，仅章节契约生效。"""
    return make_orchestrator(bindings=BINDINGS[:1])

# ---- research 阶段在 sdlc.yaml 声明的 required_sections（只读引用，验证声明真实生效）----
def _research_stage():
    orch = make_orchestrator()
    return orch.get_stage("research")


def test_stage_declares_required_sections():
    secs = _research_stage().get("required_sections") or []
    ids = {s["id"] for s in secs}
    # 注：早期曾要求 research 也卡「冲突识别」章节，但提示词已明确「冲突与调整建议不再单列章节，
    # 统一收口为 ## 待确认事项 / ## 已确认事项」，故该条已从 required_sections 移除（避免与提示词自相矛盾）。
    assert {"conclusion", "capability_gap", "business_impact"} <= ids


# ---- 1) 齐全放行 ----
def test_all_present_passes():
    stage = _research_stage()
    content = """# 需求调研报告

## 一、可行性结论

结论：已实现（主体已实现），缺口如下。

## 三、需求功能点 ↔ 参考借鉴实现 对照分析

| 需求功能点 | 参考实现 | 判定 |
| --- | --- | --- |
| 扣款 | YeshangCardPayService | 直接复用 |

## 四、业务影响范围

影响订单域与支付域联调。

## 五、冲突识别

需求要求 X，代码实现 Y。
"""
    res = validate_required_sections(stage, content)
    assert res, "应返回 3 条结果"
    assert all(r["ok"] for r in res), res


# ---- 2) 缺「业务影响范围」章节 → 该条 ok=False ----
def test_missing_business_impact():
    stage = _research_stage()
    content = """# 需求调研报告

## 一、可行性结论

结论：可实现。

## 三、需求功能点 ↔ 参考借鉴实现 对照

| 需求功能点 | 参考实现 | 判定 |
| --- | --- | --- |
| 扣款 | Svc | 直接复用 |

## 五、冲突识别

需求要求 X，代码实现 Y。
"""
    res = {r["id"]: r for r in validate_required_sections(stage, content)}
    assert res["business_impact"]["ok"] is False
    assert res["conclusion"]["ok"] is True
    assert res["capability_gap"]["ok"] is True


# ---- 3) 有标题无表格 → capability_gap ok=False ----
def test_capability_gap_requires_table():
    stage = _research_stage()
    content = """# 需求调研报告

## 一、可行性结论

结论：可实现。

## 三、需求功能点 ↔ 参考借鉴实现 对照分析

扣款对应 YeshangCardPayService，直接复用；充值对应 AdjustMoney，缺口。

## 四、业务影响范围

影响订单域。

## 五、冲突识别

需求要求 X，代码实现 Y。
"""
    res = {r["id"]: r for r in validate_required_sections(stage, content)}
    assert res["capability_gap"]["ok"] is False
    assert res["business_impact"]["ok"] is True


# ---- 4) 可行性结论缺四选一判定词 → conclusion ok=False ----
def test_conclusion_requires_verdict():
    stage = _research_stage()
    content = """# 需求调研报告

## 一、可行性结论

本报告对该需求做了技术可行性调研。

## 三、需求功能点 ↔ 参考借鉴实现 对照

| 需求功能点 | 参考实现 | 判定 |
| --- | --- | --- |
| 扣款 | Svc | 直接复用 |

## 四、业务影响范围

影响订单域。

## 五、冲突识别

需求要求 X，代码实现 Y。
"""
    res = {r["id"]: r for r in validate_required_sections(stage, content)}
    assert res["conclusion"]["ok"] is False


# ---- 5) 无声明阶段零干扰 ----
def test_no_declaration_is_noop():
    stage = {"id": "plan", "required_sections": None}
    assert validate_required_sections(stage, "任意内容") == []
    stage2 = {"id": "plan"}  # 连 key 都没有
    assert validate_required_sections(stage2, "任意内容") == []
    stage3 = {"id": "plan", "required_sections": []}
    assert validate_required_sections(stage3, "任意内容") == []


# ---- 6) 确认门禁集成：缺章节 → 409 拦截（pending 带 RESEARCH_SECTIONS_KEY）----
def test_confirm_gate_blocks_missing_sections():
    orch = _single_orch()
    content = """# 需求调研报告

## 一、可行性结论

结论：可实现。

## 三、需求功能点 ↔ 参考借鉴实现 对照

| 需求功能点 | 参考实现 | 判定 |
| --- | --- | --- |
| 扣款 | Svc | 直接复用 |

## 五、冲突识别

需求要求 X，代码实现 Y。
"""
    orch.state.put("research", "", content, status="draft")
    with pytest.raises(UpstreamPendingError) as exc:
        asyncio.run(orch.confirm_stage(REQ, "research", by="human", codebase_id=""))
    pending = exc.value.pending
    assert RESEARCH_SECTIONS_KEY in pending
    entries = pending[RESEARCH_SECTIONS_KEY]["entries"]
    missing_ids = {e["section_id"] for e in entries}
    assert "business_impact" in missing_ids
    # guidance 作为可直接执行的补写指令随结构结果返回
    assert any(e["guidance"] for e in entries)


# ---- 7) 确认门禁集成：齐全 → 正常放行（与现状一致）----
def test_confirm_gate_passes_when_complete():
    orch = _single_orch()
    content = """# 需求调研报告

## 一、可行性结论

结论：已实现（主体已实现），缺口如下。

## 三、需求功能点 ↔ 参考借鉴实现 对照分析

| 需求功能点 | 参考实现 | 判定 |
| --- | --- | --- |
| 扣款 | YeshangCardPayService | 直接复用 |

## 四、业务影响范围

影响订单域与支付域联调。

## 五、冲突识别

需求要求 X，代码实现 Y。
"""
    orch.state.put("research", "", content, status="draft")
    # 无上游待确认、无台账 → 应顺利确认
    res = asyncio.run(orch.confirm_stage(REQ, "research", by="human", codebase_id=""))
    assert res.get("status") == "confirmed"
