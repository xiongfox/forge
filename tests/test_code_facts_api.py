"""代码事实清单 API（P2-e）：读视图 / 重建 / 人工 pin 的契约。

分工与 `test_code_facts_gate.py` 同律：**本文件只管这一层的口径**（状态码、筛选、
分页、字段透传、关档时的形状），物化语义本身在 `test_code_facts_freeze.py`、判定与
门禁在 `test_code_facts_gate.py`。这里刻意不重算 tier、不重做存在性判定 —— API 层
若自写一套判据，就会出现「面板说有、门禁说没有」的两份事实。

要守住的三条：
1. **机制关掉时不是错误**：只读口返回 `enabled=false` 的空视图，写口才 400（否则
   没开清单的需求每次打开拓面都报错）；
2. **`counts` 不随分页变**：徽标数与翻页解耦，否则用户以为清单被翻空了；
3. **人工只能背书已核到的条目**：404 挡掉「往白名单里塞一条查不到的名字」。
"""

from pathlib import Path

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from conftest import BINDINGS, CB_ORDER, CB_PAY, REQ, make_orchestrator
from forge.facts.common import TIER_CITABLE, TIER_ORDER
from forge.ledger.evidence import reset_index_cache
from forge.stage_config import FACTS_STAGE_ID
from test_code_facts_freeze import (
    ORDER_IFACE,
    ORDER_LISTENER,
    PAY_IFACE,
    _research_order,
    _research_pay,
    _seed_repos,
)

import forge.api.code_facts as cf

_SNIPPET_LONG = "x" * 600


def admin_request() -> Request:
    return Request({
        "type": "http", "method": "GET", "path": "/", "headers": [],
        "query_string": b"", "state": {"user": {"id": "users:admin", "role": "admin"}},
    })


def _view(orch, request, **kw):
    """直连端点函数时 FastAPI 不会解包 `Query()` 默认值，所以五个入参显式补齐。"""
    args = {"codebase_id": None, "tier": None, "view": "live", "limit": 200, "offset": 0}
    args.update(kw)
    return cf.get_code_facts_api(REQ, request=request, **args)


def _live(fid: int, path: str, system: str = CB_ORDER, tier: str = TIER_CITABLE,
          state: str = "live", snippet: str = "// ok\n") -> dict:
    return {"id": f"F-{fid}", "system": system, "path": path, "line": 3,
            "symbol": "Svc", "kind": "java", "tier": tier, "src": "research",
            "state": state, "snippet": snippet, "first_seen": "2026-01-01T00:00:00"}


@pytest.fixture
def slot():
    """直接铺清单槽（读侧口径不需要跑物化，也避免共享仓库被别的用例干扰）。"""
    def _make(orch, facts, **extra):
        orch.state.records[(FACTS_STAGE_ID, "")] = {
            "requirement_id": REQ, "stage_id": FACTS_STAGE_ID, "codebase_id": "",
            "facts": facts, "seq": len(facts), "signature": "sig-1",
            "status": "materialized", "updated_at": "2026-01-02T00:00:00",
            **extra,
        }
        return orch
    return _make


@pytest.fixture
def api(monkeypatch):
    """真实仓库 + 真实 orchestrator，并把授权替成记账替身。

    替身不是偷懒：断言「四个口都真问了权限」要看调用记录，而不是靠 403 的副作用；
    何况内存桩里根本没有这条需求记录，走真判据只会先 404。
    """
    _seed_repos()
    orch = make_orchestrator()
    orch.state.put("research", CB_ORDER, _research_order(), status="confirmed")
    orch.state.put("research", CB_PAY, _research_pay(), status="confirmed")
    calls = []

    async def _allow(*a, **k):
        calls.append(a[1] if len(a) > 1 else k.get("requirement_id"))

    monkeypatch.setattr(cf, "orchestrator", orch)
    monkeypatch.setattr(cf, "_require_requirement_access", _allow)
    return orch, calls


# ---------------------------------------------------------------------------
# 1) 读视图
# ---------------------------------------------------------------------------
async def test_get_requires_access_on_every_endpoint(api, slot):
    orch, calls = api
    slot(orch, [_live(1, ORDER_IFACE)])
    req = admin_request()
    await _view(orch, req)
    await cf.rebuild_code_facts_api(REQ, codebase_id=CB_ORDER, request=req)
    await cf.pin_code_fact_api(REQ, "F-1", cf.CodeFactPinReq(note="看过"), request=req)
    await cf.unpin_code_fact_api(REQ, "F-1", request=req)
    assert calls == [REQ] * 4, calls


async def test_get_lists_materialized_facts(api, slot):
    orch, _ = api
    slot(orch, [_live(1, ORDER_IFACE), _live(2, PAY_IFACE, system=CB_PAY)])
    view = await _view(orch, admin_request())
    assert view["enabled"] is True
    assert view["gate"] is True                      # sdlc.yaml 里 code_facts.gate: true
    assert view["status"] == "materialized"
    assert view["signature"] == "sig-1"
    assert {f["path"] for f in view["facts"]} == {ORDER_IFACE, PAY_IFACE}
    assert view["live_total"] == 2 and view["gone_total"] == 0
    # 绑定系统名要给出来：面板得能说清「这条属于哪个库」
    assert {s["name"] for s in view["systems"]} == {"订单系统", "支付系统"}
    assert all(s["local"] for s in view["systems"])
    # tier 标签随响应下发，前端不再自己抄一份（口径漂移的源头）
    assert set(view["tier_labels"]) == set(TIER_ORDER)


async def test_counts_do_not_follow_paging(api, slot):
    orch, _ = api
    slot(orch, [_live(i, f"order-fact/A{i}.java") for i in range(1, 6)])
    req = admin_request()
    page = await _view(orch, req, limit=2, offset=0)
    assert page["returned"] == 2 and page["total"] == 5
    assert sum(page["counts"].values()) == 5, "徽标数不能因为翻页而变少"

    tail = await _view(orch, req, limit=2, offset=4)
    assert tail["returned"] == 1 and tail["offset"] == 4
    assert tail["counts"] == page["counts"]


async def test_counts_are_computed_when_state_has_none(api, slot):
    """历史槽里没有 counts（早期落的数据）→ 现算，别让首屏误显示「清单是空的」。"""
    orch, _ = api
    slot(orch, [_live(1, ORDER_IFACE)], counts={})
    view = await _view(orch, admin_request())
    assert sum(view["counts"].values()) == 1


async def test_filters_by_system_and_tier(api, slot):
    orch, _ = api
    slot(orch, [
        _live(1, ORDER_IFACE, tier=TIER_CITABLE),
        _live(2, PAY_IFACE, system=CB_PAY, tier="exists"),
    ])
    req = admin_request()
    by_sys = await _view(orch, req, codebase_id=CB_PAY)
    assert [f["path"] for f in by_sys["facts"]] == [PAY_IFACE]
    by_tier = await _view(orch, req, tier="exists")
    assert [f["path"] for f in by_tier["facts"]] == [PAY_IFACE]
    assert (await _view(orch, req, tier="nope"))["facts"] == []


async def test_gone_view_keeps_ids(api, slot):
    """失效条目不删号：`view=gone` 要能回答「这条引用何时被弄没的」。"""
    orch, _ = api
    slot(orch, [_live(1, ORDER_IFACE), _live(7, ORDER_LISTENER, state="gone")])
    req = admin_request()
    live = await _view(orch, req)
    assert {f["id"] for f in live["facts"]} == {"F-1"}
    assert live["live_total"] == 1 and live["gone_total"] == 1

    dead = await _view(orch, req, view="gone")
    assert [f["id"] for f in dead["facts"]] == ["F-7"]
    assert (await _view(orch, req, view="all"))["total"] == 2


async def test_snippet_is_clipped(api, slot):
    orch, _ = api
    slot(orch, [_live(1, ORDER_IFACE, snippet=_SNIPPET_LONG)])
    view = await _view(orch, admin_request())
    assert len(view["facts"][0]["snippet"]) == cf._SNIPPET_MAX


async def test_aux_blocks_pass_through(api, slot):
    """判定快照 / 对照表 / 构建合入原样回传：API 不折算，否则两套口径又分叉。"""
    orch, _ = api
    snaps = [{"stage": "design", "codebase_id": CB_ORDER, "fabricated": 1}]
    gaps = [{"feature": "退款", "system": CB_PAY}]
    slot(orch, [_live(1, ORDER_IFACE)], ref_checks=snaps, gaps=gaps,
         build_sync={CB_ORDER: {"at": "2026-01-04T00:00:00"}},
         derive_error="truncated:120")
    view = await _view(orch, admin_request())
    assert view["ref_checks"] == snaps
    assert view["gaps"] == gaps
    assert view["build_sync"][CB_ORDER]["at"] == "2026-01-04T00:00:00"
    assert view["derive_error"] == "truncated:120"


async def test_missing_state_reads_as_empty_not_error(api):
    orch, _ = api
    view = await _view(orch, admin_request())
    assert view["enabled"] is True
    assert view["status"] == "pending"
    assert view["facts"] == [] and view["live_total"] == 0
    assert sum(view["counts"].values()) == 0


async def test_disabled_returns_empty_view_not_error(api):
    orch, _ = api
    orch.facts_config = dict(orch.facts_config, enabled=False)
    view = await _view(orch, admin_request())
    assert view["enabled"] is False and view["status"] == "disabled"
    assert view["facts"] == [] and view["total"] == 0
    assert set(view["counts"]) == set(TIER_ORDER)


async def test_binding_failure_still_opens_the_list(api, slot, monkeypatch):
    """绑定读不到只影响「为什么没核」这句解释，不该让整个清单打不开。"""
    orch, _ = api
    slot(orch, [_live(1, ORDER_IFACE)])

    async def _boom(*a, **k):
        raise RuntimeError("forge_db 挂了")
    monkeypatch.setattr(orch, "ledger_bindings", _boom)
    view = await _view(orch, admin_request())
    assert view["systems"] == []
    assert [f["path"] for f in view["facts"]] == [ORDER_IFACE]


# ---------------------------------------------------------------------------
# 2) 重建
# ---------------------------------------------------------------------------
async def test_rebuild_forces_and_scopes(api, slot, monkeypatch):
    """端点只管透传：`force=True` 绕开幂等短路，`codebase_id` → `scope=[id]`。"""
    orch, _ = api
    seen = []

    async def _derive(rid, force=False, scope=None):
        seen.append((rid, force, scope))
        return {"enabled": True, "skipped": "", "added": 0, "renewed": 1,
                "vanished": 0, "counts": {TIER_CITABLE: 1}, "signature": "s"}
    monkeypatch.setattr(orch, "derive_code_facts", _derive)
    slot(orch, [_live(1, ORDER_IFACE)])
    req = admin_request()

    res = await cf.rebuild_code_facts_api(REQ, codebase_id=None, request=req)
    assert res["success"] is True and res["live"] == 1
    await cf.rebuild_code_facts_api(REQ, codebase_id=CB_PAY, request=req)
    assert seen == [(REQ, True, None), (REQ, True, [CB_PAY])], seen


async def test_rebuild_actually_picks_up_repo_changes(api):
    """真跑一遍：仓库里删掉被引用的文件 → 重建把它标失效（切分支/外部变更的唯一出路）。

    正常链路靠签名短路，仓库自己在磁盘上变了是看不见的；这个端点就是给「看不见」兜底。
    """
    orch, _ = api
    await orch.derive_code_facts(REQ)
    req = admin_request()
    before = await _view(orch, req)
    assert ORDER_LISTENER in {f["path"] for f in before["facts"]}

    victim = Path(BINDINGS[0]["local_path"]) / ORDER_LISTENER
    body = victim.read_text(encoding="utf-8")
    try:
        victim.unlink()
        reset_index_cache()
        res = await cf.rebuild_code_facts_api(REQ, codebase_id=None, request=req)
        assert res["vanished"] >= 1
        after = await _view(orch, req)
        assert ORDER_LISTENER not in {f["path"] for f in after["facts"]}
        gone = await _view(orch, req, view="gone")
        assert ORDER_LISTENER in {f["path"] for f in gone["facts"]}
    finally:
        victim.write_text(body, encoding="utf-8")
        reset_index_cache()


async def test_rebuild_reports_skipped_reason_as_400(api, monkeypatch):
    orch, _ = api

    async def _derive(rid, force=False, scope=None):
        return {"enabled": True, "skipped": "no_bindings"}
    monkeypatch.setattr(orch, "derive_code_facts", _derive)
    with pytest.raises(HTTPException) as ei:
        await cf.rebuild_code_facts_api(REQ, codebase_id=None, request=admin_request())
    assert ei.value.status_code == 400
    assert "no_bindings" in ei.value.detail


async def test_rebuild_when_disabled_is_400(api):
    orch, _ = api
    orch.facts_config = dict(orch.facts_config, enabled=False)
    with pytest.raises(HTTPException) as ei:
        await cf.rebuild_code_facts_api(REQ, codebase_id=None, request=admin_request())
    assert ei.value.status_code == 400
    assert "code_facts.enabled" in ei.value.detail


# ---------------------------------------------------------------------------
# 3) 人工背书（pin / unpin）
# ---------------------------------------------------------------------------
async def test_pin_and_unpin_roundtrip(api):
    orch, _ = api
    await orch.derive_code_facts(REQ)
    fid = (await _view(orch, admin_request()))["facts"][0]["id"]

    res = await cf.pin_code_fact_api(REQ, fid, cf.CodeFactPinReq(note="线下确认过"),
                                     request=admin_request())
    assert res["success"] is True
    assert res["fact"]["pinned"] is True
    assert res["fact"]["pin_note"] == "线下确认过"

    back = await cf.unpin_code_fact_api(REQ, fid, request=admin_request())
    assert back["fact"]["pinned"] is False
    # 背书理由要一起清掉：留着上一次的「线下确认过」会让下一次误以为仍有人担责
    assert not back["fact"]["pin_note"]


async def test_pin_unknown_fact_is_404(api):
    orch, _ = api
    await orch.derive_code_facts(REQ)
    with pytest.raises(HTTPException) as ei:
        await cf.pin_code_fact_api(REQ, "F-999", cf.CodeFactPinReq(note="x"),
                                   request=admin_request())
    assert ei.value.status_code == 404
    # 说清「为什么不能凭空补录」：人工塞一条 = 给下游发一张可抄的假引用
    assert "补录" in ei.value.detail

    with pytest.raises(HTTPException) as ei:
        await cf.unpin_code_fact_api(REQ, "F-999", request=admin_request())
    assert ei.value.status_code == 404


async def test_pin_without_body_still_works(api):
    """`note` 可省：面板上点一下就是背书，不该被校验挡回去。"""
    orch, _ = api
    await orch.derive_code_facts(REQ)
    fid = (await _view(orch, admin_request()))["facts"][0]["id"]
    res = await cf.pin_code_fact_api(REQ, fid, None, request=admin_request())
    assert res["success"] is True and res["fact"]["pinned"] is True


async def test_pin_when_disabled_is_400(api):
    orch, _ = api
    orch.facts_config = dict(orch.facts_config, enabled=False)
    with pytest.raises(HTTPException) as ei:
        await cf.pin_code_fact_api(REQ, "F-1", cf.CodeFactPinReq(),
                                   request=admin_request())
    assert ei.value.status_code == 400
