"""门禁只认人工确认痕——「自述不是证据」在确认链路的落地回归（2026-12-01）。

诊断背景（requirements:74ec1971 / research，真实数据）：模型把 18 个决策项直接预勾选
`- [x]` 甚至写进「## 已确认事项」章节，`human_confirmed_items` 为空，确认门静默放行。
新判据 `derive_pending_items`（运行门禁 / 确认门 / 看板确认入口同一函数）：
1. 待确认事项章节 `- [ ]` 照旧算待确认；
2. 待确认事项章节模型预勾选 `- [x]` 也算待确认（checked=True）；
3. 已确认事项章节无人工确认痕的条目也算待确认（source_section="confirmed"）；
4. 文案能对上 human_confirmed_items 的条目豁免（模糊匹配与确认动作同口径）；
5. 人工逐条确认后（confirm_pending_item），门禁放行。
"""

import asyncio

from forge.pending.pending_extract import PendingExtractMixin
from forge.stage_pending import StagePendingMixin

from conftest import CB_PAY, REQ, make_orchestrator


def _doc() -> str:
    return """# 技术方案（支付系统）

## 一、改动点

略。

## 待确认事项

- [ ] 未拍板决策甲
  - 建议：沿用现状
- [x] 模型预勾选决策乙
  - 建议：按现有枚举映射

## 已确认事项

- [x] 模型自述已确认决策丙
  - 决策意见：按现状实现
"""


def _texts(items):
    return [it["text"] for it in items]


# ---------------------------------------------------------------------------
# 纯函数判据
# ---------------------------------------------------------------------------

def test_extract_pending_items_default_excludes_checked():
    """历史口径不变：默认只收未勾选项（老调用方无感）。"""
    items = PendingExtractMixin.extract_pending_items(_doc())
    assert _texts(items) == ["未拍板决策甲"]
    # checked 字段对老调用方可见但值恒为 False
    assert all(it["checked"] is False for it in items)


def test_extract_pending_items_include_checked_flags_self_checked():
    """include_checked=True：模型预勾选项带 checked=True 一并返回。"""
    items = PendingExtractMixin.extract_pending_items(_doc(), include_checked=True)
    by_text = {it["text"]: it for it in items}
    assert by_text["未拍板决策甲"]["checked"] is False
    assert by_text["模型预勾选决策乙"]["checked"] is True
    # 子行吸附不回归：预勾选项的建议仍归自己
    assert by_text["模型预勾选决策乙"]["suggestion"] == "按现有枚举映射"


def test_derive_pending_counts_self_checked_and_self_confirmed():
    """三类来源：未勾选 / 预勾选 / 自写「已确认事项」都算待人工确认。"""
    items = PendingExtractMixin.derive_pending_items(_doc(), [])
    assert set(_texts(items)) == {"未拍板决策甲", "模型预勾选决策乙", "模型自述已确认决策丙"}
    by_text = {it["text"]: it for it in items}
    assert by_text["未拍板决策甲"]["source_section"] == "pending"
    assert by_text["未拍板决策甲"]["checked"] is False
    assert by_text["模型预勾选决策乙"]["source_section"] == "pending"
    assert by_text["模型预勾选决策乙"]["checked"] is True
    assert by_text["模型自述已确认决策丙"]["source_section"] == "confirmed"
    assert by_text["模型自述已确认决策丙"]["checked"] is True


def test_derive_pending_exempts_human_confirmed_texts():
    """人工确认痕（human_confirmed_items）豁免，模糊匹配与确认动作同口径。"""
    human = ["模型预勾选决策乙", "模型自述已确认决策丙"]
    items = PendingExtractMixin.derive_pending_items(_doc(), human)
    # 只剩从未被人工拍板的一条；带括注的复述同样能对上（宽松匹配）
    assert _texts(items) == ["未拍板决策甲"]

    items2 = PendingExtractMixin.derive_pending_items(_doc(), ["模型预勾选决策乙（全量沿用）"])
    assert "模型预勾选决策乙" not in _texts(items2)


def test_derive_pending_empty_content():
    assert PendingExtractMixin.derive_pending_items("", ["x"]) == []


# ---------------------------------------------------------------------------
# 门禁集成：get_own_pending（运行 / 确认 / 重新确认共用的唯一判据）
# ---------------------------------------------------------------------------

def _seed(orch, doc):
    orch.state.put("plan", CB_PAY, doc, status="draft")


def test_own_pending_blocks_self_confirmed_items():
    """模型自勾选 + 自写已确认事项 → 门禁照拦（旧口径会放行）。"""
    orch = make_orchestrator()
    _seed(orch, _doc())
    pending = asyncio.run(orch.get_own_pending(REQ, "plan", codebase_id=CB_PAY))
    assert set(_texts(pending)) == {"未拍板决策甲", "模型预勾选决策乙", "模型自述已确认决策丙"}


def test_own_pending_passes_after_human_confirmation():
    """人工逐条确认后（confirm_pending_item 留痕），对应条目退出待确认清单。"""
    orch = make_orchestrator()
    _seed(orch, _doc())
    for text in ("未拍板决策甲", "模型预勾选决策乙"):
        asyncio.run(orch.confirm_pending_item(
            REQ, "plan", text, codebase_id=CB_PAY))
    pending = asyncio.run(orch.get_own_pending(REQ, "plan", codebase_id=CB_PAY))
    # 两条已留人工确认痕；「模型自述已确认决策丙」从未被人工拍板 → 仍拦
    assert _texts(pending) == ["模型自述已确认决策丙"]


def test_own_pending_first_run_without_output_passes():
    """首次运行无产出 → 无待确认项 → 自然放行（不因新判据误拦首次运行）。"""
    orch = make_orchestrator()
    pending = asyncio.run(orch.get_own_pending(REQ, "plan", codebase_id=CB_PAY))
    assert pending == []


def test_stage_pending_mixin_exposes_derive():
    """编排器 Mixin 必须暴露 derive_pending_items（gate_service / api 注入依赖它）。"""
    orch = make_orchestrator()
    assert callable(getattr(orch, "derive_pending_items", None))
    # 类访问在 py3.10+ 会解包 staticmethod 描述符为普通函数，能调用即视为暴露
    assert callable(StagePendingMixin.derive_pending_items)


# ---------------------------------------------------------------------------
# 已确认区与待确认区互斥（2026-12-23 截图实测）
# ---------------------------------------------------------------------------

def _mixed_doc() -> str:
    return """# 技术方案

## 待确认事项

- [ ] 未拍板决策甲
  - 建议：沿用现状

## 已确认事项

- [x] 模型自述已确认决策丙
  - 决策意见：按现状实现
- [x] 人工确认决策丁
  - 决策意见：采用丁方案
"""


def test_derive_confirmed_items_excludes_self_confirmed_pending():
    """模型自述已确认但无人工痕的条目只在待确认区出现，不在已确认区冒充闭环。"""
    doc = _mixed_doc()
    pending = PendingExtractMixin.derive_pending_items(doc, ["人工确认决策丁"])
    assert set(_texts(pending)) == {"未拍板决策甲", "模型自述已确认决策丙"}

    confirmed = PendingExtractMixin.derive_confirmed_items(doc, pending)
    assert _texts(confirmed) == ["人工确认决策丁"]
    assert confirmed[0]["decision"] == "采用丁方案"


def test_derive_confirmed_items_matches_punctuation_drift():
    """两区文案全半角 / 标点轻微漂移时仍按 match_decision_text 同口径互斥。"""
    pending = [{"text": "预发环境页面入口为 http://a.cn:1024/#/p，接口为 POST /pageData，请求头 token 已提供"}]
    doc = ("## 已确认事项\n\n"
           "- [x] 预发环境页面入口为 http://a.cn:1024/#/p, 接口为 POST /pageData, 请求头 token 已提供\n"
           "  - 决策意见：直接采用该入口与接口\n")
    assert PendingExtractMixin.derive_confirmed_items(doc, pending) == []


def test_derive_confirmed_items_keeps_all_when_no_pending():
    """无待确认项时（全部已人工确认）已确认区照常展示全部条目。"""
    doc = _mixed_doc()
    assert _texts(PendingExtractMixin.derive_confirmed_items(doc, [])) == [
        "模型自述已确认决策丙", "人工确认决策丁"]
    orch = make_orchestrator()
    assert callable(StagePendingMixin.derive_confirmed_items)
