"""doc 阶段执行角色的解析不变量（回归「list index out of range」）。

背景：自定义阶段经 UI 创建时 roles 字段已下线（webui stageForm.ts），
后端 validate_custom_stage 把 roles 兜底成 []；但 _run_doc 旧实现无条件取
`stage["roles"][0]`，导致「调研LoopForge」这类需求里 roles=[] 的自定义 doc
阶段（fetch / 官网了解）一运行就 IndexError。

约定（本测试锁定）：
- 角色解析唯一入口是 `_doc_agent_type`，绝不在调用处再 `[0]`；
- 有首个非空角色 → 用它（内置阶段 / 历史自定义阶段行为不变）；
- roles 缺失 / None / 空列表 / 空串 / 非 list → 统一回退 DEFAULT_DOC_ROLE，
  不再抛异常；
- _run_doc 把解析结果作为 agent_type 传给 llm.run_agent_stream。
"""

import asyncio
from pathlib import Path

import yaml

from forge.doc_roles import DEFAULT_DOC_ROLE, normalize_doc_roles, resolve_doc_role
from forge.runners.runners_doc import DEFAULT_DOC_ROLE as RUNNER_DEFAULT, _doc_agent_type

_ROOT = Path(__file__).resolve().parent.parent


def test_default_doc_role_is_registered_with_prompt():
    """兜底角色必须在 agents.yaml 登记且有非空 system_prompt。

    防止 default 角色变成「幽灵角色」：runner 回退到它却查不到人设，
    使所有自定义 doc 阶段静默裸跑（无 system 消息）而无人察觉。
    """
    cfg = yaml.safe_load((_ROOT / "config" / "agents.yaml").read_text(encoding="utf-8")) or {}
    entry = cfg.get(DEFAULT_DOC_ROLE)
    assert entry, f"兜底角色 {DEFAULT_DOC_ROLE!r} 未在 config/agents.yaml 登记"
    assert isinstance(entry, dict) and (entry.get("system_prompt") or "").strip(), \
        f"兜底角色 {DEFAULT_DOC_ROLE!r} 的 system_prompt 不能为空"


# ---------------------------------------------------------------------------
# _doc_agent_type：单判据源
# ---------------------------------------------------------------------------
def test_first_role_used_when_present():
    assert _doc_agent_type({"id": "research", "roles": ["requirement_researcher"]}) == \
        "requirement_researcher"


def test_skips_empty_role_entries():
    assert _doc_agent_type({"id": "x", "roles": ["", "  ", "product_designer"]}) == \
        "product_designer"


def test_trims_role_whitespace():
    assert _doc_agent_type({"id": "x", "roles": ["  code_analyst  "]}) == "code_analyst"


def test_empty_roles_falls_back():
    assert _doc_agent_type({"id": "fetch", "roles": []}) == DEFAULT_DOC_ROLE


def test_missing_roles_falls_back():
    assert _doc_agent_type({"id": "fetch"}) == DEFAULT_DOC_ROLE


def test_none_roles_falls_back():
    assert _doc_agent_type({"id": "fetch", "roles": None}) == DEFAULT_DOC_ROLE


def test_non_list_roles_falls_back():
    # 旧数据可能把 roles 写成字符串；按约定不当作角色列表，统一回退
    assert _doc_agent_type({"id": "fetch", "roles": "requirement_researcher"}) == DEFAULT_DOC_ROLE


def test_runner_reexports_single_source():
    """运行侧与写入侧的默认角色必须是同一个判据源，不能各写一份。"""
    assert RUNNER_DEFAULT == DEFAULT_DOC_ROLE


# ---------------------------------------------------------------------------
# normalize_doc_roles：写入侧落库即合法（与运行侧共用 _valid_role 判据）
# ---------------------------------------------------------------------------
def test_normalize_empty_roles_writes_default():
    assert normalize_doc_roles({"roles": []}) == [DEFAULT_DOC_ROLE]
    assert normalize_doc_roles({"roles": None}) == [DEFAULT_DOC_ROLE]
    assert normalize_doc_roles({"roles": ["", "  "]}) == [DEFAULT_DOC_ROLE]
    assert normalize_doc_roles({"roles": "not-a-list"}) == [DEFAULT_DOC_ROLE]


def test_normalize_keeps_valid_roles():
    # 有合法角色就保留（仅去空项 + strip），多角色不删
    assert normalize_doc_roles({"roles": ["", "product_designer"]}) == ["product_designer"]
    assert normalize_doc_roles({"roles": ["  code_analyst  "]}) == ["code_analyst"]
    assert normalize_doc_roles({"roles": ["a", "b"]}) == ["a", "b"]


def test_normalized_result_is_resolvable():
    """写入侧落库的结果，运行侧解析必须得到同一个角色——两条路径闭环。"""
    for raw in ([], None, ["", "  "], ["", "product_designer"], ["a", "b"]):
        stage = {"roles": raw}
        normalized = {"roles": normalize_doc_roles(stage)}
        assert resolve_doc_role(normalized) == resolve_doc_role(stage)


# ---------------------------------------------------------------------------
# _run_doc：真实调用链把兜底角色传给 LLM，而不是崩在 [0]
# ---------------------------------------------------------------------------
def test_run_doc_with_empty_roles_uses_fallback(monkeypatch):
    captured = {}

    class _Orch:
        """仅提供 _run_doc 用到的依赖桩；角色取自真实 _doc_agent_type。"""

        async def _requirement_content(self, requirement_id):
            return "需求正文"

        def _repo_budget(self, provider=None):
            return None

        async def _codebase_str(self, requirement_id, requirement_text=None,
                                filter_ids=None, repo_budget_chars=None,
                                line_index=True):
            return ""

        async def _confirmed_inputs(self, requirement_id, stage, codebase_id=None):
            return {}

        async def _research_views(self, requirement_id, codebase_id=None):
            # 需求级投影（rq_view / research_test_view / build_change）：本用例不关心
            return {}

        async def _prompt_tpl(self, stage, key, requirement_id=None):
            return "提示词模板 {requirement_content}", "default"

        def _patch_missing_placeholders(self, stage, key, tpl):
            return tpl

        def _prompt_source_label(self, src):
            return "默认"

        def _prompt_health_notice(self, stage, key):
            return ""

        async def _realized_implementation(self, requirement_id, codebase_id=None):
            return ""

        async def _effective_acceptance(self, stage, requirement_id):
            return []

        async def render_interaction_ledger(self, requirement_id, codebase_id=None, stage_id=""):
            return ""

        async def render_code_facts(self, requirement_id, codebase_id=None, stage_id="",
                                    stage=None, repo_budget=None):
            return ""

        async def _multi_codebase_guidance(self, requirement_id, filter_ids=None):
            return ""

        def _render(self, template, **ctx):
            return template.format(**ctx)

        async def _stage_skills_context(self, stage, requirement_id=None,
                                        budget_chars=None, tool_less=False):
            return ""

        def _skills_budget(self, prompt_text, provider=None, cli=False):
            return None

        async def get_own_confirmed_items(self, requirement_id, stage_id, codebase_id=None):
            return []

        async def get_upstream_confirmed_items(self, requirement_id, stage_id, codebase_id=None):
            return []

        def _format_confirmed_reference(self, items):
            return ""

        def _format_upstream_confirmed_reference(self, items):
            return ""

        async def _append_references(self, prompt, requirement_id, stage):
            return prompt

        class _LLM:
            config = {"general_doc_writer": {"system_prompt": "兜底人格"}}

            async def run_agent_stream(self, agent_type, prompt, **kwargs):
                captured["agent_type"] = agent_type
                captured["override"] = kwargs.get("system_prompt_override")
                yield {"type": "content", "text": "ok"}

        llm = _LLM()

    from forge.runners.runners_doc import RunnersDocMixin

    class _Target(RunnersDocMixin, _Orch):
        pass

    orch = _Target()

    async def _collect(stage):
        return [e async for e in orch._run_doc(stage, "req-1")]

    # ① 空 roles → 默认角色 + 无覆盖（注册表人格由 _system_prompt 按类型取）
    events = asyncio.run(_collect({"id": "fetch", "roles": []}))
    assert any(e.get("type") == "content" for e in events)
    assert captured["agent_type"] == DEFAULT_DOC_ROLE
    assert captured["override"] is None

    # ② 阶段人格覆盖 → 原样透传给 run_agent_stream
    events = asyncio.run(_collect({"id": "fetch", "roles": ["requirement_researcher"],
                                   "persona_override": "阶段专属人格\n第二行"}))
    assert any(e.get("type") == "content" for e in events)
    assert captured["agent_type"] == "requirement_researcher"
    assert captured["override"] == "阶段专属人格\n第二行"
