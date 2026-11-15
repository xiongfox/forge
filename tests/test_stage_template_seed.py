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
