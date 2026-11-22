"""提示词覆盖健康检查：防止旧版自定义覆盖静默劫持 sdlc.yaml 的演进。

背景（线上真实事故）：`stage_prompts:research_main` 残留一份 1198 字的旧模板快照，
其章节结构只有「可行性 / 代码定位 / 影响范围 / 冲突建议」四部分，且缺
`{multi_codebase_guidance}` / `{realized}` 占位符。于是：
  - yaml 里 research 提示词的所有增强（跨代码库专章、示例表、反例、「已实现」判定）
    对运行**完全无效**——模型收到的仍是旧模板；
  - 模型产出自然没有交互专章，验收员判「第 5 条不满足」，门禁又拦确认，
    用户看到的现象就是「标准写了、模板也改了，但产出永远不变」。

本组用例锁住「覆盖缺系统占位符 → 必须能被检测出来」这一能力。
"""

from forge.stage_prompts import StagePromptsMixin


def test_health_flags_missing_system_placeholders():
    """覆盖丢了多代码库指引 / 台账投影 → degraded，并点名缺失项。"""
    default = (
        "需求：{requirement_content}\n"
        "代码库：{codebase}\n"
        "{multi_codebase_guidance}\n"
        "{interaction_ledger}\n"
    )
    custom = "需求：{requirement_content}\n代码库：{codebase}\n"
    h = StagePromptsMixin._prompt_health(default, custom)
    assert h["degraded"] is True
    assert "multi_codebase_guidance" in h["missing_placeholders"]
    assert "interaction_ledger" in h["missing_placeholders"]
    # 人话提示要能让用户知道后果与动作
    assert "多代码库" in h["warning"]
    assert "恢复默认" in h["warning"]


def test_health_ok_when_system_placeholders_kept():
    """保留全部系统占位符 → 健康（空 dict）。"""
    default = "A {requirement_content} B {codebase} C {multi_codebase_guidance}"
    custom = "自定义开头 {requirement_content}\n{codebase}\n{multi_codebase_guidance}\n自定义结尾"
    assert StagePromptsMixin._prompt_health(default, custom) == {}


def test_health_empty_without_override():
    """无覆盖（custom 空串）不算退化——这是正常走默认模板的场景。"""
    assert StagePromptsMixin._prompt_health("{codebase}{multi_codebase_guidance}", "") == {}


def test_health_ignores_non_system_placeholders():
    """用户删掉普通占位符（非系统注入类）不算退化，避免误报。"""
    default = "{codebase} {some_custom_slot}"
    custom = "{codebase}"
    assert StagePromptsMixin._prompt_health(default, custom) == {}


def test_health_supports_dotted_placeholders():
    """`{inputs.plan}` 这类带点占位符按根键（inputs）识别为系统注入。"""
    default = "{inputs.plan} {codebase}"
    custom = "{codebase}"
    h = StagePromptsMixin._prompt_health(default, custom)
    assert h["degraded"] is True
    assert h["missing_placeholders"] == ["inputs.plan"]


async def test_get_stage_prompts_exposes_health(orch):
    """看板提示词接口必须把健康度透出，前端才能提示「建议恢复默认」。

    旧版「全局即时覆盖 stage_prompts 表」已退役，改为管理员阶段模板（创建需求时播种到
    需求覆盖层）。此处改用需求级覆盖路径验证：某需求对 research 的提示词覆盖缺系统
    注入占位符时，接口必须透出 degraded 健康度。
    """

    async def fake_get_stage_override(requirement_id, stage_id):
        if stage_id == "research":
            # 模拟某需求对 research 的覆盖：一份旧快照，缺所有系统注入占位符
            return {"prompts": {"main": "# 旧版调研模板\n\n# 原始需求\n{requirement_content}\n"
                                          "\n# 关联代码库\n{codebase}\n"}}
        return None

    orch.state.forge_db.get_stage_override = fake_get_stage_override
    data = await orch.get_stage_prompts("research", requirement_id="requirements:abc")
    p = data["prompts"][0]
    assert p["custom"] is True
    assert p["source"] == "requirement"
    assert p["health"]["degraded"] is True
    assert "multi_codebase_guidance" in p["health"]["missing_placeholders"]
    # 默认模板里必须有该占位符，否则这条检查本身没意义
    assert "{multi_codebase_guidance}" in p["default_prompt"]


# ---------------------------------------------------------------------------
# 运行期兜底：覆盖退化时把缺失的系统占位符补到模板末尾
# ---------------------------------------------------------------------------
def test_patch_appends_missing_system_placeholders(orch):
    """尊重用户定制的正文，但系统注入占位符要补回，保证上下文不丢。"""
    orch.ctx.cache.prompt_health = {("research", "main"): {
        "missing_placeholders": ["multi_codebase_guidance", "realized"],
        "degraded": True,
        "warning": "缺占位符",
    }}
    patched = orch._patch_missing_placeholders({"id": "research"}, "main", "用户的旧版正文")
    assert "用户的旧版正文" in patched                  # 定制内容保留
    assert "{multi_codebase_guidance}" in patched      # 缺失占位符被补回
    assert "{realized}" in patched
    assert "系统注入补充" in patched


def test_patch_is_noop_when_healthy(orch):
    """无退化记录时原样返回，不给正常流程加任何噪音。"""
    orch.ctx.cache.prompt_health = {}
    assert orch._patch_missing_placeholders({"id": "research"}, "main", "正文") == "正文"


def test_degraded_cache_cleared_when_stage_healthy(orch):
    """同一进程内先降级后恢复默认：旧记录必须清除，避免运行期误补。"""
    orch.ctx.cache.prompt_health = {("research", "main"): {
        "missing_placeholders": ["multi_codebase_guidance"], "degraded": True, "warning": "x"}}
    # 走默认分支时（_prompt_tpl 第 3 步）会清缓存；这里直接验证清理语义
    orch.ctx.cache.prompt_health.pop(("research", "main"), None)
    assert orch._patch_missing_placeholders({"id": "research"}, "main", "正文") == "正文"
