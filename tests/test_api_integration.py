"""路由级集成测试：用 TestClient 打通「中间件 → 依赖注入 → 路由 → 编排器」。

此前 27 个测试文件都是纯逻辑单测（直接调编排器 / 解析函数），没有任何一条走 HTTP。
这一步补的是**只有跨层才能暴露**的契约：

1. 鉴权中间件：受保护接口未带令牌必须 401，白名单（/api/health）必须放行；
2. `/api/requirements/summary` 的「跨系统聚合」口径——历史缺陷是只读 codebase=None
   的共享记录，导致带代码库运行/保存的阶段被完全忽略、需求状态恒为「未开始」；
3. 确认门 409 的 `detail.blocked_by` 优先级——结构类（章节契约 / 交互格式 / 台账）
   必须压过可豁免的反思门，否则前端会被反复引导去「重新反思」，看不到真正拦下
   确认的缺章清单。

DB 用 conftest 的内存替身（`MemoryStore` / `MemoryForgeDB`）替换模块级单例：
路由在导入期就把 `state` / `db` / `orchestrator` 绑进了各自模块命名空间，
所以替换要**逐模块**改属性，改 `forge.api.state` 一处不够。
"""

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tests.conftest import (
    BINDINGS,
    CB_ORDER,
    CB_PAY,
    REQ,
    MemoryForgeDB,
    MemoryStore,
)

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "test-token"
ADMIN = {
    "id": "users:admin",
    "username": "admin",
    "display_name": "管理员",
    "role": "admin",
    "disabled": False,
}


class ApiForgeDB(MemoryForgeDB):
    """在 conftest 桩之上补出路由真正会用到的方法：需求列表 / 会话校验 / schema。"""

    def __init__(self, bindings=None):
        super().__init__(bindings)
        self.requirements = [
            {"id": REQ, "name": "跨系统支付改造", "content": "# 需求原文",
             "collaborators": [], "references": {}},
        ]

    async def ensure_schema(self):
        """启动钩子会调它建表；内存替身无需建表，但要存在，否则启动日志报错。"""
        return None

    async def list_requirements(self):
        return [dict(r) for r in self.requirements]

    async def get_requirement(self, requirement_id):
        for r in self.requirements:
            if r["id"] == requirement_id:
                return dict(r)
        return None

    async def get_session_user(self, token):
        return dict(ADMIN) if token == TOKEN else None


def _build_orchestrator(bindings=None):
    """与 conftest.make_orchestrator 同构，但把 forge_db 换成 ApiForgeDB。"""
    from forge.stage_orchestrator import StageOrchestrator

    orch = StageOrchestrator.__new__(StageOrchestrator)
    orch.sdlc_config_path = ROOT / "config" / "sdlc.yaml"
    orch.agents_config = str(ROOT / "config" / "agents.yaml")
    orch.state = MemoryStore()
    orch.forge_db = ApiForgeDB(bindings)
    orch.state.forge_db = orch.forge_db
    orch._load_sdlc()
    return orch


@pytest.fixture(autouse=True)
def _clean_reval_background():
    """端点测试里「超时转后台」的重验任务可能挂在已关闭的 TestClient 事件循环上。

    不清理会污染其它测试文件（其 drain 会 gather 到跨 loop 的 task 而抛错）。
    每条用例后取消并从强引用集合中移除，保证测试间零残留。
    """
    yield
    from forge.api import confirm as confirm_mod
    for task in list(confirm_mod._reval_background):
        task.cancel()
    confirm_mod._reval_background.clear()


@pytest.fixture
def app_ctx():
    """把应用中所有模块级单例替换为内存替身，返回 (client, orch)。"""
    import forge.server as server

    orch = _build_orchestrator()
    # 逐模块替换：每个 router 在导入期各自绑定了一份同名引用（from .state import ...）
    for name, mod in list(sys.modules.items()):
        if not name.startswith("forge.api"):
            continue
        if hasattr(mod, "state"):
            mod.state = orch.state
        if hasattr(mod, "db"):
            mod.db = orch.forge_db
        if hasattr(mod, "orchestrator"):
            mod.orchestrator = orch
    server.state = orch.state
    server.db = orch.forge_db
    server.orchestrator = orch
    # 进程内 token 缓存跨用例共享，先清空避免上个用例的登录态泄漏
    from forge.api import deps
    deps._session_cache.clear()

    # 不走 `with`：那会触发 lifespan（启动建表 / 关闭释放连接池），
    # 路由本身不依赖 lifespan，跳过可让测试完全不碰真实外部资源。
    client = TestClient(server.app)
    yield client, orch
    deps._session_cache.clear()


def _auth_client(app_ctx):
    client, orch = app_ctx
    client.headers.update({"Authorization": f"Bearer {TOKEN}"})
    return client, orch


# ---------------------------------------------------------------------------
# 1. 鉴权中间件
# ---------------------------------------------------------------------------
def test_protected_route_requires_token(app_ctx):
    client, _ = app_ctx
    r = client.get("/api/requirements")
    assert r.status_code == 401
    assert "未登录" in r.json()["detail"]


def test_health_is_whitelisted(app_ctx):
    client, _ = app_ctx
    r = client.get("/api/health")
    assert r.status_code == 200


def test_invalid_token_is_rejected(app_ctx):
    client, _ = app_ctx
    r = client.get("/api/requirements", headers={"Authorization": "Bearer nope"})
    assert r.status_code == 401


def test_requirements_list_with_valid_token(app_ctx):
    client, _ = _auth_client(app_ctx)
    r = client.get("/api/requirements")
    assert r.status_code == 200
    assert [x["id"] for x in r.json()["requirements"]] == [REQ]


# ---------------------------------------------------------------------------
# 2. 需求摘要：跨系统聚合（历史缺陷回归）
# ---------------------------------------------------------------------------
def test_summary_aggregates_across_codebases(app_ctx):
    """research 只在订单系统确认、plan 只在支付系统有草稿 → 两者都必须被计入。

    修复前 summary 只读 codebase=None 的共享记录，这两个阶段都会消失，
    需求状态退化成「未开始」、确认计数为 0。
    """
    client, orch = _auth_client(app_ctx)
    orch.state.put("research", CB_ORDER, "# 调研", status="confirmed")
    orch.state.put("plan", CB_PAY, "# 规划", status="draft")

    r = client.get("/api/requirements/summary")
    assert r.status_code == 200
    item = next(x for x in r.json()["summaries"] if x["id"] == REQ)
    assert item["confirmed"] == 1, "跨系统已确认阶段未计入"
    assert item["in_progress"] is True, "跨系统草稿未计入进行中"
    assert item["total"] == len(orch.stage_order)


def test_summary_stays_idle_without_any_state(app_ctx):
    client, orch = _auth_client(app_ctx)
    r = client.get("/api/requirements/summary")
    item = r.json()["summaries"][0]
    assert item["confirmed"] == 0
    assert item["in_progress"] is False
    assert item["total"] == len(orch.stage_order)


# ---------------------------------------------------------------------------
# 3. 确认门 409 的 blocked_by 优先级
# ---------------------------------------------------------------------------
def test_confirm_missing_sections_blocks_with_sections(app_ctx):
    """research 产出缺必备章节 → 409 且 blocked_by=research_sections（结构类主因）。"""
    client, orch = _auth_client(app_ctx)
    orch.state.put("research", CB_ORDER, "# 只有标题，无必备章节", status="draft")

    r = client.post("/api/stage/confirm/research",
                    params={"requirement_id": REQ, "codebase_id": CB_ORDER})
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["blocked_by"] == "research_sections"
    assert detail["entries"], "缺章清单不能为空，前端靠它渲染逐项补写指引"


def test_confirm_sections_outranks_reflection(app_ctx):
    """缺章 + 反思未达标同时存在时，blocked_by 必须是结构类（不可豁免）而非反思。

    反思门是可豁免的，若它抢走 blocked_by，用户会陷入「点了豁免仍然 409」的死循环。
    """
    client, orch = _auth_client(app_ctx)
    orch.state.put("research", CB_ORDER, "# 只有标题，无必备章节", status="draft",
                   reflection={"overall": "fail", "items": [
                       {"criterion": "结论明确", "met": False}]})

    r = client.post("/api/stage/confirm/research",
                    params={"requirement_id": REQ, "codebase_id": CB_ORDER})
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["blocked_by"] == "research_sections"
    # 反思信息不被丢弃，仍完整保留在 detail 中供前端展示
    assert detail.get("items"), "反思未达标项应一并返回，不能因优先级覆盖而丢失"


def test_confirm_unknown_requirement_returns_404(app_ctx):
    client, _ = _auth_client(app_ctx)
    r = client.post("/api/stage/confirm/research",
                    params={"requirement_id": "requirements:missing"})
    assert r.status_code == 404


# ---------------------------------------------------------------------------
# 4. 确认单项待确认事项：反思局部重验不得阻塞响应（「采纳 / 确认按钮失效」回归）
# ---------------------------------------------------------------------------
def test_pending_confirm_responds_fast_when_revalidation_is_slow(app_ctx, monkeypatch):
    """重验是慢 LLM 调用时，确认接口仍须立刻返回 reason=async。

    修复前这里会同步 await 重验（读超时可达 180s），数据库其实早已写入成功，
    用户点「采纳 / 确认」后界面却长时间无变化，表现为按钮失效。
    """
    import asyncio
    import time
    from forge.api import confirm as confirm_mod

    client, orch = _auth_client(app_ctx)

    async def fake_confirm(*args, **kwargs):
        return {"stage": "design", "confirmed": True}

    async def slow_reval(*args, **kwargs):
        await asyncio.sleep(0.5)  # 模拟一次真实的慢 LLM 重验
        return {"revalidated": True, "turned_met": 1}

    monkeypatch.setattr(orch, "confirm_pending_item", fake_confirm)
    monkeypatch.setattr(orch, "revalidate_unmet_reflection", slow_reval)
    monkeypatch.setattr(confirm_mod, "_REVAL_WAIT_SECONDS", 0.02)

    t0 = time.monotonic()
    r = client.post("/api/stage/pending/confirm",
                    params={"requirement_id": REQ},
                    json={"stage": "design", "text": "是否沿用上游命名", "input": None})
    elapsed = time.monotonic() - t0

    assert r.status_code == 200
    assert elapsed < 0.3, f"确认响应被重验拖住 {elapsed:.2f}s，按钮表现为失效"
    body = r.json()
    assert body["success"] is True
    assert body["confirmed"] is True, "确认结论必须照常返回（已落库）"
    assert body["reflection_revalidation"]["reason"] == "async"


def test_pending_confirm_keeps_real_result_on_fast_revalidation(app_ctx, monkeypatch):
    """重验很快完成（含 virtual_stage / no_unmet 等即时分支）→ 原样返回真实结论。"""
    from forge.api import confirm as confirm_mod

    client, orch = _auth_client(app_ctx)

    async def fake_confirm(*args, **kwargs):
        return {"stage": "design", "confirmed": True}

    async def instant_reval(*args, **kwargs):
        return {"revalidated": True, "turned_met": 2, "after_unmet": 0, "reason": ""}

    monkeypatch.setattr(orch, "confirm_pending_item", fake_confirm)
    monkeypatch.setattr(orch, "revalidate_unmet_reflection", instant_reval)
    monkeypatch.setattr(confirm_mod, "_REVAL_WAIT_SECONDS", 1)

    r = client.post("/api/stage/pending/confirm",
                    params={"requirement_id": REQ},
                    json={"stage": "design", "text": "是否沿用上游命名"})
    assert r.status_code == 200
    rv = r.json()["reflection_revalidation"]
    assert rv["revalidated"] is True and rv["turned_met"] == 2
    assert rv.get("reason") != "async"


def test_pending_confirm_survives_revalidation_error(app_ctx, monkeypatch):
    """重验抛异常不能影响已落库的确认结果，只降级为 reason=error。"""
    from forge.api import confirm as confirm_mod

    client, orch = _auth_client(app_ctx)

    async def fake_confirm(*args, **kwargs):
        return {"stage": "design", "confirmed": True}

    async def broken_reval(*args, **kwargs):
        raise RuntimeError("LiteLLM 不可用")

    monkeypatch.setattr(orch, "confirm_pending_item", fake_confirm)
    monkeypatch.setattr(orch, "revalidate_unmet_reflection", broken_reval)
    monkeypatch.setattr(confirm_mod, "_REVAL_WAIT_SECONDS", 1)

    r = client.post("/api/stage/pending/confirm",
                    params={"requirement_id": REQ},
                    json={"stage": "design", "text": "是否沿用上游命名"})
    assert r.status_code == 200
    assert r.json()["confirmed"] is True
    assert r.json()["reflection_revalidation"]["reason"] == "error"


def test_confirm_without_requirement_id_returns_422(app_ctx):
    client, _ = _auth_client(app_ctx)
    r = client.post("/api/stage/confirm/research")
    assert r.status_code == 422


# ---------------------------------------------------------------------------
# 4. review 阶段「评审范围 4 要素」的注入判据（自定义流程没有 build 阶段时不许死锁）
# ---------------------------------------------------------------------------
def test_review_scope_items_surface_without_build_stage(app_ctx, monkeypatch):
    """上游已确认但流程里**没有 build 阶段**时，4 项评审范围仍必须出现在看板上。

    历史缺陷（2026-11-17，`f50f55f4` 实测）：注入判据写死 `build_status == "confirmed"`，
    而该需求的流水线只有 research → review，`build_status` 恒为 None →
    1) 4 项永不注入 → 看板上没有任何地方能确认它们；
    2) 运行门禁（前端 handleRun + 后端 run_stage）照样要求「4 项已确认」；
    3) 点「运行」只得到「评审范围尚未确认」，且无处可确认。

    判据应表达的是「上游门禁已放行」，不是某个具体阶段 id。
    """
    client, orch = _auth_client(app_ctx)
    kinds = ("branch", "local_path", "time_range", "keywords")
    items = [
        {"scope_key": f"0:{k}", "text": f"范围项-{k}", "suggestion": "建议值",
         "impact": "", "needs_input": False, "input_hint": "", "confirmed": False}
        for k in kinds
    ]

    async def fake_gate(*_a, **_kw):
        # 模拟「上游只有 research 且已确认」：review 没有待确认上游
        return {"ok": True, "missing": []}

    async def fake_snapshot(*_a, **_kw):
        return {"ok": True, "state": "unconfirmed", "confirmed": False,
                "confirmed_at": None, "stale_reason": "", "adjusted": False,
                "scope_error": None, "repos": [], "items": [dict(it) for it in items],
                "total_commit_count": 0}

    monkeypatch.setattr(orch, "check_gate", fake_gate)
    monkeypatch.setattr(orch, "review_scope_snapshot", fake_snapshot)

    r = client.get("/api/stages", params={"requirement_id": REQ})
    assert r.status_code == 200, r.text
    review = next(s for s in r.json()["stages"] if s["id"] == "review")
    # 评审范围是独立前置条件，不再混入待确认 / 已确认事项池
    assert review["pending_items"] == []
    assert review["confirmed_items"] == []
    assert review["review_scope"] is True
    assert review["precondition"]["state"] == "unconfirmed"
    assert {it.get("scope_key") for it in review["precondition"]["items"]} == {
        it["scope_key"] for it in items}
    # 未确认时看板必须能渲染（text 是面板行与事项的展示主键）
    assert all(it.get("text") for it in review["precondition"]["items"])


def test_review_scope_items_hidden_while_upstream_unconfirmed(app_ctx, monkeypatch):
    """上游未确认（含 build 未确认）→ 不暴露范围确认入口，避免「按未定的产出确定评审范围」。"""
    client, orch = _auth_client(app_ctx)

    async def fake_gate(*_a, **_kw):
        return {"ok": False, "missing": ["build"]}

    async def fake_snapshot(*_a, **_kw):   # 不该被调用
        raise AssertionError("上游未确认时不应解析评审范围")

    monkeypatch.setattr(orch, "check_gate", fake_gate)
    monkeypatch.setattr(orch, "review_scope_snapshot", fake_snapshot)

    r = client.get("/api/stages", params={"requirement_id": REQ})
    assert r.status_code == 200, r.text
    review = next(s for s in r.json()["stages"] if s["id"] == "review")
    assert review["precondition"] is None
    assert review["pending_items"] == []


# ---------------------------------------------------------------------------
# 4. 全阶段：待确认 / 已确认两区互斥（2026-12-23 截图实测）
# ---------------------------------------------------------------------------
def test_stages_pending_and_confirmed_items_are_mutually_exclusive(app_ctx):
    """模型自述已确认但无人工痕的条目，在**所有阶段**都只出现在待确认区。

    此前 /api/stages 用 derive_pending_items 算 pending_items、用 extract_confirmed_items
    算 confirmed_items，两套口径未做互斥：同一条决策同时出现在「待确认（模型自述已确认·
    需人工复核）」与「已确认（可重新确认）」，状态自相矛盾。
    """
    client, orch = _auth_client(app_ctx)
    doc = """# 阶段产出

## 待确认事项

- [ ] 未拍板决策甲
  - 建议：沿用现状

## 已确认事项

- [x] 模型自述已确认决策丙
  - 决策意见：按现状实现
- [x] 人工确认决策丁
  - 决策意见：采用丁方案
"""
    stage_ids = [s["id"] if isinstance(s, dict) else s for s in orch.stage_order]
    for sid in stage_ids:
        orch.state.put(sid, CB_PAY, doc, status="draft",
                       human_confirmed_items=["人工确认决策丁"])

    r = client.get("/api/stages", params={"requirement_id": REQ, "codebase_id": CB_PAY})
    assert r.status_code == 200, r.text
    stages = r.json()["stages"]
    assert len(stages) == len(stage_ids)
    for st in stages:
        p_texts = {it["text"] for it in st["pending_items"]}
        c_texts = {it["text"] for it in st["confirmed_items"]}
        assert "模型自述已确认决策丙" in p_texts, f"{st['id']} 门禁应拦模型自述项"
        assert "模型自述已确认决策丙" not in c_texts, f"{st['id']} 已确认区不该冒充闭环"
        assert "人工确认决策丁" in c_texts, f"{st['id']} 人工确认项应留在已确认区"
        assert "人工确认决策丁" not in p_texts, f"{st['id']} 人工确认项不该重复待确认"
        assert not (p_texts & c_texts), f"{st['id']} 两区不得有交集：{p_texts & c_texts}"
