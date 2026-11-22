"""角色人格管理：服务层 + 路由级集成测试。

覆盖：人格写回保留注释 / 两种 YAML 格式 / 幂等 / 三级优先级 / 幽灵角色回落 /
管理员权限（member 403）/ 写回后热重载联动。

关键隔离：PUT 会真实写 agents.yaml——测试一律 monkeypatch 到临时副本，
绝不碰仓库里的 config/agents.yaml。
"""

import shutil
import sys
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from forge import doc_roles, role_service
from forge.doc_roles import DEFAULT_DOC_ROLE, resolve_persona
from forge.role_service import list_roles, update_role_prompt

ROOT = Path(__file__).resolve().parents[1]
AGENTS = ROOT / "config" / "agents.yaml"
TOKEN = "test-token"
MEMBER_TOKEN = "member-token"
ADMIN = {"id": "users:admin", "username": "admin", "role": "admin", "disabled": False}
MEMBER = {"id": "users:m", "username": "member", "role": "member", "disabled": False}


# ---------------------------------------------------------------------------
# 服务层：人格写回（保留注释 / 格式 / 幂等）
# ---------------------------------------------------------------------------
@pytest.fixture
def agents_copy(tmp_path):
    p = tmp_path / "agents.yaml"
    shutil.copy(AGENTS, p)
    return p


def test_update_literal_block_keeps_comments(agents_copy):
    r = update_role_prompt("general_doc_writer", "新人格第一行\n第二行", agents_copy)
    assert r["changed"] is True
    cfg = yaml.safe_load(agents_copy.read_text(encoding="utf-8"))
    assert cfg["general_doc_writer"]["system_prompt"].strip() == "新人格第一行\n第二行"
    # 注释与其它角色不受影响
    text = agents_copy.read_text(encoding="utf-8")
    assert "# forge · 角色注册表" in text
    assert cfg["product_designer"]["system_prompt"].startswith("你是一位专业的产品设计师")


def test_update_quoted_scalar(agents_copy):
    update_role_prompt("requirement_researcher", "调研人格 v2", agents_copy)
    cfg = yaml.safe_load(agents_copy.read_text(encoding="utf-8"))
    assert cfg["requirement_researcher"]["system_prompt"].strip() == "调研人格 v2"


def test_update_is_idempotent(agents_copy):
    update_role_prompt("general_doc_writer", "同样人格", agents_copy)
    snap = agents_copy.read_text(encoding="utf-8")
    r2 = update_role_prompt("general_doc_writer", "同样人格", agents_copy)
    assert r2["changed"] is False
    assert agents_copy.read_text(encoding="utf-8") == snap


def test_update_unknown_role_raises(agents_copy):
    with pytest.raises(KeyError):
        update_role_prompt("ghost_role", "x", agents_copy)


def test_list_roles_shape():
    roles = list_roles()
    assert any(r["name"] == "requirement_researcher" for r in roles)
    researcher = next(r for r in roles if r["name"] == "requirement_researcher")
    assert "research" in researcher["used_by_stages"]  # 内置阶段引用统计
    assert researcher["builtin"] is True


def test_no_orphan_builtin_role():
    """每个内置角色要么被某阶段引用，要么是显式兜底，不留无人使用的孤儿人格。"""
    roles = list_roles()
    FALLBACKS = {"general_doc_writer", "dev_engineer"}  # dev_engineer 由 shell 阶段按 id 取，非 roles 字段
    orphans = [r["name"] for r in roles
               if not r["used_by_stages"] and r["name"] not in FALLBACKS]
    assert not orphans, f"孤儿角色（无任何内置阶段引用）: {orphans}"
    assert "code_reviewer" not in {r["name"] for r in roles}, "已废弃的 code_reviewer 不应复活"


def test_personas_do_not_promise_unsupported_runtime():
    """人格不得承诺宿主运行态不具备的能力（自研 runner 无 tool_call 回灌循环）。

    test_executor_webview 曾写「运行在 while True 守护循环 / 无时长次数限制」，
    而自研 runner 是单次 LLM 调用、无工具回灌 —— 属于空承诺，会诱导模型编造执行记录。
    """
    FORBIDDEN = ["while True", "没有任何执行时长", "无限资源", "零容忍", "<tool_call>"]
    for r in list_roles():
        bad = [x for x in FORBIDDEN if x in r["system_prompt"]]
        assert not bad, f"角色 {r['name']} 的人格含不支持的运行时承诺: {bad}"


def test_test_architect_has_no_hardcoded_business_data():
    """通用人格不得固化特定业务的商品 / 账号 / 测试数据。"""
    r = next(r for r in list_roles() if r["name"] == "test_architect")
    sp = r["system_prompt"]
    for bad in ["吕止痒", "韭菜猪肉", "testuser@example.com", "8801042718159"]:
        assert bad not in sp, f"test_architect 残留硬编码业务数据: {bad}"
    assert "以输入材料中注入的内容为准" in sp, "应显式声明数据来源纪律"


# ---------------------------------------------------------------------------
# 三级优先级（唯一判据源）
# ---------------------------------------------------------------------------
def test_resolve_persona_override_wins():
    cfg = yaml.safe_load(AGENTS.read_text(encoding="utf-8"))
    agent, override = resolve_persona(
        {"roles": ["requirement_researcher"], "persona_override": "自定义人格全文"}, cfg)
    assert agent == "requirement_researcher" and override == "自定义人格全文"


def test_resolve_persona_builtin_role_uses_registry():
    cfg = yaml.safe_load(AGENTS.read_text(encoding="utf-8"))
    agent, override = resolve_persona({"roles": ["product_designer"]}, cfg)
    assert agent == "product_designer" and override is None  # _system_prompt 按类型取人格


@pytest.mark.parametrize("roles", [[], None, ["ghost_role"], ["dev_engineer"]])
def test_resolve_persona_falls_back_for_no_persona(roles):
    cfg = yaml.safe_load(AGENTS.read_text(encoding="utf-8"))
    agent, override = resolve_persona({"roles": roles}, cfg)
    assert agent == DEFAULT_DOC_ROLE and override is None


# ---------------------------------------------------------------------------
# 路由级集成：权限 + 写回热重载联动
# ---------------------------------------------------------------------------
class _LLMStub:
    def __init__(self, cfg):
        self.config = cfg
        self.reloaded = 0

    def reload_agents(self):
        # 模拟重载：重新从 role_service 当前事实源读
        self.config = role_service.load_roles()
        self.reloaded += 1
        return len(self.config)


class _ApiDB:
    """路由鉴权所需的最小 DB 桩：按 token 返回 admin / member。"""

    async def get_session_user(self, token):
        if token == TOKEN:
            return dict(ADMIN)
        if token == MEMBER_TOKEN:
            return dict(MEMBER)
        return None


@pytest.fixture
def roles_ctx(monkeypatch, tmp_path, agents_copy):
    import forge.server as server
    from forge.api import deps

    # 人格写回指向临时副本（API 端点通过 role_service 模块级路径读写）
    monkeypatch.setattr(role_service, "AGENTS_PATH", agents_copy)
    monkeypatch.setattr(role_service, "SDLC_PATH", ROOT / "config" / "sdlc.yaml")

    config = role_service.load_roles(agents_copy)
    llm = _LLMStub(config)

    class _Orch:
        pass

    orch = _Orch()
    orch.llm = llm

    from tests.conftest import MemoryStore
    orch.state = MemoryStore()
    orch.forge_db = _ApiDB()
    orch.state.forge_db = orch.forge_db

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
    deps._session_cache.clear()

    client = TestClient(server.app)
    yield client, orch, agents_copy
    deps._session_cache.clear()


def test_get_roles_requires_auth(roles_ctx):
    client, _, _ = roles_ctx
    assert client.get("/api/roles").status_code == 401


def test_get_roles_any_logged_in_user(roles_ctx):
    client, _, _ = roles_ctx
    client.headers.update({"Authorization": f"Bearer {MEMBER_TOKEN}"})
    r = client.get("/api/roles")
    assert r.status_code == 200
    names = [x["name"] for x in r.json()["roles"]]
    assert "requirement_researcher" in names


def test_update_prompt_admin_ok_and_reload(roles_ctx):
    client, orch, agents_copy = roles_ctx
    client.headers.update({"Authorization": f"Bearer {TOKEN}"})
    r = client.put("/api/admin/roles/general_doc_writer/prompt",
                   json={"system_prompt": "管理端改的人格"})
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True
    assert orch.llm.reloaded == 1  # 写回后立即热重载
    # 内存与磁盘都已是新人格
    assert orch.llm.config["general_doc_writer"]["system_prompt"].strip() == "管理端改的人格"
    assert yaml.safe_load(agents_copy.read_text(encoding="utf-8"))["general_doc_writer"] \
        ["system_prompt"].strip() == "管理端改的人格"


def test_update_prompt_member_forbidden(roles_ctx):
    client, orch, agents_copy = roles_ctx
    client.headers.update({"Authorization": f"Bearer {MEMBER_TOKEN}"})
    before = agents_copy.read_text(encoding="utf-8")
    r = client.put("/api/admin/roles/general_doc_writer/prompt",
                   json={"system_prompt": "越权改动"})
    assert r.status_code == 403
    assert orch.llm.reloaded == 0
    assert agents_copy.read_text(encoding="utf-8") == before  # 未写盘


def test_update_prompt_rejects_empty(roles_ctx):
    client, _, _ = roles_ctx
    client.headers.update({"Authorization": f"Bearer {TOKEN}"})
    r = client.put("/api/admin/roles/general_doc_writer/prompt",
                   json={"system_prompt": "   "})
    assert r.status_code == 400


def test_update_prompt_unknown_role_404(roles_ctx):
    client, _, _ = roles_ctx
    client.headers.update({"Authorization": f"Bearer {TOKEN}"})
    r = client.put("/api/admin/roles/no_such_role/prompt",
                   json={"system_prompt": "x"})
    assert r.status_code == 404
