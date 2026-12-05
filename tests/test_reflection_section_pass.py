"""章节契约已通过 ↔ 反思「缺章」误判的确定性纠正（与单系统豁免对称）。

事故背景：plan 产出明明含《代码库现状分析》与 Mermaid 图，反思仍判「缺现状分析」，
导致章节实际存在的产出被反复打回；而缺章自愈只处理真正的 kind=missing，无法自愈。
本文件锁住三件事：
1. 章节确定性通过时，纠正 LLM 的缺章误判（source=section_pass）；
2. 章节 malformed（有标题但缺 must_contain）时**不**纠正，形态问题仍交人工；
3. plan 阶段「规模评估」已进入 required_sections、业务语言纪律已含例外二口径。
"""

from pathlib import Path

from forge.stage_config import resolve_sdlc_config
from forge.stage_orchestrator import StageOrchestrator
from forge.stage_sections import validate_required_sections

ROOT = Path(__file__).resolve().parents[1]

_STAGE = {
    "id": "plan",
    "required_sections": [
        {"id": "status_analysis_with_diagram",
         "match": "现状分析|现状流程图|mermaid",
         "must_contain": "mermaid",
         "guidance": "缺「代码库现状分析」章节或其中未含 Mermaid 图"},
        {"id": "scale_assessment",
         "match": "规模评估|需求规模|规模判定",
         "must_contain": "Epic|Feature|BugFix|Enhancement|功能增强|缺陷修复|新功能",
         "guidance": "缺《需求规模评估》章节"},
    ],
}

# 两个必备章节都通过（现状分析含 mermaid，规模评估含 Feature）
_FULL_OK = """# 需求
## 一、代码库现状分析
主体现已实现扫码核销，详见流程图。

```mermaid
flowchart TD
  A[扫码] --> B[核销]
```

## 四、需求规模评估
判定为 Feature + Enhancement，影响面限于收银端，不新建独立服务。
"""

# 现状分析有标题但缺 mermaid → malformed；规模评估通过
_FULL_MALFORMED = """# 需求
## 一、代码库现状分析
主体现已实现扫码核销。

## 四、需求规模评估
判定为 Feature。
"""


def _data(*items):
    return {"overall": "partial", "summary": "", "checked": len(items),
            "unmet": sum(1 for i in items if not i["met"]),
            "items": [dict(i) for i in items], "suggestions": []}


# ---------------------------------------------------------------------------
# 纠正路径
# ---------------------------------------------------------------------------
def test_false_missing_is_corrected(orch: StageOrchestrator):
    data = _data(
        {"criterion": "已结合关联代码库做现状分析（定位 / 技术栈 / 既有能力与缺口）",
         "met": False, "comment": "未找到现状分析章节"},
        {"criterion": "已做规模评估（Epic/Feature 还是 BugFix/Enhancement）",
         "met": False, "comment": "全文未提及 Epic/Feature"},
    )
    out = orch._apply_section_pass_exemption(_STAGE, _FULL_OK, data)
    assert [i["met"] for i in out["items"]] == [True, True]
    assert out["items"][0]["source"] == "section_pass"
    assert "确定性校验已通过" in out["items"][0]["comment"]
    assert out["unmet"] == 0
    assert out["overall"] == "pass"


def test_already_met_items_untouched(orch: StageOrchestrator):
    data = _data({"criterion": "已做规模评估（Epic/Feature 还是 BugFix/Enhancement）",
                  "met": True, "comment": "已判定 Feature", "source": "met"})
    out = orch._apply_section_pass_exemption(_STAGE, _FULL_OK, data)
    assert out["items"][0]["source"] == "met"
    assert out["overall"] == "partial"  # 未变更则不动 overall


# ---------------------------------------------------------------------------
# 不纠正路径（防止把真问题也放过）
# ---------------------------------------------------------------------------
def test_malformed_section_not_corrected(orch: StageOrchestrator):
    """有标题但缺 must_contain（mermaid）属形态不符，不得纠正为满足。"""
    data = _data({"criterion": "现状与改动点已用流程图 / 时序图可视化说明（Mermaid）",
                  "met": False, "comment": "缺 Mermaid 图"})
    out = orch._apply_section_pass_exemption(_STAGE, _FULL_MALFORMED, data)
    assert out["items"][0]["met"] is False
    assert out["unmet"] == 1


def test_unrelated_long_criterion_untouched(orch: StageOrchestrator):
    """「业务语言纪律」这类长文本不得被章节 match 正则误命中。"""
    data = _data({"criterion": "业务语言纪律（全文档适用，唯一例外见下）：方案、需求规划等"
                              "均须用业务语言描述",
                  "met": False, "comment": "多处违规"})
    out = orch._apply_section_pass_exemption(_STAGE, _FULL_OK, data)
    assert out["items"][0]["met"] is False
    assert "source" not in out["items"][0]


def test_no_sections_declared_is_noop(orch: StageOrchestrator):
    data = _data({"criterion": "任意标准", "met": False, "comment": ""})
    out = orch._apply_section_pass_exemption({"id": "plan"}, _FULL_OK, data)
    assert out["items"][0]["met"] is False


# ---------------------------------------------------------------------------
# 配置守护：规模评估进了 required_sections，业务语言纪律含留痕区例外
# ---------------------------------------------------------------------------
_REAL_STAGES = resolve_sdlc_config(ROOT / "config" / "sdlc.yaml")["stages"]  # id -> stage
_PLAN = _REAL_STAGES["plan"]


def test_plan_declares_scale_assessment_section():
    ids = [s["id"] for s in _PLAN.get("required_sections") or []]
    assert "status_analysis_with_diagram" in ids
    assert "scale_assessment" in ids
    sec = [s for s in _PLAN["required_sections"] if s["id"] == "scale_assessment"][0]
    assert "规模评估" in sec["match"]
    assert "Epic" in sec["must_contain"]


def test_business_language_acceptance_has_trace_exception():
    """业务语言纪律必须同时声明：留痕区例外 + 业务名词非标识符。"""
    biz = [a for a in _PLAN["acceptance"] if a.startswith("业务语言纪律")]
    assert len(biz) == 1
    assert "例外二是" in biz[0] and "澄清留痕区" in biz[0]
    assert "美团提货券" in biz[0]


# ---------------------------------------------------------------------------
# 章节契约本身：缺章 → missing（可自愈），补齐 → ok
# ---------------------------------------------------------------------------
def test_scale_section_missing_then_ok():
    stage = {"required_sections": [_STAGE["required_sections"][1]]}
    miss = validate_required_sections(stage, "## 一、需求背景\n收银员扫码核销。")
    assert miss[0]["ok"] is False and miss[0]["kind"] == "missing"

    ok = validate_required_sections(stage, "## 四、需求规模评估\n判定为 Feature。")
    assert ok[0]["ok"] is True


def test_scale_section_title_without_verdict_is_malformed():
    stage = {"required_sections": [_STAGE["required_sections"][1]]}
    bad = validate_required_sections(stage, "## 四、需求规模评估\n后续再定。")
    assert bad[0]["ok"] is False and bad[0]["kind"] == "malformed"
