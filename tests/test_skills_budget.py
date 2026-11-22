"""技能正文注入的上下文预算不变量测试。

背景：技能段（config/skills/<name>/SKILL.md 全文内联）此前**没有任何上限**。
research 阶段的两份技能就有 12,980 字符，build 阶段 5 份近 3 万字符——
小窗口（本地 Ollama qwen3:14b，num_ctx=32768）下与执行器 17k 固有开销叠加后，
提示词预算被挤穿，阶段被预检直接拦下，用户只看到一句「未产生有效产出」。

约定（本测试锁定）：
- 预算由**已渲染提示词**的实测体量反算（``_skills_budget``），未配置 context_limit → 不限制；
- 装填按技能声明顺序，放不下的整份省略并显式声明（绝不静默丢弃）；
- 首份技能就超预算时才截断（保证至少有一部分方法论），并标注被截断。
"""

import asyncio

from conftest import make_orchestrator


class _FakeLLM:
    def __init__(self, provider):
        self._p = provider

    def get_provider(self, name=None):
        return self._p


def _orch(provider):
    orch = make_orchestrator()
    orch.llm = _FakeLLM(provider)
    return orch


SMALL_WINDOW = {
    "label": "Claude CLI", "type": "claude_cli",
    "context_limit": 32768, "max_output_tokens": 6000,
    "max_tokens": 9000,
}
BIG_WINDOW = {
    "label": "cloud", "type": "openai",
    "context_limit": 200000, "max_output_tokens": 32000, "max_tokens": 16000,
}
NO_LIMIT = {"label": "cloud", "type": "openai"}

SKILLS = ["prime-codebase", "ast-grep"]


def _ctx(budget, skills=SKILLS):
    orch = _orch(SMALL_WINDOW)

    async def _effective(stage, rid=None):
        return skills

    orch._effective_skills = _effective
    return asyncio.run(
        orch._stage_skills_context({"id": "research"}, None, budget_chars=budget))


# ---------------------------------------------------------------------------
# _skills_budget：按窗口反算
# ---------------------------------------------------------------------------
def test_skills_budget_none_when_no_context_limit():
    """未配置 context_limit（云模型窗口足够大）→ 不限制，沿用历史注入量。"""
    assert _orch(NO_LIMIT)._skills_budget("x" * 5000, "cloud", cli=True) is None


def test_skills_budget_reflects_remaining_window():
    """32k 执行器窗口：扣掉固有开销 17k + 输出 6k + 已渲染提示词后才是技能预算。"""
    orch = _orch(SMALL_WINDOW)
    # 1000 个 ASCII 字符 ≈ 250 tokens
    budget = orch._skills_budget("x" * 1000, "claude_litellm", cli=True)
    assert budget == 32768 - 6000 - 17000 - 250 - orch.SKILLS_SAFETY_TOKENS


def test_skills_budget_zero_when_window_exhausted():
    """提示词已把窗口占满 → 返回 0（而不是负数/静默放行），由技能段落整份省略。"""
    orch = _orch(SMALL_WINDOW)
    assert orch._skills_budget("x" * 200_000, "claude_litellm", cli=True) == 0


def test_skills_budget_bigger_window_gives_bigger_budget():
    """同一提示词，大窗口后端给出的技能预算必须显著更大（注入量随窗口缩放）。"""
    prompt = "需求正文 " * 2000
    small = _orch(SMALL_WINDOW)._skills_budget(prompt, "claude_litellm", cli=True)
    big = _orch(BIG_WINDOW)._skills_budget(prompt, "cloud", cli=False)
    # 小窗口下几乎没余量（远小于任何一份技能正文），大窗口则绰绰有余
    assert small < 1000
    assert big > 100_000


# ---------------------------------------------------------------------------
# _stage_skills_context：按预算装填
# ---------------------------------------------------------------------------
def test_skills_unlimited_keeps_all_when_no_budget():
    """不限制（None）时行为与改造前完全一致：所有技能全文内联。"""
    ctx = _ctx(None)
    assert "# 参考技能（方法指引）" in ctx
    assert "### 技能 · prime-codebase" in ctx
    assert "### 技能 · ast-grep" in ctx
    assert "未注入" not in ctx and "截断" not in ctx


def test_skills_overflow_is_omitted_with_explicit_note():
    """预算只够第一份 → 第二份整份省略，且提示词里显式声明（不静默丢弃）。"""
    ctx = _ctx(4000)
    assert "### 技能 · prime-codebase" in ctx
    assert "### 技能 · ast-grep" not in ctx
    assert "以下技能未注入：ast-grep" in ctx
    assert len(ctx) < 4000 + 2000


def test_skills_first_one_over_budget_is_truncated():
    """首份技能就超预算 → 截断而不是全丢，并标注被截断。"""
    ctx = _ctx(2000)
    assert "### 技能 · prime-codebase" in ctx
    assert "因当前模型上下文预算被截断" in ctx
    # 截断后总长不得超预算（截断标记本身也算预算）
    assert len(ctx) < 2000 + 500


def test_skills_budget_below_min_omits_even_first():
    """预算低于「最小可读长度」→ 一份都不注入，但仍说明原因（避免配了技能却毫无痕迹）。"""
    ctx = _ctx(200)
    assert "### 技能 · " not in ctx
    assert "以下技能未注入：prime-codebase、ast-grep" in ctx


def test_skills_zero_budget_injects_nothing():
    """预算为 0（窗口已被固有开销 + 输出预留 + 提示词占满）→ 连说明都不加，交给预检报错。"""
    assert _ctx(0) == ""
