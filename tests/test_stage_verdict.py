"""结论值门禁：读「评审判定 / 通过率」的**值**，而不是只校章节形态。

背景（审查 P1-1）：`required_sections` 的 `must_contain` 里含「不通过」，于是
一份写着「综合评审结论：不通过」的报告能顺利过结构校验，再被点一下确认，下游就
拿着「已通过的评审」开工。本组测试锁定三件事：

1. **判据本身**：结论值 / 通过率的读法（含否定式罗列、表格逐项判定、多值取最低）；
2. **门禁接线**：`evaluate_confirm_gate` 真的会因此拦确认，且允许带责放行留痕；
3. **配置同源**：review / test 在 sdlc.yaml 里声明了判据，不是代码里写死阶段 id。
"""

import pytest

from forge.gate_service import UpstreamPendingError
from forge.stage_config import VERDICT_ACK_KEY, VERDICT_GATE_KEY
from forge.stage_verdict import evaluate_verdict, extract_conclusion, verdict_policy

REVIEW_POLICY = {"section": "综合评审结论|评审结论",
                 "fail_values": ["不通过"], "warn_values": ["有条件通过"]}
TEST_POLICY = {"section": "执行结果|执行概览",
               "min_pass_rate": 90, "rate_absent_fail_text": "未执行"}

REVIEW_FAIL = """# 业务逻辑审查报告

## 一、综合评审结论

**判定：不通过（存在 2 个阻塞级问题）**

根因：退款幂等键未落库，重复退款会二次扣款。

## 二、需求一致性核查

| 需求条目 | 实现位置 | 判定 |
|---|---|---|
| 退款 | /refund | 通过 |
"""

REVIEW_PASS = """# 业务逻辑审查报告

## 综合评审结论

结论：通过

| 维度 | 判定 |
|---|---|
| 安全 | 通过 |

- 不通过项：无
"""

REVIEW_CONDITIONAL = """# 业务逻辑审查报告

## 综合评审结论

结论：有条件通过（测试前须修复日志脱敏）

## 阻塞项清单

- 日志打印了手机号
"""


def _stage(policy):
    return {"id": "x", "label": "x", "verdict_policy": policy}


# ---------------------------------------------------------------- 判据本身
def test_reject_conclusion_blocks():
    out = evaluate_verdict(_stage(REVIEW_POLICY), REVIEW_FAIL)
    assert out["blocking"] is True
    assert out["conclusion"] == "fail"
    assert "verdict_reject" in out["codes"]
    assert out["items"]


def test_pass_conclusion_does_not_block_even_with_negated_list():
    """「不通过项：无」是否定式罗列，不是结论；表格逐行的「通过」也不能当总结论。"""
    out = evaluate_verdict(_stage(REVIEW_POLICY), REVIEW_PASS)
    assert out["conclusion"] == "pass"
    assert out["blocking"] is False


def test_conditional_conclusion_warns_without_blocking():
    out = evaluate_verdict(_stage(REVIEW_POLICY), REVIEW_CONDITIONAL)
    assert out["conclusion"] == "warn"
    assert out["blocking"] is False


def test_prefix_wins_over_later_negation():
    """`判定：通过（另有 2 项不通过项）` 的结论是「通过」——句首锚定优先，不被后文带偏。

    这类写法在真实评审报告里很常见（结论 + 遗留问题一条龙），整句搜索会误判为不合格，
    把一份合格的评审拦下来。
    """
    doc = "## 综合评审结论\n\n**判定：通过**，另有 2 项不通过项需后置修复\n"
    out = evaluate_verdict(_stage(REVIEW_POLICY), doc)
    assert out["conclusion"] == "pass" and out["blocking"] is False


def test_quoted_verdict_value_is_read():
    doc = "## 综合评审结论\n\n结论：「不通过」\n"
    assert evaluate_verdict(_stage(REVIEW_POLICY), doc)["blocking"] is True


def test_table_rows_alone_do_not_decide_conclusion():
    """结论章节里只有逐项判定表、没有总结论句时，不臆造结论（宁漏不误杀）。

    需求一致性核查表逐行写「通过」是逐项判定，不是本阶段的总结论；把它当结论会让
    真正的「不通过」被前面的行掩盖。
    """
    from forge.stage_sections import extract_section_block

    doc = ("## 综合评审结论\n\n| 需求 | 判定 |\n|---|---|\n"
           "| A | 通过 |\n| B | 通过 |\n")
    block = extract_section_block(doc, REVIEW_POLICY["section"])
    assert extract_conclusion(block, REVIEW_POLICY) is None
    assert evaluate_verdict(_stage(REVIEW_POLICY), doc)["blocking"] is False


def test_low_pass_rate_blocks_and_takes_minimum():
    doc = ("# 测试执行结果报告\n\n## 执行结果\n\n"
           "单测通过率：96%\n集成通过率：82%\n")
    out = evaluate_verdict(_stage(TEST_POLICY), doc)
    assert out["pass_rate"] == 82.0
    assert out["blocking"] is True
    assert "pass_rate_low" in out["codes"]


def test_pass_rate_above_threshold_passes():
    doc = "## 执行结果\n\n通过率：96%（48/50）\n"
    out = evaluate_verdict(_stage(TEST_POLICY), doc)
    assert out["pass_rate"] == 96.0
    assert out["blocking"] is False


def test_not_executed_blocks_when_rate_absent():
    doc = "## 执行结果\n\n执行用例数：0，通过率：未执行（缺少执行记录）\n"
    out = evaluate_verdict(_stage(TEST_POLICY), doc)
    assert out["pass_rate"] is None
    assert out["blocking"] is True
    assert "not_executed" in out["codes"]


def test_no_policy_means_no_gate():
    out = evaluate_verdict({"id": "research"}, "## 可行性结论\n\n不可实现\n")
    assert out["applicable"] is False and out["blocking"] is False


def test_invalid_policy_is_ignored_not_raised():
    """配置写坏了（缺 section / 阈值越界）不阻断主流程，也不假装在判。"""
    assert verdict_policy({"verdict_policy": {"fail_values": ["不通过"]}}) is None
    # 阈值越界只丢这一条约束，结论值判据仍生效
    pol = verdict_policy({"verdict_policy": {"section": "结论",
                                             "fail_values": ["不通过"],
                                             "min_pass_rate": 180}})
    assert pol is not None and pol["min_pass_rate"] is None
    assert pol["fail_values"] == ["不通过"]


# ---------------------------------------------------------------- 门禁接线
class _StubPipeline:
    def __init__(self, stage):
        self._stage = stage

    async def effective_pipeline(self, requirement_id):
        return {"stages": {"review": self._stage}}

    async def effective_stage(self, requirement_id, stage_id):
        return self._stage


class _StubConfig:
    def ledger_source_stage(self):
        return "research"

    def reflection_policy(self, stage_id, stage=None):
        return {"gate_on_confirm": False}


class _StubState:
    def __init__(self, content):
        self._content = content

    async def list_states(self, requirement_id):
        return {}

    def is_confirmed(self, state):
        return False

    async def get_state(self, requirement_id, stage_id, codebase_id=None):
        return {"status": "draft", "draft_content": self._content, "stage_id": stage_id}


def _svc(content, stage):
    from forge.gate_service import GateService

    async def no_pending(*a, **k):
        return []

    return GateService(state=_StubState(content), pipeline=_StubPipeline(stage),
                       config=_StubConfig(), extract_pending_items=no_pending,
                       get_own_pending=no_pending)


@pytest.mark.asyncio
async def test_gate_blocks_on_reject_and_ack_clears_it():
    stage = {"id": "review", "label": "评审",
             "verdict_policy": {"section": "综合评审结论",
                                "fail_values": ["不通过"]}}
    svc = _svc(REVIEW_FAIL, stage)

    with pytest.raises(UpstreamPendingError) as ei:
        await svc.evaluate_confirm_gate("requirements:x", "review")
    block = ei.value.pending[VERDICT_GATE_KEY]
    assert block["conclusion"] == "fail"
    assert block["items"]

    # 带责放行：只解这一条，且必须留下理由
    out = await svc.evaluate_confirm_gate(
        "requirements:x", "review",
        accept_verdict=True, accept_verdict_reason="已线下复核，问题可后置修复", by="张三")
    assert VERDICT_GATE_KEY not in out["pending"]
    ack = out["verdict_ack"]
    assert ack["reason"] == "已线下复核，问题可后置修复"
    assert ack["by"] == "张三"
    assert ack["conclusion"] == "fail"


@pytest.mark.asyncio
async def test_ack_does_not_clear_other_blocks():
    """带责放行只解结论值这一条：同时还有其它阻塞时不生效，不能一并放掉。

    与回归核验的 `accept_regression` 同构——先逐项确认完待确认项，再对结论值放行；
    否则「点了放行却还是 409」会被误读成按钮失效。
    """
    stage = {"id": "review", "label": "评审",
             "verdict_policy": {"section": "综合评审结论", "fail_values": ["不通过"]}}
    svc = _svc(REVIEW_FAIL, stage)

    async def one_pending(*a, **k):
        return [{"text": "是否保留旧接口的兼容"}]

    svc._get_own_pending = one_pending
    with pytest.raises(UpstreamPendingError) as ei:
        await svc.evaluate_confirm_gate(
            "requirements:x", "review", accept_verdict=True,
            accept_verdict_reason="先放行评审结论")
    # 两条阻塞都还在：放行不生效，也不留痕（没放行就没有可追溯的「已接受」）
    assert VERDICT_GATE_KEY in ei.value.pending
    assert ei.value.pending.get("review")


@pytest.mark.asyncio
async def test_conditional_pass_reports_warning_without_blocking():
    stage = {"id": "review", "label": "评审",
             "verdict_policy": {"section": "综合评审结论",
                                "fail_values": ["不通过"], "warn_values": ["有条件通过"]}}
    out = await _svc(REVIEW_CONDITIONAL, stage).evaluate_confirm_gate("requirements:x", "review")
    assert out["pending"] == {}
    assert out["verdict"]["conclusion"] == "warn"


@pytest.mark.asyncio
async def test_verdict_gate_is_recomputed_even_when_node_reports_passed():
    """双轨判据的唯一例外：节点上报「已通过」也要服务端自算结论值。

    节点的 sdlc.yaml 可能是旧版（没有 verdict_policy），它算出的 passed=true 会静默绕过
    本门禁——而「模型自评通过」正是这条门禁要拦的东西。所以 `pending_override` 为空时
    仍要重算（纯正则，零外部 IO）。
    """
    stage = {"id": "review", "label": "评审",
             "verdict_policy": {"section": "综合评审结论", "fail_values": ["不通过"]}}
    svc = _svc(REVIEW_FAIL, stage)
    with pytest.raises(UpstreamPendingError) as ei:
        await svc.evaluate_confirm_gate("requirements:x", "review", pending_override={})
    assert VERDICT_GATE_KEY in ei.value.pending


# ---------------------------------------------------------------- 配置同源
def test_sdlc_declares_verdict_policy_for_review_and_test():
    """判据来自阶段定义而非代码里的阶段 id：两个内置阶段都声明了，research 没有。"""
    from conftest import make_orchestrator

    o = make_orchestrator()
    review = o.get_stage("review")
    test = o.get_stage("test")
    assert review["verdict_policy"]["fail_values"] == ["不通过"]
    assert review["verdict_policy"]["warn_values"] == ["有条件通过"]
    assert test["verdict_policy"]["min_pass_rate"] == 90
    assert not o.get_stage("research").get("verdict_policy")


def test_ack_key_is_a_state_field_not_a_pending_key():
    """留痕字段与阻塞键必须分开：前者进 stage_states，后者只活在门禁清单里。"""
    assert VERDICT_ACK_KEY != VERDICT_GATE_KEY
