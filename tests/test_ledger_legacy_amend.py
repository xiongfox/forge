"""历史「已确认但无代码依据」条目的元数据修订（线上 C-13 回归）。

现场：旧提示词时代入账的 C-13 是一条业务流程描述（`**余额查询流**：POS → 订单系统
→ … → 冶商渠道`），已确认、但契约要点里既没有 `证据：` 段，也没有代码路径 / DTO 类名。
用户用「修订契约」给它补调用方向（方向待标注 → 明确）时，
`mixin_confirm.py` 的证据门禁把 final_detail 一律判为「无依据」并拒绝——
证据继承又从原契约继承不到任何东西，于是这条僵尸条目**永远修不好**。

证据铁律的本意（stage_config.ledger_require_evidence 注释）是：
「不允许凭需求文档推测的字段被下游当既成事实施工」。
它应当拦「新增 / 改写契约声明」，而不该拦「只补方向元数据、契约正文一字未改」的
存量修订。本文件锁定这条边界：
  - 历史已确认 + 原本无证据 + 仅补方向 → 放行
  - 新草案条目无证据 → 仍拦
  - 改写契约要点（新增字段）却无证据 → 仍拦
  - 删掉原有证据 → 仍拦
  - 补方向同时补证据 → 正常放行
"""

import pytest

from forge.ledger.render import render_ledger_doc
from forge.stage_ledger import contract_body_without_direction

from conftest import CB_ORDER, CB_PAY, REQ, make_orchestrator

# C-13 线上原文（无 `证据：` 段、无 .java 路径、无 DTO / Controller 类名）
LEGACY_DETAIL = (
    "**余额查询流**：POS → 订单系统（`queryValueCardBalance` RPC）→ 订单系统通过 "
    "`OrderPosYeshangCardFacade` + `YeshangCardApiUtil` 直连冶商渠道 HTTP 接口查询余额 "
    "→ 原路返回 POS 回显。"
)
EVIDENCE = "证据：order-core/src/main/java/com/x/order/client/OrderPosYeshangCardFacade.java"


async def _seed(orch, *, status="confirmed", detail=LEGACY_DETAIL):
    """直接落一条台账条目（绕过 research 入账，模拟历史遗留数据）。"""
    entries = [{
        "id": "C-13", "iface": "OrderPosYeshangCardFacade", "detail": detail,
        "source": "订单系统", "source_id": CB_ORDER,
        "peer": "支付系统", "peer_id": CB_PAY,
        "status": status, "version": 1, "evidence": [],
        "caller": "", "callee": "", "caller_id": "", "callee_id": "",
        "systems": [CB_ORDER, CB_PAY],
    }]
    doc = render_ledger_doc(entries, requirement_name="跨系统支付改造", revision=1)
    await orch._save_ledger_state(REQ, {
        "requirement_id": REQ, "stage_id": "interaction_ledger", "codebase_id": "",
        "status": "confirmed" if status == "confirmed" else "draft",
        "draft_content": doc, "confirmed_content": doc if status == "confirmed" else "",
        "entries": entries, "revision": 1, "virtual": True,
    })


# ---------------------------------------------------------------------------
# 纯函数：剥离方向子句后的契约正文等价判定
# ---------------------------------------------------------------------------
def test_contract_body_strips_direction_clause():
    assert contract_body_without_direction(
        "方向：订单系统 → 冶商渠道；" + LEGACY_DETAIL
    ) == contract_body_without_direction(LEGACY_DETAIL)


def test_contract_body_strips_caller_callee_labels():
    assert contract_body_without_direction(
        "调用方：订单系统；被调方：冶商渠道；" + LEGACY_DETAIL
    ) == contract_body_without_direction(LEGACY_DETAIL)


def test_contract_body_detects_substantive_change():
    assert contract_body_without_direction(
        "方向：订单系统 → 冶商渠道；字段：cardNo/balance；" + LEGACY_DETAIL
    ) != contract_body_without_direction(LEGACY_DETAIL)


def test_contract_body_ignores_formatting_noise():
    assert contract_body_without_direction(
        "方向：订单系统 → 支付系统；； " + LEGACY_DETAIL + "。"
    ) == contract_body_without_direction(LEGACY_DETAIL)


# ---------------------------------------------------------------------------
# 集成：历史已确认条目的「仅补方向」修订
# ---------------------------------------------------------------------------
async def test_legacy_confirmed_direction_only_amend_is_allowed():
    """复现 C-13：已确认 + 原无证据，只补方向，契约正文未改 → 应放行。"""
    orch = make_orchestrator()
    await _seed(orch)
    res = await orch.confirm_interaction_entry(
        REQ, "C-13",
        resolution="方向：订单系统 → 冶商渠道；" + LEGACY_DETAIL,
        codebase_id=CB_ORDER,
    )
    assert res["status"] == "confirmed"
    entries = await orch.get_ledger_entries(REQ)
    e = next(x for x in entries if x["id"] == "C-13")
    assert e["caller"] == "订单系统"
    assert e["callee"]  # 外部系统走 ext 伪节点


async def test_legacy_confirmed_amend_with_evidence_is_allowed():
    """补方向同时补齐代码依据 → 正常放行（不受豁免影响）。"""
    orch = make_orchestrator()
    await _seed(orch)
    res = await orch.confirm_interaction_entry(
        REQ, "C-13",
        resolution=f"方向：订单系统 → 冶商渠道；{EVIDENCE}；{LEGACY_DETAIL}",
        codebase_id=CB_ORDER,
    )
    assert res["status"] == "confirmed"


async def test_draft_entry_without_evidence_still_blocked():
    """新草案条目无证据 → 证据铁律不放松，仍拦。"""
    orch = make_orchestrator()
    await _seed(orch, status="draft")
    with pytest.raises(ValueError, match="代码依据"):
        await orch.confirm_interaction_entry(
            REQ, "C-13",
            resolution="方向：订单系统 → 冶商渠道；" + LEGACY_DETAIL,
            codebase_id=CB_ORDER,
        )


async def test_legacy_confirmed_rewriting_contract_still_blocked():
    """历史条目改写契约要点（新增字段声明）却不补证据 → 仍拦。"""
    orch = make_orchestrator()
    await _seed(orch)
    with pytest.raises(ValueError, match="代码依据"):
        await orch.confirm_interaction_entry(
            REQ, "C-13",
            resolution="方向：订单系统 → 冶商渠道；字段：cardNo/balance；" + LEGACY_DETAIL,
            codebase_id=CB_ORDER,
        )


async def test_removing_existing_evidence_is_restored_by_inheritance():
    """原契约有证据，修订时即便漏贴证据 → 既有继承机制自动沿用，契约仍带依据。

    这是 mixin_confirm 第 80-83 行的既有语义（改措辞不改变代码锚点），
    与本次存量豁免互补：有证据的条目走继承，原本无证据的历史条目才走豁免。
    """
    orch = make_orchestrator()
    with_evidence = f"{EVIDENCE}；{LEGACY_DETAIL}"
    await _seed(orch, detail=with_evidence)
    res = await orch.confirm_interaction_entry(
        REQ, "C-13",
        resolution="方向：订单系统 → 冶商渠道；" + LEGACY_DETAIL,
        codebase_id=CB_ORDER,
    )
    assert res["status"] == "confirmed"
    e = next(x for x in await orch.get_ledger_entries(REQ) if x["id"] == "C-13")
    assert "证据：" in (e.get("detail") or "")
