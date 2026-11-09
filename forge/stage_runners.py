"""兼容层：阶段运行引擎已拆分到 `forge.runners` 包，此处保留原导入路径。

拆分按职责划分为 5 个内聚 mixin（渲染 / 文档 / 工作区 / 验证 / 执行器 CLI），
由 `StageRunnersMixin` 组合；对外名字与行为不变。

⚠️ 模块级**标量**常量（`KILL_GRACE_SECONDS` / `BUILD_VERIFY_TIMEOUT` /
`TEST_VERIFY_TIMEOUT`）在此只是快照导出（`from ... import *` 对不可变标量是值拷贝）。
它们的**唯一持有者是 `forge.runners.common`**：
- 运行时调整（尤其测试里缩短超时）请改 `forge.runners.common.<NAME>`；
- 或设环境变量 `FORGE_EXECUTOR_KILL_GRACE` / `FORGE_BUILD_VERIFY_TIMEOUT` /
  `FORGE_TEST_VERIFY_TIMEOUT`（进程启动前）。
所有消费方均经 `common.<NAME>` 读取，改一处即全局生效。
"""

from .runners import *  # noqa: F401,F403
from .runners import __all__  # noqa: F401
