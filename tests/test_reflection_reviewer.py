"""验收反思「独立裁判」改造的回归测试（G5）。

背景：反思原本由生成该产出的同一模型来评，存在自评价偏差（self-preference bias）。
本组用例锁定改造后的三条性质：

1. **缺省零变化**：未配置 `sdlc.policies.reflection_reviewer` 时，裁判后端 = 阶段自身 provider/model；
2. **可切换独立裁判**：配置后改用指定后端，并标记 `independent=True`；
3. **严格证据纪律**：默认要求 `met=true` 必须可定位依据（可配置关闭），且裁判身份随结论落库、
   在控制台 Markdown 中可见。
"""

import types

import pytest

from forge.stage_reflection import (
    _STRICT_EVIDENCE_DISCIPLINE,
    _reflection_system_prompt,
)
from conftest import make_orchestrator

STAGE = {
    "id": "research",
    "name": "需求调研",
    "provider": "ollama",
    "model": "chat",
    "acceptance": ["有可行性结论"],
}

PASS_JSON = '{"overall":"pass","summary":"满足","items":[],"suggestions":[]}'


class _FakeStreamLLM:
    """最小 LLMClient 替身：记录本次调用的后端与 system prompt。"""

    def __init__(self, content: str = PASS_JSON):
        self.content = content
        self.calls = []

    async def run_agent_stream(self, role, prompt, provider=None, model=None,
                               system_prompt_override=None, temperature=None):
        self.calls.append({
            "role": role, "provider": provider, "model": model,
            "system": system_prompt_override or "", "temperature": temperature,
        })
        yield {"type": "content", "text": self.content}


def _orch(reviewer: dict = None):
    orch = make_orchestrator()
    orch.llm = _FakeStreamLLM()
    if reviewer is not None:
        orch.reflection_reviewer_config = {**orch.reflection_reviewer_config, **reviewer}
    return orch


# ---------------------------------------------------------------- 缺省即现状
def test_reviewer_defaults_to_stage_backend():
    """未配置独立裁判 → 沿用阶段自身 provider/model，与改造前完全一致。"""
    orch = _orch()
    provider, model, meta = __import__("asyncio").run(
        orch._resolve_reflection_reviewer(STAGE, "requirements:r"))
    assert (provider, model) == ("ollama", "chat")
    assert meta["independent"] is False
    assert meta["mode"] == "self_review"
    assert meta["generator"]["provider"] == "ollama"
    assert meta["generator"]["model"] == "chat"
    # 执行方案也一并记录（验收方案与执行方案解耦后，需能对照「谁写的 / 谁评的」）
    assert meta["generator"]["execution_mode"] == "self"


def test_reviewer_uses_configured_backend():
    """配置独立裁判 → 切换后端并标记 independent（用于前端可信度提示）。"""
    orch = _orch({"provider": "claude_proxy", "model": "opus"})
    provider, model, meta = __import__("asyncio").run(
        orch._resolve_reflection_reviewer(STAGE, "requirements:r"))
    assert (provider, model) == ("claude_proxy", "opus")
    assert meta["independent"] is True
    assert meta["mode"] == "independent"
    # 生成侧仍如实保留，便于追溯「谁写的 / 谁评的」
    assert meta["generator"]["provider"] == "ollama"
    assert meta["generator"]["model"] == "chat"
    # 执行方案也一并记录（验收方案与执行方案解耦后，需能对照「谁写的 / 谁评的」）
    assert meta["generator"]["execution_mode"] == "self"


def test_reviewer_partial_override_keeps_other_side():
    """只配 model 时 provider 沿用阶段自身；反之亦然。"""
    orch = _orch({"model": "qwen2.5-72b-instruct"})
    provider, model, _ = __import__("asyncio").run(
        orch._resolve_reflection_reviewer(STAGE, "requirements:r"))
    assert (provider, model) == ("ollama", "qwen2.5-72b-instruct")


def test_reviewer_explicit_param_wins_over_stage_config():
    """调用参数（如需求级覆盖）优先于阶段默认；裁判配置仍在其上生效。"""
    orch = _orch()
    provider, model, _ = __import__("asyncio").run(
        orch._resolve_reflection_reviewer(
            STAGE, "requirements:r", provider="p2", model="m2"))
    assert (provider, model) == ("p2", "m2")


# ---------------------------------------------------------------- 严格证据纪律
def test_strict_evidence_discipline_injected_by_default():
    prompt = _reflection_system_prompt(True)
    assert _STRICT_EVIDENCE_DISCIPLINE in prompt
    assert "不构成证据" in prompt          # 作者自述不算证据
    assert "无法定位依据" in prompt        # 无依据必须判 false


def test_strict_evidence_can_be_disabled():
    base = _reflection_system_prompt(False)
    assert _STRICT_EVIDENCE_DISCIPLINE not in base
    assert base.strip()                     # 仍保留基础评审员人格


def test_reflection_strict_evidence_reads_config():
    orch = _orch()
    assert orch.reflection_strict_evidence() is True      # 默认开
    orch.reflection_reviewer_config["strict_evidence"] = False
    assert orch.reflection_strict_evidence() is False


# ---------------------------------------------------------------- 端到端（mock LLM）
def test_run_reflection_llm_uses_reviewer_backend_and_records_identity():
    orch = _orch({"provider": "claude_proxy", "model": "opus"})
    data = __import__("asyncio").run(orch._run_reflection_llm(
        STAGE, "requirements:r", "# 产出\n\n## 结论\n可实现。", STAGE["acceptance"]))

    call = orch.llm.calls[0]
    assert (call["provider"], call["model"]) == ("claude_proxy", "opus")
    assert call["temperature"] == 0                      # 判定必须确定性
    assert _STRICT_EVIDENCE_DISCIPLINE in call["system"]  # 严格纪律已注入
    # 裁判身份随结论落库
    assert data["reviewer"]["mode"] == "independent"
    assert data["reviewer"]["provider"] == "claude_proxy"
    # model 字段反映实际裁判（反思确由它产出）
    assert data["model"] == "claude_proxy/opus"


def test_run_reflection_llm_default_keeps_original_backend():
    orch = _orch()
    data = __import__("asyncio").run(orch._run_reflection_llm(
        STAGE, "requirements:r", "# 产出", STAGE["acceptance"]))
    call = orch.llm.calls[0]
    assert (call["provider"], call["model"]) == ("ollama", "chat")
    assert data["reviewer"]["mode"] == "self_review"


# ---------------------------------------------------------------- 可见性
def test_render_md_shows_reviewer_identity():
    orch = _orch()
    md_indep = orch._render_reflection_md({
        "overall": "pass", "summary": "ok", "items": [],
        "reviewer": {"provider": "p", "model": "m", "independent": True}})
    assert "验收裁判" in md_indep and "独立裁判" in md_indep

    md_self = orch._render_reflection_md({
        "overall": "pass", "summary": "ok", "items": [],
        "reviewer": {"provider": "p", "model": "m", "independent": False}})
    assert "同模型自评" in md_self


def test_self_review_warns_only_when_independent_required():
    """require_independent=true 且实际同源 → 运行流必须显式告警（不阻断）。"""

    async def _collect(orch):
        return [ev async for ev in orch._reflect_on_acceptance(
            STAGE, "requirements:r", "# 产出", STAGE["acceptance"])]

    def _warn_events(events):
        # 只看 notice（页脚 Markdown 里本来就会显示裁判身份，那不是告警）
        return [e for e in events
                if e.get("type") == "notice" and "同模型自评" in (e.get("text") or "")]

    # 仓库默认已把 require_independent 打开（2026-11-30 P0：让自评当场可见），
    # 所以「静默」这一侧要显式关掉——否则断言的是配置，不是本用例要验的行为。
    quiet = _orch({"require_independent": False})
    events = __import__("asyncio").run(_collect(quiet))
    assert not _warn_events(events)

    strict = _orch({"require_independent": True})
    events = __import__("asyncio").run(_collect(strict))
    assert _warn_events(events)
    # 告警不阻断：结论仍然随事件流返回（不落单例属性 → 多系统并发反思不会互相覆盖）
    results = [e for e in events if e.get("type") == "reflection_result"]
    assert results and results[0].get("data")


# ---------------------------------------------------------------- 配置装载
def test_sdlc_config_exposes_reviewer_section():
    orch = make_orchestrator()
    cfg = orch.reflection_reviewer()
    for k in ("provider", "model", "require_independent", "strict_evidence"):
        assert k in cfg
    # 仓库默认配置留空 → 不影响既有行为
    assert cfg["provider"] == "" and cfg["model"] == ""


# ---------------------------------------------------------------------------
# 截断 / 复读容错：模型输出不闭合时不能整份丢弃
# ---------------------------------------------------------------------------
def _mirror():
    from conftest import make_orchestrator
    return make_orchestrator()


def test_truncated_reflection_is_salvaged_not_dropped():
    """模型复读到 max_tokens 截断时 JSON 不闭合——overall / summary / 已完成条目必须救回来。

    真实故障：`vllm/chat-nothink` 在第一条 item 的 comment 里死循环，输出被截断，
    `_extract_json_object` 返回 None，整份 fail 结论退化成「解析失败 / 未知」。
    用户看到的是系统故障，而评审意见其实早写完了。
    """
    raw = (
        '{ "overall": "fail", "summary": "跨库交互专章存在事实错误。", "items": [ '
        '{ "criterion": "1. 已给出明确的可行性结论", "met": false, '
        '"comment": "产出判定为已实现，但对照表把退款判为缺口。" }'
    )
    data = _mirror()._normalize_reflection(raw, "vllm", "chat-nothink")
    assert data["overall"] == "fail", "结论必须保住，不能回落 unknown"
    assert "跨库交互专章" in data["summary"]
    assert len(data["items"]) == 1
    assert data["items"][0]["met"] is False
    assert data["items"][0]["criterion"].startswith("1. 已给出明确")
    assert data["checked"] == 1
    # 必须告诉用户「是被截断，不是漏判」
    assert "截断" in data["summary"]


def test_repeated_comment_is_collapsed():
    """复读折叠：同一段话重复几十遍时只留首次出现，不让界面被同一句刷屏。"""
    sentence = "问题在于，产出在可行性结论中声称已实现，但对照表判定为缺口，这是正确的。"
    raw = ('{"overall":"fail","summary":"有问题","items":[{"criterion":"x","met":false,'
           '"comment":"' + sentence * 12 + '"}]}')
    data = _mirror()._normalize_reflection(raw)
    comment = data["items"][0]["comment"]
    assert comment.count(sentence) == 1, "重复段落必须折叠成一次"
    assert "重复" in comment, "要标注发生过复读，而不是静默截断"


def test_short_comment_is_untouched_by_repeat_collapse():
    """正常简短的 comment 不能被折叠逻辑误伤。"""
    raw = ('{"overall":"pass","summary":"满足","items":['
           '{"criterion":"x","met":true,"comment":"第 3 章表格已列出全部接口。"}]}')
    data = _mirror()._normalize_reflection(raw)
    assert data["items"][0]["comment"] == "第 3 章表格已列出全部接口。"


def test_reflection_prompt_limits_comment_length():
    """提示词必须约束 comment 长度——复读的根因之一是没给长度上限。"""
    o = _mirror()
    prompt = o._build_reflection_prompt(STAGE, "## 可行性结论\n已实现", ["有可行性结论"])
    assert "100 字以内" in prompt
