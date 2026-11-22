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


async def test_exec_config_save_and_list(wired):
    """执行配置（绑定角色 / 执行器 / 模型）纳入模板：保存 → 列表展示 → 清除。

    语义：设值写入；显式 null = 清除模板覆盖（回落 sdlc 默认）；未传 = 不动。
    """
    orch, db = wired
    # 合法角色 + 执行器 + 模型（research 默认角色是 requirement_researcher，
    # 换一个不同角色才能体现「已定制」）
    await st.save_stage_template(
        "research",
        st.StageTemplateReq(**{
            "roles": ["general_doc_writer"],
            "execution_mode": "self",
            "provider": "vllm",
            "model": "chat",
        }),
        admin_request(),
    )
    resp = await st.list_stage_templates(admin_request())
    research = next(s for s in resp["stages"] if s["stage_id"] == "research")
    ex = research["exec"]
    assert ex["roles"]["template"] == ["general_doc_writer"]
    assert ex["roles"]["customized"] is True
    assert ex["execution_mode"]["template"] == "self"
    assert ex["provider"]["template"] == "vllm"
    # 反思验收方案：与执行配置解耦，独立保存与展示
    assert ex["reviewer_provider"]["template"] is None
    assert "shell_model" not in ex, "CLI 内建模型已从模板层撤掉"
    assert research["customized"] is True

    # 显式 null 清除：只清 provider，其它保留
    await st.save_stage_template(
        "research", st.StageTemplateReq(**{"provider": None}), admin_request())
    rec = db.data["research"]
    assert "provider" not in rec
    assert rec["model"] == "chat"
    assert rec["roles"] == ["general_doc_writer"]

    # 空串 / 空列表同样规范化为清除
    await st.save_stage_template(
        "research", st.StageTemplateReq(**{"model": "", "roles": []}), admin_request())
    rec = db.data["research"]
    assert "model" not in rec and "roles" not in rec
    assert rec["execution_mode"] == "self"


async def test_exec_config_validation(wired):
    """写入即合法：未知角色 / 非法执行模式 / 未注册供应商 → 400，不落库。
    反思验收方案沿用同一套校验口径（执行模式枚举 / CLI 白名单 / 供应商注册）。"""
    for body, needle in (
        ({"roles": ["ghost_role"]}, "未知角色"),
        ({"execution_mode": "weird"}, "self / shell"),
        ({"provider": "no_such_provider"}, "未知供应商"),
        ({"reviewer_execution_mode": "weird"}, "reviewer_execution_mode 仅支持"),
        ({"reviewer_shell_cli": "no_such_cli"}, "不在 CLI 白名单"),
        ({"reviewer_provider": "no_such_provider"}, "未知供应商"),
    ):
        with pytest.raises(Exception) as ei:
            await st.save_stage_template(
                "research", st.StageTemplateReq(**body), admin_request())
        assert ei.value.status_code == 400
        assert needle in ei.value.detail


async def test_exec_config_view_defaults(wired):
    """列表视图给出阶段默认执行配置（供前端「默认：X」展示与 diff 比对）。"""
    orch, _ = wired
    resp = await st.list_stage_templates(admin_request())
    by_id = {s["stage_id"]: s for s in resp["stages"]}
    for sid, view in by_id.items():
        ex = view["exec"]
        stage = orch.stages[sid]
        assert ex["roles"]["default"] == list(stage.get("roles") or [])
        # 模板为空时 customized=False（不误标已定制）
        assert all(not v["customized"] for v in ex.values())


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


async def test_phase_roles_save_and_view(wired):
    """子阶段角色绑定（multi_doc）：保存 → 视图 → 清除；doc 阶段视图为 None。"""
    orch, db = wired
    # design 是 multi_doc：code_analyst → product_designer（合法注册角色）
    await st.save_stage_template(
        "design",
        st.StageTemplateReq(**{"phase_roles": {"code_analyst": "product_designer"}}),
        admin_request(),
    )
    resp = await st.list_stage_templates(admin_request())
    design = next(s for s in resp["stages"] if s["stage_id"] == "design")
    pr = design["phase_roles"]
    assert pr is not None and "code_analyst" in pr
    assert pr["code_analyst"]["default"] == "code_analyst"
    assert pr["code_analyst"]["template"] == "product_designer"
    assert pr["code_analyst"]["customized"] is True
    # 未绑定的子阶段 template=None
    assert pr["system_architect"]["template"] is None
    assert design["customized"] is True
    # doc 阶段（research）视图为 None
    research = next(s for s in resp["stages"] if s["stage_id"] == "research")
    assert research["phase_roles"] is None

    # 显式 null 清除全部绑定
    await st.save_stage_template(
        "design", st.StageTemplateReq(**{"phase_roles": None}), admin_request())
    assert "phase_roles" not in db.data["design"]


async def test_phase_roles_validation(wired):
    """子阶段绑定写入即合法：未知子阶段 key / 未知角色 / doc 阶段误用 → 400。"""
    _, db = wired
    for body, needle in (
        ({"phase_roles": {"ghost_phase": "product_designer"}}, "未知子阶段"),
        ({"phase_roles": {"code_analyst": "ghost_role"}}, "未知角色"),
    ):
        with pytest.raises(Exception) as ei:
            await st.save_stage_template(
                "design", st.StageTemplateReq(**body), admin_request())
        assert ei.value.status_code == 400
        assert needle in ei.value.detail
    # 空 map 规范化为显式 null = 清除全部绑定（合法，与 model="" 同口径）
    await st.save_stage_template(
        "design", st.StageTemplateReq(**{"phase_roles": {}}), admin_request())
    assert "phase_roles" not in db.data["design"]
    # research 是 doc 阶段：不支持子阶段绑定
    with pytest.raises(Exception) as ei:
        await st.save_stage_template(
            "research",
            st.StageTemplateReq(**{"phase_roles": {"main": "product_designer"}}),
            admin_request(),
        )
    assert ei.value.status_code == 400
    assert "没有子阶段" in ei.value.detail
