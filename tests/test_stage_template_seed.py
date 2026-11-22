"""创建需求时播种阶段模板：仅写入与默认不同的内容字段，仅影响新需求。"""

import pytest

import forge.api.requirements as reqmod


class SeedDB:
    """ForgeDB 的内存替身（仅实现播种路径用到的方法）。"""

    def __init__(self, templates=None):
        self.templates = {t["stage_id"]: t for t in (templates or [])}
        self.overrides = {}

    async def list_stage_templates(self):
        return list(self.templates.values())

    async def save_stage_override(self, mid, sid, patch):
        self.overrides[(mid, sid)] = patch
        return patch

    async def get_stage_override(self, mid, sid):
        return self.overrides.get((mid, sid))


@pytest.fixture
def seeded_env(monkeypatch, orch):
    db = SeedDB()
    monkeypatch.setattr(reqmod, "db", db)
    monkeypatch.setattr(reqmod, "orchestrator", orch)
    return orch, db


def test_diff_only_captures_changes(seeded_env):
    orch, _ = seeded_env
    stage = orch.stages["research"]
    # 模板与默认完全一致 -> 空 patch（不应凭空生成覆盖）
    assert reqmod._diff_template_vs_catalog(stage, {"stage_id": "research"}) == {}
    # 只改 prompts 的 main
    diff = reqmod._diff_template_vs_catalog(
        stage, {"stage_id": "research", "prompts": {"main": "定制 {requirement_content}"}})
    assert diff == {"prompts": {"main": "定制 {requirement_content}"}}
    # 改 acceptance + skills
    diff2 = reqmod._diff_template_vs_catalog(
        stage, {"stage_id": "research", "acceptance": ["a", "b"], "skills": ["x"]})
    assert diff2["acceptance"] == ["a", "b"]
    assert diff2["skills"] == ["x"]
    # 与默认相同的 acceptance 不应出现在 patch 里
    assert "acceptance" not in reqmod._diff_template_vs_catalog(
        stage, {"stage_id": "research", "acceptance": list(stage.get("acceptance", []) or [])})


async def test_seed_writes_only_diff_and_only_existing_templates(seeded_env):
    orch, db = seeded_env
    db.templates["research"] = {
        "stage_id": "research", "prompts": {"main": "定制 {requirement_content}"}}
    await reqmod._seed_stage_templates("requirements:new")
    # 只有被模板化的 research 被播种，且只有 prompts 差异
    assert ("requirements:new", "research") in db.overrides
    assert db.overrides[("requirements:new", "research")] == {
        "prompts": {"main": "定制 {requirement_content}"}}
    # 其它内置阶段无覆盖
    for sid in orch.stages:
        if sid != "research":
            assert ("requirements:new", sid) not in db.overrides


async def test_seed_no_templates_is_noop(seeded_env):
    _, db = seeded_env
    await reqmod._seed_stage_templates("requirements:new")
    assert db.overrides == {}


async def test_exec_fields_seed_only_on_diff(seeded_env):
    """执行配置播种：与阶段默认不同才写入；空模板值（未设置）不播种；与默认一致不播种。"""
    orch, db = seeded_env
    stage = orch.stages["research"]
    cat_roles = list(stage.get("roles") or [])

    # 全部与默认一致 → 空 patch
    tpl_same = {"stage_id": "research",
                "roles": list(cat_roles) or [],
                "execution_mode": reqmod._default_exec_mode(stage),
                "provider": stage.get("provider") or "",
                "model": stage.get("model") or ""}
    if not cat_roles:
        tpl_same["roles"] = []
    assert reqmod._diff_template_vs_catalog(stage, tpl_same) == {}

    # 角色不同 → 播种 roles；空 roles 模板值 → 不播种
    if cat_roles:
        diff = reqmod._diff_template_vs_catalog(
            stage, {"stage_id": "research", "roles": ["general_doc_writer"]})
        assert diff == {"roles": ["general_doc_writer"]}
    assert "roles" not in reqmod._diff_template_vs_catalog(
        stage, {"stage_id": "research", "roles": []})

    # 模型 / 执行模式不同 → 播种
    diff2 = reqmod._diff_template_vs_catalog(
        stage, {"stage_id": "research", "model": "other-model",
                "execution_mode": "shell", "shell_cli": "claude"})
    assert diff2["model"] == "other-model"
    assert diff2["execution_mode"] == "shell"
    assert diff2["shell_cli"] == "claude"
    # shell_model 已从模板层撤掉，即便模板残留旧值也不播种
    assert "shell_model" not in reqmod._diff_template_vs_catalog(
        stage, {"stage_id": "research", "shell_model": "deepseek-v4-pro"})

    # 反思验收方案：与阶段 acceptance_llm 声明比对；差异写 reviewer_* 覆盖键
    # research 未声明 acceptance_llm（默认空串），设值即差异 → 播种
    diff3 = reqmod._diff_template_vs_catalog(
        stage, {"stage_id": "research", "reviewer_provider": "vllm",
                "reviewer_model": "chat-nothink",
                "reviewer_execution_mode": "self"})
    assert diff3["reviewer_provider"] == "vllm"
    assert diff3["reviewer_model"] == "chat-nothink"
    assert diff3["reviewer_execution_mode"] == "self"
    # 空模板值 = 未设置，不播种
    assert "reviewer_model" not in reqmod._diff_template_vs_catalog(
        stage, {"stage_id": "research", "reviewer_model": ""})


def test_phase_roles_seed_only_on_diff(seeded_env):
    """子阶段角色绑定播种：仅与 catalog phases 声明不同的绑定才写入覆盖层。"""
    orch, _ = seeded_env
    stage = orch.stages["design"]  # multi_doc，3 个子阶段
    cat_map = {ph["role"]: str(ph.get("agent") or ph["role"])
               for ph in stage["phases"]}

    # 与默认全部一致 → 不播种
    tpl_same = {"stage_id": "design", "phase_roles": dict(cat_map)}
    assert "phase_roles" not in reqmod._diff_template_vs_catalog(stage, tpl_same)

    # 换一个子阶段的人设 → 只播种该键
    first_role = stage["phases"][0]["role"]
    new_role = "general_doc_writer" if cat_map[first_role] != "general_doc_writer" else "product_designer"
    diff = reqmod._diff_template_vs_catalog(
        stage, {"stage_id": "design",
                "phase_roles": {**cat_map, first_role: new_role}})
    assert diff["phase_roles"] == {first_role: new_role}

    # 空绑定 / doc 阶段（research 无 phases）不播种
    assert "phase_roles" not in reqmod._diff_template_vs_catalog(
        stage, {"stage_id": "design", "phase_roles": {}})
    assert "phase_roles" not in reqmod._diff_template_vs_catalog(
        orch.stages["research"],
        {"stage_id": "research", "phase_roles": {"main": "product_designer"}})


async def test_seed_exec_fields_writes_override(seeded_env):
    """端到端播种：模板执行配置写入新需求覆盖层（运行侧经覆盖层生效）。"""
    orch, db = seeded_env
    stage = orch.stages["research"]
    cat_roles = list(stage.get("roles") or [])
    new_roles = ["general_doc_writer"] if cat_roles != ["general_doc_writer"] else ["product_designer"]
    db.templates["research"] = {
        "stage_id": "research",
        "roles": new_roles,
        "provider": "vllm",
        "model": "chat",
    }
    # vllm/chat 与 research 默认一致时不会播种该字段——先确认默认，构造必然差异
    if (stage.get("provider") or "") == "vllm" and (stage.get("model") or "") == "chat":
        db.templates["research"]["model"] = "other-model"
    await reqmod._seed_stage_templates("requirements:new")
    ov = db.overrides.get(("requirements:new", "research"))
    assert ov is not None
    assert ov["roles"] == new_roles
    assert ov["model"] == "other-model"
