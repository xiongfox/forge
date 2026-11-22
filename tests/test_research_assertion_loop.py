"""research 最小 loop 的 R2 断言级自查测试。

锁定（对应 M1 改造）：
1. `_extract_conclusion_section` 只取「可行性结论」章（聚焦核对、省 token）；
2. `_assertion_has_judgment` 的「零判定」判据——只有开场白不算核对结果；
3. `_run_assertion_self_check` 的边界：无事实 / 通道失败 / 零判定 → 返回空串；
4. `_build_assertion_check_prompt` 含事实清单 + 结论 + 只核对不改写的指令。
"""

import asyncio

from forge.runners.runners_doc import RunnersDocMixin


# ---------------------------------------------------------------------------
# 纯函数
# ---------------------------------------------------------------------------
def test_extract_conclusion_section_takes_first_chapter():
    draft = "## 一、可行性结论\n判定：已实现\n\n## 二、对照表\n内容"
    sec = RunnersDocMixin._extract_conclusion_section(draft)
    assert "判定：已实现" in sec
    assert "对照表" not in sec, "只取结论章，不把后文对照表带进来"


def test_extract_conclusion_section_falls_back_when_no_heading():
    draft = "没有「可行性结论」标题的正文"
    sec = RunnersDocMixin._extract_conclusion_section(draft)
    assert sec == draft


def test_assertion_has_judgment_positive():
    assert RunnersDocMixin._assertion_has_judgment("| 结论 | 支持 | 依据 |")
    assert RunnersDocMixin._assertion_has_judgment("无依据：凭空断言")


def test_assertion_has_judgment_rejects_empty_chatter():
    # 模型只回了句开场白 / 没有「支持/推断/无依据」任何标记 → 不算判过
    assert RunnersDocMixin._assertion_has_judgment("") is False
    assert RunnersDocMixin._assertion_has_judgment("好的，我来核对一下。") is False


def test_build_assertion_check_prompt_contains_facts_and_instruction():
    p = RunnersDocMixin._build_assertion_check_prompt("事实清单", "结论正文")
    assert "事实清单" in p
    assert "结论正文" in p
    assert "支持" in p and "推断" in p and "无依据" in p
    assert "不要改写" in p or "不改写" in p


# ---------------------------------------------------------------------------
# _run_assertion_self_check 边界
# ---------------------------------------------------------------------------
class _LLM:
    """可控的 run_agent_stream 桩：按预设文本流式返回 content 事件。"""

    def __init__(self, text=None, error=False, config=None):
        self.text = text or ""
        self.error = error
        self.config = config or {}

    async def run_agent_stream(self, agent_type, prompt, **kwargs):
        if self.error:
            yield {"type": "error", "text": "gateway down"}
            return
        if self.text:
            yield {"type": "content", "text": self.text}


class _Runner(RunnersDocMixin):
    """带桩的最小实例：只提供 R2 用到的依赖。"""

    def __init__(self, llm, detection_result):
        self.llm = llm
        self._det = detection_result

    async def _realized_detection(self, requirement_id, codebase_id=None):
        return self._det


def _det(facts_lines, any_hit=True):
    return facts_lines, {"角色"}, any_hit


def test_self_check_no_facts_returns_empty():
    r = _Runner(_LLM(text="| x | 支持 |"), _det([], any_hit=False))
    out = asyncio.run(r._run_assertion_self_check(
        {"id": "research"}, "req:1", "## 可行性结论\n判定：已实现"))
    assert out == ""


def test_self_check_channel_failure_returns_empty():
    r = _Runner(_LLM(error=True), _det(["# 事实", "- 类"]))
    out = asyncio.run(r._run_assertion_self_check(
        {"id": "research"}, "req:1", "## 可行性结论\n判定：已实现"))
    assert out == ""


def test_self_check_zero_judgment_returns_empty():
    # 模型回了内容但没有「支持/推断/无依据」标记 → 零判定，返回空串
    r = _Runner(_LLM(text="好的，收到。"), _det(["# 事实", "- 类"]))
    out = asyncio.run(r._run_assertion_self_check(
        {"id": "research"}, "req:1", "## 可行性结论\n判定：已实现"))
    assert out == ""


def test_self_check_valid_judgment_returns_table():
    table = "| 草稿判断 | 核对结果 | 依据 |\n|---|---|---|\n| 已实现 | 支持 | 调度任务 |"
    r = _Runner(_LLM(text=table), _det(["# 事实", "- 类"]))
    out = asyncio.run(r._run_assertion_self_check(
        {"id": "research"}, "req:1", "## 可行性结论\n判定：已实现"))
    assert "支持" in out
    assert "调度任务" in out


def test_self_check_empty_conclusion_returns_empty():
    r = _Runner(_LLM(text="| x | 支持 |"), _det(["# 事实"]))
    out = asyncio.run(r._run_assertion_self_check(
        {"id": "research"}, "req:1", ""))
    assert out == ""
