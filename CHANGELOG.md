# 变更记录

本项目遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/) 与语义化版本。

## [Unreleased]

### Added
- 开源基建：`LICENSE`（MIT）、`pyproject.toml`、`requirements.txt`、`.env.example`。
- 容器化：`Dockerfile`、`webui/Dockerfile` + `nginx.conf`（SSE 反代）、`docker-compose.yml` 骨架。
- CI：`.github/workflows/ci.yml`（pytest + 前端构建 + 非阻塞 ruff）。
- 文档：`CONTRIBUTING.md`、`SECURITY.md`、`CHANGELOG.md`、`scripts/legacy/README.md`。
- `FORGE_PROXY_URL` 环境变量：可覆盖后端默认 LLM 代理地址（缺省行为不变）。
- 架构守卫：`tests/test_architecture.py`（分层方向 / shim 引用 / MRO 顺序快照）。
- 安全守卫：`tests/test_config_security.py`（明文密钥、环境变量声明、占位值）。
- 运行态中断标记：`stage_runs.status=interrupted` + 启动收敛 `run_manager.reconcile_orphans()`
  （进程重启后遗留 `running` 标为中断，统计口径单列、不进失败率分母）。
- 运行前置门禁 `binding_untrusted`：代码库检出分支与绑定的分支不一致（含分支缺失 / HEAD 游离）时
  拒绝运行，事件直达前端提示。
- **构建后契约回归核验**（`forge/ledger/regression.py`）：改码阶段确认前，把台账「确认时快照」
  与当前代码事实重算，承诺失效（`regressed`）即拦（`blocked_by=contract_regression`）；
  分支不可信 / 库不可查只报「无从核实」，不据此定罪；「新增待实现」落地记 `implemented`。
  带责放行走 `accept_regression` + 理由，留痕 `contract_regression_ack`。
  API：`GET /api/requirements/{id}/interaction-ledger/regression`。
- **效果度量**（`forge/effect_metrics.py` + `GET /api/effect-metrics`）：阶段一次通过率、
  返工积压率、门禁拦截率、拦截命中率、契约核实率 / 承诺失效率。每个指标带定义、分子分母、
  样本量与 `low_sample`；分母为 0 返回 `null` 而非 0；仅供归因，不进考核。
- **构建隔离（轻量执行器接口）**（`forge/build_sandbox.py`）：Build 在 `git worktree` 副本里
  改码，原检出一行不动；确认时提交并 `merge --ff-only` 回原分支，驳回即丢弃副本。
  提示词里的原始绝对路径被改写到副本目录（防绕过）；非 git / 游离 HEAD 降级为直改并如实提示；
  原分支前进时拒绝强合并（`ff_failed`），副本保留。开关 `FORGE_BUILD_SANDBOX=0`。
  API：`GET/POST /api/requirements/{id}/build-sandbox[/apply|/discard]`。
- **状态收口 `StageContext`**（`forge/stage_context.py`）：此前散落在 5 个 Mixin 里、靠
  `getattr(self, "_x", {})` 懒初始化的运行态统一收口为三类——`RunState`（一次 `run_stage`
  的构建变更 / 构建验证 / 测试验证，经 `contextvars` 绑定，随 run 产生与销毁）、
  `ConfigCache`（自定义阶段索引 / 提示词退化记录，实例级跨 run 复用）、`ledger_locks`
  （按需求分键）。`self.ctx` 由 `StageContextMixin` 懒装配，裸 Mixin 实例（单测）同样可用。
  守卫：`tests/test_architecture.py` 用 AST 扫描旧属性名防回退，
  `tests/test_stage_context.py` 断言并发 run 隔离与作用域回收。
- **验收结论门禁内核**（`forge/stage_verdict.py`）：是否「合格」唯一由 `evaluate_verdict` 判定，
  策略来自阶段定义 `verdict_policy`（不按阶段 id 硬编码）；结论句按**句首锚定**匹配，
  放行必须走 `accept_verdict` + 理由留痕（`verdict_ack`），不存在「模型自述已达标即放行」。
- **公域素材链路**（`forge/media_service.py` / `forge/api/media.py` / `forge/store/db_media.py`
  + `config/skills/media-harvest/SKILL.md`）：运行前检索真实图片并落库，清单随快照下发执行节点；
  产出正文只允许 `![描述（来源：host）](forge-media:<id>)` 一种写法，禁止占位名与本地路径。
  抓取开关只认阶段声明的技能，不在代码里按阶段 id 或用途推断。
- **执行器看门狗**（`forge/runners/watchdog.py`）：wall（总时长）/ idle（无输出）双形态失效
  分开计时、统一归 `timeout` 并以 `reason_detail` 区分；收尾必发终止事件，终止时按进程组清理。
- **契约台账读侧派生**（`forge/ledger/contract.py` / `forge/ledger/discover.py`）：条目结构化
  在读时派生而不落库，漏写反查对端要求是另一个绑定系统，覆盖判定用严格版 `same_iface`；只提示不拦门禁。
- `GET /api/executors?node_id=`：按执行节点心跳上报的能力覆盖 `installed` / `executable`，
  未上报时保留服务端探测值并标注来源，节点本机绝对路径不下发。
- 路由签名守卫 `tests/test_api_route_signatures.py`：AST 扫描所有路由函数，用到 `request`
  却未声明即失败（此类漏写会让端点恒 500，且无测试覆盖）。

### Changed
- **阶段级真并行（控制面）**：建任务的锁粒度默认从「整需求」改为「按阶段」
  （`api/agent.py`：`LOCK_SCOPES` / `_default_lock_scope` / `_lock_scope_key`）。同一需求的不同
  阶段各持一把锁、可同时运行；同一阶段仍去重（`deduplicated`）且仍互斥（409
  `requirement_locked`）。显式传 `lock_scope="requirement"` 可退回整需求串行（共享产物的任务用）。
  并修掉由此暴露的静默失败：`sse.ts` 曾把非 lock 类 409 当「已在跑」，探测不到任务就静默返回。
- **并行组 / 跨系统扇出改走 Agent 任务通道**：`/api/stage/group/run` 与
  `/api/stage/run/{stage}/fanout` 不再走本地 `run_manager` + `_skip_lock`，改为逐阶段
  `api_create_task(lock_scope="stage")`；`/api/stage/run/{stage}/status`、`/status/all`
  以 Agent 任务为权威（`_task_brief`），旧本地会话仅在任务完全查不到时兜底。前端因此能订阅到
  真实时输出，也守住「控制面不执行」（`plane.py` 的执行面端点不再被并行入口依赖）。
- **执行节点并发**：`forge_agent` 从「认领 → 执行 → 提交」单循环改为 N 路 worker
  （`max_parallel`，默认 2，可用 `--max-parallel` 或 node.yaml 覆盖）；outbox 补发抽成独立
  循环（多 worker 各自补发会重复投递同一份 outbox）；401/403 视为致命并整体退出，其余异常
  只记日志继续拉任务。启动日志交代**钳位后**的生效并发数。
- **页面不停闪烁**：`lib/sse.ts` 新增 `onOpen`（真的开出一条事件流才回调）；`useStageRun`
  的收尾兜底刷新以「本次确实连上过流」为硬前置；`App.tsx` 的后端运行态探测从「问本地 status +
  依赖 `followStage` 身份」改为「问 Agent 任务（`api.getActiveTask`）+ ref + 3s 冷却」。
  此前构成自激环：刷新 → `stages` 变 → `followStage` 身份变 → effect 重跑 → 再刷新。
- **并行进度胶囊**补上 Agent 任务态映射（`pending`/`claimed` → 运行中、`failed`/`interrupted`
  → 失败、`cancelled` → 未运行），否则真并行时胶囊显示「未运行」、「停止全部」入口也不出现。
- **编排面板泳道判据**抽成 `stageView.isParallelLane`：第 0 层按 `needs_declared` 区分
  「用户显式写了 `needs: []`（要第一层并跑）」与「还没排依赖」。`needs` 没有默认依赖，此前
  只认 `layer > 0` 会让泳道在默认管道里永不出现，「并行运行本组」入口点不到。
- **上下文文件引用清单**：绝对路径允许含空格（`facts/common.py`）。仓库目录名带空格时
  （`~/My Projects/repo`）严格正则会在最后一个空格处截断，把绝对路径降级成相对写法，
  整份清单被逐条误判「在绑定的代码库中不存在」。新逻辑仅在严格匹配失败时兜底，既有解析结果不变。
- 「目录是不是 git 仓库」统一判据为 `repo_state.is_git_root()`（目录内直接有 `.git`，
  worktree / submodule 的 `.git` 文件同样认）。`build_sandbox` 与构建变更检测改为共用，
  不再用 `git rev-parse --git-dir`——它答的是「在不在某个仓库里」，绑定子目录会把父仓库
  的全部改动算到自己头上。
- 一次性脚本（`migrate_*` / `verify_*`）归档到 `scripts/legacy/`，工程根恢复整洁。
- `run_forge.py` 增加 `main()`，支持 `forge` console script 入口（行为不变）。
- **架构解耦（第一步）**：纯文本处理下沉到 `forge/pending_text.py`，存储层不再反向依赖业务
  Mixin；内部调用点统一改走 `ledger` / `runners` / `pending` 子包，`stage_ledger` 等三个旧路径
  仅作兼容 shell（带 `DeprecationWarning`）。
- **架构解耦（第二步）**：运行态从实例属性迁到 `StageContext`。由此消除两处隐患——
  ① 同一 codebase 的两个需求并发跑 build 时 `build_check` 互相覆盖（旧实现靠按 codebase
  分槽 + 每轮 `pop` 清槽位规避，仍会互踩）；② 清槽位时机是条靠注释维护的约定。
  现在每次 `run_stage` 拿到独立的 `RunState`，作用域天然干净。`_last_build_result`
  一并从实例属性迁入 `RunState`（此前只写不读，测试据其断言正文提取）。
- **架构解耦（第三步 · 去 Mixin）**：8 个关注点迁出为组合式服务，依赖从构造函数注入，
  原 Mixin 退化为薄转发层、**方法名与签名一字未改**（调用点与测试实例覆盖零改动）。
  - `research` → `forge/research_service.py::ResearchService`（`db` / `walk_feature`），
    新增 `tests/test_research_service.py`（21 例）：两个桩覆盖「无绑定 / 存储报错 / 单系统过滤 /
    特征词剔除 / 三角判据 / 档位锁定 / 横幅纠正」全部分支，不再需要构造编排器。
  - `content` → `forge/content_service.py::ContentService`（`db` / `state` / `llm` / `stages` /
    仓库扫描三件套 / 待确认章节剥离），新增 `tests/test_content_service.py`（28 例）：预算换算、
    范围声明、豁免传导、引用注入（含「需求记录只读一次」计数断言）全部无需 DB / LLM。
    跨系统指引那约 100 行文案改为无参静态方法，可直接校验表头列名与方向判定依据。
  - `config` → `forge/config_service.py::ConfigService`（421 → 348 行，其中 216 行是门禁键常量
    与缺省值表）；`pipeline` → `forge/pipeline_service.py::PipelineService`（653 → 108）；
    `prompts` → `forge/prompts_service.py::PromptsService`（424 → 86）；
    `render` → `forge/render_service.py::RenderService`（219 → 65）；
    `review` → `forge/review_service.py::ReviewService`（499 → 90）；
    `gate` → `forge/gate_service.py::GateService`（756 → 121）。
  - 三种兼容模式（每次踩到都红一片测试，记下来省得重犯）：① **属性代理** ——
    `ledger_config` / `seed` / `stages` / `stage_order` / `reflection_reviewer_config` 改
    `property` + setter 转发到服务，否则「装载结果复制一份挂实例」会让外部直接赋值失效；
    ② **可调用而非服务注入** —— `RenderService` 拿 `skills_resolver` 而非 `PromptsService`，
    否则实例级替换（`orch._effective_skills = fake`）被绕过；③ **现取不缓存** ——
    `_pipeline_service()` 比对 `svc.db is not forge_db` 并重建，测试会换 `orch.forge_db`。
  - `tests/test_architecture.py` 的 `THIN_FORWARDERS` 表冻结 8 个 Mixin 的方法集合并 AST 扫描
    「转发层不得写 `self._x = ...`」；无状态守卫放行 `config` / `pipeline` 两个服务句柄
    （组合根装配出的引用，不是业务状态）。
  - 新增 `tests/test_stage_services.py`（28 例）：四个服务独立构造，不建编排器、不连 DB / LLM。
    覆盖 `ledger_mode` 五层优先级、「`needs` 只认显式声明」、自定义阶段进共享缓存、
    `prompt_health_of` 退化检测、`effective_reviewer` 跟随 / 独立判定、上游阻塞与
    本阶段门禁的文案分流。
- **`${ENV}` 插值收口**到 `forge/env_expand.py`：后端与 LiteLLM 代理共用一份实现，变量未注入时
  打去重告警；启动时对「远程地址 + 空密钥」的供应商点名告警。
- **密钥全部走环境变量**：`providers.yaml` 移除 `sk-` 字面量，改 `${FORGE_LLM_KEY}`；
  deepseek 占位值（`xxxxx` / `test`）改为 `${DEEPSEEK_BASE_URL}` / `${DEEPSEEK_API_KEY}`，
  未配置时按 F6 跳过路由而不是冒充可用供应商。
- README 重写核心机制章节（阶段 DAG / 三道门禁 / 契约台账五步 / 状态与失效传导）。
- `config/sdlc.yaml` 的 build 阶段新增 `writes_code: true`：显式声明「本阶段改代码」，
  回归核验与构建隔离都据此生效（判据看声明与 `kind`，不看阶段 id）。

### Fixed
- **并发写回丢产出（有版本、没状态）**（`store/db_core.py`）：阶段级并行后两个系统同时写回
  同一阶段，SurrealDB 对后提交的事务回 `Failed to commit transaction due to a read or write
  conflict. This transaction can be retried`。`_exec` 当时只认连接层错误，冲突直接上抛 →
  控制面 500，而 `_attach_revision` 已先写了版本链 → `stage_states` 里没有指针。表现是某个
  系统的阶段产出在界面上彻底消失（实测：售后服务那条 research 只剩版本链，需求级 pending
  因此只剩订单系统那半份）。现 `_exec` 对事务冲突按指数退避重试（默认 3 次，带抖动），
  连接层重试预算与冲突重试预算相互独立；非冲突异常仍然一次都不多试。
- **「本次未调研某系统代码」被当成待确认项长期挂着**（`pending/pending_extract.py`）：
  按系统推进时每份产出都会写一条范围声明（`scope_boundary_block` 引导的），需求级聚合后
  一直挂在看板上——用户看到的是「明明绑定了该系统，系统却说没调研」（实测：需求同时绑定
  订单与售后服务）。现 `is_scope_only_item` 把纯范围声明从待确认清单里摘掉（覆盖「本次未
  包含 X」与「X 系统代码未注入」两种语序），但**含缺口 / 需新增等结论的条目仍保留**；
  `scope_boundary_block` 同时改为明确禁止把范围声明写成待确认项，只允许写
  「需<对端系统>提供<具体资料>」。
- **容器镜像丢失全部提示词与技能正文**（`.dockerignore`）：此前用裸 `*.md` 排除了所有
  Markdown，而阶段提示词（`config/stage_content/*.prompt.md`，10 份）与技能方法论
  （`config/skills/**/SKILL.md`，37 份 + references）全是 Markdown。镜像能起来、能跑，
  但阶段静默退化成通用提示词，产出质量塌陷且没有任何报错。现改为只排除项目说明类
  Markdown，保留 `config/**/*.md`。
- **启动脚本会误杀本机其它项目的 vite**（`start.sh`）：`stop_all` 内联的 `pgrep -f 'vite'`
  与 `stop.sh` 里收敛过的 `${ROOT}/webui/node_modules/.*vite` 是同一件事的两套实现。
  现统一调用 `stop.sh`，不再维护第二份名单。
- **未填本地路径的绑定被当成「代码就在进程工作目录」**（`content_service.codebase_str` /
  `research_service.realized_detection`）：`Path(x or "")` 在 `x` 为空时等于 `Path(".")`，
  `is_dir()` 恒为 True。两处各写了一遍这个判断，所以一直没被发现；实测会把 4003 字符的
  forge 自身目录树与源码注入需求上下文，`any_hit` 还可能凭无关文件命中。  现统一走
  `repo_state.local_dir()`（与 `local_state` 的 `no_path` 口径同源，先 strip 再判空），
  `sandbox_path` 同类写法一并收紧。三处测试锁住（content / research / repo_state）。
  去 Mixin 时在 `review_service.collect_review_scope` / `run_finding_fix` 发现**第三处**同款
  写法，同一并改掉；`repo_state.local_dir` 另补 `expanduser()`（原实现漏了，带 `~` 的路径会被
  判成不可用）。
- `stage_sections._section_status` 的 `return "ok" if not sec else "ok"`（两分支相同）改为
  `return "ok"`；`extract_section_block` 同一行内调用两次 `_extract_section_block` 改为只调一次。
  顺带给这个此前零覆盖的「缺章自愈」入口补 `tests/test_stage_sections.py`（16 例）。

### Removed
- 清理 18 个 4 字节随机临时文件与 `final_draft.json`（已取消 git 跟踪）。

## [0.2.0] - 2026-10

### Added
- 六阶段确认门管道、stale 传导、多代码库绑定。
- 跨系统交互契约台账（方向/证据铁律、三级归并、悬空过滤）。
- 章节契约门禁（research/plan/design/review/test）。
- 决策确认后反思局部重验。
- 需求状态跨系统聚合修复（已确认或有草稿 = 进行中）。
