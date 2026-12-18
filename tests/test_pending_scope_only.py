"""「本次未调研某系统代码」这类**范围声明**不该出现在待确认清单里。

实测事故（2026-12-03）：需求同时绑定了订单系统与售后服务，订单系统那份 research 产出写
`- [x] 本次调研未包含「售后服务」系统代码，相关接口契约与字段映射需在对端系统调研后确认。`
（这是 scope_boundary_block 引导模型写的），于是这条一直挂在需求级待确认里，用户看到的是
「明明绑定了售后系统，系统却说没调研」——范围声明不是决策点，确认它确认不出任何结论。

不是所有带「未调研」的条目都该丢：若它同时在下结论（「因此需新增接口」），那是真的要人
拍板，静默丢弃等于把缺口藏了。两条边界都在这里守住。
"""

from forge.stage_constants import is_placeholder_pending_item
from forge.pending.pending_extract import PendingExtractMixin, is_scope_only_item


DOC = """# 技术方案调研

## 待确认事项

- [ ] 门店履约通道开关字段定义与存储方案

## 已确认事项

- [x] 本次调研未包含「售后服务」系统代码，相关接口契约与字段映射需在对端系统调研后确认。
- [x] 代码中存在 `IAfterSaleProvideRpcService`，具备售后协同 RPC 接口基础，但具体调用逻辑需确认。
- [x] 本次未注入「支付系统」代码，因此判定支付侧存在缺口，需新增回调接口。
"""


class TestScopeOnlyJudge:
    def test_pure_scope_note_is_dropped(self):
        assert is_scope_only_item(
            "本次调研未包含「售后服务」系统代码，相关接口契约与字段映射需在对端系统调研后确认。")
        assert is_scope_only_item("本次未注入「支付系统」代码，需对端确认。")
        assert is_scope_only_item("仅包含订单系统代码，其余系统本次不参与分析。")

    def test_inline_scope_note_is_dropped(self):
        """另一种语序：主语是被漏掉的系统（实测文案，出自售后服务那份产出）。"""
        assert is_scope_only_item(
            "订单系统代码未注入，其相关能力（鲸品云推送、回推、取消）均标注为"
            "「⚠️ 未验证（本次未调研该系统的代码）」，需依赖对端调研确认。")
        assert is_scope_only_item("支付系统代码本次未注入，相关字段映射待确认。")

    def test_decision_items_are_kept(self):
        # 真正的决策点：要去拿接口文档
        assert not is_scope_only_item("售后服务系统上门取件/缺发退款接口契约")
        assert not is_scope_only_item("门店履约通道开关字段定义与存储方案")
        # 代码事实类结论
        assert not is_scope_only_item(
            "代码中存在 `IAfterSaleProvideRpcService`，具备售后协同 RPC 接口基础。")

    def test_scope_note_with_conclusion_is_kept(self):
        """范围声明 + 缺口结论 = 要人拍板的判断，不能静默丢。"""
        assert not is_scope_only_item(
            "本次未注入「支付系统」代码，因此判定支付侧存在缺口，需新增回调接口。")

    def test_empty_text(self):
        assert not is_scope_only_item("")
        assert not is_scope_only_item(None)


class TestDerivePendingItems:
    def test_scope_note_absent_from_pending_board(self):
        items = PendingExtractMixin.derive_pending_items(DOC)
        texts = [i["text"] for i in items]
        assert "门店履约通道开关字段定义与存储方案" in texts
        assert not any("本次调研未包含" in t for t in texts)

    def test_scope_note_with_conclusion_still_shown(self):
        items = PendingExtractMixin.derive_pending_items(DOC)
        texts = [i["text"] for i in items]
        assert any("需新增回调接口" in t for t in texts)

    def test_confirmed_but_undecided_items_still_flagged(self):
        """模型自述已确认的普通条目仍要人复核——过滤只针对范围声明。"""
        items = PendingExtractMixin.derive_pending_items(DOC)
        flagged = [i for i in items if i.get("source_section") == "confirmed"]
        assert any("IAfterSaleProvideRpcService" in i["text"] for i in flagged)


# ---------------------------------------------------------------------------
# 否定式占位项：`- [ ] 无` 不是决策点，用户点确认确认不出任何结论（2026-12-12 截图）
# ---------------------------------------------------------------------------
class TestPlaceholderPendingItem:
    def test_judge_table(self):
        for text in ("无", "暂无", "N/A", "n/a", "none", "无（按现状实现）", "无待确认事项",
                     "暂无待确认事项", "本次无待确认事项", "无需确认", "无须确认",
                     "无需额外资料", "没有需要确认的问题", "无新增待确认项"):
            assert is_placeholder_pending_item(text), f"{text} 应为占位"
        # 反向对照：这些「无 X」是实质内容 / 真实诉求，不能被静默丢弃。
        for text in ("无关决策", "无字段映射表", "无法确认的字段映射", "无权限访问第三方",
                     "无接口变更需确认"):
            assert not is_placeholder_pending_item(text), f"{text} 不应被判占位"

    def test_placeholder_absent_from_derive_and_extract(self):
        doc = """# 技术方案

## 待确认事项

- [ ] 无
- [ ] 暂无待确认事项
- [ ] 扣款接口超时取哪个值
  - 建议：沿用 5s

## 已确认事项

- [x] 无
- [x] 不新增 API 端点
  - 决策意见：沿用现有端点
"""
        derived = [i["text"] for i in PendingExtractMixin.derive_pending_items(doc)]
        assert derived == ["扣款接口超时取哪个值", "不新增 API 端点"]
        assert "无" not in [i["text"] for i in PendingExtractMixin.extract_pending_items(
            doc, include_checked=True)]
        assert "无" not in [i["text"] for i in PendingExtractMixin.extract_confirmed_items(doc)]
