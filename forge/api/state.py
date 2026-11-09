"""forge · 应用级单例（从 server.py 抽取，供各 API router 共享）

注意 import 路径为 `..`（指向 forge 包），因本模块位于 forge/api/ 子包内。
"""
from ..stage_orchestrator import StageOrchestrator
from ..stage_run_manager import run_manager

orchestrator = StageOrchestrator()
state = orchestrator.state
db = orchestrator.forge_db  # 需求存储：ForgeDB（SurrealDB，文件兜底见 stage_store）
run_manager.orchestrator = orchestrator
