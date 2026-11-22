"""确认门禁报错文案：区分「上游阶段待确认」与「本阶段门禁」。

对应事故（2026-11-15）：台账条目被改脏 / 删掉后确认 plan，409 message 写成
「上一阶段待确认事项未全部确认：跨系统交互契约（interaction_ledger）尚有 1 项待确认」——
台账是需求级共享产物，既不是「上一阶段」，也不需要去上游阶段逐项点确认。用户按这句话
去 research 阶段找待办，什么也找不到。

判定口径：
  - key == 当前阶段 id            → 本阶段自身的待确认事项；
  - key ∈ 伪阶段门禁 key 集合      → 本阶段门禁（产出格式 / 章节契约 / 台账 / 反思）；
  - 其余 key                      → 真·上游阶段，保持「上一阶段待确认事项未全部确认」原措辞。
"""

from forge.stage_config import (LEDGER_RESEARCH_FORMAT_KEY, LEDGER_STAGE_ID,
                                RESEARCH_SECTIONS_KEY, REFLECTION_GATE_KEY)
from forge.stage_gate import UpstreamPendingError


def _msg(pending, **kw):
    return str(UpstreamPendingError(pending, **kw))


def test_ledger_gate_is_not_reported_as_upstream():
    msg = _msg({LEDGER_STAGE_ID: {"name": "跨系统交互契约",
                                  "items": [{"text": "C-4 契约修订待确认"}]}},
               stage_id="plan", stage_label="规划")
    assert "上一阶段" not in msg
    assert "本阶段规划（plan）门禁未通过" in msg
    # 台账条目数仍要如实报出，供前端定位
    assert "尚有 1 项待确认" in msg


def test_other_self_gates_also_excluded_from_upstream_wording():
    for key, name in ((REFLECTION_GATE_KEY, "验收反思"),
                      (RESEARCH_SECTIONS_KEY, "章节契约（必备章节）"),
                      (LEDGER_RESEARCH_FORMAT_KEY, "研究产出的跨系统交互清单")):
        msg = _msg({key: {"name": name, "items": [{"text": "x"}]}},
                   stage_id="plan", stage_label="规划")
        assert "上一阶段" not in msg, key
        assert "本阶段规划（plan）门禁未通过" in msg, key


def test_real_upstream_keeps_original_wording():
    """纯上游场景文案不变：前端提示与既有交互按这句话对齐。"""
    msg = _msg({"research": {"name": "需求调研",
                             "items": [{"text": "a"}, {"text": "b"}]}},
               stage_id="plan", stage_label="规划")
    assert msg.startswith("上一阶段待确认事项未全部确认：")
    assert "需求调研（research）尚有 2 项待确认" in msg


def test_upstream_and_self_gate_are_listed_separately():
    msg = _msg({"research": {"name": "需求调研", "items": [{"text": "a"}]},
                REFLECTION_GATE_KEY: {"name": "验收反思", "items": [{"text": "x"}]}},
               stage_id="plan", stage_label="规划")
    upstream_part, self_part = msg.split("本阶段门禁：")
    assert "需求调研（research）" in upstream_part
    assert "验收反思（reflection_gate）" not in upstream_part
    assert "验收反思（reflection_gate）" in self_part


def test_own_stage_pending_is_self_not_upstream():
    """本阶段自身的待确认事项（pending 以本阶段 id 为 key）不能算上游。"""
    msg = _msg({"research": {"name": "需求调研", "items": [{"text": "a"}]}},
               stage_id="research", stage_label="需求调研")
    assert "上一阶段" not in msg
    assert "本阶段自身待确认事项" in msg


def test_cleared_ledger_does_not_report_zero_items():
    """台账已清空未重建：条目数为 0，必须说原因而不是「尚有 0 项待确认」。"""
    msg = _msg({LEDGER_STAGE_ID: {"name": "跨系统交互契约", "items": [],
                                  "cleared": True,
                                  "reason": "台账已被清空且尚未重建"}},
               stage_id="plan", stage_label="规划")
    assert "尚有 0 项待确认" not in msg
    assert "台账已被清空且尚未重建" in msg
