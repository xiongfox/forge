"""intake 澄清轮（规则模板）的纯函数测试。

锁定：
- should_clarify 的阈值判定（剥离 Markdown 后 <200 字符）；
- generate_clarifications 的信号词命中 / 兜底 / 上限；
- init_clarification 的触发与字段结构；
- clarification_block 只注入已答题、未触发/全空返回空串。
"""

from forge.clarification import (
    CLARIFY_MAX_QUESTIONS,
    should_clarify,
    generate_clarifications,
    init_clarification,
    clarification_block,
)# ---------------------------------------------------------------------------
# should_clarify
# ---------------------------------------------------------------------------
def test_should_clarify_short_content():
    assert should_clarify("优化订单导出性能") is True


def test_should_clarify_long_content():
    long_text = "需求：订单导出性能优化\n\n" + "背景描述 " * 80  # 远超 200 字符
    assert should_clarify(long_text) is False


def test_should_clarify_strips_markdown():
    # 大量 Markdown 格式膨胀、真实信息量极低 → 仍触发
    noisy = ("# " * 30) + ("**加粗**" * 20) + ("- 列表项" * 5)
    # 剥离后实际内容远少于 200
    assert should_clarify(noisy) is True


def test_should_clarify_empty():
    assert should_clarify("") is True


# ---------------------------------------------------------------------------
# generate_clarifications
# ---------------------------------------------------------------------------
def test_generate_clarifications_respects_max():
    qs = generate_clarifications("任意标题", "任意内容")
    assert len(qs) <= CLARIFY_MAX_QUESTIONS


def test_generate_clarifications_hit_signal_orders_first():
    # 正文命中「性能」「数据」信号 → 这两维的针对性题应排在兜底题之前
    qs = generate_clarifications("导出", "要求性能高、数据来自订单表")
    keys = [q["key"] for q in qs]
    # 命中维度：constraint(性能)、data_source(数据) 应出现在未命中维度之前
    assert keys.index("constraint") < keys.index("scope")
    assert keys.index("data_source") < keys.index("scope")


def test_generate_clarifications_has_labels_and_questions():
    for q in generate_clarifications("t", "c"):
        assert q["key"]
        assert q["label"]
        assert q["question"]


# ---------------------------------------------------------------------------
# init_clarification
# ---------------------------------------------------------------------------
def test_init_clarification_triggers_on_short():
    clar = init_clarification("订单导出", "优化性能")
    assert clar is not None
    assert clar["status"] == "pending"
    assert len(clar["questions"]) <= CLARIFY_MAX_QUESTIONS
    assert clar["answers"] == {}


def test_init_clarification_none_on_long():
    long_text = "需求正文 " * 100
    assert init_clarification("t", long_text) is None


# ---------------------------------------------------------------------------
# clarification_block
# ---------------------------------------------------------------------------
def test_clarification_block_empty_when_no_record():
    assert clarification_block(None) == ""
    assert clarification_block({}) == ""


def test_clarification_block_empty_when_unanswered():
    clar = {"questions": [{"key": "a", "label": "验收", "question": "q"}],
            "answers": {}, "status": "pending"}
    assert clarification_block({"clarification": clar}) == ""


def test_clarification_block_only_injects_answered():
    clar = {
        "questions": [
            {"key": "a", "label": "验收", "question": "q1"},
            {"key": "b", "label": "边界", "question": "q2"},
        ],
        "answers": {"a": "完成即可"},
        "status": "pending",
    }
    block = clarification_block({"clarification": clar})
    assert "验收" in block
    assert "完成即可" in block
    # 未答的 b 绝不注入
    assert "边界" not in block


def test_clarification_block_skips_blank_answers():
    clar = {
        "questions": [{"key": "a", "label": "验收", "question": "q1"}],
        "answers": {"a": "   "},  # 空白答案
        "status": "pending",
    }
    assert clarification_block({"clarification": clar}) == ""


def test_clarification_block_full_answered():
    clar = {
        "questions": [{"key": "a", "label": "验收标准", "question": "q"}],
        "answers": {"a": "P95 < 500ms"},
        "status": "answered",
    }
    block = clarification_block({"clarification": clar})
    assert "需求澄清" in block
    assert "P95 < 500ms" in block


# ---------------------------------------------------------------------------
# requirement_content 注入（content_service 单一注入点）
# ---------------------------------------------------------------------------
def test_requirement_content_injects_clarification():
    import asyncio
    from forge.content_service import ContentService

    class _DB:
        def __init__(self, req):
            self._req = req

        async def get_requirement(self, _rid):
            return self._req

    req = {
        "name": "订单导出",
        "content": "优化性能",
        "clarification": {
            "questions": [
                {"key": "acceptance", "label": "验收标准", "question": "q"},
                {"key": "scope", "label": "边界范围", "question": "q"},
            ],
            "answers": {"acceptance": "P95 < 500ms"},
            "status": "pending",
        },
    }
    svc = ContentService(db=_DB(req), state=None, llm=None)
    out = asyncio.run(svc.requirement_content("req:1"))
    # 正文照常
    assert "优化性能" in out
    # 已答澄清注入
    assert "P95 < 500ms" in out
    assert "验收标准" in out
    # 未答维度不注入
    assert "边界范围" not in out


def test_requirement_content_no_clarification_unchanged():
    import asyncio
    from forge.content_service import ContentService

    class _DB:
        async def get_requirement(self, _rid):
            return {"name": "x", "content": "正文"}

    svc = ContentService(db=_DB(), state=None, llm=None)
    out = asyncio.run(svc.requirement_content("req:1"))
    assert out == "## 需求: x\n\n正文"
