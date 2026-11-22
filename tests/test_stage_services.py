"""组合式服务的独立测试：不构造编排器、不连 DB / LLM。

这些用例是「去 Mixin」的**收益凭证**：此前同样的分支要靠
`class _Runner(StageConfigMixin, StagePipelineMixin)` + mock db + `asyncio.run` 间接断言，
或干脆没有覆盖。现在每个服务只要给它那几个构造依赖就能精确验证。

覆盖重点（都是历史上出过事或最容易静默出错的地方）：
- 台账参与模式的**唯一判定点** `ConfigService.ledger_mode` 的五层优先级；
- 有效管道的「未声明即无上游」与「停用阶段透明跳过」；
- 提示词覆盖退化的检测与「覆盖优先级链」；
- 确认门的「上游阻塞 vs 本阶段门禁」文案分流。
"""

import asyncio
from pathlib import Path

import pytest

from forge.config_service import ConfigService
from forge.gate_service import GateService, UpstreamPendingError
from forge.pipeline_service import PipelineService
from forge.prompts_service import PromptsService, prompt_health_of
from forge.stage_config import (
    LEDGER_MODE_CONSUME,
    LEDGER_MODE_OFF,
    LEDGER_MODE_REQUIRE,
)
from forge.stage_context import ConfigCache

ROOT = Path(__file__).resolve().parents[1]
SDLC = ROOT / "config" / "sdlc.yaml"


# ---------------------------------------------------------------------------
# ConfigService
# ---------------------------------------------------------------------------

def _cfg(**ledger):
    svc = ConfigService(SDLC)
    svc.ledger_config = {"enabled": True, **ledger}
    return svc


def test_ledger_mode_off_when_globally_disabled():
    """全局关 = 所有阶段恒 off，阶段无从配置（避免「阶段开了也没数据」的错觉）。"""
    svc = _cfg()
    svc.ledger_config = {"enabled": False}
    assert svc.ledger_mode("plan", {"ledger_mode": "require"}) == LEDGER_MODE_OFF


def test_ledger_mode_stage_declaration_wins():
    svc = _cfg()
    assert svc.ledger_mode("plan", {"ledger_mode": "off"}) == LEDGER_MODE_OFF
    assert svc.ledger_mode("plan", {"ledger_mode": "require"}) == LEDGER_MODE_REQUIRE


def test_ledger_mode_legacy_bool_still_works():
    """旧字段 require_ledger_confirmed：true→require / false→consume。"""
    svc = _cfg()
    assert svc.ledger_mode("x", {"require_ledger_confirmed": True}) == LEDGER_MODE_REQUIRE
    assert svc.ledger_mode("x", {"require_ledger_confirmed": False}) == LEDGER_MODE_CONSUME


def test_ledger_mode_consumer_whitelist_then_default_consume():
    svc = _cfg(consumers=["plan"])
    assert svc.ledger_mode("plan", {}) == LEDGER_MODE_REQUIRE
    assert svc.ledger_mode("build", {}) == LEDGER_MODE_CONSUME


def test_ledger_mode_ignores_illegal_declaration():
    """非法值不静默生效——回落下一层，否则「我明明写错了却没报」会很难查。"""
    svc = _cfg()
    assert svc.ledger_mode("x", {"ledger_mode": "always"}) == LEDGER_MODE_CONSUME


def test_acceptance_llm_bad_data_falls_back_to_empty():
    """阶段定义是数据：坏数据只回落，不抛错炸掉整条流水线。"""
    svc = ConfigService(SDLC)
    assert svc.acceptance_llm({"acceptance_llm": "not-a-dict"})["execution_mode"] == ""
    assert svc.acceptance_llm({"acceptance_llm": {"execution_mode": "bogus"}})["execution_mode"] == ""


def test_reflection_policy_normalizes_out_of_range():
    svc = ConfigService(SDLC)
    p = svc.reflection_policy("x", {"reflection_policy": {"auto_fix": "sometimes", "max_auto_fix": -3}})
    assert p["auto_fix"] == "on_format"
    assert p["max_auto_fix"] == 1


def test_get_stage_falls_back_to_custom_cache():
    """自定义阶段注册后，同步 get_stage 必须认识它（否则门禁恒走默认策略）。"""
    cache = {}
    svc = ConfigService(SDLC, custom_stages=lambda: cache)
    cache["my_stage"] = {"id": "my_stage", "name": "自定义"}
    assert svc.get_stage("my_stage")["name"] == "自定义"
    with pytest.raises(KeyError):
        svc.get_stage("nope")


# ---------------------------------------------------------------------------
# PipelineService
# ---------------------------------------------------------------------------

class _FakeDB:
    def __init__(self, overrides=None, custom=None):
        self.overrides = overrides or {}
        self.custom = custom or []

    async def list_stage_overrides(self, requirement_id):
        return self.overrides

    async def list_custom_stages(self, requirement_id):
        return list(self.custom)

    async def list_all_custom_stages(self):
        return list(self.custom)


def _pipe(overrides=None, custom=None, config=None, cache=None):
    cfg = config or ConfigService(SDLC)
    return PipelineService(cfg, db=_FakeDB(overrides, custom), cache=cache or ConfigCache())


def test_effective_pipeline_declared_needs_only():
    """依赖只认显式 needs：没连线就是独立节点（可单独跑），不继承任何隐含前序。"""
    svc = _pipe()
    eff = asyncio.run(svc.effective_pipeline("req:1"))
    assert eff["stages"]["design"]["input_doc_types"] == []
    assert eff["derived"] is True


def test_effective_pipeline_keeps_needs_before_only():
    """只允许指向前序：指后序 / 指自己的边被静默收敛（顺序即拓扑序）。"""
    svc = _pipe(overrides={"design": {"needs": ["plan", "build", "design"]}})
    eff = asyncio.run(svc.effective_pipeline("req:1"))
    assert eff["stages"]["design"]["input_doc_types"] == ["plan"]


def test_effective_pipeline_disabled_stage_is_skipped():
    svc = _pipe(overrides={"research": {"enabled": False}})
    eff = asyncio.run(svc.effective_pipeline("req:1"))
    assert "research" not in eff["stages"]
    assert "research" in eff["disabled"]


def test_custom_stage_registered_into_shared_cache():
    """管道注册的自定义阶段必须落进 ConfigCache——ConfigService.get_stage 读的是同一份。"""
    cache = ConfigCache()
    cfg = ConfigService(SDLC, custom_stages=lambda: cache.custom_stages or {})
    svc = PipelineService(cfg, db=_FakeDB(custom=[{"id": "x_stage", "name": "自定义", "kind": "doc"}]),
                          cache=cache)
    asyncio.run(svc.effective_pipeline("req:1"))
    assert "x_stage" in cfg.get_stage("x_stage")["id"]
    assert "x_stage" in svc.known_stage_ids()


def test_pipeline_health_reports_unknown_upstream():
    """声明指向不存在的阶段会被静默收敛，但工作台必须点出来（否则「连了线不生效」）。"""
    svc = _pipe(overrides={"design": {"needs": ["ghost"]}})
    eff = asyncio.run(svc.effective_pipeline("req:1"))
    health = svc.pipeline_health(eff, eff["overrides"])
    assert health["ok"] is False
    assert any(i["code"] == "unknown_upstream" for i in health["issues"])


def test_pipeline_health_empty_when_not_configured():
    svc = _pipe()
    eff = asyncio.run(svc.effective_pipeline("req:1"))
    assert svc.pipeline_health(eff, eff["overrides"])["ok"] is True


def test_validate_custom_stage_rejects_reserved_id():
    svc = _pipe()
    ok, err, _ = svc.validate_custom_stage({"id": "interaction_ledger", "name": "x",
                                            "acceptance": ["a"]}, "req:1")
    assert ok is False and "内置阶段冲突" in err


# ---------------------------------------------------------------------------
# PromptsService
# ---------------------------------------------------------------------------

class _OverrideDB:
    def __init__(self, override=None):
        self.override = override

    async def get_stage_override(self, requirement_id, stage_id):
        return self.override


STAGE = {
    "id": "plan", "name": "规划", "kind": "doc",
    "prompt": "正文 {requirement_content} {multi_codebase_guidance}",
    "acceptance": ["a1"], "skills": ["s1"],
}


def test_prompt_health_detects_missing_system_placeholder():
    h = prompt_health_of(STAGE["prompt"], "正文 {requirement_content}")
    assert h["degraded"] is True
    assert h["missing_placeholders"] == ["multi_codebase_guidance"]


def test_prompt_health_ignores_user_added_placeholders():
    """用户新增占位符不算退化——只看「默认有、覆盖没有」。"""
    assert prompt_health_of("正文 {requirement_content}", "正文 {requirement_content} {my_var}") == {}


def test_prompt_tpl_prefers_requirement_override_and_records_degradation():
    svc = PromptsService(db=_OverrideDB({"prompts": {"main": "只有正文 {requirement_content}"}}))
    tpl, source = asyncio.run(svc.prompt_tpl(STAGE, "main", "req:1"))
    assert source == "requirement"
    assert tpl.startswith("只有正文")
    # 退化记录进的是调用方给的同一份 dict（渲染层据此补占位符 / 出 notice）
    health = svc._health
    assert health[("plan", "main")]["degraded"] is True


def test_prompt_tpl_clears_stale_degradation_when_back_to_default():
    """恢复默认后必须清掉旧记录，否则运行期会一直误报「覆盖已退化」。"""
    health = {("plan", "main"): {"degraded": True, "missing_placeholders": ["x"]}}
    svc = PromptsService(db=_OverrideDB(None), prompt_health=health)
    _tpl, source = asyncio.run(svc.prompt_tpl(STAGE, "main", "req:1"))
    assert source == "default"
    assert ("plan", "main") not in health


def test_effective_llm_field_level_fallback():
    svc = PromptsService(db=_OverrideDB({"model": "ov-model"}), default_provider="ollama")
    provider, model = asyncio.run(svc.effective_llm(STAGE, "req:1"))
    assert (provider, model) == ("ollama", "ov-model")


def test_effective_reviewer_follows_generator_when_unconfigured():
    """零配置零变化：验收方案缺省跟随执行方案，标 generator。"""
    cfg = ConfigService(SDLC)
    svc = PromptsService(db=_OverrideDB({}), default_provider="ollama", config=cfg)
    mode, cli, provider, model, meta = asyncio.run(svc.effective_reviewer(STAGE, "req:1"))
    assert meta["source"] == "generator"
    assert meta["independent"] is False
    assert meta["mode"] == "self_review"


def test_effective_reviewer_requirement_layer_wins_and_marks_independent():
    cfg = ConfigService(SDLC)
    svc = PromptsService(
        db=_OverrideDB({"reviewer_provider": "cloud", "reviewer_model": "big-model"}),
        default_provider="ollama", config=cfg)
    mode, cli, provider, model, meta = asyncio.run(svc.effective_reviewer(STAGE, "req:1"))
    assert (provider, model) == ("cloud", "big-model")
    assert meta["source"] == "requirement"
    assert meta["independent"] is True and meta["mode"] == "independent"


def test_effective_skills_empty_override_is_respected():
    """覆盖成 [] 表示「本需求不用技能」，不能被真值判断吞掉回落默认。"""
    svc = PromptsService(db=_OverrideDB({"skills": []}))
    assert asyncio.run(svc.effective_skills(STAGE, "req:1")) == []


# ---------------------------------------------------------------------------
# GateService
# ---------------------------------------------------------------------------

class _FakeState:
    def __init__(self, states=None):
        self.states = states or {}

    def is_confirmed(self, st):
        return bool((st or {}).get("status") == "confirmed")

    async def list_states(self, requirement_id):
        return dict(self.states)

    async def list_states_for_system(self, requirement_id, codebase_id=None):
        return {k[0]: v for k, v in self.states.items() if (k[1] or "") == (codebase_id or "")}

    async def get_state(self, requirement_id, stage_id, codebase_id=None):
        return self.states.get((stage_id, codebase_id or ""))


def _gate_config():
    return ConfigService(SDLC)


def test_check_gate_transparent_for_disabled_upstream():
    """被停用的上游「透明通过」——需求不需要调研时，plan 不该被永久卡住。"""
    pipe = _pipe(overrides={"research": {"enabled": False}})
    gate = GateService(state=_FakeState(), pipeline=pipe, config=_gate_config())
    res = asyncio.run(gate.check_gate("req:1", "plan"))
    assert res == {"ok": True, "missing": []}


def test_check_gate_blocks_when_upstream_unconfirmed():
    pipe = _pipe(overrides={"plan": {"needs": ["research"]}})
    gate = GateService(state=_FakeState(), pipeline=pipe, config=_gate_config())
    res = asyncio.run(gate.check_gate("req:1", "plan"))
    assert res["ok"] is False and res["missing"] == ["research"]


def test_upstream_pending_error_separates_upstream_and_self_gates():
    """两类阻塞源的文案必须分开，否则用户会去上游阶段找不存在的东西。"""
    err = UpstreamPendingError(
        {"plan": {"name": "规划", "items": [{"text": "x"}]},
         "interaction_ledger": {"name": "跨系统交互契约", "items": [{"text": "y"}]}},
        stage_id="design", stage_label="设计")
    msg = str(err)
    assert "上游：" in msg and "本阶段门禁：" in msg
    assert "跨系统交互契约" in msg


def test_contract_regression_is_skipped_without_ledger():
    """台账没启用就不核验——但也不能因此判「有回归」。"""
    gate = GateService(state=_FakeState(), pipeline=_pipe(), config=ConfigService(SDLC))
    report = asyncio.run(gate.check_contract_regression("req:1"))
    assert report["ok"] is True and report["checked"] == 0


def test_stage_writes_code_follows_declaration_over_kind():
    from forge.gate_service import GateService as G

    assert G.stage_writes_code({"writes_code": True, "kind": "doc"}) is True
    assert G.stage_writes_code({"writes_code": False, "kind": "claude_code"}) is False
    assert G.stage_writes_code({"kind": "claude_code"}) is True
    assert G.stage_writes_code({}) is False
