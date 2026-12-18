"""forge · 验收反思闭环（Reflection Loop）测试。

覆盖设计文档第 10 节验收要点：
1. 修复重跑提示词注入上一轮产出（F1）；
2. 确认门 409（reflection_unmet / reflection_stale）+ 豁免留痕（F3）；
3. 编辑后 reflection_stale → re-reflect 清除（F5）；
4. 仅格式类 unmet + auto_fix=on_format → 自动触发一次修复重跑；质量类不触发（F7）；
5. 连续两轮 unmet 不降 → reflection_stalled=true，自动修复停用（F6/F7）；
6. 下游 run 的 inputs 含上游豁免风险块（F4）；
7. confirm_without_run 阶段无 reflection 时不拦截（build 外部完成场景回归）；
8. source 标签确定性归类（section_contract / interaction_gate / objective / llm / met）。
"""

import os
import shutil
from pathlib import Path

import pytest

from forge.stage_orchestrator import StageOrchestrator
from forge.stage_config import (
    REFLECTION_STALE_KEY,
    REFLECTION_GATE_KEY,
    CONFIRM_EXEMPTIONS_KEY,
)
from forge.reflection_verdict import preserve_objective_unmet
from forge.stage_gate import UpstreamPendingError
from forge.stage_store import StageStateStore
from tests.conftest import make_orchestrator, REQ

# ---- 反思样本（经后端确定性 source 归类后的形态）----
FORMAT_REFLECTION = lambda: {
    "overall": "partial", "summary": "",
    "items": [{"criterion": "缺跨代码库数据交互专章", "met": False,
               "comment": "补专章", "source": "interaction_gate"}],
    "suggestions": ["补专章"], "checked": 1, "unmet": 1,
}
QUALITY_REFLECTION = lambda: {
    "overall": "partial", "summary": "",
    "items": [{"criterion": "业务逻辑不严谨", "met": False, "comment": "", "source": "llm"}],
    "suggestions": [], "checked": 1, "unmet": 1,
}
PASS_REFLECTION = lambda: {
    "overall": "pass", "summary": "",
    "items": [{"criterion": "a", "met": True, "comment": "", "source": "met"}],
    "suggestions": [], "checked": 1, "unmet": 0,
}


# ---------------------------------------------------------------------------
# 纯单元：F1 修复反馈块渲染
# ---------------------------------------------------------------------------
def test_fix_feedback_block_renders(orch: StageOrchestrator):
    refl = FORMAT_REFLECTION()
    block = orch._build_fix_feedback_block(refl, "PRIOR OUTPUT TEXT")
    assert "PRIOR OUTPUT TEXT" in block
    assert "<PREVIOUS_OUTPUT>" in block
    assert "缺跨代码库数据交互专章" in block
    # 无反思 / 无未达标 → 空串（不注入）
    assert orch._build_fix_feedback_block(None, "x") == ""
    assert orch._build_fix_feedback_block(PASS_REFLECTION(), "x") == ""


# ---------------------------------------------------------------------------
# 纯单元：source 标签确定性归类（F7 依据）
# ---------------------------------------------------------------------------
def test_classify_reflection_sources(orch: StageOrchestrator):
    verifications = [{"label": "本地构建/编译", "passed": False}]
    data = {"items": [
        {"criterion": "已实现结论", "met": True, "comment": ""},
        {"criterion": "跨代码库数据交互专章缺失", "met": False, "comment": ""},
        {"criterion": "本地构建/编译未通过", "met": False, "comment": ""},
        {"criterion": "业务逻辑不严谨", "met": False, "comment": ""},
    ]}
    out = orch._classify_reflection_sources({}, "", [], verifications, data)
    src = [i["source"] for i in out["items"]]
    assert src[0] == "met"
    assert src[1] == "interaction_gate"
    assert src[2] == "objective"
    assert src[3] == "llm"


def test_classify_reflection_sources_strict_keywords(orch: StageOrchestrator):
    """收窄回归：裸词「契约 / 交互 / 对接」不再归 interaction_gate（格式类）。

    「前端原型已与后端接口契约对齐」是单系统实质质量标准——旧关键词表按裸词
    「契约」命中会把它归成格式类，F7 就可能对实质质量问题自动重跑。
    """
    data = {"items": [
        {"criterion": "前端原型已与后端接口契约对齐", "met": False, "comment": ""},
        {"criterion": "含接口契约、数据模型、关键改动点", "met": False, "comment": ""},
        {"criterion": "对端系统的接口清单已梳理", "met": False, "comment": ""},
    ]}
    out = orch._classify_reflection_sources({}, "", [], [], data)
    src = [i["source"] for i in out["items"]]
    assert src[0] == "llm"
    assert src[1] == "llm"
    assert src[2] == "interaction_gate"  # 「对端系统」是跨系统级明确标记，仍命中


# ---------------------------------------------------------------------------
# 纯单元：全量重判保护 preserve_objective_unmet（re-reflect 不翻案客观事实）
# ---------------------------------------------------------------------------
def _old_obj_item():
    return {"criterion": "本地构建/编译通过", "met": False,
            "comment": "构建失败", "source": "objective"}


def test_preserve_objective_unmet_blocks_flip():
    fresh = {"overall": "partial", "checked": 1, "unmet": 0,
             "items": [{"criterion": "本地构建/编译通过", "met": True,
                        "comment": "正文称已构建", "source": "llm"}]}
    out = preserve_objective_unmet([_old_obj_item()], fresh)
    it = out["items"][0]
    assert it["met"] is False  # 客观事实不许文字翻案
    assert "不因文字重判翻案" in it["comment"]
    assert out["unmet"] == 1 and out["overall"] == "fail"
    assert out["objective_preserved"] is True


def test_preserve_objective_unmet_keeps_unmet_untouched():
    fresh = {"overall": "partial", "checked": 1, "unmet": 1,
             "items": [{"criterion": "本地构建/编译通过", "met": False,
                        "comment": "仍未通过", "source": "llm"}]}
    out = preserve_objective_unmet([_old_obj_item()], fresh)
    assert out["items"][0]["met"] is False
    assert "objective_preserved" not in out  # 无改动不置标记、不加注释


def test_preserve_objective_unmet_section_pass_allows_flip():
    old = {"criterion": "现状分析章节完整", "met": False,
           "comment": "缺章", "source": "section_contract"}
    fresh = {"overall": "partial", "checked": 1, "unmet": 0,
             "items": [{"criterion": "现状分析章节完整", "met": True,
                        "comment": "已补写", "source": "llm"}]}
    # 章节校验当前仍有失败 → 保守不翻案
    out1 = preserve_objective_unmet([old], fresh, all_sections_pass=False)
    assert out1["items"][0]["met"] is False
    # 章节确定性校验当前全部通过 → 现实已变，允许翻案
    out2 = preserve_objective_unmet([old], fresh, all_sections_pass=True)
    assert out2["items"][0]["met"] is True


def test_preserve_objective_unmet_respects_deterministic_pass():
    old = {"criterion": "现状分析章节完整", "met": False,
           "comment": "缺章", "source": "section_contract"}
    fresh = {"overall": "pass", "checked": 1, "unmet": 0,
             "items": [{"criterion": "现状分析章节完整", "met": True,
                        "comment": "章节校验通过", "source": "section_pass"}]}
    # 新判定本身带确定性通过信号（section_pass），比旧结论硬 → 不翻回
    out = preserve_objective_unmet([old], fresh, all_sections_pass=None)
    assert out["items"][0]["met"] is True
    assert "objective_preserved" not in out


# ---------------------------------------------------------------------------
# 纯单元：单系统豁免（绑定 <2 系统时，「跨代码库数据交互」类验收项不适用）
# ---------------------------------------------------------------------------
def test_single_system_exemption(orch: StageOrchestrator):
    # research 验收 #5：以「当绑定多个代码库时」开头、要求跨代码库数据交互专章
    acc = [
        "已给出明确的可行性结论",
        "当绑定多个代码库时，已在「跨代码库数据交互」专章以系统要求的表格梳理代码库之间的"
        "数据交互（同步接口调用 / 异步 MQ 消息 / 共享存储 / 定时任务）…该条为强制项…",
    ]

    # 单系统：跨库专章项应被强制判为满足（N/A），unmet 归零、overall 升为 pass
    data_single = {"overall": "partial", "summary": "", "checked": 2, "unmet": 1,
                   "items": [
                       {"criterion": "已给出明确的可行性结论", "met": True, "comment": ""},
                       {"criterion": "缺失强制要求的「跨代码库数据交互」专章及指定表头",
                        "met": False, "comment": "违反强制项"},
                   ], "suggestions": []}
    out1 = orch._apply_single_system_exemption(data_single, acc, 1)
    assert out1["items"][1]["met"] is True
    assert "单系统" in out1["items"][1]["comment"]
    assert out1["items"][1]["source"] == "single_system_exempt"
    assert out1["unmet"] == 0
    assert out1["overall"] == "pass"

    # 多系统（绑定 2 个）：同输入不应豁免，保持 met=false
    data_multi = {"overall": "partial", "summary": "", "checked": 2, "unmet": 1,
                  "items": [
                      {"criterion": "已给出明确的可行性结论", "met": True, "comment": ""},
                      {"criterion": "缺失强制要求的「跨代码库数据交互」专章及指定表头",
                       "met": False, "comment": "违反强制项"},
                  ], "suggestions": []}
    out2 = orch._apply_single_system_exemption(data_multi, acc, 2)
    assert out2["items"][1]["met"] is False
    assert out2["unmet"] == 1

    # 单系统但 acceptance 不含「多系统条件类」关键词：不应误伤真正的质量问题
    acc_plain = ["已给出明确的可行性结论", "业务逻辑严谨"]
    data_plain = {"overall": "partial", "summary": "", "checked": 1, "unmet": 1,
                  "items": [{"criterion": "业务逻辑不严谨", "met": False, "comment": ""}],
                  "suggestions": []}
    out3 = orch._apply_single_system_exemption(data_plain, acc_plain, 1)
    assert out3["items"][0]["met"] is False
    assert out3["unmet"] == 1


# ---------------------------------------------------------------------------
# 纯单元：F7 自动修复决策
# ---------------------------------------------------------------------------
def test_auto_fix_decision(orch: StageOrchestrator):
    # 格式类 + 策略 on_format + 未超预算 + 未停滞 → 触发
    ok, why = orch._auto_fix_decision("research", FORMAT_REFLECTION(), False, 0)
    assert ok is True, why
    # 质量类未达标 → 不触发
    ok, why = orch._auto_fix_decision("research", QUALITY_REFLECTION(), False, 0)
    assert ok is False and "质量类" in why
    # 停滞 → 不触发
    ok, why = orch._auto_fix_decision("research", FORMAT_REFLECTION(), True, 0)
    assert ok is False and "停滞" in why
    # 无反思 → 不触发
    ok, _ = orch._auto_fix_decision("research", None, False, 0)
    assert ok is False
    # 预算耗尽（depth=1 时 next_depth=2>max_auto_fix=1）→ 不触发
    ok, why = orch._auto_fix_decision("research", FORMAT_REFLECTION(), False, 1)
    assert ok is False and "上限" in why
    # 策略关闭 → 不触发
    orig = orch.reflection_policy
    try:
        orch.reflection_policy = lambda sid: {"auto_fix": "off", "max_auto_fix": 1, "gate_on_confirm": True}
        ok, _ = orch._auto_fix_decision("research", FORMAT_REFLECTION(), False, 0)
        assert ok is False
    finally:
        orch.reflection_policy = orig


# ---------------------------------------------------------------------------
# 纯单元：F3 确认门 check_reflection_gate
# ---------------------------------------------------------------------------
async def test_reflection_gate_stale(orch: StageOrchestrator):
    orch.state.put("research", "", "# r", status="draft",
                   reflection=FORMAT_REFLECTION(), **{REFLECTION_STALE_KEY: True})
    g = await orch.check_reflection_gate(REQ, "research")
    assert g["ok"] is False and g["blocked_by"] == "reflection_stale"


async def test_reflection_gate_unmet(orch: StageOrchestrator):
    orch.state.put("research", "", "# r", status="draft", reflection=FORMAT_REFLECTION())
    g = await orch.check_reflection_gate(REQ, "research")
    assert g["ok"] is False and g["blocked_by"] == "reflection_unmet"
    assert g["items"] and g["suggestions"]


async def test_reflection_gate_ok_pass(orch: StageOrchestrator):
    orch.state.put("research", "", "# r", status="draft", reflection=PASS_REFLECTION())
    g = await orch.check_reflection_gate(REQ, "research")
    assert g["ok"] is True


async def test_reflection_gate_no_reflection_ok(orch: StageOrchestrator):
    # 无反思 → 不拦截（build 外部完成场景）
    orch.state.put("build", "", "# b", status="draft")
    g = await orch.check_reflection_gate(REQ, "build")
    assert g["ok"] is True


# ---------------------------------------------------------------------------
# F4 豁免传导下游输入
# ---------------------------------------------------------------------------
async def test_downstream_inputs_include_exemption(orch: StageOrchestrator):
    orch.state.put("research", "", "research confirmed content", status="confirmed",
                   **{CONFIRM_EXEMPTIONS_KEY: {
                       "reason": "先对齐 plan",
                       "unmet_snapshot": [{"criterion": "缺专章", "comment": "补专章"}]}})
    plan_stage = orch.get_stage("plan")
    inputs = await orch._confirmed_inputs(REQ, plan_stage)
    assert "research" in inputs
    block = inputs["research"]
    assert "带责确认风险" in block
    assert "缺专章" in block
    assert "先对齐 plan" in block


# ---------------------------------------------------------------------------
# 真实存储：收敛轨迹 / 停滞 / 保鲜 re-reflect / 豁免留痕
# ---------------------------------------------------------------------------
@pytest.fixture
def real_orch():
    # 用项目本地 tmp/ 作存储根，避开 /tmp（macOS /private/tmp 被 broker 拦截，
    # 会导致 tmp_path fixture 的 mkdir 抛 FileExistsError）。
    base = Path(__file__).resolve().parents[1] / "tmp"
    base.mkdir(parents=True, exist_ok=True)
    d = base / f"refl_{os.getpid()}_{id(real_orch)}"
    d.mkdir(parents=True, exist_ok=True)
    orch = make_orchestrator()
    store = StageStateStore(state_dir=str(d))
    orch.state = store
    orch.forge_db = None
    store.forge_db = None
    yield orch
    shutil.rmtree(d, ignore_errors=True)


async def test_save_draft_stalled_after_two_rounds(real_orch):
    st = real_orch.state
    rec = {"overall": "partial", "items": [{"criterion": "a", "met": False,
                                            "comment": "", "source": "llm"}],
           "unmet": 1, "checked": 1}
    await st.save_draft(REQ, "research", "out1", reflection=rec, iteration=0, fix_mode="run")
    await st.save_draft(REQ, "research", "out2", reflection=rec, iteration=1, fix_mode="reflection_fix")
    s = await st.get_state(REQ, "research")
    assert s["reflection_stalled"] is True
    # 达标轮打破停滞
    rec2 = PASS_REFLECTION()
    await st.save_draft(REQ, "research", "out3", reflection=rec2, iteration=2, fix_mode="reflection_fix")
    s = await st.get_state(REQ, "research")
    assert s["reflection_stalled"] is False


async def test_update_reflection_clears_stale(real_orch):
    st = real_orch.state
    await st.save_draft(REQ, "research", "out", reflection=PASS_REFLECTION())
    s = await st.get_state(REQ, "research")
    s[REFLECTION_STALE_KEY] = True
    await st._persist(REQ, "research", s)  # 注入过期标记（模拟人工编辑）
    s = await st.get_state(REQ, "research")
    assert s.get(REFLECTION_STALE_KEY) is True
    await st.update_reflection(REQ, "research", PASS_REFLECTION())
    s = await st.get_state(REQ, "research")
    assert s.get(REFLECTION_STALE_KEY) is not True


async def test_apply_reflection_stale_clears_stalled(real_orch):
    """三条置 stale 路径行为一致的锁：置过期必须顺带清停滞预警。

    此前人工编辑 / 采纳历史版本两处直接写字段、漏清 reflection_stalled，
    出现「手动改稿（基准已换）后自动修复仍被停滞拦住」的矛盾状态。
    """
    st = real_orch.state
    rec = {"overall": "partial", "items": [{"criterion": "a", "met": False,
                                            "comment": "", "source": "llm"}],
           "unmet": 1, "checked": 1}
    await st.save_draft(REQ, "research", "out1", reflection=rec, iteration=0, fix_mode="run")
    await st.save_draft(REQ, "research", "out2", reflection=rec, iteration=1, fix_mode="reflection_fix")
    s = await st.get_state(REQ, "research")
    assert s["reflection_stalled"] is True
    # 人工编辑路径的置标入口（api/stages 编辑接口同款调用）
    st.apply_reflection_stale(s)
    assert s[REFLECTION_STALE_KEY] is True
    assert s.get("reflection_stalled") is None  # 停滞预警已随基准变更一起清除


async def test_confirm_exemption_roundtrip(real_orch):
    # 上游 research 已确认（解锁下游 plan）；plan draft 带 unmet 反思
    await real_orch.state.save_draft(REQ, "research", "research content")
    await real_orch.state.confirm(REQ, "research")
    # plan 已启用章节契约门禁（status_analysis_with_diagram 须含 mermaid），
    # 这里给一份满足章节门禁的草稿，使「唯一阻塞源」仍是反思域（验证豁免逻辑）。
    plan_draft = (
        "# Plan\n\n"
        "## 现状分析\n\n"
        "```mermaid\nflowchart TD\n  A[现有模块] --> B[待改造点]\n```\n\n"
        "内容\n\n"
        "## 需求规模评估\n\n判定为 Feature。\n"
    )
    await real_orch.state.save_draft(REQ, "plan", plan_draft,
                                     reflection=FORMAT_REFLECTION())
    # 无豁免理由 → 409（仅反思域阻塞）
    with pytest.raises(UpstreamPendingError) as exc:
        await real_orch.confirm_stage(REQ, "plan")
    assert REFLECTION_GATE_KEY in exc.value.pending
    # 携带豁免理由 → 放行 + 留痕
    state = await real_orch.confirm_stage(REQ, "plan", exempt_reason="风险可接受，先推进")
    assert state.get("status") == "confirmed"
    ex = state.get(CONFIRM_EXEMPTIONS_KEY)
    assert ex and ex["reason"] == "风险可接受，先推进"
    assert ex["unmet_snapshot"]


# ---------------------------------------------------------------------------
# F1 注入 + F7 自动修复：run_stage 集成（桩掉 LLM / 代理 / 入库）
# ---------------------------------------------------------------------------
async def _drive_run(orch, fix_mode=None, reflection_factory=None):
    """用桩替换 LLM 相关调用，驱动一次 run_stage，返回 (run_doc 调用次数, 捕获的 fix_feedback 列表)。"""
    calls = {"n": 0}
    captured = []

    async def fake_run_doc(stage, requirement_id, provider, model,
                           code_changes="", codebase_id=None, fix_feedback=""):
        calls["n"] += 1
        captured.append(fix_feedback)
        yield {"type": "content", "text": "# 调研产出\n\n## 可行性结论\n结论：可实现。\n"}

    async def fake_reflect(*args, **kwargs):
        # 结论随事件流返回（与真实实现一致）：不写 singleton 属性，多系统并发不串扰
        data = reflection_factory() if reflection_factory else None
        if data is not None:
            yield {"type": "reflection_result", "data": data}
        yield {"type": "notice", "text": "fake reflect"}

    orch._run_doc = fake_run_doc
    orch._reflect_on_acceptance = fake_reflect
    orch._probe_proxy = lambda: True
    orch.default_provider = "ollama"
    orch.llm = type("L", (), {"default_provider": "ollama"})()
    async for _ in orch.run_stage("research", REQ, fix_mode=fix_mode):
        pass
    return calls["n"], captured


async def test_fix_mode_injects_previous_output(orch: StageOrchestrator):
    # 种子上一轮产出 + 反思，再以 reflection_fix 重跑，断言提示词含上一轮产出
    orch.state.put("research", "", "PRIOR OUTPUT TEXT", status="draft",
                   reflection=FORMAT_REFLECTION())
    n, captured = await _drive_run(orch, fix_mode="reflection_fix",
                                   reflection_factory=lambda: None)
    assert n == 1  # 无反思不再自动重跑
    assert captured and "PRIOR OUTPUT TEXT" in captured[0]
    assert "<PREVIOUS_OUTPUT>" in captured[0]


async def test_auto_fix_triggers_once_for_format(orch: StageOrchestrator):
    n, _ = await _drive_run(orch, reflection_factory=FORMAT_REFLECTION)
    assert n == 2  # 首轮 + 1 次自动修复重跑


async def test_auto_fix_skips_for_quality(orch: StageOrchestrator):
    n, _ = await _drive_run(orch, reflection_factory=QUALITY_REFLECTION)
    assert n == 1  # 质量类不自动修复
