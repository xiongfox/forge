"""兼容层（已废弃）：待确认处理位于 `forge.pending`，纯文本函数位于 `forge.pending_text`。

**请改用新路径**：
- 待确认解析 / 确认 / 门禁：`from forge.pending import StagePendingMixin`
- 无状态文本处理（存储层、API 层直接调用）：`from forge.pending_text import separate_confirmed`

保留原因：外部脚本与既有测试仍按旧路径导入。内部代码已于 2026-11-18 全部切换。

计划移除：2026-12-31 之后。
"""

import warnings

warnings.warn(
    "forge.stage_pending 已废弃：实现位于 forge.pending（纯文本函数在 forge.pending_text），"
    "请改用新路径；该兼容层计划于 2026-12-31 后移除。",
    DeprecationWarning,
    stacklevel=2,
)

from .pending import *  # noqa: F401,F403,E402
from .pending import __all__  # noqa: F401,E402
