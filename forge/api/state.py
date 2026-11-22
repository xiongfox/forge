"""forge · 应用级单例（从 server.py 抽取，供各 API router 共享）

注意 import 路径为 `..`（指向 forge 包），因本模块位于 forge/api/ 子包内。
"""
from ..stage_orchestrator import StageOrchestrator
from ..stage_run_manager import run_manager
from ..store.runs_store import StageRunStore

orchestrator = StageOrchestrator()
state = orchestrator.state
db = orchestrator.forge_db  # 需求存储：ForgeDB（SurrealDB，文件兜底见 stage_store）
run_manager.orchestrator = orchestrator
# P0-4 / M1-2：注入运行埋点存储（复用同一个 DB 实例；无 DB 时 store 自己走文件兜底）。
run_manager.run_store = StageRunStore(forge_db=db)
# 需求锁与 Agent 通道共用同一个 DB：**并发控制只允许有一套实现**。
# 单机 SSE 运行与团队节点运行若各用各的锁，「两个人都点了运行」照样会双跑。
run_manager.forge_db = db
