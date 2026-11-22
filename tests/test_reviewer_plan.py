"""阶段「执行方案」与「验收方案」解耦的回归测试。

背景：改造前验收反思只能跟随阶段的 provider / model（或全局 policies.reflection_reviewer
的 provider / model），**执行器维度完全不可配**——想把「本地小模型自研产出 + 云端大模型
执行器验收」这种组合配出来是做不到的。本组用例锁定四条性质：

1. **零配置零变化**：未配验收方案时，四字段（执行器 / CLI / 供应商 / 模型）全部跟随执行方案；
2. **四层优先级**：需求级覆盖 > 阶段 acceptance_llm > 全局策略 > 跟随执行方案；
3. **逐字段回落**：只配模型时，供应商 / 执行器仍从更外层取（局部覆盖不误伤其它维度）；
4. **执行器分流**：验收方案选 shell 时走外部 CLI 单轮判定，失败降级为自研同模型，
   且「同模型换执行器」仍判为同源自评（换壳不等于换模型）。
"""

import asyncio

import pytest

from forge.stage_reflection import _STRICT_EVIDENCE_DISCIPLINE
from conftest import make_orchestrator

REQ = "requirements:r"

BASE_STAGE = {
    "id": "research",
    "name": "需求调研",
    "provider": "ollama",
    "model": "chat",
    "execution_mode": "self",
    "acceptance": ["有可行性结论"],
}

# 注意：`items` 不能为空。零条目的「pass」在系统里等于「没判过任何验收标准」
# （`reflection_has_judgment`），执行器通道会因此被判零判定并降级重判——
# 那是刻意的行为，不是本用例要测的路由问题，故样本必须带一条真实判定。
PASS_JSON = ('{"overall":"pass","summary":"满足","items":'
             '[{"criterion":"有可行性结论","met":true,"comment":"见「结论」节"}],'
             '"suggestions":[]}')


class _FakeStreamLLM:
    """最小 LLMClient 替身：记录自研路径的调用参数，并提供供应商表供执行器解析。"""

    # 执行器后端（type=claude_cli）：反思走 shell 时用它做 CLI 后端
    PROVIDERS = {
        "claude_litellm": {
            "type": "claude_cli", "base_url": "http://127.0.0.1:4000",
            "default_model": "chat", "max_output_tokens": 6000,
        },
        "ollama": {"type": "openai", "base_url": "http://127.0.0.1:11434/v1"},
    }

    def __init__(self, content: str = PASS_JSON):
        self.content = content
        self.calls = []

    async def run_agent_stream(self, role, prompt, provider=None, model=None,
                               system_prompt_override=None, temperature=None):
        self.calls.append({"role": role, "provider": provider, "model": model,
                           "system": system_prompt_override or ""})
        yield {"type": "content", "text": self.content}

    def get_provider(self, name):
        if name not in self.PROVIDERS:
            raise KeyError(name)
        return dict(self.PROVIDERS[name])

    def list_providers(self):
        return {"providers": [{"name": k, "type": v["type"]}
                              for k, v in self.PROVIDERS.items()]}


def _orch(policy: dict = None, stage: dict = None):
    orch = make_orchestrator()
    orch.llm = _FakeStreamLLM()
    orch.reflection_reviewer_config = {**orch.reflection_reviewer_config, **(policy or {})}
    return orch, {**BASE_STAGE, **(stage or {})}


def _plan(orch, stage, rid=REQ, **kw):
    return asyncio.run(orch._effective_reviewer(stage, rid, **kw))


# ---------------------------------------------------------------- 零配置即现状
def test_default_follows_generator_on_all_four_fields():
    orch, stage = _orch()
    mode, cli, provider, model, meta = _plan(orch, stage)
    assert (mode, cli, provider, model) == ("self", None, "ollama", "chat")
    assert meta["source"] == "generator"
    assert meta["source_label"] == "跟随执行方案"
    assert meta["mode"] == "self_review" and meta["independent"] is False
    # 执行方案完整留档，便于对照「谁写的 / 谁评的」
    assert meta["generator"]["provider"] == "ollama"
    assert meta["generator"]["execution_mode"] == "self"


def test_default_preserves_legacy_policy_provider_model():
    """旧配置（只写 policies.reflection_reviewer.provider/model）行为完全不变。"""
    orch, stage = _orch(policy={"provider": "vllm", "model": "qwen2.5-72b-instruct"})
    mode, cli, provider, model, meta = _plan(orch, stage)
    assert (mode, cli, provider, model) == ("self", None, "vllm", "qwen2.5-72b-instruct")
    assert meta["source"] == "policy" and meta["independent"] is True


# ---------------------------------------------------------------- 四层优先级
def test_stage_acceptance_llm_overrides_generator():
    orch, stage = _orch(stage={"acceptance_llm": {
        "execution_mode": "self", "provider": "vllm", "model": "qwen2.5-72b-instruct"}})
    mode, _cli, provider, model, meta = _plan(orch, stage)
    assert (provider, model) == ("vllm", "qwen2.5-72b-instruct")
    assert meta["source"] == "stage" and meta["independent"] is True


def test_stage_beats_global_policy():
    orch, stage = _orch(
        policy={"provider": "policy_provider", "model": "policy_model"},
        stage={"acceptance_llm": {"provider": "stage_provider", "model": "stage_model"}})
    _m, _c, provider, model, meta = _plan(orch, stage)
    assert (provider, model) == ("stage_provider", "stage_model")
    assert meta["source"] == "stage"


def test_requirement_override_beats_everything():
    orch, stage = _orch(policy={"provider": "policy_provider", "model": "policy_model"},
                        stage={"acceptance_llm": {"provider": "sp", "model": "sm"}})
    asyncio.run(orch.forge_db.save_stage_override(REQ, "research", {
        "reviewer_provider": "req_provider", "reviewer_model": "req_model"}))
    mode, _c, provider, model, meta = _plan(orch, stage)
    assert (provider, model) == ("req_provider", "req_model")
    assert meta["source"] == "requirement"
    # 执行方案未受任何影响（两套方案互不串味）
    assert asyncio.run(orch._effective_llm(stage, REQ)) == ("ollama", "chat")


# ---------------------------------------------------------------- 逐字段回落
def test_fieldwise_fallback_keeps_other_dimensions():
    """只覆盖模型时，执行器 / 供应商仍按外层取，不被空值清空。"""
    orch, stage = _orch(stage={"acceptance_llm": {"model": "judge-32b"}})
    mode, cli, provider, model, _meta = _plan(orch, stage)
    assert (mode, cli, provider, model) == ("self", None, "ollama", "judge-32b")


def test_requirement_override_can_only_switch_executor():
    """需求级只切执行器（不动模型）也能生效，其它维度继续向外回落。"""
    orch, stage = _orch()
    asyncio.run(orch.forge_db.save_stage_override(
        REQ, "research", {"reviewer_execution_mode": "shell"}))
    mode, cli, provider, model, meta = _plan(orch, stage)
    assert mode == "shell" and cli == "claude"
    assert (provider, model) == ("ollama", "chat")
    assert meta["source"] == "requirement"


# ---------------------------------------------------------------- 执行器归一化
def test_shell_mode_defaults_cli_and_rejects_unknown():
    orch, stage = _orch(stage={"acceptance_llm": {"execution_mode": "shell"}})
    _m, cli, _p, _md, _meta = _plan(orch, stage)
    assert cli == "claude"

    orch2, stage2 = _orch(stage={"acceptance_llm": {
        "execution_mode": "shell", "shell_cli": "some-other-cli"}})
    _m2, cli2, _p2, _md2, _meta2 = _plan(orch2, stage2)
    assert cli2 == "claude"          # 白名单外一律回落 claude


def test_self_mode_drops_shell_cli():
    orch, stage = _orch(stage={"acceptance_llm": {
        "execution_mode": "self", "shell_cli": "claude"}})
    _m, cli, _p, _md, _meta = _plan(orch, stage)
    assert cli is None               # 自研模式没有「CLI」概念，不能把残留值往上传


def test_same_model_via_other_executor_is_still_self_review():
    """换执行器不等于换模型：同一模型评自己仍是自恋偏差，必须判同源。"""
    orch, stage = _orch(stage={"acceptance_llm": {"execution_mode": "shell"}})
    mode, cli, _p, model, meta = _plan(orch, stage)
    assert (mode, cli, model) == ("shell", "claude", "chat")
    assert meta["independent"] is False and meta["mode"] == "self_review"


def test_missing_models_compares_backend_and_executor():
    """双方都没显式给模型时，退回比较 (供应商, 执行器)。"""
    orch, stage = _orch(stage={"model": None,
                               "acceptance_llm": {"provider": "vllm"}})
    _m, _c, provider, model, meta = _plan(orch, stage)
    assert provider == "vllm" and model == ""
    assert meta["independent"] is True


# ---------------------------------------------------------------- 执行分流
def test_run_reflection_llm_routes_to_shell(monkeypatch):
    orch, stage = _orch(stage={"acceptance_llm": {"execution_mode": "shell"}})
    captured = {}

    async def fake_shell(prompt, provider_name, model, stage_def, events=None, shell_cli=None):
        captured.update(prompt=prompt, provider=provider_name, model=model,
                        shell_cli=shell_cli)
        yield PASS_JSON

    orch._run_reviewer_shell = fake_shell
    data = asyncio.run(orch._run_reflection_llm(stage, REQ, "# 产出\n\n## 结论\n可实现。",
                                                stage["acceptance"]))
    # 走执行器：自研调用一次都不应发生
    assert orch.llm.calls == []
    assert captured["model"] == "chat"
    # CLI 没有独立 system 通道 → 严格证据纪律必须并入正文，否则整体丢失
    assert _STRICT_EVIDENCE_DISCIPLINE in captured["prompt"]
    assert data["reviewer"]["execution_mode"] == "shell"
    assert data["reviewer"]["shell_cli"] == "claude"
    # 验收执行器必须真的下发到 CLI 启动层（此前恒为默认 claude，选了别的执行器不生效）
    assert captured["shell_cli"] == "claude"


def test_shell_failure_degrades_to_self_and_records_truth():
    orch, stage = _orch(stage={"acceptance_llm": {"execution_mode": "shell"}})

    async def boom(*a, **kw):
        raise RuntimeError("claude CLI 未安装")
        yield  # pragma: no cover

    orch._run_reviewer_shell = boom
    data = asyncio.run(orch._run_reflection_llm(stage, REQ, "# 产出", stage["acceptance"]))
    # 降级为自研同模型，结论仍产出（反思是检查而非门禁）
    assert orch.llm.calls and orch.llm.calls[0]["provider"] == "ollama"
    assert data["reviewer"]["degraded_to"] == "self"
    assert data["reviewer"]["requested"]["execution_mode"] == "shell"
    assert data["reviewer"]["execution_mode"] == "self"


def test_self_path_unaffected(monkeypatch):
    orch, stage = _orch()
    data = asyncio.run(orch._run_reflection_llm(stage, REQ, "# 产出", stage["acceptance"]))
    call = orch.llm.calls[0]
    assert (call["provider"], call["model"]) == ("ollama", "chat")
    assert _STRICT_EVIDENCE_DISCIPLINE in call["system"]
    assert data["reviewer"]["execution_mode"] == "self"


# ---------------------------------------------------------------- 自定义阶段校验
def _custom(**kw):
    base = {"id": "compliance", "name": "合规检查", "kind": "doc",
            "provider": "ollama", "model": "chat", "acceptance": ["有结论"]}
    base.update(kw)
    return base


def test_custom_stage_acceptance_llm_is_validated_and_normalized():
    orch, _st = _orch()
    ok, _err, d = orch.validate_custom_stage(_custom(acceptance_llm={
        "execution_mode": "shell", "shell_cli": "claude",
        "provider": "vllm", "model": "qwen2.5-72b-instruct"}), REQ)
    assert ok and d["acceptance_llm"]["execution_mode"] == "shell"
    assert d["acceptance_llm"]["model"] == "qwen2.5-72b-instruct"

    bad, err, _d = orch.validate_custom_stage(
        _custom(id="c2", acceptance_llm={"execution_mode": "docker"}), REQ)
    assert not bad and "self 或 shell" in err

    # 非 shell 模式不保留无意义的 shell_cli
    ok2, _e2, d2 = orch.validate_custom_stage(_custom(id="c3", acceptance_llm={
        "execution_mode": "self", "shell_cli": "claude", "model": "m"}), REQ)
    assert ok2 and d2["acceptance_llm"]["shell_cli"] == ""


def test_custom_stage_without_acceptance_llm_has_no_field():
    orch, _st = _orch()
    ok, _err, d = orch.validate_custom_stage(_custom(), REQ)
    assert ok and "acceptance_llm" not in d


def test_reviewer_shell_caps_output_reserve_and_grants_no_tools():
    """反思走执行器时，输出预留必须单独压低（否则 32k 窗口装不下整份产出）。"""
    orch, stage = _orch(stage={"acceptance_llm": {"execution_mode": "shell"}})
    captured = {}

    async def fake_stream(cli, cwd, dev_doc, allowed_tools, cli_provider,
                          override_model=None, **kw):
        captured.update(cli=cli, tools=allowed_tools,
                        max_output=cli_provider.get("max_output_tokens"),
                        model=override_model)
        yield PASS_JSON

    orch._run_shell_stream = fake_stream

    async def drain():
        out = ""
        async for chunk in orch._run_reviewer_shell(
                "PROMPT", "ollama", "chat", stage):
            out += chunk
        return out

    assert asyncio.run(drain()) == PASS_JSON
    assert captured["max_output"] == 2000          # 阶段配置 6000 → 反思压到 2000
    assert captured["tools"] == []                 # 验收只做判定，不授予工具
    assert captured["model"] == "chat"             # 仍按验收方案选的模型走
