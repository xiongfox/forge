"""forge · 待确认事项解析、运行/确认门禁、单条确认。

以 Mixin 形式提供，由 StageOrchestrator 多重继承组合；依赖的共享实例属性
（self.state）由主类 __init__ 设置，评审范围相关调用经 self 转发到 StageReviewMixin。
"""

from .pending_common import (
    _META_PREAMBLE_RE,
    _NARRATION_CONTAINS_RE,
    _NARRATION_START_RE,
    _SELF_ANSWERED_VERIFY_RE,
    _SELF_ANSWERED_ENTITY_RE,
)
from .pending_mixin import StagePendingMixin

__all__ = [
    "StagePendingMixin",
    "_META_PREAMBLE_RE",
    "_NARRATION_CONTAINS_RE",
    "_NARRATION_START_RE",
    "_SELF_ANSWERED_ENTITY_RE",
    "_SELF_ANSWERED_VERIFY_RE",
]
