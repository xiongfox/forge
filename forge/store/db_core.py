"""ForgeDB 核心：连接 / 查询原语 / schema。"""

import asyncio
import os
import logging
import random

from typing import (
    Dict,
    Any,
)
from surrealdb import (
    AsyncSurreal,
    RecordID,
)

from .common import (
    norm_mid,
    record_id_to_str,
    safe_rid,
)

logger = logging.getLogger(__name__)

# SurrealDB 事务冲突的错误文案（不同版本措辞略有差异，统一按短语匹配）。
# 只匹配「事务级冲突」，不匹配任何业务错误：误判的代价是多重试几次无副作用的查询，
# 漏判的代价是丢一份产出。
_CONFLICT_HINTS = (
    "read or write conflict",
    "failed to commit transaction",
    "this transaction can be retried",
)

# 冲突重试次数：并发窗口是毫秒级，3 次指数退避（50/100/200ms + 抖动）已远超实际需要；
# 再多就说明库存层面有问题，应该让调用方看到错误而不是无限重试。
_CONFLICT_RETRIES = 3

class ForgeDBCore:
    """连接管理、查询原语与 schema 初始化。"""

    def __init__(self, db_url: str = None, namespace: str = "test", database: str = "test"):
        self.db_url = db_url or os.environ.get("SURREALDB_URL", "ws://127.0.0.1:8001/rpc")
        # P3-1：凭据从环境变量读取，缺省回落 root/root（仅绑 127.0.0.1 风险可控）。
        # 生产/共享环境请通过 SURREAL_USER / SURREAL_PASS 覆盖为强口令。
        self.user = os.environ.get("SURREAL_USER", "root")
        self.password = os.environ.get("SURREAL_PASS", "root")
        self.namespace = namespace
        self.database = database
        # P1-8：复用单个 AsyncSurreal 实例，避免每个方法每次新建 WebSocket 连接。
        self._client = AsyncSurreal(self.db_url)
        self._connected = False
        # G13：schema 一次性初始化成功后置位，避免每次读写都重跑 ~10 条 DEFINE TABLE
        # （原缓存逻辑在 StageStateStore，现下沉到 DB 实例——所有读写路径共享同一缓存）。
        self._schema_ready = False

    async def _get_client(self):
        """懒连接 + 复用单连接；未连接时完成 connect/signin/use，已连接直接返回。"""
        if not self._connected:
            await self._client.connect()
            await self._client.signin({"username": self.user, "password": self.password})
            await self._client.use(self.namespace, self.database)
            self._connected = True
        return self._client

    @staticmethod
    def _is_conn_error(e: Exception) -> bool:
        """粗判连接层错误（断连 / 关闭 / 底层 OSError），用于触发重连。"""
        name = type(e).__name__.lower()
        return (
            "connection" in name
            or "websocket" in name
            or "closed" in name
            or isinstance(e, OSError)
        )

    @staticmethod
    def _is_conflict_error(e: Exception) -> bool:
        """是否 SurrealDB 的**事务级**读/写冲突（可安全重试的那类失败）。

        现象：并发写同一批记录时（典型：阶段级并行后，两个系统/两个阶段同时写回
        产出），后提交的事务被服务端拒绝，报
        `Failed to commit transaction due to a read or write conflict. This
        transaction can be retried`。

        为什么必须在这里吸收：它**不是**业务错误，那次事务整体未提交，所以重试
        不产生重复副作用；但若上抛，控制面直接 500，而此时版本链的 revision 已经
        落库（`_attach_revision` 先写版本、再写状态），结果是「有产出、没状态」——
        用户在另一侧完全看不到这份产出，且 pending / 门禁都按「没跑过」算。
        （实测：售后系统的 research 就这样从 stage_states 里消失，只剩版本链。）
        """
        msg = str(e).lower()
        return any(h in msg for h in _CONFLICT_HINTS)

    async def _exec(self, fn, *, conflict_retries: int = _CONFLICT_RETRIES,
                    conflict_backoff: float = 0.05):
        """执行一次 DB 操作（fn 接收 db 并返回协程）。

        两类瞬时错误在此吸收，其它异常原样上抛：
        - 连接层错误（断连 / 关闭）：重置连接后重试**一次**（保持历史语义）；
        - 事务冲突（并发写同一批记录）：指数退避重试，最多 `conflict_retries` 次。
        两者都不改变调用的幂等前提：失败的事务没有生效，重试等价于「第一次没发生」。
        """
        conn_retried = False
        conflicts = 0
        while True:
            try:
                db = await self._get_client()
                return await fn(db)
            except Exception as e:
                if self._is_conn_error(e) and not conn_retried:
                    conn_retried = True
                    self._connected = False
                    continue
                if conflicts < conflict_retries and self._is_conflict_error(e):
                    conflicts += 1
                    # 抖动是必要的：两个并发写同时醒来会再次撞在一起，
                    # 固定退避等于把冲突变成周期性重放。
                    delay = conflict_backoff * (2 ** (conflicts - 1)) * (0.5 + random.random())
                    logger.warning("DB 事务冲突，第 %d 次重试（%.0fms 后）：%s",
                                   conflicts, delay * 1000, str(e)[:100])
                    await asyncio.sleep(delay)
                    continue
                raise

    @staticmethod
    def _rid_obj(rid) -> RecordID:
        """合法 rid 字符串 → RecordID 对象（供参数绑定）。

        先过 safe_rid 白名单（拒绝一切 SurrealQL 元字符），再拆成
        RecordID(table, id) 交给 query 参数绑定——RecordID 参数走 CBOR
        序列化为数据值，不进入 SQL 文本，从机制上断绝注入。
        """
        s = safe_rid(rid)
        table, _, ident = s.partition(":")
        return RecordID(table, ident)

    async def _q(self, query: str, params: Dict[str, Any] = None):
        """统一查询出口：query 必须是**常量字符串**，外部输入一律走 params 绑定。

        涉及 record id 的查询，用 self._rid_obj(rid) 生成 RecordID 对象作参数
        （禁止把 id 拼进 query 字符串）。新增查询只允许走本出口，从结构上
        消灭注入面。WHERE 条件的值同样必须参数化（$t / $u 形式）。
        """
        return await self._exec(lambda db: db.query(query, params or {}))

    async def ensure_schema(self):
        if self._schema_ready:
            return
        try:
            db = await self._get_client()
            await db.query("DEFINE TABLE IF NOT EXISTS requirements SCHEMALESS;")
            await db.query("DEFINE TABLE IF NOT EXISTS stage_states SCHEMALESS;")
            # P0-4 / M1-2：阶段运行埋点（一次运行一行，按 attempt_no 覆盖写三次）
            await db.query("DEFINE TABLE IF NOT EXISTS stage_runs SCHEMALESS;")
            # 需求 ↔ 代码库绑定（git 地址 / 分支 / 本地路径），一个需求可绑多个代码库
            await db.query("DEFINE TABLE IF NOT EXISTS requirement_codebases SCHEMALESS;")
            # 管理员阶段模板（仅内置阶段的内容字段：prompt/验收/skill/role；
            # 仅作为「新需求模板」，创建需求时播种到覆盖层，不影响已存在需求；
            # record id: stage_templates:<stage>）
            await db.query("DEFINE TABLE IF NOT EXISTS stage_templates SCHEMALESS;")
            # 每需求 × 每阶段的覆盖层（模型 / 验收标准 / 提示词），record id:
            # requirement_stage_overrides:<mid>_<stage>
            await db.query("DEFINE TABLE IF NOT EXISTS requirement_stage_overrides SCHEMALESS;")
            # 需求级自定义阶段定义（管道定制），record id:
            # requirement_custom_stages:<mid>_<stage_id>；字段即完整阶段定义
            await db.query("DEFINE TABLE IF NOT EXISTS requirement_custom_stages SCHEMALESS;")
            # 评审配置（review 阶段：本地代码地址 / 分支 / 时间范围），record id: review_configs:<mid>
            await db.query("DEFINE TABLE IF NOT EXISTS review_configs SCHEMALESS;")
            # 评审范围确认状态（上游确认后，4 个评审范围要素需用户确认后方可运行评审），
            # record id: review_scope_states:<mid>，字段：confirmed / signature / snapshot / confirmed_at
            await db.query("DEFINE TABLE IF NOT EXISTS review_scope_states SCHEMALESS;")
            # 评审发现（从评审报告抽取的「静态审查问题清单」结构化条目 + 逐条采纳修复状态），
            # record id: review_findings:<mid>，字段：content_hash / findings[]；findings 每项含
            # 抽取字段（severity/category/file/line/description/impact/suggestion）与修复状态
            # （fix_status/fix_diff/fix_error/fix_at）。
            await db.query("DEFINE TABLE IF NOT EXISTS review_findings SCHEMALESS;")
            # 用户与认证：users（账号）/ sessions（会话令牌 → 用户）
            await db.query("DEFINE TABLE IF NOT EXISTS users SCHEMALESS;")
            await db.query("DEFINE INDEX IF NOT EXISTS unique_username ON users FIELDS username UNIQUE;")
            await db.query("DEFINE TABLE IF NOT EXISTS sessions SCHEMALESS;")
            # P1-2：sessions 按 token 检索是每个请求的鉴权路径，无索引 = 全表扫，
            # 会话量增长后线性退化。加普通索引（token 由 32 字节随机生成，冲突概率
            # 可忽略，无需 UNIQUE——UNIQUE 还会给登录写入增加额外检查开销）。
            await db.query("DEFINE INDEX IF NOT EXISTS idx_session_token ON sessions FIELDS token;")
            # 控制面 / 执行面分离：节点身份、任务队列、运行事件、门禁结论
            # （agent_nodes 只存令牌哈希，明文令牌不落库：库被读走也拿不到可用凭据）
            await db.query("DEFINE TABLE IF NOT EXISTS agent_nodes SCHEMALESS;")
            await db.query("DEFINE INDEX IF NOT EXISTS idx_agent_token ON agent_nodes FIELDS token_hash;")
            await db.query("DEFINE TABLE IF NOT EXISTS agent_tasks SCHEMALESS;")
            # 认领路径每个拉取周期都要按 status 过滤：无索引 = 全表扫，任务量上来后拉取变慢
            await db.query("DEFINE INDEX IF NOT EXISTS idx_task_status ON agent_tasks FIELDS status;")
            await db.query("DEFINE TABLE IF NOT EXISTS run_events SCHEMALESS;")
            await db.query("DEFINE TABLE IF NOT EXISTS gate_results SCHEMALESS;")
            # 阶段产出的不可变版本链：`draft_content` 是指针，这里是历史。
            # 多人共享同一需求后，「谁在什么时候覆盖了谁」只能靠这条链回答。
            await db.query("DEFINE TABLE IF NOT EXISTS stage_doc_revisions SCHEMALESS;")
            # 按 (需求, 阶段) 列举版本是文档头 / 变更记录的必经路径，无索引会全表扫
            await db.query(
                "DEFINE INDEX IF NOT EXISTS idx_rev_stage ON stage_doc_revisions "
                "FIELDS requirement_id, stage_id;")
            # 需求级互斥锁：同一需求同一时刻只允许一次执行（跨节点并发必须落库，
            # 进程内 asyncio.Lock 在多节点下直接失效）
            await db.query("DEFINE TABLE IF NOT EXISTS requirement_locks SCHEMALESS;")
            await db.query(
                "DEFINE INDEX IF NOT EXISTS idx_lock_req ON requirement_locks "
                "FIELDS requirement_id;")
            # 控制面进程注册表：每个控制面进程一个 boot_id，注册 → 心跳 → 退出标记。
            # 启动收敛据此区分「死进程遗留锁」与「别的活进程持有的锁」，
            # 替代多控制面下会互踩的 local_ 前缀口径（见 db_agent.converge_stale_node_work）。
            # lease_expires_at 是倒计时租约（唯一存活判据），status=stopped 表示优雅退出。
            await db.query("DEFINE TABLE IF NOT EXISTS control_planes SCHEMALESS;")
            await db.query(
                "DEFINE INDEX IF NOT EXISTS idx_cp_lease ON control_planes "
                "FIELDS status, lease_expires_at;")
            # M4 配置服务端化：角色注册表从 config/agents.yaml 搬进库（那里降级为
            # 「首启种子 + 导出产物」）。理由见 store/db_roles.py 模块头。
            await db.query("DEFINE TABLE IF NOT EXISTS roles SCHEMALESS;")
            # 配置快照按 version 去重（同版本只认第一次写入），供重放与审计
            await db.query("DEFINE TABLE IF NOT EXISTS config_snapshots SCHEMALESS;")
            # 第九轮：供应商注册表从 config/providers.yaml 搬进库（那里降级为
            # 「首启种子 + 导出产物」）。provider_settings 存 default_provider 这类
            # 不属于任何单个供应商的全局开关。理由见 store/db_providers.py 模块头。
            await db.query("DEFINE TABLE IF NOT EXISTS providers SCHEMALESS;")
            await db.query("DEFINE TABLE IF NOT EXISTS provider_settings SCHEMALESS;")
            # 效果度量基线：按 scope 存一份累计快照 + 打基线时间，供「基线以来」增量对比
            await db.query("DEFINE TABLE IF NOT EXISTS metric_baselines SCHEMALESS;")
            logger.info("✅ forge requirements / stage_states / requirement_codebases / stage_templates / requirement_stage_overrides / review_configs / users / sessions / agent_nodes / agent_tasks / run_events / gate_results / stage_doc_revisions / requirement_locks / control_planes / roles / config_snapshots / providers / provider_settings / metric_baselines 表就绪")
            self._schema_ready = True
        except Exception as e:
            # 注意：已显式配置 SurrealDB 时初始化失败是**致命**的（下方直接 raise），
            # 不会回落文件兜底——旧文案「将走文件兜底」会误导运维以为服务可用。
            logger.error("SurrealDB 初始化失败（已配置 DB，不做文件兜底，服务启动中止）: %s", e)
            raise

    @staticmethod
    def _rid_to_str(v) -> str:
        """见模块级 record_id_to_str（保留方法签名供既有调用）。"""
        return record_id_to_str(v)

    @staticmethod
    def _norm_mid(requirement_id) -> str:
        """见模块级 norm_mid（server.py 等处仍以 `forge_db._norm_mid(...)` 调用，保留方法）。"""
        return norm_mid(requirement_id)
