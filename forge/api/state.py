"""forge · 应用级单例（从 server.py 抽取，供各 API router 共享）

注意 import 路径为 `..`（指向 forge 包），因本模块位于 forge/api/ 子包内。
"""
from ..stage_orchestrator import StageOrchestrator
from ..store.runs_store import StageRunStore

orchestrator = StageOrchestrator()
state = orchestrator.state
db = orchestrator.forge_db  # 需求存储：ForgeDB（SurrealDB，文件兜底见 stage_store）
# P0-4 / M1-2：运行埋点存储（复用同一个 DB 实例；无 DB 时 store 自己走文件兜底）。
# 旧的本地执行通道（StageRunManager）已下线，运行态与埋点统一归 Agent 任务通道，
# run_store 不再挂在 run_manager 上，直接作为应用级单例供 stages / metrics 共享。
run_store = StageRunStore(forge_db=db)
