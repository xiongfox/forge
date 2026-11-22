"""零判定反思：不得当作成功写入（2026-11-21 现场）。

现象：验收标准被定制后点「重新反思」，接口两次 200 OK、前端提示「已重新反思」，
但卡片毫无变化；库里该系统的 reflection 变成 `overall=unknown / checked=0 / items=[]`，
且 `reflection_stale` 被清掉。

根因不是模型崩了，而是**「没有判定」被当成了「判定结论」**：模型返回了合法 JSON
却没有一条 `criterion`（执行器通道只回叙述 / 把外层包装字段当结论），
`update_reflection` 照单全收，覆盖旧结论并顺手清掉过期标记。

判据：`reflection_has_judgment(data)` —— 只看条目数，不掺 overall。
条目为空时「通过」与「不通过」都没有依据，放行与拦截同样失去意义。
"""

import pytest
from fastapi import HTTPException

from forge.stage_reflection import reflection_has_judgment, reflection_empty_hint
from forge.api import confirm as confirm_api
from conftest import make_orchestrator

REQ = "requirements:74ec1971"
CB = "requirement_codebases:3a7b9d35f7ce"

# 事故原型：模型只回了叙述 / 包装字段，没有一个 criterion
EMPTY_JSON = '{"overall":"unknown","summary":"","items":[],"suggestions":[]}'
EMPTY_REFL = {"overall": "unknown", "summary": "", "items": [], "suggestions": [],
              "checked": 0, "unmet": 0,
              "narrative": "I'll analyze the codebase and produce the research report."}
REAL_JSON = ('{"overall":"partial","summary":"缺一节","items":'
             '[{"criterion":"已给出可行性结论","met":false,"comment":"无依据"}],'
             '"suggestions":["补结论"]}')


# --------------------------------------------------------------- 判据本身
def test_empty_items_is_not_a_judgment():
    assert reflection_has_judgment({"items": [], "checked": 0, "overall": "unknown"}) is False
    assert reflection_has_judgment({"items": [], "overall": "pass"}) is False, \
        "空条目的「通过」同样没有依据，不算判过"
    assert reflection_has_judgment({}) is False
    assert reflection_has_judgment(None) is False


def test_items_present_is_a_judgment():
    assert reflection_has_judgment(
        {"items": [{"criterion": "x", "met": False}], "checked": 1}) is True
    # checked 缺失时按 items 长度兜底
    assert reflection_has_judgment({"items": [{"criterion": "x", "met": True}]}) is True


# --------------------------------------------------------- 原始输出必须可见
def test_normalize_keeps_raw_output_when_no_items():
    """零判定不能只剩 overall=unknown：原文要留，否则排查时无从下手。"""
    orch = make_orchestrator()
    data = orch._normalize_reflection(EMPTY_JSON, "vllm", "chat-nothink")

    assert data["checked"] == 0
    assert data["narrative"].strip() == EMPTY_JSON, "模型原文必须保留"
    assert "没有 criterion" in data["summary"] or "未产生任何条目判定" in data["summary"]


def test_normalize_keeps_model_summary_when_present():
    orch = make_orchestrator()
    data = orch._normalize_reflection('{"overall":"unknown","summary":"无法判定","items":[]}')
    assert data["summary"] == "无法判定", "模型自己给的说明优先于系统补的白话"


def test_empty_hint_contains_excerpt():
    hint = reflection_empty_hint({"narrative": "I'll analyze the codebase first."})
    assert "没有判定任何一条验收标准" in hint
    assert "I'll analyze" in hint
    assert "带责豁免" in hint


# ------------------------------------------------------------------ 端点行为
class _FakeState:
    def __init__(self):
        self.updated = []

    async def get_state(self, requirement_id, stage, codebase_id=None):
        return {"draft_content": "阶段产出正文", "reflection": {"overall": "partial",
                                                               "items": [{"criterion": "old"}],
                                                               "checked": 1},
                "reflection_stale": True}

    async def update_reflection(self, requirement_id, stage, reflection, codebase_id=None):
        self.updated.append(reflection)
        return {}


class _FakeOrch:
    def __init__(self, reflection: dict):
        self.reflection = reflection

    def get_stage(self, stage):
        return {"id": stage, "name": "需求调研", "acceptance": ["已给出可行性结论"]}

    async def _effective_llm(self, stage, requirement_id):
        return "vllm", "chat-nothink"

    async def _effective_acceptance(self, stage, requirement_id):
        return ["已给出可行性结论"]

    async def _reflect_on_acceptance(self, stage, requirement_id, content, acceptance,
                                     provider=None, model=None, verifications=None):
        yield {"type": "reflection_result", "data": self.reflection}


@pytest.fixture
def wire(monkeypatch):
    """把端点依赖换成替身；返回 (state, set_reflection)。"""
    state = _FakeState()

    async def _no_access(request, requirement_id):
        return {"id": requirement_id}

    def set_reflection(reflection: dict):
        monkeypatch.setattr(confirm_api, "orchestrator", _FakeOrch(reflection))

    set_reflection(EMPTY_REFL)
    monkeypatch.setattr(confirm_api, "state", state)
    monkeypatch.setattr(confirm_api, "_require_requirement_access", _no_access)
    return state, set_reflection


async def test_re_reflect_rejects_empty_judgment(wire):
    """零判定 → 502 且**不写库**（旧结论与过期标记都保住）。"""
    state, _ = wire
    with pytest.raises(HTTPException) as ei:
        await confirm_api.re_reflect_stage("research", requirement_id=REQ,
                                           codebase_id=CB, request=None)
    assert ei.value.status_code == 502
    assert "没有判定任何一条验收标准" in ei.value.detail
    assert state.updated == [], "零判定绝不能覆盖既有结论"


async def test_re_reflect_accepts_real_judgment(wire):
    state, set_reflection = wire
    orch = make_orchestrator()
    set_reflection(orch._normalize_reflection(REAL_JSON, "vllm", "chat-nothink"))

    res = await confirm_api.re_reflect_stage("research", requirement_id=REQ,
                                             codebase_id=CB, request=None)
    assert res["success"] is True
    assert res["reflection_stale"] is False
    assert len(state.updated) == 1
    assert state.updated[0]["checked"] == 1


# ------------------------------------------------- 执行器零判定 → 自研重判
class _SelfLLM:
    """自研通道替身：记录调用并回一段正文。"""

    def __init__(self, text: str):
        self.text = text
        self.calls = 0

    async def run_agent_stream(self, role, prompt, provider=None, model=None,
                               system_prompt_override=None, temperature=None):
        self.calls += 1
        yield {"type": "content", "text": self.text}


async def test_shell_zero_judgment_falls_back_to_self():
    """执行器只回叙述、没有一条判定时，必须降级自研重判——否则「重新反思」永远空转。"""
    orch = make_orchestrator()
    orch.llm = _SelfLLM(REAL_JSON)

    async def _reviewer(stage, requirement_id=None, provider=None, model=None):
        return "claude_cli", "sonnet", {
            "execution_mode": "shell", "shell_cli": "claude",
            "generator": {"execution_mode": "shell", "provider": "vllm", "model": "chat"},
            "provider": "claude_cli", "model": "sonnet", "source_label": "需求级覆盖",
        }

    async def _shell_narration(prompt, provider_name, model, stage, events=None, shell_cli=None):
        yield "I'll analyze the codebase and produce the research report."

    orch._resolve_reflection_reviewer = _reviewer
    orch._run_reviewer_shell = _shell_narration

    data = await orch._run_reflection_llm(
        {"id": "research", "name": "需求调研"}, REQ, "阶段产出", ["已给出可行性结论"])

    assert orch.llm.calls == 1, "零判定必须触发一次自研重判"
    assert data["checked"] == 1, "重判要拿到真实判定，而不是把空结论落库"
    assert data["reviewer"]["degraded_to"] == "self"
    assert data["reviewer"]["execution_mode"] == "self"
    assert data["reviewer"]["requested"]["execution_mode"] == "shell"


async def test_self_zero_judgment_keeps_narrative_for_diagnosis():
    """自研通道也零判定时：如实记「未知」并保留原文，不再二次重试（避免无限空转）。"""
    orch = make_orchestrator()
    orch.llm = _SelfLLM("抱歉，我无法评审这份产出。")

    data = await orch._run_reflection_llm(
        {"id": "research", "name": "需求调研"}, REQ, "阶段产出", ["已给出可行性结论"])

    assert orch.llm.calls == 1
    assert data["checked"] == 0 and data["overall"] == "unknown"
    assert "抱歉" in (data.get("narrative") or "")


# ---------------------------------------- 通道不可用 ≠ 产出不合格（要说人话）
def test_channel_failure_is_explained_as_environment_issue():
    from forge.stage_reflection import reflection_channel_failed
    cli_warning = {"narrative": '⚠️ Claude Code 警告:\n[claude-code:unrecognized_model] {"model":"x"}'}
    assert reflection_channel_failed(cli_warning) is True
    hint = reflection_empty_hint(cli_warning)
    assert "不是产出内容的问题" in hint
    assert "LiteLLM 代理" in hint
    assert "[claude-code:" in hint, "原文摘录要保留，否则用户无法自查"

    assert reflection_channel_failed({"narrative": "抱歉，我无法评审。"}) is False


async def test_shell_channel_failure_does_not_retry_other_channel():
    """代理 / 上游断了时降级重判毫无意义——只会让用户多等一轮，应直接如实报错。"""
    orch = make_orchestrator()
    orch.llm = _SelfLLM(REAL_JSON)

    async def _reviewer(stage, requirement_id=None, provider=None, model=None):
        return "claude_cli", "sonnet", {
            "execution_mode": "shell", "shell_cli": "claude",
            "generator": {"execution_mode": "shell", "provider": "vllm", "model": "chat"},
        }

    async def _shell_down(prompt, provider_name, model, stage, events=None, shell_cli=None):
        yield ('⚠️ Claude Code 警告:\n[claude-code:unrecognized_model] {"model":"chat-nothink"}\n')

    orch._resolve_reflection_reviewer = _reviewer
    orch._run_reviewer_shell = _shell_down

    data = await orch._run_reflection_llm(
        {"id": "research", "name": "需求调研"}, REQ, "阶段产出", ["已给出可行性结论"])

    assert orch.llm.calls == 0, "通道已断，不该再换通道白等一轮"
    assert data["checked"] == 0
    assert "claude-code" in (data.get("narrative") or "")
