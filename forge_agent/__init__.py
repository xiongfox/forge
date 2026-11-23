"""ForgeAgent：本地执行节点（控制面 / 执行面分离后的执行侧）。

形态是一个**纯 CLI 常驻进程**，不是 Web 服务：

    forge-agent              # 常驻：拉任务 → 执行 → 上报
    forge-agent --once       # 只处理一轮（排障 / cron 用）
    forge-agent --task <id>  # 只跑指定任务（手工重试 / 调试）

它不带 uvicorn、不带 15 个 router、不开端口——暴露面归零。
本地保留**完整编排能力**（`stage_orchestrator` / `runners` / `build_sandbox` /
`ledger` / `repo_state`），因此执行链一行都不用改；与服务端之间只有四条 HTTP 通道：

    拉任务（拉取即认领） → 取执行快照 → 上报事件（成批） → 提交结果（原子）

本地配置见 `~/.forge/node.yaml`（节点 id / 服务端地址 / 令牌 / 代码库路径映射）。
令牌只存在本机，服务端存的是哈希；代码库路径**只在本机**用于合成 binding，
永不上行。
"""

__all__ = ["__version__"]

__version__ = "0.1.0"
