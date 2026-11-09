"""「自问自答」型待确认项清洗回归。

背景：research 是逐条枚举代码事实（枚举值 / 配置项 / 常量 / 类方法）的调研报告。
模型偶尔在正文已把某标识符型事实陈述为既定结论，却又在 `## 待确认事项` 以「是否已…/
是否正确…」的核实口吻重新提问，制造无意义的确认阻塞下游。

本用例锁住 `StagePendingMixin.cleanup_self_answered_pending`：
1. 正文已陈述的代码标识符型事实（YESHANG_CARD / optType=11），其「核实问句型」待确认项
   被自动移除；
2. 真正的决策项（是否新增 / 是否需要 / 是否应 等未发生动作，且引用中文业务名词）
   不被误删；
3. 标识符只在待确认章节出现、正文未陈述时，保留该待确认项（避免误判）；
4. 被掏空的「待确认事项」章节被一并删除；
5. 无命中时原样返回。
"""

from forge.stage_pending import StagePendingMixin


# 复现用户报告的「冶商购物卡」场景：正文已说明枚举含 YESHANG_CARD 且 optType=11，
# 待确认事项里却用核实口吻重新提问。
RESEARCH_YESHANG = """# 需求调研报告（冶商购物卡）

## 一、可行性结论

结论：已实现（主体已实现）。PaymentType 枚举已包含 YESHANG_CARD（optType=11 已配置），
冶商购物卡支付能力已在代码中落地。

## 二、需求功能点 ↔ 现有实现对照表

| 需求功能点 | 参考实现 | 判定 |
| --- | --- | --- |
| 冶商购物卡支付 | PaymentType.YESHANG_CARD / PayChannelConfig(optType=11) | 直接复用 |

## 三、业务影响范围

涉及支付渠道扩展。

## 待确认事项

- [ ] PaymentType 枚举中 YESHANG_CARD 是否已注册并正确映射 optType=11
  - 建议：按现状实现
  - 影响：无
- [ ] 冶商购物卡是否需要在对账文件中新增一列交易来源
  - 建议：新增「购物卡」来源列
  - 影响：影响对账报表
"""

# 标识符仅在待确认章节出现、正文未陈述 → 应保留（避免误删真正的疑问）。
RESEARCH_ONLY_PENDING = """# 需求调研报告

## 一、可行性结论

结论：可实现。

## 二、业务影响范围

影响支付域。

## 待确认事项

- [ ] HttpClientUtil 是否已支持连接池
  - 建议：建议启用连接池
"""

# 真正的决策项（「是否需要」+ 中文业务名词）→ 不应被清洗。
RESEARCH_REAL_DECISION = """# 需求调研报告

## 一、可行性结论

结论：可实现。

## 二、业务影响范围

影响支付域。

## 待确认事项

- [ ] 冶商购物卡是否需要新增退款逆向流程
  - 建议：本期不接退款
"""


def test_self_answered_item_removed():
    out = StagePendingMixin.cleanup_self_answered_pending(RESEARCH_YESHANG)
    pending = StagePendingMixin.extract_pending_items(out)
    texts = [it["text"] for it in pending]
    # 自问自答项（YESHANG_CARD / optType 已在正文陈述）被移除
    assert not any("YESHANG_CARD" in t and "optType" in t for t in texts), texts
    # 真正的决策项（新增对账列）保留
    assert any("对账文件" in t for t in texts), texts
    # 正文未被改动
    assert "YESHANG_CARD" in out
    assert "optType=11" in out or "optType" in out


def test_identifier_only_in_pending_kept():
    out = StagePendingMixin.cleanup_self_answered_pending(RESEARCH_ONLY_PENDING)
    pending = StagePendingMixin.extract_pending_items(out)
    texts = [it["text"] for it in pending]
    # 正文未陈述 HttpClientUtil 的事实 → 保留疑问
    assert any("HttpClientUtil" in t for t in texts), texts


def test_real_decision_kept():
    out = StagePendingMixin.cleanup_self_answered_pending(RESEARCH_REAL_DECISION)
    pending = StagePendingMixin.extract_pending_items(out)
    texts = [it["text"] for it in pending]
    assert any("退款逆向流程" in t for t in texts), texts


def test_empty_pending_section_dropped():
    # 正文先陈述事实（PaymentType / YESHANG_CARD / optType），待确认项再核实提问 → 被移除后章节掏空
    doc = ("# 报告\n\nPaymentType 枚举已包含 YESHANG_CARD（optType=11 已配置）。\n\n"
           "## 待确认事项\n\n"
           "- [ ] PaymentType 枚举中 YESHANG_CARD 是否已注册并正确映射 optType=11\n"
           "  - 建议：按现状实现\n\n## 已确认事项\n\n- [x] 无缺口\n")
    out = StagePendingMixin.cleanup_self_answered_pending(doc)
    assert "## 待确认事项" not in out
    assert "## 已确认事项" in out


def test_no_hit_returns_unchanged():
    out = StagePendingMixin.cleanup_self_answered_pending(RESEARCH_REAL_DECISION)
    # 本样例无命中，内容应保持不变（仅末尾换行规整）
    assert "退款逆向流程" in out


def test_strip_pending_confirmed_sections():
    body = StagePendingMixin._strip_own_pending_confirmed_sections(RESEARCH_YESHANG)
    # 章节之外正文保留，章节内容被剥离
    assert "可行性结论" in body
    assert "## 待确认事项" not in body
    assert "## 已确认事项" not in body
