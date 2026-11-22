"""已确认事项块渲染与「待确认/已确认」分离。

实现已下沉到无状态模块 `forge.pending_text`（存储层 `store.state_store` 需要直接调用
其中纯函数；留在包内会拉起 `pending/__init__` 的依赖链并与 store 成环）。
本模块仅保留原类与方法名，逐方法委托，保证 `self.` 调用与外部静态调用全部兼容。
"""

from typing import List

from .. import pending_text


class PendingSeparateMixin:
    """已确认事项块渲染与「待确认/已确认」分离（委托 `pending_text`）。"""

    @staticmethod
    def _dedup_confirmed_section(lines: List[str]) -> List[str]:
        """删除 `## 已确认事项` 章节内文案重复的条目，保留首次出现及其子行。"""
        return pending_text.dedup_confirmed_section(lines)

    @staticmethod
    def _block_subline(block: List[str], pattern) -> str:
        """取条目块内首条匹配 `pattern` 的子行值（去空白）；无则空串。"""
        return pending_text.block_subline(block, pattern)

    @staticmethod
    def _block_decision(block: List[str]) -> str:
        """条目块当前承载的决策值：决策意见 > 确认（历史子行） > 建议（旧格式）。"""
        return pending_text.block_decision(block)

    @staticmethod
    def _to_confirmed_block(block: List[str], decision_input: str = "") -> List[str]:
        """把「待确认」条目块改写为「已确认」块（`- 建议：` → `- 决策意见：`）。"""
        return pending_text.to_confirmed_block(block, decision_input)

    @staticmethod
    def _collect_item_block(lines: List[str], idx: int) -> (List[str], int):
        """收集下标 `idx` 处主项的完整条目块，返回 (block_lines, end)。"""
        return pending_text.collect_item_block(lines, idx)

    @staticmethod
    def _append_confirmed_section(lines: List[str], blocks: List[List[str]]) -> List[int]:
        """把若干条目块追加到「## 已确认事项」章节，返回各块首行最终下标。"""
        return pending_text.append_confirmed_section(lines, blocks)

    @staticmethod
    def separate_confirmed(text: str) -> str:
        """把「待确认事项」章节内误写的已确认项（`- [x]`）整体迁到「已确认事项」。"""
        return pending_text.separate_confirmed(text)
