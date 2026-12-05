"""产出清单的公共硬约束必须同时覆盖 doc 与 shell 两份清单（两份清单手工同步，易漏改）。

背景（2026-11-30）：调研阶段产出里成片出现 `![正面宽松廓形图](placeholder_front.jpg)`。
模型按「版型图参考」的惯性编了占位文件名，而 forge 既不生成图片也不托管工作区本地文件，
这些引用必然加载失败——读者只看到破图，还会误判成查看器故障。约束落在提示词层（治源头），
前端 MarkdownView 的 DocImage 兜底只负责把「取不到图」说清楚（治观感）。
"""

from forge.runners.guidance import (
    _ASSET_REF_RULE,
    _DOC_OUTPUT_RULES,
    _SHELL_DOC_OUTPUT_RULES,
)


def test_both_output_rule_sets_share_asset_rule():
    for rules in (_DOC_OUTPUT_RULES, _SHELL_DOC_OUTPUT_RULES):
        assert _ASSET_REF_RULE in rules
        # 唯一合法通道必须写清楚，否则模型只能「什么都不放」或退回画框图
        assert "forge-media:" in rules


def test_asset_ref_rule_names_the_failure_mode():
    # 必须点明具体反面样本，否则模型仍会照抄 placeholder_front.jpg 这类名字
    assert "placeholder_front.jpg" in _ASSET_REF_RULE
    # Mermaid 只能用于流程 / 结构，不能替代外观 / 版型等视觉素材
    assert "Mermaid" in _ASSET_REF_RULE
    assert "不能替代视觉素材" in _ASSET_REF_RULE


def test_rule_sits_before_output_heading():
    # 位置在「产出格式约束」标题之前：与 Mermaid 约定同属「输出形态」硬约束，
    # 不要下沉到待确认事项那种局部小节里（会被阶段提示词覆盖后淡出注意力）。
    for rules in (_DOC_OUTPUT_RULES, _SHELL_DOC_OUTPUT_RULES):
        assert rules.index("正文配图只有一条合法通道") < rules.index("# 产出格式约束")
