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

### Changed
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
