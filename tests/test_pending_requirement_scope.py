"""pending_scope=requirement：需求级待确认聚合（发现 A 的修复，2026-12-01）。

诊断背景（只读结论）：门禁按 (需求, 阶段, 绑定) 判 pending，换一个绑定就是另一份
草稿——11-20 两次「分钟级成功重跑」都是拦 A 绑定后跑 B 绑定（3.5min / 1.8min）。
research 的「决策未拍板」是需求级语义，被绑定级门禁范围漏掉。

修复语义（sdlc.yaml 阶段声明 `pending_scope: requirement`）：
- 聚合：同需求任一绑定的待确认项未人工确认前，所有绑定都过不了该阶段的门禁；
- 确认痕合并池：在任一绑定上人工确认过即算确认（决策只拍板一次）；
- 来源标注：其它绑定来的条目带 codebase_id / codebase_name，当前绑定条目不标；
- 默认 `codebase` 阶段行为完全不变（多绑定互不干扰是既有显式设计）。
"""

import pytest

from forge.stage_config import HUMAN_CONFIRMED_ITEMS_KEY
from tests.conftest import (
    CB_ORDER,
    CB_PAY,
    make_orchestrator,
)

REQ = "requirements:utreq"

PENDING_DOC = """# 需求调研报告

## 一、可行性结论

结论：可实现。

## 待确认事项

- [ ] 渠道优先级待拍板
  - 建议：先接微信小程序渠道
"""


def _seed(orch, stage, cb, extra=None):
    orch.state.put(stage, cb, PENDING_DOC, **(extra or {}))


# ---------------------------------------------------------------------------

def test_research_stage_declares_requirement_scope():
    """sdlc.yaml 的 research 必须声明 pending_scope=requirement——本文件所有用例的前提。"""
    orch = make_orchestrator()
    assert orch.stage_pending_scope("research") == "requirement"
    assert orch.stage_pending_scope("design") == "codebase"
    # 未知阶段安全回落，不抛
    assert orch.stage_pending_scope("no_such_stage") == "codebase"


@pytest.mark.asyncio
async def test_requirement_scope_aggregates_other_bindings():
    """A 绑定有待确认项时，在 B 绑定上查询也必须拦到（换绑定绕不过门禁）。"""
    orch = make_orchestrator()
    _seed(orch, "research", CB_ORDER)          # 订单系统：有未确认项
    # 支付系统 research 无产出
    items = await orch.get_own_pending(REQ, "research", CB_PAY)
    assert [it["text"] for it in items] == ["渠道优先级待拍板"]
    it = items[0]
    assert it["codebase_id"] == CB_ORDER
    assert it["codebase_name"] == "订单系统"


@pytest.mark.asyncio
async def test_current_binding_items_not_annotated():
    """当前绑定自己的条目不带来源标注（UI 不给它加「来自其它绑定」徽章）。"""
    orch = make_orchestrator()
    _seed(orch, "research", CB_PAY)
    items = await orch.get_own_pending(REQ, "research", CB_PAY)
    assert len(items) == 1
    assert "codebase_id" not in items[0]


@pytest.mark.asyncio
async def test_human_confirmation_pooled_across_bindings():
    """确认痕合并池：在 B 绑定上确认过 A 产出里的同文案条目 → A、B 都放行。"""
    orch = make_orchestrator()
    _seed(orch, "research", CB_ORDER)
    # B 绑定状态存在（哪怕无产出），其确认痕对 A 的条目同样生效
    orch.state.put("research", CB_PAY, "", **{
        HUMAN_CONFIRMED_ITEMS_KEY: ["渠道优先级待拍板"]})
    for cb in (CB_ORDER, CB_PAY):
        assert await orch.get_own_pending(REQ, "research", cb) == [], cb


@pytest.mark.asyncio
async def test_dedupe_same_text_keeps_current_binding_version():
    """同文案条目在两个绑定都有：只出一条，且是当前绑定版本（不带来源标注）。"""
    orch = make_orchestrator()
    _seed(orch, "research", CB_ORDER)
    _seed(orch, "research", CB_PAY)
    items = await orch.get_own_pending(REQ, "research", CB_PAY)
    assert len(items) == 1
    assert "codebase_id" not in items[0]


@pytest.mark.asyncio
async def test_codebase_scope_stage_stays_isolated():
    """绑定级阶段（design）绝不聚合：B 绑定查询看不到 A 绑定的待确认项。"""
    orch = make_orchestrator()
    _seed(orch, "design", CB_ORDER)
    assert await orch.get_own_pending(REQ, "design", CB_PAY) == []
    items = await orch.get_own_pending(REQ, "design", CB_ORDER)
    assert [it["text"] for it in items] == ["渠道优先级待拍板"]
    assert "codebase_id" not in items[0]


@pytest.mark.asyncio
async def test_binding_read_failure_falls_back_to_current():
    """读不到绑定列表（文件后端 / DB 不可达）：安全回落为只看当前绑定，不抛错。"""
    orch = make_orchestrator()

    class BrokenDB:
        async def list_codebase_bindings(self, requirement_id):
            raise RuntimeError("db down")

    orch.forge_db = BrokenDB()
    _seed(orch, "research", CB_ORDER)
    items = await orch.get_own_pending(REQ, "research", CB_ORDER)
    assert [it["text"] for it in items] == ["渠道优先级待拍板"]


@pytest.mark.asyncio
async def test_stage_api_pending_items_routes_by_scope(monkeypatch):
    """看板确认入口与门禁同源：requirement 阶段走聚合（含跨绑定条目）。"""
    orch = make_orchestrator()
    _seed(orch, "research", CB_ORDER)
    # 直接验证编排器方法（api/stages.py 的 content_items 就是对它的调用）
    items = await orch.get_own_content_pending(REQ, "research", CB_PAY)
    assert len(items) == 1 and items[0]["codebase_id"] == CB_ORDER
    # 绑定级阶段同一方法返回当前绑定口径
    _seed(orch, "design", CB_ORDER)
    assert await orch.get_own_content_pending(REQ, "design", CB_PAY) == []
