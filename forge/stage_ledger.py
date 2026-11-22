"""兼容层（已废弃）：台账实现位于 `forge.ledger` 包。

**请改用新路径**：`from forge.ledger import ...`

保留原因：外部脚本与既有测试仍按旧路径导入。内部代码已于 2026-11-18 全部切换到
`forge.ledger`，本文件不再承载任何实现。

计划移除：2026-12-31 之后。移除前需确认仓库内无 `stage_ledger` 引用。
"""

import warnings

warnings.warn(
    "forge.stage_ledger 已废弃：实现位于 forge.ledger，"
    "请改用 `from forge.ledger import ...`；该兼容层计划于 2026-12-31 后移除。",
    DeprecationWarning,
    stacklevel=2,
)

from .ledger import *  # noqa: F401,F403,E402
from .ledger import __all__  # noqa: F401,E402
