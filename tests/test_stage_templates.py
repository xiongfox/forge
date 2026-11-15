"""管理员阶段模板 API：内容字段维护 + 仅内置阶段 + 仅管理员。

单元测试覆盖解析器，本文件直接调用 FastAPI 端点函数（monkeypatch 单例为内存桩），
验证 请求模型 → 管理员鉴权 → 落库 → 列表合并展示 这条完整链路。
"""

import pytest
from starlette.requests import Request

import forge.api.deps as deps
import forge.api.stage_templates as st


class TemplateDB:
    """ForgeDB 的模板相关方法内存替身（其余方法不实现，本测试用不到）。"""

    def __init__(self):
        self.data = {}

    async def get_stage_template(self, stage_id: str):
        return self.data.get(stage_id)

    async def save_stage_template(self, stage_id: str, patch: dict) -> dict:
        existing = self.data.get(stage_id, {})
        merged = dict(existing)
        for k, v in patch.items():
            if v is None:
                merged.pop(k, None)
            elif k == "prompts" and isinstance(v, dict) and isinstance(merged.get("prompts"), dict):
                merged["prompts"] = {**merged["prompts"], **v}
            else:
                merged[k] = v
        merged["stage_id"] = stage_id
        self.data[stage_id] = merged
        return merged

    async def delete_stage_template(self, stage_id: str) -> None:
        self.data.pop(stage_id, None)

    async def list_stage_templates(self) -> list:
        return list(self.data.values())


@pytest.fixture
def wired(monkeypatch, orch):
    db = TemplateDB()
    monkeypatch.setattr(st, "db", db)
    monkeypatch.setattr(st, "orchestrator", orch)
    monkeypatch.setattr(deps, "db", db)   # _require_admin 不依赖 db，但保持其它依赖一致
    return orch, db


def admin_request() -> Request:
    return Request({
        "type": "http", "method": "GET", "path": "/", "headers": [],
        "query_string": b"", "state": {"user": {"id": "users:admin", "role": "admin"}},
    })


def member_request() -> Request:
    return Request({
        "type": "http", "method": "GET", "path": "/", "headers": [],
        "query_string": b"", "state": {"user": {"id": "users:member", "role": "member"}},
    })


async def test_list_templates_shows_builtin_stages(wired):
    orch, _ = wired
    resp = await st.list_stage_templates(admin_request())
    sids = [s["stage_id"] for s in resp["stages"]]
    # 列表与 catalog 顺序一致（stage_order 是排好序的 stage 字典列表）
    assert sids == [s["id"] for s in orch.stage_order]
    # 默认无任何定制
    assert all(not s["customized"] for s in resp["stages"])


async def test_non_admin_rejected(wired):
    with pytest.raises(Exception) as ei:
        await st.list_stage_templates(member_request())
    assert ei.value.status_code == 403


async def test_save_then_list_then_delete(wired):
    orch, _ = wired
    resp = await st.save_stage_template(
        "research",
        st.StageTemplateReq(
            prompts={"main": "定制调研提示词 {requirement_content}"},
            acceptance=["须输出可行性结论"],
            skills=["research-helper"],
        ),
        admin_request(),
    )
    assert resp["success"] is True

    lst = await st.list_stage_templates(admin_request())
    research = next(s for s in lst["stages"] if s["stage_id"] == "research")
    assert research["customized"] is True
    assert research["prompts"][0]["template_prompt"] == "定制调研提示词 {requirement_content}"
    assert research["acceptance"]["template"] == ["须输出可行性结论"]
    assert research["skills"]["template"] == ["research-helper"]
    # 结构字段不得被模板改动：仍取自 catalog
    assert research["name"] == orch.stages["research"].get("name")
    assert research["kind"] == orch.stages["research"].get("kind")

    # 删除恢复默认
    await st.delete_stage_template("research", admin_request())
    lst = await st.list_stage_templates(admin_request())
    research = next(s for s in lst["stages"] if s["stage_id"] == "research")
    assert research["customized"] is False
    assert research["prompts"][0]["template_prompt"] is None


async def test_save_rejects_non_builtin_stage(wired):
    with pytest.raises(Exception) as ei:
        await st.save_stage_template(
            "not_a_stage", st.StageTemplateReq(prompts={"main": "x"}), admin_request())
    assert ei.value.status_code == 400


async def test_save_rejects_non_admin(wired):
    with pytest.raises(Exception) as ei:
        await st.save_stage_template(
            "research", st.StageTemplateReq(prompts={"main": "x"}), member_request())
    assert ei.value.status_code == 403


async def test_empty_save_rejected(wired):
    with pytest.raises(Exception) as ei:
        await st.save_stage_template(
            "research", st.StageTemplateReq(), admin_request())
    assert ei.value.status_code == 400


async def test_prompt_items_expose_role_and_placeholders(wired):
    """提示词管理要能看清「这条挂在哪个子阶段」以及「这里能用哪些占位符」。"""
    resp = await st.list_stage_templates(admin_request())
    by_id = {s["stage_id"]: s for s in resp["stages"]}

    # doc 阶段：单条主提示词，没有角色；至少能用需求正文
    research = by_id["research"]
    assert research["prompts"][0]["key"] == "main"
    assert research["prompts"][0]["role"] is None
    assert "{requirement_content}" in {p["token"] for p in research["placeholders"]}

    # multi_doc 阶段：每条提示词都锚定一个子阶段角色，且给出 inputs / phase 占位符
    design = by_id["design"]
    roles = [p["role"] for p in design["prompts"]]
    assert roles and all(roles), "多角色文档的每条提示词都要带角色锚点"
    assert [p["key"] for p in design["prompts"]] == roles
    tokens = {p["token"] for p in design["placeholders"]}
    assert any(t.startswith("{inputs.") for t in tokens), tokens
    assert any(t.startswith("{phase.") for t in tokens), tokens

    # 评审阶段额外有代码变更占位符（其它阶段没有）
    assert "{code_changes}" in {p["token"] for p in by_id["review"]["placeholders"]}
    assert "{code_changes}" not in {p["token"] for p in by_id["plan"]["placeholders"]}


async def test_roles_removed_from_templates(wired):
    """关联角色已下线：不再出现在模板视图里（角色由 sdlc.yaml 决定，不进新需求模板）。"""
    resp = await st.list_stage_templates(admin_request())
    assert all("roles" not in s for s in resp["stages"])
    # 只发 roles 等于没有可保存字段 → 400（不会被静默写回）
    with pytest.raises(Exception) as ei:
        await st.save_stage_template(
            "research", st.StageTemplateReq(**{"roles": ["requirement_researcher"]}), admin_request())
    assert ei.value.status_code == 400


async def test_prompt_item_carries_health_warning(wired):
    """模板漏掉系统注入占位符时，列表接口当场给出 degraded 提示（不用等跑一次才发现）。"""
    await st.save_stage_template(
        "research",
        st.StageTemplateReq(prompts={"main": "只写需求：{requirement_content}"}),
        admin_request(),
    )
    lst = await st.list_stage_templates(admin_request())
    research = next(s for s in lst["stages"] if s["stage_id"] == "research")
    h = research["prompts"][0]["health"]
    assert h["degraded"] is True
    assert "multi_codebase_guidance" in h["missing_placeholders"]
