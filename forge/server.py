"""
forge · FastAPI 服务层

暴露「六阶段 SDLC + 人工确认门」的 REST / SSE 接口：
  GET  /api/pipeline                   管道阶段定义（无需 requirement）
  GET  /api/stages                     阶段总览（含状态 / 是否可运行 / 验收标准）
  POST /api/stage/run/{stage}?requirement_id=   [已废弃·410] 旧的本地执行通道；阶段运行走
                                                 POST /api/agent/tasks（执行节点认领）
  POST /api/stage/confirm/{stage}?requirement_id=  人工确认（draft 固化 confirmed，解锁下游；
                                                  confirm_without_run 阶段支持未运行直接确认；
                                                  上一阶段待确认事项未全部确认时返回 409 拦截）
  POST /api/stage/reject/{stage}?requirement_id=   驳回（回到 draft，下游锁回）
  GET  /api/stage/output/{stage}?requirement_id=  读取阶段产出（draft 优先，否则 confirmed）
  PUT  /api/stage/draft/{stage}?requirement_id=   人工编辑 draft 后回写
  GET  /api/requirements/{id}/review-scope       评审范围（review 阶段：按需求绑定的代码库 + 需求名称关键词解析，不调 LLM）
  POST /api/stage/review/collect?requirement_id=  预览评审范围（按代码库绑定采集 commit / diff，不调 LLM）
  GET/POST /api/requirements               需求管理（ForgeDB · SurrealDB）
  （注：references/upload 与 attachments 下载接口已下线，文档/附件改为直接存库，勿再对接）
"""

import os
import uuid
import socket
import logging
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles

from .plane import (PLANE_CONTROL, ACCESS_BLOCKED_EXEC, ACCESS_BLOCKED_UNDECLARED,
                    blocked_payload, plane_access_decision, resolve_role)
from . import provider_service
from .proxy_runtime_service import sync_runtime_config

# 部署角色：standalone（默认，控制面 + 执行面同进程）/ control（不碰本机文件）。
# 模块级解析一次，让非法取值在启动期就炸，而不是等到第一次执行才 500。
# 具体哪些端点属执行面见 `forge/plane.py` 的规则表。
ROLE = resolve_role()

# 拆分后的 API router（端点契约不变，仅做编配）
from .api.state import orchestrator, state, db, run_store
from .api.deps import (
    _session_cache_get, _session_cache_set, _session_cache_invalidate,
)
from .api.requirements import router as requirements_router
from .api.stages import router as stages_router
from .api.stage_run import router as stage_run_router
from .api.confirm import router as confirm_router
from .api.review import router as review_router
from .api.ledger import router as ledger_router
from .api.code_facts import router as code_facts_router
from .api.providers import router as providers_router
from .api.executors import router as executors_router
from .api.litellm_config import router as litellm_config_router
from .api.overrides import router as overrides_router
from .api.users import router as users_router
from .api.pipeline import router as pipeline_router
from .api.stage_templates import router as stage_templates_router
from .api.metrics import router as metrics_router
from .api.media import router as media_router
from .api.roles import router as roles_router
from .api.agent import router as agent_router


logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logger = logging.getLogger("forge")

# 附加 RotatingFileHandler：stdout 由 start.sh 重定向到 logs/forge.log（运维 tail 用），
# 轮转文件是长期留痕（单文件 10MB × 5 份封顶，不会随运行次数无界增长）。
# 环境变量 FORGE_LOG_DIR 可覆盖（默认 <项目根>/logs；测试 / 容器内可指到别处）。
def _attach_rotating_file_handler():
    try:
        from logging.handlers import RotatingFileHandler
        log_dir = os.environ.get("FORGE_LOG_DIR") or str(_PROJECT_ROOT / "logs")
        os.makedirs(log_dir, exist_ok=True)
        handler = RotatingFileHandler(
            os.path.join(log_dir, "forge-backend.log"),
            maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8")
        handler.setFormatter(logging.Formatter(
            "%(asctime)s %(levelname)s %(name)s %(message)s"))
        logging.getLogger().addHandler(handler)
    except Exception as e:  # noqa: BLE001 - 文件日志失败不影响服务
        logger.warning(f"轮转日志文件初始化失败（仅 stdout 落盘）: {e}")


_PROJECT_ROOT = Path(__file__).resolve().parents[1]
_attach_rotating_file_handler()


# P1-E：用 lifespan 上下文管理器替代已废弃的 @app.on_event("startup")；
# FastAPI 0.96+ 已弃用 on_event，lifespan 是同构且推荐的写法（启动逻辑放 yield 前）。
# 注意：本函数仅在应用启动 / 关闭时（模块已完全加载）被调用，故内部引用模块级 `db`
# 不存在前向引用问题；函数定义位置亦无限制。
async def _control_plane_heartbeat_loop(db, boot_id: str):
    """控制面心跳：每 20s 推一次倒计时租约（120s）。

    失败只记 warning 不中断：极端情况下本进程被别的实例判 stale、锁被收敛，
    版本链 / late_upload 会兜底最终一致性；但心跳本身不该成为运行前提。
    """
    while True:
        await asyncio.sleep(20)
        try:
            await db.touch_control_plane(boot_id)
        except Exception as e:
            logger.warning(f"控制面心跳失败（boot_id={boot_id}，下轮再试）: {e}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    heartbeat_task = None
    # 控制面进程代：每个控制面进程唯一。注册 → 心跳 → 退出标记，
    # 需求锁写 holder_boot_id，使多控制面共享 DB 时启动收敛只清死进程的锁。
    boot_id = uuid.uuid4().hex
    # 交付强制门（先于一切初始化）：FORGE_REQUIRE_STRONG_CREDENTIALS=1 时，
    # 管理员口令仍是默认值直接拒绝启动（多机 / 公网交付用；本地单人开发不开此门，
    # 保持零配置可用）。必须放在 try 块之外——否则会被 SurrealDB 兜底吞成 warning。
    _admin_pwd = os.environ.get("FORGE_ADMIN_PASSWORD")
    if os.environ.get("FORGE_REQUIRE_STRONG_CREDENTIALS", "").strip().lower() \
            in ("1", "true", "yes", "on"):
        if not _admin_pwd or _admin_pwd in ("admin123", "change-me-to-a-strong-password"):
            raise RuntimeError(
                "FORGE_REQUIRE_STRONG_CREDENTIALS=1 但管理员口令仍是默认值"
                "（FORGE_ADMIN_PASSWORD 未设置 / admin123 / change-me-to-a-strong-password）。"
                "交付模式拒绝以弱口令启动：请先设置强口令再上线，"
                "或在开发环境移除该环境变量。")
    # 启动：确保 SurrealDB 表结构就绪（失败仅告警，运行时走文件兜底）
    try:
        await db.ensure_schema()
        # 首次启动种子：users 表为空时创建默认管理员（admin / admin123），避免系统被锁死。
        try:
            created = await db.ensure_admin(
                os.environ.get("FORGE_ADMIN_USER", "admin"),
                os.environ.get("FORGE_ADMIN_PASSWORD", "admin123"),
            )
            if created:
                logger.warning(
                    "⚠️ 已创建默认管理员账号 admin / admin123，请尽快在「用户管理」中修改密码或禁用该账号。"
                )
            # 安全提示：若未通过环境变量设置管理员口令（仍在用默认 admin123），
            # 每次启动都告警，提醒部署者修改，避免开源 / 公网部署留下弱口令。
            cfg_pwd = os.environ.get("FORGE_ADMIN_PASSWORD")
            if not cfg_pwd or cfg_pwd == "admin123":
                logger.warning(
                    "⚠️ 管理员仍在使用默认口令 admin123（FORGE_ADMIN_PASSWORD 未设置或等于默认值），"
                    "公网 / 多用户部署前请务必通过环境变量设置一个强口令。"
                )
        except Exception as e:
            logger.warning(f"种子管理员失败（不影响启动）: {e}")
        # 角色注册表：表为空时用 agents.yaml 播种，然后装载进内存 LLMClient。
        # 顺序很关键——必须在校验「阶段配置里的角色是否存在」之前完成，否则首启时
        # 注册表还是空的，所有角色都会被判成未知。
        try:
            loaded = await orchestrator.sync_roles(seed=True)
            logger.info(f"角色注册表就绪：{loaded} 个角色")
        except Exception as e:
            logger.warning(f"角色注册表装载失败（沿用种子文件，不影响启动）: {e}")
        # 供应商注册表：表为空时用 providers.yaml 播种 → 整体替换 LLMClient 内存注册表
        # → 投影一次代理运行时配置（供 run_litellm 独立进程直接加载，不从 yaml 重新生成）。
        # LLMClient 构造时已同步读种子文件起步，故这里失败也能正常启动（只是事实源未切换）。
        try:
            seeded = await provider_service.seed_if_empty(db)
            registry = await provider_service.load_registry(db)
            if registry:
                orchestrator.llm.apply_providers(
                    registry, await provider_service.default_provider(db))
                view = await provider_service.config_view(db)
                sync = await sync_runtime_config(providers_view=view)
                logger.info(f"供应商注册表就绪：播种 {seeded} 家 / 生效 {len(registry)} 家，"
                            f"代理投影 {sync['routes']} 条路由")
            else:
                logger.warning("供应商注册表为空（沿用种子文件，LLM 调用可能因无供应商失败）")
        except Exception as e:
            logger.warning(f"供应商注册表装载/投影失败（沿用种子文件，不影响启动）: {e}")
        # 幂等迁移：早期经「人工编辑草稿」首次落库的阶段状态缺 requirement_id / stage_id，
        # 按需求列举时查不到（stale 传导 / 系统进度会漏算），启动时按 record id 回填。
        # 需求级自定义阶段：先全量预热实例缓存，既让同步的 get_stage(自定义id)
        # 在任意运行 / 确认链路都能命中，也让下面的孤儿修复白名单覆盖自定义阶段
        # （否则自定义阶段的历史状态会被判「阶段名非法」而永久跳过修复）。
        try:
            n_custom = await orchestrator.refresh_custom_stages()
            if n_custom:
                logger.info(f"已加载 {n_custom} 个需求级自定义阶段定义")
        except Exception as e:
            logger.warning(f"预热自定义阶段缓存失败（不影响启动）: {e}")
        try:
            await state.repair_orphan_states(orchestrator.known_stage_ids())
        except Exception as e:
            logger.warning(f"修复孤儿阶段状态失败（不影响启动）: {e}")
        # 垃圾回收：需求删除后残留的阶段状态 / 代码库绑定 / 覆盖层等记录不会再被任何
        # 查询命中，只会随「建需求 → 删需求」累积（本机曾积到 77 条）。启动时清一次；
        # 需求表读到空集合时函数内部会拒绝执行，避免连错库时误删全部产出。
        try:
            purged = await state.purge_orphan_requirement_records()
            if purged:
                logger.warning(f"已清理 {sum(purged.values())} 条悬空需求级记录：{purged}")
        except Exception as e:
            logger.warning(f"清理悬空需求级记录失败（不影响启动）: {e}")
    except Exception as e:
        logger.warning(f"SurrealDB 初始化失败（运行时将走文件兜底）: {e}")
    # 控制面注册 + 心跳：先注册（自己的租约 fresh），再做启动收敛——顺序不可换，
    # 否则自己刚写的锁会被当成「上一代遗留」误清。心跳每 20s 推 120s 倒计时租约。
    try:
        await db.register_control_plane(
            boot_id, label=f"{socket.gethostname()}:{os.getpid()}")
        heartbeat_task = asyncio.ensure_future(_control_plane_heartbeat_loop(db, boot_id))
    except Exception as e:
        logger.warning(f"控制面注册失败（收敛将回退旧口径）: {e}")
    # 运行态收敛：进程重启后 asyncio 任务已随进程消失，把 stage_runs 里遗留的 running
    # 标记为 interrupted，避免统计与运维视图永远显示「运行中」（无法续跑，只能重跑）。
    # 旧的本地执行通道已下线，只需按运行埋点表收敛，不再清理进程内会话表。
    try:
        marked = await run_store.mark_interrupted_runs()
        if marked:
            logger.warning(
                "检测到 %d 条上次进程遗留的 running 记录，已标记为 interrupted："
                "任务已随进程结束、不会自动续跑，需要的话请手动重跑对应阶段。", marked)
    except Exception as e:
        logger.warning(f"收敛遗留运行记录失败（不影响启动）: {e}")
    # Agent 域收敛：执行节点任务（agent_tasks）与需求锁只靠租约超时（TTL 1800s）
    # 收敛，全栈重启后最长 30 分钟内任务显示「运行中」、需求锁「被占用」，
    # 用户既看到假运行又无法立即重跑。启动时按节点心跳存活性（last_seen）识别
    # 上代死节点，立即把其名下任务标 interrupted、其持有锁与控制面 local_ 锁置
    # expired——重启后可直接重跑，不必等租约过期。
    try:
        await db.converge_stale_node_work()
    except Exception as e:
        logger.warning(f"启动收敛 agent 任务/需求锁失败（不影响启动）: {e}")
    # 服务端自主租约扫描 + 指针对账：不再依赖「有节点来认领」才触发（所有节点同时
    # 失联时锁与任务会冻结到管理员强释）；启动时先对账一次「有版本、没指针」的崩溃残留。
    sweep_task = None
    try:
        from .store.db_revisions import reconcile_pointer_lag
        _fixed = await reconcile_pointer_lag(db)
        if _fixed:
            logger.warning("启动指针对账：补齐 %d 条「有版本、没状态」的阶段指针", _fixed)
    except Exception as e:
        logger.warning(f"启动指针对账失败（不影响启动）: {e}")
    try:
        from .api.agent import start_lease_sweeper
        sweep_task = start_lease_sweeper()
    except Exception as e:
        logger.warning(f"启动服务端租约扫描失败（不影响启动）: {e}")
    yield
    # 关闭：取消后台任务（其余状态随进程退出回收，无需其它释放）
    if sweep_task is not None:
        sweep_task.cancel()
        try:
            await sweep_task
        except Exception:
            pass
    # 控制面优雅退出：先停心跳，再标 stopped——下次启动无需等 120s 租约过期，
    # 可立即收敛本进程遗留的需求锁。崩溃 (SIGKILL) 走不到这里，由租约兜底。
    if heartbeat_task is not None:
        heartbeat_task.cancel()
        try:
            await heartbeat_task
        except Exception:
            pass
    try:
        await db.mark_control_plane_stopped(boot_id)
    except Exception:
        pass


app = FastAPI(title="forge · AI Native SDLC Workbench", lifespan=lifespan)


@app.exception_handler(ValueError)
async def _value_error_handler(request: Request, exc: ValueError):
    """业务校验失败（非法 record id / 用户名格式 / 绑定不存在等）→ 400。

    P0-1 后 safe_rid 对畸形 id 抛 ValueError；若无此处理器会以 500 冒出，
    用户侧只看到「内部错误」而不知道是输入不合法。detail 均为自有中文提示，
    不含内部细节，可安全透出。
    """
    return JSONResponse(status_code=400, content={"detail": str(exc)})


app.add_middleware(
    CORSMiddleware,
    # Bearer 令牌方案（无 cookie），无需凭据；allow_origins=["*"] 与
    # allow_credentials=True 组合违反 CORS 规范会被浏览器拒绝，故凭据关闭。
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


# 全局保护：除登录、SPA 入口（/ 与 /board）、静态资源、健康检查之外的所有 /api 请求
# 必须携带有效会话（Authorization: Bearer <token>），否则返回 401。
# 解析出的用户挂在 request.state.user、令牌挂在 request.state.token，供后续接口做权限判断
# （如用户管理需 admin、登出需作废当前令牌）。
# 注意：仅放行「登录」接口本身（登录前没有令牌）；me / logout 仍需令牌，必须走鉴权，
# 否则 logout 读不到令牌无法作废会话、me 读不到用户会误判未登录。CORS 预检（OPTIONS）
# 由外层 CORSMiddleware 先行处理，这里直接放行。
_AUTH_WHITELIST_EXACT = ("/", "/board", "/health", "/api/health", "/api/auth/login")


# P1-2：进程内 token→user 短 TTL 缓存。每个 /api 请求原本要串行做「sessions 查令牌 +
# users 查用户」两次 DB 访问；命中缓存则降为 0 次。token 为 32 字节随机串、不可枚举，
# 缓存仅作读放大优化，**不参与任何鉴权决策**——过期 / 账号禁用仍以 DB 为准（DB 判否即清
# 缓存），因此即便缓存短暂命中失效账户也只局限在 TTL 窗口内，且本就是本地工具。
# _SESSION_CACHE_TTL / _session_cache 已迁至 forge/api/deps.py（与 _session_cache_* 助手共享同一份）


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    response = await _auth_guard(request, call_next)
    # /api 响应一律 no-store。这些都是动态状态（台账条目 / 候选池 / 阶段进度 / 摘要），
    # 而 uvicorn 默认不发任何缓存头 —— 浏览器对「无缓存头 + 200」的 GET 会走启发式缓存。
    # 后果很隐蔽：写操作（重置需求 / 合并 / 重建 / 清空）已经落库，但紧接着的 GET 命中
    # 旧响应，面板继续显示库里早已不存在的历史状态（实测出现过「已清空 · 待重建」幽灵态：
    # 记录已删除、接口 clear，界面仍停在旧快照，看起来像没修好）。
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    return response


async def _auth_guard(request: Request, call_next):
    path = request.url.path
    # 放行：登录、静态看板、健康检查、CORS 预检
    if request.method == "OPTIONS" or path in _AUTH_WHITELIST_EXACT:
        return await call_next(request)

    # 执行节点通道：节点令牌不是用户会话，这一层只「放行带令牌的请求」，
    # 真实校验在 `api/agent.py:_require_node`（对库查哈希，吊销立即失效）。
    # 刻意不让中间件自己解析令牌：同一件事只留一处判定，避免两套鉴权口径。
    if path.startswith("/api/agent/node/") and request.headers.get("x-forge-node-token"):
        return await call_next(request)

    token = ""
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        token = auth[len("Bearer "):].strip()

    user = None
    if token:
        # 先查短 TTL 缓存；未命中再查 DB 并回填（命中即省去两次 DB 访问）
        user = _session_cache_get(token)
        if user is None:
            try:
                user = await db.get_session_user(token)
            except Exception as e:
                logger.warning(f"会话校验失败（按未登录处理）: {e}")
                user = None
            if user is None:
                _session_cache_invalidate(token)
            else:
                _session_cache_set(token, user)

    if user is None:
        # 受保护的 /api 接口未登录 → 401（前端据此跳登录）；静态资源放行给 SPA 自行处理
        if path.startswith("/api/"):
            return JSONResponse(status_code=401, content={"detail": "未登录或会话已过期，请先登录"})
        return await call_next(request)

    request.state.user = user
    request.state.token = token

    # 部署角色闸门（§3.2 B1）：控制面角色下，「必须读本机代码库 / 起本机子进程 /
    # 写本机投影文件」的端点不可达。放在鉴权之后有两个理由：
    #  ① 未登录访问仍是 401，不把「这台机器有哪些能力」变成免鉴权探测面；
    #  ② 已登录用户拿到的是 501 + 明确原因，而不是路由不存在的 404（那会把排查
    #     引向「版本不一致」）。
    # 端点归属的唯一判据在 `forge/plane.py`，这里只做执行，不另写一套表。
    if ROLE == PLANE_CONTROL:
        decision, reason = plane_access_decision(request.method, path, ROLE)
        if decision == ACCESS_BLOCKED_EXEC:
            return JSONResponse(status_code=501, content=blocked_payload(reason, ROLE))
        if decision == ACCESS_BLOCKED_UNDECLARED:
            # fail-closed：新增 /api/ 端点忘登记归属时默认拒绝，而不是静默可用。
            return JSONResponse(
                status_code=501,
                content=blocked_payload(reason, ROLE, code="undeclared_plane_capability"))

    return await call_next(request)


# 注：应用级单例（orchestrator / state / db / run_store）在 forge/api/state.py，
# REQUIREMENTS_DIR 的创建在 forge/api/requirements.py（本文件不再直接持有这些副作用）。

# 引用以「两种类型」存在：(1) 本地文件引用（通过具体文件路径）；(2) 外部链接引用。
# 引用关系内嵌于需求正文 Markdown：选中文字后插入 [文字](ref:<id>)，
# 同时在需求的 references 字段保存 id → 地址（path / url）的结构化映射，供 AI 阶段取用与管理。
# 引用不再做服务端附件落地（无 file_id / 下载），仅以结构化 JSON 随需求一起持久化。

# 前端静态目录：唯一的客户端是 webui/（React SPA），由后端同源托管其构建产物。
# 旧的 web/board.html 单文件原型已移除，不再提供第二个界面口径。
SPA_DIR = Path(__file__).parent.parent / "webui" / "dist"


def _spa_index() -> Response:
    """返回 SPA 入口；未构建时给明确提示，而不是抛 FileNotFoundError 变成 500。"""
    index = SPA_DIR / "index.html"
    if index.is_file():
        return FileResponse(index)
    return HTMLResponse(
        "<h1>forge 前端尚未构建</h1>"
        "<p>请执行 <code>cd webui &amp;&amp; npm run build</code> 后刷新，"
        "或开发态访问 <a href=\"http://127.0.0.1:5173\">http://127.0.0.1:5173</a>。</p>",
        status_code=503,
    )


@app.get("/")
async def index():
    """根路径返回三栏看板 SPA；前端端口 = 后端端口（默认 8011）。"""
    return _spa_index()


@app.get("/board")
async def board_page():
    """/board 保留为兼容别名（旧链接仍可用），内容与根路径一致。"""
    return _spa_index()


# Vite 产物带内容哈希文件名，按 /assets/* 直接取；check_dir=False 让「未构建时启动」
# 不会在导入期炸掉，构建完成后无需重启即可生效。
app.mount("/assets", StaticFiles(directory=SPA_DIR / "assets", check_dir=False), name="assets")


# 存活探针：`_AUTH_WHITELIST_EXACT` 一直放行 /health 与 /api/health，但此前并没有对应
# 路由（探针会拿到 404）。容器 / 负载均衡的 healthcheck 需要它，故补齐。
# 刻意不触碰 DB / LLM：探针只回答「进程能响应 HTTP」，任何外部依赖抖动都不应让容器被判死。
@app.get("/health")
@app.get("/api/health")
async def health():
    # `role` 告诉前端与运维「这台实例能不能执行」：控制面角色下执行类端点返回
    # 501（`requires_execution_plane`），界面据此隐藏 / 禁用本机执行入口。
    return {"status": "ok", "role": ROLE}


# ---------------------------------------------------------------------------
# 注册各业务域 router（端点路径与请求/响应契约保持不变，前端无需改动）
# ---------------------------------------------------------------------------
app.include_router(requirements_router)
app.include_router(stages_router)
app.include_router(stage_run_router)
app.include_router(confirm_router)
app.include_router(review_router)
app.include_router(ledger_router)
app.include_router(code_facts_router)
app.include_router(providers_router)
app.include_router(executors_router)
app.include_router(litellm_config_router)
app.include_router(overrides_router)
app.include_router(users_router)
app.include_router(pipeline_router)
app.include_router(media_router)
app.include_router(stage_templates_router)
app.include_router(metrics_router)
app.include_router(roles_router)
app.include_router(agent_router)


if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("FORGE_PORT", 8011))
    uvicorn.run(app, host="0.0.0.0", port=port)

