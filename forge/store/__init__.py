"""
forge · 数据存储层

职责：
- requirements：需求实体：name + content（原始需求文档）
- stage_states：每阶段独立状态：draft（草稿）/ confirmed（已确认）/ rejected（已驳回）。
  阶段跑完先把产出写入 draft_content；人工确认后把 draft 固化为 confirmed_content，
  并解锁下游阶段（下游只能读取 confirmed_content）
- requirement_codebases：需求 ↔ 代码库绑定（git 地址 / 分支 / 本地路径，可多个）
- stage_templates：管理员维护的内置阶段内容模板（提示词 / 验收 / 技能），
  仅作为新需求模板，创建需求时播种到覆盖层

持久化优先用 SurrealDB，若不可达自动降级到本地 JSON 文件，便于无 DB 演示。

P1 重构要点（相对原始实现）：
- P1-8：surrealdb 提到模块顶层 import；ForgeDB 复用单个 AsyncSurreal 连接
        （懒连接 + 断连自动重连一次），去掉每个方法每次新建 WebSocket 的开销。
- P1-7：写操作统一用 `UPSERT <rid> CONTENT $data` 幂等覆盖，去掉前置 `DELETE`
        （原 DELETE+CREATE 两连发，多一倍写往返；且 CREATE 固定 rid 在已存在时会报错）。
- P1-6：id 归一化 / RecordID 转字符串 / 记录解析 抽到模块级函数，消除 ForgeDB 与
        StageStateStore 内多处重复实现。
"""

from .common import (
    _RID_RE,
    safe_rid,
    _sys_suffix,
    norm_mid,
    strip_mid,
    record_id_to_str,
    parse_records,
    select_one,
)
from .forge_db import ForgeDB
from .state_store import StageStateStore
from .runs_store import (
    StageRunStore,
    compute_run_stats,
    new_attempt_no,
    FAILURE_REASONS,
    INTERCEPT_REASONS,
    TERMINAL_OUTCOMES,
    PENDING_FIELDS,
)
from .backend import (
    StorageBackend,
    FileStorageBackend,
    SurrealStorageBackend,
)

__all__ = [
    "ForgeDB",
    "StageStateStore",
    "StageRunStore",
    "compute_run_stats",
    "new_attempt_no",
    "FAILURE_REASONS",
    "INTERCEPT_REASONS",
    "TERMINAL_OUTCOMES",
    "PENDING_FIELDS",
    "StorageBackend",
    "FileStorageBackend",
    "SurrealStorageBackend",
    "_RID_RE",
    "_sys_suffix",
    "norm_mid",
    "parse_records",
    "record_id_to_str",
    "safe_rid",
    "select_one",
    "strip_mid",
]
