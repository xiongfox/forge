"""StagePendingMixin 组合根：三个并列 mixin 组合为原单一类，行为不变。"""

from .pending_extract import PendingExtractMixin
from .pending_strip import PendingStripMixin
from .pending_separate import PendingSeparateMixin
from .pending_confirm import PendingConfirmMixin


class StagePendingMixin(PendingExtractMixin, PendingStripMixin, PendingSeparateMixin, PendingConfirmMixin):
    """兼容原 `stage_pending.StagePendingMixin` 的对外名字。"""
    pass
