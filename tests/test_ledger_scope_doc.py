"""忽略 / 删除一条契约后，**阶段文档**必须同步移除它。

用户 2026-11-17：「跨系统台账进行忽略和删除某项契约时，在阶段的输出文档中，也需要移除
对应的部分，确保阶段文档能正确确认」。

为什么这不是「顺手清理一下」：阶段文档就是确认面——`get_own_pending` 把文档里每一条
`- [ ]` 都当成「本阶段自身的待确认事项」。被忽略的契约若还留在文档里，门禁早已按
`_ledger_entry_actionable` 放行（`out` 不拦门禁），阶段却永远确认不掉：用户点确认只会
得到一条既点不掉、也不该存在的待确认项。删除同理——删了却还在文档里就是幽灵项。

覆盖三层：
  1. 渲染层：`render_ledger_doc` / 卡片只认范围内条目；
  2. 状态层：整体状态按范围内条目算（忽略的那条不该把台账卡在「待定稿」）；
  3. 联动层：改判后重渲染台账文档 + 摘除下游系统文档里的 `[C-x]` 引用 / 投影。
"""

from forge.ledger.render import (
    all_in_scope_confirmed,
    in_scope_entries,
    ledger_confirmed_cards,
    ledger_pending_cards,
    render_ledger_doc,
    render_ledger_projection,
)

from conftest import CB_ORDER, CB_PAY, REQ, stale_of


def _entry(eid: str, iface: str, status: str = "draft", scope: str = "in") -> dict:
    return {
        "id": eid, "iface": iface, "detail": f"{iface} 的契约要点", "status": status,
        "scope": scope, "version": 1, "flow": "支付改造", "flow_code": "F-1",
        "systems": [CB_ORDER, CB_PAY], "pair": sorted([CB_ORDER, CB_PAY]),
        "caller": "订单系统", "caller_id": CB_ORDER, "callee": "支付系统",
        "callee_id": CB_PAY, "peer": "支付系统", "peer_id": CB_PAY,
    }


# ---------------------------------------------------------------------------
# 1) 渲染层
# ---------------------------------------------------------------------------
def test_doc_drops_ignored_entry_everywhere():
    """忽略的条目从表格 / 待确认 / 已确认 / 业务流四处一并消失，只留一句「已忽略 N 条」。"""
    live = _entry("C-1", "POST /api/pay/deduct", status="confirmed")
    ignored = _entry("C-2", "离线 POS 订单同步", status="confirmed", scope="out")
    doc = render_ledger_doc([live, ignored], requirement_name="跨系统支付改造", revision=3)

    assert "| C-1 |" in doc and "POST /api/pay/deduct" in doc
    # 表格 / 清单 / 业务流里都不能再有它（只在「已忽略」脚注里留 ID，便于对账）
    assert "| C-2 |" not in doc
    assert "离线 POS 订单同步" not in doc
    assert "已忽略 1 条" in doc and "C-2" in doc
    # 已确认章节里也不能残留
    confirmed_part = doc.split("## 已确认事项", 1)[1]
    assert "离线 POS 订单同步" not in confirmed_part


def test_doc_with_only_ignored_entries_has_no_pending_items():
    """全部被忽略 → 文档里没有任何 `- [ ]`，阶段自然可确认。"""
    entries = [_entry("C-1", "离线 POS 订单同步", scope="out"),
               _entry("C-2", "POS 会员积分同步", scope="out")]
    doc = render_ledger_doc(entries, requirement_name="跨系统支付改造")
    assert "- [ ]" not in doc
    assert "| C-1 |" not in doc and "| C-2 |" not in doc
    assert "离线 POS 订单同步" not in doc and "POS 会员积分同步" not in doc
    assert "全部条目已闭环" in doc


def test_cards_skip_ignored_entries():
    """待确认 / 已确认卡片同样只认范围内条目（前端折叠区之外不该再冒出这些条目）。"""
    entries = [_entry("C-1", "POST /api/pay/deduct"),
               _entry("C-2", "离线 POS 订单同步", scope="out")]
    assert [c["text"] for c in ledger_pending_cards(entries)] == [
        "C-1 接口契约：订单系统 → 支付系统 · POST /api/pay/deduct"]
    assert ledger_confirmed_cards([_entry("C-3", "离线同步", status="confirmed",
                                          scope="out")]) == []


def test_projection_still_skips_ignored():
    """投影口径不变（`_ledger_entry_actionable` 早已排除 out），这里锁住「文档与投影一致」。"""
    txt = render_ledger_projection(
        [_entry("C-1", "POST /api/pay/deduct", status="confirmed"),
         _entry("C-2", "离线 POS 订单同步", status="confirmed", scope="out")],
        CB_PAY, "plan", bound_ids={CB_ORDER, CB_PAY})
    assert "[C-1]" in txt and "[C-2]" not in txt


# ---------------------------------------------------------------------------
# 2) 状态层
# ---------------------------------------------------------------------------
def test_status_ignores_out_of_scope_entries():
    confirmed = _entry("C-1", "POST /api/pay/deduct", status="confirmed")
    ignored = _entry("C-2", "离线 POS 订单同步", scope="out")
    assert all_in_scope_confirmed([confirmed, ignored]) is True   # 不再被忽略项卡住
    assert all_in_scope_confirmed([confirmed, _entry("C-3", "POST /x")]) is False
    assert all_in_scope_confirmed([]) is False                    # 空台账不算定稿
    assert all_in_scope_confirmed([ignored]) is True               # 全忽略 = 无可确认项
    assert [e["id"] for e in in_scope_entries([confirmed, ignored])] == ["C-1"]


# ---------------------------------------------------------------------------
# 3) 联动层（真实编排器 + 内存存储）
# ---------------------------------------------------------------------------
async def test_ignore_rerenders_doc_and_purges_downstream(seeded):
    orch = seeded
    await orch.sync_ledger_from_research(REQ, CB_ORDER)
    await orch.sync_ledger_from_research(REQ, CB_PAY)
    entries = await orch.get_ledger_entries(REQ)
    target = next(e for e in entries if e["iface"] == "POST /api/pay/deduct")
    assert target["status"] == "confirmed"

    # 下游 plan 里既引用了这条契约（契约修订待确认项），也给了一条不相关的
    plan = ("# 规划\n\n## 待确认事项\n\n"
            f"- [ ] 契约修订：[{target['id']}] 字段待补充\n"
            "- [ ] 是否复用旧库存服务\n")
    orch.state.put("plan", CB_PAY, plan, status="draft")

    doc_before = (await orch.get_ledger_state(REQ))["draft_content"]
    assert target["iface"] in doc_before

    res = await orch.set_entry_scope(REQ, target["id"], "out")
    assert res["scope"] == "out" and res["locked"] is True

    # ① 台账文档：条目与它的待确认项立刻消失，行为可解释（写明忽略了几条）
    doc_after = (await orch.get_ledger_state(REQ))["draft_content"]
    assert target["iface"] not in doc_after
    assert f"- [ ] {target['id']} " not in doc_after
    assert "已忽略 1 条" in doc_after

    # ② 下游文档：该条目的 `[C-x]` 引用被摘除，与它无关的待确认项原样保留
    plan_after = (await orch.state.get_state(REQ, "plan", CB_PAY))["draft_content"]
    assert target["id"] not in plan_after
    assert "是否复用旧库存服务" in plan_after

    # ③ 已投影的契约被忽略 → 下游须重跑（否则会继续按已忽略的契约施工）
    assert stale_of(orch, "plan", CB_PAY) is True


async def test_ignore_then_restore_brings_entry_back(seeded):
    """忽略是可逆的：纳回后台账文档重新包含它（阶段文档与条目状态不脱节）。"""
    orch = seeded
    await orch.sync_ledger_from_research(REQ, CB_ORDER)
    await orch.sync_ledger_from_research(REQ, CB_PAY)
    target = next(e for e in await orch.get_ledger_entries(REQ)
                  if e["iface"] == "POST /api/pay/deduct")

    await orch.set_entry_scope(REQ, target["id"], "out")
    assert target["iface"] not in (await orch.get_ledger_state(REQ))["draft_content"]

    await orch.set_entry_scope(REQ, target["id"], "in")
    assert target["iface"] in (await orch.get_ledger_state(REQ))["draft_content"]


async def test_delete_ignored_entry_does_not_stale_systems(seeded):
    """删一条「已被忽略」的条目：它从未投影出去，不必让全部系统重跑。"""
    orch = seeded
    await orch.sync_ledger_from_research(REQ, CB_ORDER)
    await orch.sync_ledger_from_research(REQ, CB_PAY)
    target = next(e for e in await orch.get_ledger_entries(REQ)
                  if e["iface"] == "POST /api/pay/deduct")
    await orch.set_entry_scope(REQ, target["id"], "out")
    # 清掉改判留下的 stale 标记，单看「删除」这一步的传导
    for (sid, cb), rec in orch.state.records.items():
        if sid in ("plan", "build"):
            rec["stale"] = False

    res = await orch.remove_interaction_entry(REQ, target["id"], allow_confirmed=True)
    assert res["removed"] == target["id"]
    assert stale_of(orch, "plan", CB_PAY) is False
    assert stale_of(orch, "build", CB_ORDER) is False
    # 台账文档同步：条目不在文档里
    assert target["iface"] not in (await orch.get_ledger_state(REQ))["draft_content"]


async def test_pending_filter_drops_refs_to_ignored_entry(seeded):
    """读侧兜底：文档里若还残留指向「已忽略」条目的待确认项，也不该拦住阶段确认。

    写侧（`_purge_ledger_in_system_docs`）会摘引用，但它只覆盖台账变更的那一刻；
    历史残留 / 别处写进来的引用仍需在读取待确认清单时过滤——否则阶段永远确认不掉。
    """
    orch = seeded
    await orch.sync_ledger_from_research(REQ, CB_ORDER)
    await orch.sync_ledger_from_research(REQ, CB_PAY)
    target = next(e for e in await orch.get_ledger_entries(REQ)
                  if e["iface"] == "POST /api/pay/deduct")
    await orch.set_entry_scope(REQ, target["id"], "out")
    orch.state.put("plan", CB_PAY,
                   "# 规划\n\n## 待确认事项\n\n"
                   f"- [ ] 契约修订：[{target['id']}] 字段待补充\n", status="draft")

    items = await orch.get_own_pending(REQ, "plan", CB_PAY)
    assert all(target["id"] not in (it.get("text") or "") for it in items)
