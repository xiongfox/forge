"""澄清 API 端点的路由级测试：PUT /api/requirements/{id}/clarification。

复用 test_api_integration 的 app_ctx 构造，但用带 clarification + update_requirement
能力的 DB 桩，覆盖：
- 无澄清字段的需求 → 400；
- 提交合法 answers → status 由「是否答完」推导（不信任前端传值）；
- 未知 key → 400；
- skip → status=skipped；
- 澄清结果不写回 content。
"""

import sys

import pytest

from tests.test_api_integration import (
    ApiForgeDB, _build_orchestrator, _auth_client, app_ctx,
)


class ClarificationForgeDB(ApiForgeDB):
    """在 ApiForgeDB 上补 update_requirement（含 clarification）与带澄清的需求。"""

    async def update_requirement(self, requirement_id, title=None, content=None,
                                 references=None, collaborators=None,
                                 clarification=None):
        for i, r in enumerate(self.requirements):
            if r["id"] == requirement_id:
                if title is not None:
                    r["name"] = title
                if content is not None:
                    r["content"] = content
                if clarification is not None:
                    r["clarification"] = clarification
                return dict(r)
        raise ValueError(f"需求 {requirement_id} 不存在")


@pytest.fixture
def clar_ctx():
    """把应用单例替换为带澄清能力的 DB 桩，返回 (client, orch)。"""
    import forge.server as server

    orch = _build_orchestrator()
    # 换成带 clarification 的 DB
    orch.forge_db = ClarificationForgeDB(orch.forge_db._binds if hasattr(orch.forge_db, "_binds") else None)
    orch.state.forge_db = orch.forge_db
    # 预置一个触发澄清的需求
    orch.forge_db.requirements = [{
        "id": "requirements:clar1",
        "name": "订单导出",
        "content": "优化性能",
        "collaborators": [],
        "references": {},
        "clarification": {
            "questions": [
                {"key": "acceptance", "label": "验收标准", "question": "q"},
                {"key": "scope", "label": "边界范围", "question": "q"},
            ],
            "answers": {},
            "status": "pending",
        },
    }]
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
    from forge.api import deps
    deps._session_cache.clear()
    from fastapi.testclient import TestClient
    client = TestClient(server.app)
    yield client, orch
    deps._session_cache.clear()


def test_clarification_requires_auth(app_ctx):
    client, _ = app_ctx
    r = client.put("/api/requirements/requirements:clar1/clarification",
                   json={"answers": {}})
    assert r.status_code == 401


def test_clarification_unknown_key_rejected(clar_ctx):
    client, _ = _auth_client(clar_ctx)
    r = client.put("/api/requirements/requirements:clar1/clarification",
                   json={"answers": {"not_a_key": "x"}})
    assert r.status_code == 400
    assert "未知澄清题" in r.json()["detail"]


def test_clarification_partial_answer_stays_pending(clar_ctx):
    client, _ = _auth_client(clar_ctx)
    r = client.put("/api/requirements/requirements:clar1/clarification",
                   json={"answers": {"acceptance": "P95 < 500ms"}})
    assert r.status_code == 200
    clar = r.json()["requirement"]["clarification"]
    assert clar["status"] == "pending"
    assert clar["answers"]["acceptance"] == "P95 < 500ms"
    # 未答的 scope 仍在 questions 里，但答案不写
    assert "scope" not in clar["answers"]


def test_clarification_full_answer_becomes_answered(clar_ctx):
    client, _ = _auth_client(clar_ctx)
    r = client.put("/api/requirements/requirements:clar1/clarification",
                   json={"answers": {"acceptance": "a", "scope": "b"}})
    assert r.status_code == 200
    clar = r.json()["requirement"]["clarification"]
    assert clar["status"] == "answered"


def test_clarification_skip(clar_ctx):
    client, _ = _auth_client(clar_ctx)
    r = client.put("/api/requirements/requirements:clar1/clarification",
                   json={"skip": True})
    assert r.status_code == 200
    clar = r.json()["requirement"]["clarification"]
    assert clar["status"] == "skipped"


def test_clarification_not_write_back_to_content(clar_ctx):
    client, orch = _auth_client(clar_ctx)
    r = client.put("/api/requirements/requirements:clar1/clarification",
                   json={"answers": {"acceptance": "P95", "scope": "x"}})
    assert r.status_code == 200
    req = r.json()["requirement"]
    # content 保持原样，澄清独立存
    assert req["content"] == "优化性能"
    assert req["clarification"]["answers"]["acceptance"] == "P95"


def test_clarification_no_clar_field_returns_400(clar_ctx):
    client, orch = _auth_client(clar_ctx)
    # 换成一个没有 clarification 字段的需求
    orch.forge_db.requirements = [{
        "id": "requirements:plain", "name": "x", "content": "y",
        "collaborators": [], "references": {},
    }]
    r = client.put("/api/requirements/requirements:plain/clarification",
                   json={"answers": {"acceptance": "a"}})
    assert r.status_code == 400
