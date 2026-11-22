"""StageLedgerMixin 组合根：五个并列 mixin 组合为原单一类，方法集与行为不变。"""

from .mixin_state import LedgerStateMixin
from .mixin_sync import LedgerSyncMixin
from .mixin_mutation import LedgerMutationMixin
from .mixin_confirm import LedgerConfirmMixin
from .mixin_gate import LedgerGateMixin
from .mixin_repair import LedgerRepairMixin


class StageLedgerMixin(LedgerStateMixin, LedgerSyncMixin, LedgerMutationMixin,
                      LedgerConfirmMixin, LedgerGateMixin, LedgerRepairMixin):
    """兼容原 `stage_ledger.StageLedgerMixin` 的对外名字。"""
    pass
