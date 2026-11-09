"""需求路由遮蔽回归测试（GET /api/requirements/summary 必须先于 /{requirement_id} 注册）。

背景：P2-1 新增 `GET /api/requirements/{requirement_id}`（单条需求回填正文）时，
把它注册在了 `GET /api/requirements/summary` 之后？不——恰恰注册在了它**之前**。
FastAPI 按注册顺序匹配，导致请求 `/api/requirements/summary` 时 "summary" 被当作
requirement_id 捕获 → 404「需求不存在」→ 前端侧栏需求摘要加载失败（页面已有数据
不展示）。本测试从两个层面锁死该顺序：

1. 路由表 introspection：summary 的注册顺序必须早于动态 id 路由；
2. HTTP 级：打桩 db 后请求 summary 必须返回 200 且带 summaries 字段（而非 404）。
"""

import pytest
from fastapi.testclient import TestClient

try:
    from forge import server as _srv
    _HAVE_SERVER = True
except Exception:  # 模块级初始化需要本地 DB 时跳过（不阻断其余测试）
    _HAVE_SERVER = False


pytestmark = pytest.mark.skipif(not _HAVE_SERVER, reason="forge.server 模块初始化需要本地 SurrealDB")


def _route_paths():
    """收集所有路由 path，穿透 FastAPI（0.143+）的 _IncludedRouter 包装。

    server.py 已按业务域拆分为 APIRouter 并 include_router 注册；新版 FastAPI 会把
    被 include 的 router 包成 _IncludedRouter（不再平铺进 app.routes），故这里递归取其
    original_router.routes，保持「注册顺序」不变，便于断言 summary 先于动态 id。
    """
    paths = []
    for r in _srv.app.routes:
        if type(r).__name__ == "_IncludedRouter":
            sub = getattr(r, "original_router", None)
            sub_routes = getattr(sub, "routes", []) if sub is not None else []
            paths.extend(getattr(x, "path", None) for x in sub_routes)
        else:
            paths.append(getattr(r, "path", None))
    return paths


def test_requirements_summary_registered_before_dynamic_id():
    """路由表顺序：静态 summary 路由必须排在 /{requirement_id} 之前。"""
    paths = _route_paths()
    assert "/api/requirements/summary" in paths, "summary 路由丢失"
    assert "/api/requirements/{requirement_id}" in paths, "单条需求路由丢失"
    assert paths.index("/api/requirements/summary") < paths.index(
        "/api/requirements/{requirement_id}"
    ), (
        "GET /api/requirements/summary 被动态路由 /{requirement_id} 遮蔽："
        "FastAPI 按注册顺序匹配，summary 必须先注册，否则 'summary' 被当作 id → 404"
    )


@pytest.fixture
def client(monkeypatch):
    # 绕过鉴权：任何会话令牌都返回虚拟用户（仅验证路由匹配，与登录无关）
    monkeypatch.setattr(_srv, "_session_cache_get", lambda token: {"id": "u1", "name": "t", "role": "owner"})
    c = TestClient(_srv.app)
    c.headers.update({"Authorization": "Bearer faketoken"})
    return c


def test_summary_endpoint_returns_200_not_404(client, monkeypatch):
    """HTTP 级：请求 /api/requirements/summary 必须命中 summary 处理器而非 404。"""
    async def fake_list_requirements():
        return []  # 空列表即可，不触发 list_states_for_system

    monkeypatch.setattr(_srv.db, "list_requirements", fake_list_requirements)
    r = client.get("/api/requirements/summary")
    assert r.status_code == 200, f"summary 不应 404/500：{r.status_code} {r.text[:300]}"
    assert "summaries" in r.json()
