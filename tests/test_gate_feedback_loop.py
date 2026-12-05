"""确认门驳回反馈闭环：409 落反馈 → run_stage 注入 → 新稿落库清环。

对应诉求：人工确认门提示的错误信息不能只是「一句报错」——要形成
「拦截 → 意见落库 → 带反馈重跑 → 门禁重判」的闭环。本组用例锁住三个环节：

1. `_self_gate_feedback`：只把「重跑本阶段能解决」的结构类门禁（章节契约 /
   交互格式 / 结论值）落成反馈；上游待确认类阻塞不落（重跑解不了，注入只会误导）。
2. `_build_gate_feedback_block`：反馈块逐条列出意见 + <PREVIOUS_OUTPUT> 包裹上一轮
   产出（定向修订而非空白重写）；空反馈返回空串（不注入空块）。
3. `set_gate_feedback`：落库 / 清除（None 即清），新草稿落库后必须清环。
"""

import asyncio

from forge.api.confirm import _self_gate_feedback
from forge.stage_config import (
    LEDGER_RESEARCH_FORMAT_KEY,
    RESEARCH_SECTIONS_KEY,
    VERDICT_GATE_KEY,
    GATE_FEEDBACK_KEY,
)
from forge.stage_orchestrator import StageOrchestrator
from forge.stage_store import StageStateStore


class FakeForgeDB:
    """内存版阶段状态后端：只实现 StageStateStore 需要的三个方法。"""

    def __init__(self):
        self.records = {}

    async def ensure_schema(self):
        return None

    async def get_stage_state(self, rid):
        return self.records.get(rid)

    async def upsert_stage_state(self, rid, data):
        self.records[rid] = data


# ---------------- 1. 409 → 反馈落库内容的挑选 ----------------

def test_research_format_issues_are_picked():
    pending = {
        LEDGER_RESEARCH_FORMAT_KEY: {
            "name": "研究产出的跨代码库交互清单",
            "issues": ["缺少「跨代码库数据交互」专章", "交互表里 2 条接口引用核不到（疑似杜撰）"],
        },
        # 真·上游阻塞混在一起也不许落：重跑本阶段解不了它
        "research": {"name": "需求调研", "items": [{"text": "a"}]},
    }
    fb = _self_gate_feedback(pending)
    assert fb is not None
    assert fb["blocked_by"] == "research_interaction_format"
    assert "缺少「跨代码库数据交互」专章" in fb["issues"]
    assert "research" not in fb


def test_sections_and_verdict_are_picked_with_priority():
    pending = {
        RESEARCH_SECTIONS_KEY: {
            "entries": [{"section_id": "capability_gap", "guidance": "有标题但缺对照表",
                         "kind": "malformed"}],
        },
        VERDICT_GATE_KEY: {
            "items": [{"text": "综合评审结论为「不通过」"}],
            "codes": ["verdict_reject"], "conclusion": "reject", "pass_rate": 0.4,
        },
    }
    fb = _self_gate_feedback(pending)
    assert fb["blocked_by"] == "research_sections"  # 章节契约优先级高于结论值
    assert fb["sections"][0]["section_id"] == "capability_gap"
    assert "综合评审结论为「不通过」" in fb["items"]


def test_upstream_only_rejection_persists_nothing():
    """纯上游待确认：没有可注入的产出修订意见 → 返回 None（不落反馈）。"""
    assert _self_gate_feedback({"research": {"name": "需求调研",
                                             "items": [{"text": "a"}]}}) is None
    assert _self_gate_feedback({}) is None


# ---------------- 2. 反馈 → 提示词块 ----------------

def test_feedback_block_lists_issues_and_wraps_previous_output():
    fb = {
        "blocked_by": "research_sections",
        "issues": ["缺少「跨代码库数据交互」专章"],
        "sections": [{"section_id": "capability_gap", "guidance": "缺对照表", "kind": "missing"}],
        "items": ["综合评审结论为「不通过」"],
    }
    block = StageOrchestrator._build_gate_feedback_block(None, fb, "上一轮产出正文")
    assert "人工确认门驳回反馈" in block
    assert "缺少「跨代码库数据交互」专章" in block
    assert "缺失章节" in block and "capability_gap" in block
    assert "综合评审结论为「不通过」" in block
    assert "<PREVIOUS_OUTPUT>" in block and "上一轮产出正文" in block
    # 修订语义必须写明：不许空白重写
    assert "不要空白重写" in block


def test_malformed_section_is_told_to_rewrite_not_fill():
    fb = {"sections": [{"section_id": "capability_gap", "guidance": "有标题但缺对照表",
                        "kind": "malformed"}]}
    block = StageOrchestrator._build_gate_feedback_block(None, fb, "")
    assert "形态不符" in block


def test_empty_feedback_block_returns_empty_string():
    assert StageOrchestrator._build_gate_feedback_block(None, {}, "有产出") == ""
    assert StageOrchestrator._build_gate_feedback_block(
        None, {"issues": [], "sections": [], "items": []}, "有产出") == ""


# ---------------- 3. 反馈落库 / 清环 ----------------

def _store(tmp_path) -> StageStateStore:
    return StageStateStore(forge_db=FakeForgeDB(), state_dir=str(tmp_path))


def test_set_gate_feedback_roundtrip(tmp_path):
    store = _store(tmp_path)
    asyncio.run(store.set_gate_feedback(
        "abc12345", "research", {"blocked_by": "research_interaction_format",
                                 "issues": ["x"]}))
    st = asyncio.run(store.get_state("abc12345", "research"))
    assert st[GATE_FEEDBACK_KEY]["issues"] == ["x"]

    # None 即清环：新草稿落库后由 run_stage 调用，避免过期意见反复注入
    asyncio.run(store.set_gate_feedback("abc12345", "research", None))
    st2 = asyncio.run(store.get_state("abc12345", "research"))
    assert GATE_FEEDBACK_KEY not in st2


def test_set_gate_feedback_is_per_codebase(tmp_path):
    """多代码库下反馈按系统独立：A 系统的驳回不注入 B 系统的重跑。"""
    store = _store(tmp_path)
    asyncio.run(store.set_gate_feedback("abc12345", "research", {"issues": ["A 系统的问题"]},
                                        codebase_id="cb_a"))
    st_b = asyncio.run(store.get_state("abc12345", "research", codebase_id="cb_b"))
    assert st_b is None or GATE_FEEDBACK_KEY not in (st_b or {})
