"""部署角色闸门（`forge/plane.py`）：纯函数判据 + 路由对账 + 端点级集成。

为什么需要这些测试：`--role=control` 的收益完全落在「那些必须碰本机文件的端点
真的不可达」上。三类失效都必须在测试里被拦住：

1. **规则打错字** → 端点静默可用，运维以为关掉了执行面（对账测试兜住）。
2. **新增执行面端点忘了登记** → 同上（`MUST_BLOCK` 清单兜住，新增时同步加一行）。
3. **误伤控制面端点** → 团队部署后「确认」「模板」这些操作也 501（`MUST_ALLOW` 兜住）。

集成用例只断言「是不是 501」，不关心业务返回值——本文件测的是闸门，不是各端点
自身的语义，那有各自的测试文件。
"""

import pytest
from fastapi.testclient import TestClient

from forge import server
from forge.api import deps
from forge.plane import (
    PLANE_CONTROL,
    PLANE_STANDALONE,
    EXECUTION_ONLY_RULES,
    CONTROL_SAFE_RULES,
    ACCESS_ALLOWED,
    ACCESS_BLOCKED_EXEC,
    ACCESS_BLOCKED_UNDECLARED,
    blocked_payload,
    execution_block_reason,
    is_execution_blocked,
    plane_access_decision,
    resolve_role,
)

TOKEN = "plane-test-token"
USER = {"id": "users:plane", "username": "plane", "role": "admin", "disabled": False}


# ---------------------------------------------------------------------------
# 角色解析
# ---------------------------------------------------------------------------
def test_default_role_is_standalone():
    assert resolve_role({}) == PLANE_STANDALONE


def test_role_from_env_and_case_insensitive():
    assert resolve_role({"FORGE_ROLE": "control"}) == PLANE_CONTROL
    assert resolve_role({"FORGE_ROLE": "  CONTROL  "}) == PLANE_CONTROL


def test_illegal_role_fails_loudly():
    """非法值必须抛错——静默按 standalone 起是最坏的失效方式。"""
    with pytest.raises(ValueError) as exc:
        resolve_role({"FORGE_ROLE": "executor"})
    assert "FORGE_ROLE" in str(exc.value)


def test_standalone_never_blocks():
    assert not is_execution_blocked("POST", "/api/stage/run/product_design", PLANE_STANDALONE)


# ---------------------------------------------------------------------------
# 规则表：该拦的拦、该放的放
# ---------------------------------------------------------------------------
MUST_BLOCK = [
    ("POST", "/api/stage/run/product_design"),
    ("GET", "/api/stage/run/product_design/status"),
    ("GET", "/api/stage/run/product_design/status/all"),
    ("GET", "/api/stage/run/product_design/stream"),
    ("POST", "/api/stage/run/product_design/cancel"),
    ("POST", "/api/stage/run/product_design/cancel/all"),
    ("POST", "/api/stage/run/product_design/fanout"),
    ("POST", "/api/stage/group/run"),
    ("POST", "/api/stage/review/collect"),
    ("GET", "/api/requirements/req1/review-scope"),
    ("GET", "/api/requirements/req1/build-sandbox"),
    ("POST", "/api/requirements/req1/build-sandbox/apply"),
    ("POST", "/api/requirements/req1/build-sandbox/discard"),
    ("POST", "/api/requirements/req1/references/ref1/refresh"),
    ("POST", "/api/requirements/req1/interaction-ledger/rebuild"),
    ("POST", "/api/requirements/req1/interaction-ledger/rejudge"),
    ("GET", "/api/executors"),
    ("GET", "/api/executors/claude/models"),
    ("GET", "/api/providers"),
    ("POST", "/api/providers"),
    ("GET", "/api/providers/vllm"),
    ("PUT", "/api/providers/vllm"),
    ("DELETE", "/api/providers/vllm"),
    ("GET", "/api/providers/vllm/models"),
    ("POST", "/api/providers/vllm/probe"),
    ("GET", "/api/litellm-config"),
    ("PUT", "/api/litellm-config"),
    ("GET", "/api/litellm-status"),
]

# 控制面必须照常可用：它们只读写库，或只做状态转移校验。
MUST_ALLOW = [
    ("GET", "/api/stages"),
    ("GET", "/api/requirements"),
    ("POST", "/api/stage/confirm/product_design"),
    ("POST", "/api/stage/reject/product_design"),
    ("POST", "/api/stage/pending/confirm"),
    ("PUT", "/api/stage/draft/product_design"),
    ("GET", "/api/stage/output/product_design"),
    ("POST", "/api/stages/product_design/re-reflect"),
    ("POST", "/api/requirements/req1/review-scope/confirm"),
    ("GET", "/api/requirements/req1/interaction-ledger"),
    ("POST", "/api/requirements/req1/interaction-ledger/ingest"),
    ("POST", "/api/requirements/req1/interaction/merge"),
    ("GET", "/api/agent/tasks"),
    ("POST", "/api/agent/tasks"),
    ("GET", "/api/agent/nodes"),
    ("GET", "/api/agent/gate-results"),
    ("GET", "/api/roles"),
    ("PUT", "/api/admin/roles/code_analyst/prompt"),
    ("GET", "/api/pipeline"),
    ("GET", "/api/config"),
]


@pytest.mark.parametrize("method,path", MUST_BLOCK)
def test_execution_endpoints_are_blocked(method, path):
    assert execution_block_reason(method, path) is not None


@pytest.mark.parametrize("method,path", MUST_ALLOW)
def test_control_endpoints_are_not_blocked(method, path):
    assert execution_block_reason(method, path) is None


def test_method_matters_for_run_status():
    """同一路径下 GET/POST 都属执行面（status/stream 是 GET，run/cancel 是 POST）。"""
    assert execution_block_reason("GET", "/api/stage/run/x/status")
    assert execution_block_reason("POST", "/api/stage/run/x")
    assert execution_block_reason("DELETE", "/api/stage/run/x") is None  # 无此方法的路由不拦


def test_prefix_rules_do_not_overreach():
    """前缀规则不能吃掉名字相近的控制面路径（`/api/providers-x` 之类）。"""
    assert execution_block_reason("GET", "/api/providers-extra") is None
    assert execution_block_reason("GET", "/api/executorship") is None
    assert execution_block_reason("GET", "/api/litellm-config-extra") is None


# ---------------------------------------------------------------------------
# 规则 ↔ 真实路由对账
# ---------------------------------------------------------------------------
def _iter_routes(routes):
    """摊平 include_router 的结果。

    新版 FastAPI 的 `include_router` 在 app.routes 里放 `_IncludedRouter` 占位符
    （仍持有 `original_router`），旧版直接展开成 APIRoute；两种都要能遍历。
    """
    for r in routes:
        sub = getattr(r, "original_router", None)
        if sub is not None:
            yield from _iter_routes(sub.routes)
            continue
        if getattr(r, "path", None):
            yield r


def _real_routes():
    return [r for r in _iter_routes(server.app.routes) if str(r.path).startswith("/api/")]


@pytest.mark.parametrize("rule", EXECUTION_ONLY_RULES, ids=lambda r: r.pattern.pattern)
def test_every_rule_matches_a_real_route(rule):
    """规则匹配不到任何真实路由 → 端点被改名/删除或规则写错，闸门静默失效。"""
    method_filter = rule.methods
    hits = []
    for r in _real_routes():
        if not rule.pattern.search(r.path):
            continue
        if method_filter is not None and not (
            {m.upper() for m in (r.methods or [])} & set(method_filter)
        ):
            continue
        hits.append(r.path)
    assert hits, f"规则 {rule.pattern.pattern} 匹配不到任何已注册路由"


def test_blocked_payload_shape():
    """detail 必须是字符串：前端有 `new Error(body.detail)` 的路径，对象会变 `[object Object]`。"""
    payload = blocked_payload("需要本机文件", PLANE_CONTROL)
    assert isinstance(payload["detail"], str)
    assert payload["code"] == "requires_execution_plane"
    assert payload["role"] == PLANE_CONTROL
    assert "执行节点" in payload["detail"]


# ---------------------------------------------------------------------------
# 端点级：中间件真的拦得住
# ---------------------------------------------------------------------------
@pytest.fixture
def client(monkeypatch):
    """控制面角色 + 内存鉴权替身（不碰真库，也不读真会话表）。"""

    async def fake_session_user(_token):
        return USER

    monkeypatch.setattr(server.db, "get_session_user", fake_session_user)
    monkeypatch.setattr(server, "ROLE", PLANE_CONTROL)
    deps._session_cache.clear()
    # raise_server_exceptions=False：本文件只关心「是不是被闸门拦下」，
    # 无库环境下业务端点抛 500 也属「放行」，不该把异常冒到测试里。
    c = TestClient(server.app, raise_server_exceptions=False)
    yield c
    deps._session_cache.clear()


def test_health_reports_role(client):
    body = client.get("/api/health").json()
    assert body == {"status": "ok", "role": PLANE_CONTROL}


def test_anonymous_still_gets_401_not_501(client):
    """未登录先 401：不把「这台机器有哪些能力」变成免鉴权探测面。"""
    r = client.post("/api/stage/run/product_design")
    assert r.status_code == 401


def test_logged_in_execution_endpoint_gets_501(client):
    r = client.post("/api/stage/run/product_design", headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 501
    body = r.json()
    assert body["code"] == "requires_execution_plane"
    assert body["role"] == PLANE_CONTROL
    assert isinstance(body["detail"], str) and "执行节点" in body["detail"]


def test_logged_in_providers_endpoint_gets_501(client):
    r = client.get("/api/providers", headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 501


def test_control_endpoint_is_not_501_under_control_role(client):
    """/api/roles 只读库，控制面必须照常服务（不是 501；具体码由业务决定）。"""
    r = client.get("/api/roles", headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code != 501


def test_standalone_role_does_not_block(monkeypatch):
    """默认角色下闸门完全静默——单机部署行为与改造前一致。"""

    async def fake_session_user(_token):
        return USER

    monkeypatch.setattr(server.db, "get_session_user", fake_session_user)
    monkeypatch.setattr(server, "ROLE", PLANE_STANDALONE)
    deps._session_cache.clear()
    c = TestClient(server.app, raise_server_exceptions=False)
    r = c.post("/api/stage/run/product_design", headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code != 501
    deps._session_cache.clear()


# ---------------------------------------------------------------------------
# fail-closed：未归属的 /api/ 路由默认拒绝（清单第 5 条）
# ---------------------------------------------------------------------------
def _hit(rules, method, path):
    return any(r.matches(method, path) for r in rules)


def test_every_api_route_is_classified_exactly_once():
    """每条真实 `/api/` 路由必须恰好归入 EXECUTION_ONLY 或 CONTROL_SAFE 之一。

    这是 fail-closed 的对账保证：新增端点若两张表都没登记，中间件会在 control
    角色下拒绝它；本测试提前把它暴露在测试阶段（带可操作的修复指引），而不是
    等运行时静默失效。两张表都命中也不允许——归属必须唯一，避免误判拦/放。
    """
    problems = []
    for r in _real_routes():
        path = str(r.path)
        for m in sorted(x for x in (r.methods or []) if x not in ("HEAD", "OPTIONS")):
            in_exec = _hit(EXECUTION_ONLY_RULES, m, path)
            in_safe = _hit(CONTROL_SAFE_RULES, m, path)
            if in_exec and in_safe:
                problems.append(f"重复归属: {m} {path}（同时在 EXECUTION_ONLY 与 CONTROL_SAFE）")
            elif not in_exec and not in_safe:
                problems.append(f"未归属: {m} {path}（control 角色下会被默认拒绝，请登记）")
    assert not problems, "\n".join(problems)


def test_every_control_safe_rule_matches_a_real_route():
    """CONTROL_SAFE 规则匹配不到真实路由 = 端点被改名/删除，规则成了僵尸。"""
    for rule in CONTROL_SAFE_RULES:
        hits = []
        for r in _real_routes():
            if not rule.pattern.search(str(r.path)):
                continue
            if rule.methods is not None and not (
                {m.upper() for m in (r.methods or [])} & set(rule.methods)
            ):
                continue
            hits.append(r.path)
        assert hits, f"控制面安全规则 {rule.pattern.pattern} 匹配不到任何真实路由"


@pytest.mark.parametrize("method,path,decision", [
    ("GET", "/api/stage/run/x/status", ACCESS_BLOCKED_EXEC),
    ("GET", "/api/roles", ACCESS_ALLOWED),
    ("GET", "/api/health", ACCESS_ALLOWED),
    ("POST", "/api/auth/login", ACCESS_ALLOWED),
    # 未登记的虚构端点 → 默认拒绝
    ("GET", "/api/brand-new-endpoint", ACCESS_BLOCKED_UNDECLARED),
    ("POST", "/api/requirements/r1/doing-something-local", ACCESS_BLOCKED_UNDECLARED),
])
def test_plane_access_decision(method, path, decision):
    got, _ = plane_access_decision(method, path, PLANE_CONTROL)
    assert got == decision


def test_standalone_decision_never_blocks_even_undeclared():
    got, _ = plane_access_decision("GET", "/api/brand-new-endpoint", PLANE_STANDALONE)
    assert got == ACCESS_ALLOWED


def test_undeclared_endpoint_gets_501_with_actionable_code(client):
    """匿名登录访问未归属端点：先 401（鉴权在前）；登录后 501 + 可操作 code。"""
    assert client.get("/api/brand-new-endpoint").status_code == 401
    r = client.get("/api/brand-new-endpoint", headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 501
    body = r.json()
    assert body["code"] == "undeclared_plane_capability"
    assert "EXECUTION_ONLY_RULES" in body["detail"]
    assert isinstance(body["detail"], str)
