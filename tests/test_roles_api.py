"""角色注册表：存储语义 / 服务层 / 路由级集成。

M4 之后角色人格的事实源是 `roles` 表，`config/agents.yaml` 只是首启种子 + 导出产物。
因此本文件覆盖的就从「YAML 文本块保留注释地写回」变成了：

- 播种：空表才从种子文件导入；非空不动（否则删掉的角色会复活）
- 版本：真改动才递增，同值保存不虚增（版本要回答「这次产出用的是哪版人格」）
- 引用拦截：内置阶段 / 模板覆盖 / 自定义阶段三个来源任一命中即拒绝删除
- 端点：权限（member 403 / 匿名 401）+ 写库后热生效（sync_roles 真的跑过）

SQL 层契约（参数绑定、注入防护、快照去重）在 `tests/test_db_roles.py`，
这里用 `conftest.FakeRolesDB` 内存替身，不碰 SurrealQL。
"""

import asyncio
import shutil
import sys
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from forge import role_service
from forge.doc_roles import DEFAULT_DOC_ROLE, resolve_persona
from forge.llm_client import LLMClient
from forge.stage_orchestrator import StageOrchestrator
from tests.conftest import FakeRolesDB, MemoryStore

ROOT = Path(__file__).resolve().parents[1]
AGENTS = ROOT / "config" / "agents.yaml"
TOKEN = "test-token"
MEMBER_TOKEN = "member-token"
ADMIN = {"id": "users:admin", "username": "admin", "role": "admin", "disabled": False}
MEMBER = {"id": "users:m", "username": "member", "role": "member", "disabled": False}


@pytest.fixture
def agents_copy(tmp_path):
    p = tmp_path / "agents.yaml"
    shutil.copy(AGENTS, p)
    return p


@pytest.fixture
def db(agents_copy, monkeypatch):
    """已播种的内存角色库（种子来自临时副本，绝不碰仓库里的 agents.yaml）。"""
    monkeypatch.setattr(role_service, "AGENTS_PATH", agents_copy)
    monkeypatch.setattr(role_service, "SDLC_PATH", ROOT / "config" / "sdlc.yaml")
    d = FakeRolesDB()
    asyncio.run(role_service.seed_if_empty(d))
    return d


# ---------------------------------------------------------------------------
# 播种
# ---------------------------------------------------------------------------
def test_seed_imports_every_role_from_file(db, agents_copy):
    seed = role_service.load_roles(agents_copy)
    assert set(db.roles) == set(seed)
    # label / system_prompt / allowed_tools 都得搬过来，否则搬完等于丢配置
    assert db.roles["product_designer"]["system_prompt"].startswith("你是一位专业的产品设计师")
    assert db.roles["general_doc_writer"]["version"] == 1
    assert all(r["builtin"] is True for r in db.roles.values())


def test_seed_is_skipped_when_table_not_empty(db):
    """非空表不再播种：否则管理员删掉的角色会在下次重启时复活，删除变成假的。"""
    db.roles.pop("general_doc_writer")
    before = len(db.roles)
    assert asyncio.run(role_service.seed_if_empty(db)) == 0
    assert "general_doc_writer" not in db.roles
    assert len(db.roles) == before


def test_seed_rejects_illegal_role_id(agents_copy, monkeypatch):
    """非法 id 直接跳过：角色 id 会进提示词文件名与 SurrealQL 记录 id。"""
    bad = ROOT / "config" / "__bad_agents.yaml"
    bad.write_text(yaml.safe_dump({
        "ok_role": {"system_prompt": "x"},
        "Bad-Role": {"system_prompt": "y"},
    }, allow_unicode=True), encoding="utf-8")
    try:
        monkeypatch.setattr(role_service, "AGENTS_PATH", bad)
        d = FakeRolesDB()
        assert asyncio.run(role_service.seed_if_empty(d)) == 1
        assert set(d.roles) == {"ok_role"}
    finally:
        bad.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# 写入口：版本与幂等
# ---------------------------------------------------------------------------
def test_update_prompt_bumps_version(db):
    r = asyncio.run(role_service.update_role_prompt(
        db, "general_doc_writer", "新人格第一行\n第二行", actor="admin"))
    assert r["changed"] is True and r["version"] == 2
    rec = db.roles["general_doc_writer"]
    assert rec["system_prompt"] == "新人格第一行\n第二行"
    assert rec["updated_by"] == "admin"
    # 其它角色不受影响
    assert db.roles["product_designer"]["version"] == 1


def test_update_prompt_same_value_is_noop(db):
    asyncio.run(role_service.update_role_prompt(db, "general_doc_writer", "同样人格"))
    snap = dict(db.roles["general_doc_writer"])
    r2 = asyncio.run(role_service.update_role_prompt(db, "general_doc_writer", "同样人格"))
    assert r2["changed"] is False
    assert db.roles["general_doc_writer"] == snap
    assert db.roles["general_doc_writer"]["version"] == 2  # 没有虚增到 3


def test_update_prompt_rejects_blank(db):
    with pytest.raises(ValueError):
        asyncio.run(role_service.update_role_prompt(db, "general_doc_writer", "   "))


def test_update_prompt_unknown_role_raises(db):
    with pytest.raises(KeyError):
        asyncio.run(role_service.update_role_prompt(db, "ghost_role", "x"))


def test_update_tools_is_safety_field(db):
    """allowed_tools 会拼进 CLI 的 --allowedTools，写入必须走独立入口并归一。"""
    r = asyncio.run(role_service.update_role_tools(
        db, "dev_engineer", ["Bash", " Bash ", "", "Read"], actor="admin"))
    assert r["changed"] is True
    assert db.roles["dev_engineer"]["allowed_tools"] == ["Bash", "Read"]
    # 人格未被工具变更连带改写
    assert db.roles["dev_engineer"]["system_prompt"] == ""


def test_create_role_marks_not_builtin(db):
    asyncio.run(role_service.create_role(
        db, "qa_helper", label="测试助手", system_prompt="你是测试助手"))
    rec = db.roles["qa_helper"]
    assert rec["builtin"] is False and rec["version"] == 1
    assert rec["label"] == "测试助手"


def test_create_role_rejects_duplicate_and_bad_name(db):
    with pytest.raises(ValueError):
        asyncio.run(role_service.create_role(db, "general_doc_writer"))
    with pytest.raises(ValueError):
        asyncio.run(role_service.create_role(db, "Bad Name"))


# ---------------------------------------------------------------------------
# 引用统计与删除拦截（三个来源缺一不可）
# ---------------------------------------------------------------------------
def test_role_usage_includes_builtin_stages(db):
    usage = asyncio.run(role_service.role_usage(db))
    assert "research" in usage["requirement_researcher"]


def test_delete_blocked_by_template_override(db):
    """模板覆盖改了引用，只查 sdlc.yaml 就会漏判 —— 删掉即静默裸跑。"""
    db.templates.append({"stage_id": "plan", "roles": ["product_designer"]})
    with pytest.raises(ValueError) as ei:
        asyncio.run(role_service.delete_role(db, "product_designer"))
    assert "模板:plan" in str(ei.value)
    assert "product_designer" in db.roles


def test_delete_blocked_by_custom_stage(db):
    db.custom_stages.append({"id": "requirement_custom_stages:cs1",
                             "roles": ["test_architect"]})
    with pytest.raises(ValueError) as ei:
        asyncio.run(role_service.delete_role(db, "test_architect"))
    assert "自定义:cs1" in str(ei.value)


def test_delete_allowed_when_unreferenced(db):
    asyncio.run(role_service.create_role(db, "qa_helper", system_prompt="x"))
    r = asyncio.run(role_service.delete_role(db, "qa_helper"))
    assert r["deleted"] is True
    assert "qa_helper" not in db.roles


def test_delete_unknown_role_raises(db):
    with pytest.raises(KeyError):
        asyncio.run(role_service.delete_role(db, "ghost_role"))


# ---------------------------------------------------------------------------
# 运行时注册表与导出
# ---------------------------------------------------------------------------
def test_load_registry_shape_matches_agents_yaml(db):
    reg = asyncio.run(role_service.load_registry(db))
    assert set(reg) == set(db.roles)
    entry = reg["dev_engineer"]
    assert set(entry) >= {"label", "system_prompt", "allowed_tools", "version"}
    # 结构必须与 agents.yaml 顶层同形，LLMClient 才能直接吃
    assert isinstance(entry["allowed_tools"], list)


def test_list_roles_shape(db):
    roles = asyncio.run(role_service.list_roles(db))
    researcher = next(r for r in roles if r["name"] == "requirement_researcher")
    assert "research" in researcher["used_by_stages"]
    assert researcher["builtin"] is True
    assert researcher["version"] == 1
    assert researcher["has_persona"] is True


def test_no_orphan_builtin_role(db):
    """每个内置角色要么被某阶段引用，要么是显式兜底，不留无人使用的孤儿人格。"""
    roles = asyncio.run(role_service.list_roles(db))
    FALLBACKS = {"general_doc_writer", "dev_engineer"}  # dev_engineer 由 shell 阶段按 id 取
    orphans = [r["name"] for r in roles
               if not r["used_by_stages"] and r["name"] not in FALLBACKS]
    assert not orphans, f"孤儿角色（无任何引用）: {orphans}"
    assert "code_reviewer" not in {r["name"] for r in roles}, "已废弃的 code_reviewer 不应复活"


def test_personas_do_not_promise_unsupported_runtime(db):
    """人格不得承诺宿主运行态不具备的能力（自研 runner 无 tool_call 回灌循环）。"""
    FORBIDDEN = ["while True", "没有任何执行时长", "无限资源", "零容忍", "<tool_call>"]
    for r in asyncio.run(role_service.list_roles(db)):
        bad = [x for x in FORBIDDEN if x in r["system_prompt"]]
        assert not bad, f"角色 {r['name']} 的人格含不支持的运行时承诺: {bad}"


def test_test_architect_has_no_hardcoded_business_data(db):
    """通用人格不得固化特定业务的商品 / 账号 / 测试数据。"""
    roles = asyncio.run(role_service.list_roles(db))
    sp = next(r for r in roles if r["name"] == "test_architect")["system_prompt"]
    for bad in ["吕止痒", "韭菜猪肉", "testuser@example.com", "8801042718159"]:
        assert bad not in sp, f"test_architect 残留硬编码业务数据: {bad}"
    assert "以输入材料中注入的内容为准" in sp, "应显式声明数据来源纪律"


def test_export_yaml_roundtrips(db):
    """导出产物必须还能被当种子读回来（否则「导出」等于把注册表弄坏）。"""
    asyncio.run(role_service.update_role_prompt(db, "general_doc_writer", "导出的新人格"))
    out = asyncio.run(role_service.export_yaml(db))
    parsed = yaml.safe_load(out["yaml"])
    assert parsed["general_doc_writer"]["system_prompt"] == "导出的新人格"
    assert set(parsed) == set(db.roles)
    # 带注释的表头是给「直接改文件的人」看的：改文件不生效
    assert "事实源是 roles 表" in out["yaml"]


# ---------------------------------------------------------------------------
# 三级优先级（唯一判据源，仍以 agents.yaml 作为一份合法注册表来源）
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
# 路由级集成：权限 + 写库后热生效
# ---------------------------------------------------------------------------
class _ApiDB(FakeRolesDB):
    """在角色库之上补鉴权：按 token 返回 admin / member。"""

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

    monkeypatch.setattr(role_service, "AGENTS_PATH", agents_copy)
    monkeypatch.setattr(role_service, "SDLC_PATH", ROOT / "config" / "sdlc.yaml")

    db = _ApiDB()
    asyncio.run(role_service.seed_if_empty(db))

    # 真实编排器（`__new__` 装配，与 conftest.make_orchestrator 同法）：
    # 角色装载走真正的 sync_roles，不用桩替代，否则「热生效」这条根本没被测到。
    orch = StageOrchestrator.__new__(StageOrchestrator)
    orch.sdlc_config_path = ROOT / "config" / "sdlc.yaml"
    orch.agents_config = str(agents_copy)
    orch.llm = LLMClient(str(agents_copy))
    orch._roles_from_snapshot = False
    orch.forge_db = db
    orch.state = MemoryStore()
    orch.state.forge_db = db
    orch._load_sdlc()

    for name, mod in list(sys.modules.items()):
        if not name.startswith("forge.api"):
            continue
        if hasattr(mod, "state"):
            mod.state = orch.state
        if hasattr(mod, "db"):
            mod.db = db
        if hasattr(mod, "orchestrator"):
            mod.orchestrator = orch
    server.state = orch.state
    server.db = db
    server.orchestrator = orch
    deps._session_cache.clear()

    client = TestClient(server.app)
    yield client, orch, db, agents_copy
    deps._session_cache.clear()


def test_get_roles_requires_auth(roles_ctx):
    client = roles_ctx[0]
    assert client.get("/api/roles").status_code == 401


def test_get_roles_any_logged_in_user(roles_ctx):
    client = roles_ctx[0]
    client.headers.update({"Authorization": f"Bearer {MEMBER_TOKEN}"})
    r = client.get("/api/roles")
    assert r.status_code == 200
    names = [x["name"] for x in r.json()["roles"]]
    assert "requirement_researcher" in names


def test_update_prompt_admin_writes_db_and_hot_reloads(roles_ctx):
    client, orch, db, agents_copy = roles_ctx
    client.headers.update({"Authorization": f"Bearer {TOKEN}"})
    r = client.put("/api/admin/roles/general_doc_writer/prompt",
                   json={"system_prompt": "管理端改的人格"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True and body["changed"] is True and body["version"] == 2
    # ① 落到库里
    assert db.roles["general_doc_writer"]["system_prompt"] == "管理端改的人格"
    # ② 内存那份同步换了（下一次运行立即生效，无需重启）
    assert orch.llm.config["general_doc_writer"]["system_prompt"] == "管理端改的人格"
    # ③ 种子文件**不该**被写：它已降级为导出产物，隐式写盘会让文件与库悄悄分叉
    assert yaml.safe_load(agents_copy.read_text(encoding="utf-8"))[
        "general_doc_writer"]["system_prompt"] != "管理端改的人格"


def test_update_prompt_member_forbidden(roles_ctx):
    client, _, db, _ = roles_ctx
    client.headers.update({"Authorization": f"Bearer {MEMBER_TOKEN}"})
    r = client.put("/api/admin/roles/general_doc_writer/prompt",
                   json={"system_prompt": "越权改动"})
    assert r.status_code == 403
    assert db.roles["general_doc_writer"]["version"] == 1


def test_update_prompt_rejects_empty(roles_ctx):
    client = roles_ctx[0]
    client.headers.update({"Authorization": f"Bearer {TOKEN}"})
    r = client.put("/api/admin/roles/general_doc_writer/prompt",
                   json={"system_prompt": "   "})
    assert r.status_code == 400


def test_update_prompt_unknown_role_404(roles_ctx):
    client = roles_ctx[0]
    client.headers.update({"Authorization": f"Bearer {TOKEN}"})
    r = client.put("/api/admin/roles/no_such_role/prompt",
                   json={"system_prompt": "x"})
    assert r.status_code == 404


def test_update_tools_endpoint(roles_ctx):
    client, orch, db, _ = roles_ctx
    client.headers.update({"Authorization": f"Bearer {TOKEN}"})
    r = client.put("/api/admin/roles/dev_engineer/tools",
                   json={"allowed_tools": ["Bash", "Read"]})
    assert r.status_code == 200, r.text
    assert db.roles["dev_engineer"]["allowed_tools"] == ["Bash", "Read"]
    assert orch.llm.config["dev_engineer"]["allowed_tools"] == ["Bash", "Read"]


def test_delete_referenced_role_returns_409(roles_ctx):
    client, _, db, _ = roles_ctx
    client.headers.update({"Authorization": f"Bearer {TOKEN}"})
    r = client.delete("/api/admin/roles/product_designer")
    assert r.status_code == 409
    assert "product_designer" in db.roles


def test_create_then_delete_role(roles_ctx):
    client, orch, db, _ = roles_ctx
    client.headers.update({"Authorization": f"Bearer {TOKEN}"})
    r = client.post("/api/admin/roles",
                    json={"name": "qa_helper", "label": "测试助手",
                          "system_prompt": "你是测试助手"})
    assert r.status_code == 200, r.text
    assert "qa_helper" in orch.llm.config
    r2 = client.delete("/api/admin/roles/qa_helper")
    assert r2.status_code == 200, r2.text
    assert "qa_helper" not in db.roles and "qa_helper" not in orch.llm.config


def test_create_duplicate_role_returns_400(roles_ctx):
    client = roles_ctx[0]
    client.headers.update({"Authorization": f"Bearer {TOKEN}"})
    r = client.post("/api/admin/roles", json={"name": "general_doc_writer"})
    assert r.status_code == 400


def test_export_endpoint(roles_ctx):
    client = roles_ctx[0]
    client.headers.update({"Authorization": f"Bearer {TOKEN}"})
    r = client.get("/api/admin/roles/export")
    assert r.status_code == 200
    assert "general_doc_writer" in yaml.safe_load(r.json()["yaml"])


def test_export_requires_admin(roles_ctx):
    client = roles_ctx[0]
    client.headers.update({"Authorization": f"Bearer {MEMBER_TOKEN}"})
    assert client.get("/api/admin/roles/export").status_code == 403
