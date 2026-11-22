"""兼容层（已废弃）：阶段运行引擎位于 `forge.runners` 包。

**请改用新路径**：`from forge.runners import ...`

拆分按职责划分为 5 个内聚 mixin（渲染 / 文档 / 工作区 / 验证 / 执行器 CLI），
由 `StageRunnersMixin` 组合。

⚠️ 模块级**标量**常量（`KILL_GRACE_SECONDS` / `BUILD_VERIFY_TIMEOUT` /
`TEST_VERIFY_TIMEOUT`）在此只是快照导出（`from ... import *` 对不可变标量是值拷贝）。
它们的**唯一持有者是 `forge.runners.common`**：
- 运行时调整（尤其测试里缩短超时）请改 `forge.runners.common.<NAME>`；
- 或设环境变量 `FORGE_EXECUTOR_KILL_GRACE` / `FORGE_BUILD_VERIFY_TIMEOUT` /
  `FORGE_TEST_VERIFY_TIMEOUT`（进程启动前）。
所有消费方均经 `common.<NAME>` 读取，改一处即全局生效。

计划移除：2026-12-31 之后。
"""

import warnings

warnings.warn(
    "forge.stage_runners 已废弃：实现位于 forge.runners，"
    "请改用 `from forge.runners import ...`；该兼容层计划于 2026-12-31 后移除。",
    DeprecationWarning,
    stacklevel=2,
)

from .runners import *  # noqa: F401,F403,E402
from .runners import __all__  # noqa: F401,E402
