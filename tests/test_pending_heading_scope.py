"""章节标题归一 + 已确认章节普通列表项确认（2026-12-18 回归）。

现场：design 产出含正文小节 `### 设计约束（来自已确认决策）`，旧实现直接对原始标题
search「已确认」→ 整个小节被当成「已确认事项」章节，其下 4 条普通 `- ` 设计约束被抽成
「模型自述已确认」的待确认项；用户点确认时 `confirm_pending_item` 只认 `- [ ]` / `- [x]`，
报「未在阶段 design 中找到待确认项：…」。同文件还给「已确认事项」里模型自写的无勾选
普通列表项补上确认闭环，并锁住占位项判定不被以 `/` 开头的路径文案误伤。
"""

import asyncio

from forge.pending.pending_extract import PendingExtractMixin
from forge.stage_config import HUMAN_CONFIRMED_ITEMS_KEY
from forge.stage_constants import (
    heading_core,
    is_confirmed_heading,
    is_pending_heading,
    is_placeholder_pending_item,
)
from tests.conftest import make_orchestrator

REQ = "requirements:utreq"

DESIGN_DOC = """# 技术方案

## 总体设计

### 设计约束（来自已确认决策）

- 主选复用 `MerchantInfoManager` 已解密记录，避免逐行解密与逐行查库。
- 匹配口径为「解密后参数值 == `tripleMchId`」全量匹配并聚合去重 `shopId`。

## 待确认事项

- [ ] `/pageData` 的 HTTP 方法与类级 `@RequestMapping` 路径前缀
  - 建议：构建阶段代码核对类级注解与方法级注解后拼接真实路径

## 已确认事项

- [x] 三方商家参数分页查询已实现，本次直接复用
  - 决策意见：直接复用
"""


def _texts(items):
    return [it["text"] for it in items]


# ---------------------------------------------------------------- 标题归一
def test_heading_core_strips_parenthetical_and_numbering():
    assert heading_core("设计约束（来自已确认决策）") == "设计约束"
    assert heading_core("六、待确认事项") == "待确认事项"
    assert heading_core("9.1 补充说明") == "补充说明"
    assert is_confirmed_heading("已确认事项")
    assert is_confirmed_heading("六、已确认事项（本阶段）")
    assert is_pending_heading("待确认事项")
    assert is_pending_heading("六、待确认事项")
    # 关键回归：括注里的「已确认决策」不是已确认章节
    assert not is_confirmed_heading("设计约束（来自已确认决策）")
    assert not is_pending_heading("设计约束（来自待确认假设）")


def test_design_constraint_section_not_parsed_as_pending_items():
    """`### 设计约束（来自已确认决策）` 下的普通列表项不得成为待确认 / 已确认条目。"""
    assert PendingExtractMixin.extract_pending_items(DESIGN_DOC, include_checked=True) == [
        {"text": "`/pageData` 的 HTTP 方法与类级 `@RequestMapping` 路径前缀",
         "checked": False,
         "suggestion": "构建阶段代码核对类级注解与方法级注解后拼接真实路径",
         "impact": "", "needs_input": False, "input_hint": "", "confirmation": ""}
    ]
    confirmed = PendingExtractMixin.extract_confirmed_items(DESIGN_DOC)
    assert _texts(confirmed) == ["三方商家参数分页查询已实现，本次直接复用"]

    derived = PendingExtractMixin.derive_pending_items(
        DESIGN_DOC, ["三方商家参数分页查询已实现，本次直接复用"])
    assert _texts(derived) == ["`/pageData` 的 HTTP 方法与类级 `@RequestMapping` 路径前缀"]


def test_placeholder_detection_not_fooled_by_leading_slash():
    """以 `/` 开头的真实决策句不能被「首段为空」误判成否定占位项。"""
    assert not is_placeholder_pending_item(
        "`/pageData` 的 HTTP 方法与类级 `@RequestMapping` 路径前缀")
    assert not is_placeholder_pending_item("是否新增接口/字段")
    # 既有否定式占位仍须识别
    assert is_placeholder_pending_item("无")
    assert is_placeholder_pending_item("暂无待确认事项")
    assert is_placeholder_pending_item("本次无待确认事项")
    assert is_placeholder_pending_item("无（按现状实现）")
    assert is_placeholder_pending_item("N/A")


# ---------------------------------------------------------------- 确认闭环
def test_confirm_plain_bullet_item_in_confirmed_section():
    """「已确认事项」里模型自写的无勾选普通列表项：点确认应原地升级为 `- [x]` 并留痕。"""
    doc = (
        "# 方案\n\n## 已确认事项\n\n"
        "- 前端列表新增「使用店铺」列\n"
        "- 接口响应扩展 shopIds 字段\n"
    )
    orch = make_orchestrator()
    orch.state.put("design", "", doc, status="draft")

    pending = asyncio.run(orch.get_own_content_pending(REQ, "design", ""))
    assert _texts(pending) == ["前端列表新增「使用店铺」列", "接口响应扩展 shopIds 字段"]

    res = asyncio.run(orch.confirm_pending_item(
        REQ, "design", "前端列表新增「使用店铺」列", confirmation_input="仅查询期展示"))
    assert res["confirmed_content"].count("- [x]") == 1
    assert "- [x] 前端列表新增「使用店铺」列" in res["confirmed_content"]
    assert "  - 决策意见：仅查询期展示" in res["confirmed_content"]
    # 未确认的另一条仍是普通列表项，待确认清单只剩它
    assert "- 接口响应扩展 shopIds 字段" in res["confirmed_content"]

    st = asyncio.run(orch.state.get_state(REQ, "design", ""))
    assert st[HUMAN_CONFIRMED_ITEMS_KEY] == ["前端列表新增「使用店铺」列"]
    remaining = asyncio.run(orch.get_own_content_pending(REQ, "design", ""))
    assert _texts(remaining) == ["接口响应扩展 shopIds 字段"]


def test_confirm_does_not_touch_plain_bullet_outside_confirmed_section():
    """正文里同名普通列表项不在「已确认事项」章节内 → 不得被确认动作命中。"""
    doc = (
        "# 方案\n\n## 设计约束\n\n"
        "- 这是正文约束，不是待确认项\n\n## 已确认事项\n\n"
        "- [x] 已闭环结论\n"
    )
    orch = make_orchestrator()
    orch.state.put("design", "", doc, status="draft")
    try:
        asyncio.run(orch.confirm_pending_item(REQ, "design", "这是正文约束，不是待确认项"))
        raised = False
    except ValueError as e:
        raised = "未在阶段 design 中找到待确认项" in str(e)
    assert raised, "正文普通列表项不应被确认动作命中"


def test_strip_pending_section_keeps_design_constraint_section():
    """下游上下文剥离只针对真正的待确认/已确认章节，正文设计约束章节原样保留。"""
    from forge.pending.pending_strip import PendingStripMixin
    out = PendingStripMixin.strip_pending_section(DESIGN_DOC)
    assert "### 设计约束（来自已确认决策）" in out
    assert "主选复用 `MerchantInfoManager` 已解密记录" in out


# ---------------------------------------------------------------- 同类误判扫描（2026-12-18）
def test_heading_scope_requires_whole_section_name():
    """含关键词的正文小节不是确认章节：只有规范章节名（归一后整名）才算。"""
    assert is_pending_heading("待确认事项（重要）")
    assert is_pending_heading("7. 待确认事项 / 已确认事项")
    assert is_confirmed_heading("7. 待确认事项 / 已确认事项")
    # 正文小节：关键词只是修饰 / 括注 / 前缀
    assert not is_pending_heading("待确认风险")
    assert not is_confirmed_heading("已确认方案摘要")
    assert not is_confirmed_heading("上游已确认的技术方案")
    # 下游剥离改写出的标题仍算已确认章节（且不得被当成待确认）
    rewritten = "已确认决策（用户已拍板，直接采用，勿重新列入待确认事项）"
    assert is_confirmed_heading(rewritten)
    assert not is_pending_heading(rewritten)


def test_strip_pending_section_leaves_prose_pending_risk_section():
    """`## 待确认风险`（有序风险列表）不是决策清单：下游剥离不得改写成「已确认决策」。"""
    from forge.pending.pending_strip import PendingStripMixin
    doc = "# 调研\n\n## 待确认风险\n\n1. **风险甲**：需确认是否提供接口\n"
    out = PendingStripMixin.strip_pending_section(doc)
    assert out == doc
    assert "已确认决策（用户已拍板" not in out


def test_ledger_purge_does_not_treat_design_constraint_as_checklist():
    """台账清理只认真正的确认清单章节：`### 设计约束（来自已确认决策）` 内的 `[C-x]` 行不得被删。"""
    from forge.ledger.render import purge_ledger_entry_refs, purge_ledger_from_document
    doc = (
        "# 技术方案\n\n"
        "### 设计约束（来自已确认决策）\n\n"
        "- [C-1] 契约约束必须保留在正文里\n\n"
        "## 已确认事项\n\n"
        "- [x] [C-1] 已确认契约\n"
    )
    out = purge_ledger_entry_refs(doc, ["C-1"])
    assert "契约约束必须保留在正文里" in out
    assert "已确认契约" not in out

    out2 = purge_ledger_from_document(doc)
    assert "契约约束必须保留在正文里" in out2
    assert "已确认契约" not in out2


def test_required_section_not_satisfied_by_parenthetical_keyword():
    """章节契约按归一标题匹配：括注里的「表结构」不能顶替《数据模型》章节。"""
    from forge.stage_sections import validate_required_sections
    stage = {"required_sections": [
        {"id": "data_model", "match": "数据模型|表结构|实体模型|数据表"}]}
    fake = "## 设计\n\n### 既有实体（不新增字段、不改表结构）\n\n- 实体 A\n"
    res = validate_required_sections(stage, fake)
    assert res[0]["ok"] is False and res[0]["kind"] == "missing"

    real = "## 设计\n\n## 数据模型（不落库）\n\n- 实体 A\n"
    assert validate_required_sections(stage, real)[0]["ok"] is True


def test_facts_mask_pending_heading_ignores_parenthetical():
    """事实核验遮罩的待确认章判定同样先归一：括注里带关键词的正文小节不遮。"""
    from forge.facts.verify import mask_exempt_lines
    prose = "## 冲突识别（风险与待办）\nGhostService.java:12\n"
    masked, n = mask_exempt_lines(prose)
    assert n == 0 and "GhostService" in masked

    pending = "## 待确认事项（待核实）\nGhostService.java:12\n"
    masked2, n2 = mask_exempt_lines(pending)
    assert n2 >= 1 and "GhostService" not in masked2


def test_scope_verdict_skips_only_real_pending_section():
    """越界扫描的确认章豁免只认规范章节名：括注里带「待确认事项」的正文小节照扫。"""
    from forge.ledger.research import _scope_verdict_lines
    src = {"id": "cb_pay", "name": "支付系统"}
    peer = {"id": "cb_order", "name": "订单系统"}
    prose = ("# 报告\n\n## 影响说明（待确认事项见文末）\n"
             "- 订单系统：需扩展支付方式字段\n")
    assert len(_scope_verdict_lines(prose, src, [src, peer])) == 1

    pending = ("# 报告\n\n## 待确认事项\n"
               "- 订单系统：需扩展支付方式字段\n")
    assert _scope_verdict_lines(pending, src, [src, peer]) == []
