# forge · AI Native SDLC 产研一体智能工作台

**独立实现的产研一体智能工作台**，以「按阶段」的 AI Native SDLC 管道组织产研全流程：

```
Research → Plan → Design → Build → Review → Test
```

每个阶段都有**产出文档**与**人工确认门**：阶段跑完产出 draft（草稿）；人工在 UI 审阅 / 编辑后
点击「确认」→ 状态变为 `confirmed`，并解锁下一阶段；**下游阶段只能读取已确认的上游产出**作为输入。
上游产出变更（重跑 / 人工编辑）后，下游自动标记「上游已变更（stale）」，提示重新运行与再次确认。

---

## 1. 核心特性

| 能力 | 说明 |
|---|---|
| 六阶段确认门管道 | 每阶段 `draft → confirmed` 人工确认；下游只读已确认产出 |
| stale 传导 | 上游重跑 / 编辑后，下游自动标记「上游已变更」，需重跑再确认 |
| 需求级流程编排 | 阶段依赖由 `needs` 声明成 DAG；可按需求增删阶段、改执行方案、覆盖台账参与度 |
| 三道门禁 | 结构（章节契约）· 事实（契约台账 / 待确认事项）· 环境（上游确认 / 评审范围 / 代码库分支） |
| 跨系统契约台账 | 从 research 交互抽取接口契约，双侧代码佐证后才准入，三态判定，投影进下游提示词 |
| 构建后契约回归核验 | 改码阶段确认前重算台账：确认过的接口在构建后核不到即拦（「实现可信」而非仅「文档可信」） |
| 确认门双轨判据 | 执行节点算完整 7 类确认门禁并上报；确认端点有有效结论就消费、无结论/过期就回落服务端现算（单机不回归）。输入指纹防「拿旧结论放行」 |
| 控制面 / 执行面分离 | `--role=control` 下碰本机文件 / 进程的端点返回 501；`forge-agent` 执行节点往外拉任务，门禁判据在执行面计算（见 §4.3） |
| 构建隔离与可回滚 | Build 在 git worktree 副本里改码，原检出一行不动；确认才快进合入，驳回即丢弃副本 |
| 多供应商 LLM | `config/providers.yaml` 单一事实源，`${ENV}` 插值密钥，经 LiteLLM 代理按请求动态路由 |
| 阶段提示词可维护 | 看板内联 + 顶栏全局入口；自定义提示词保存 SurrealDB，运行即生效 |
| 多代码库绑定 | 需求可绑定多个代码库（git 地址 + 分支 + 可选本地路径）；Build 对有本地路径的库直接改码 |
| 三栏看板 UI | React + Vite：侧栏需求列表 ｜ 单环节聚焦主区 ｜ 右侧流程节点步骤条（点击联动） |

---

## 2. 角色 → 阶段映射

角色 system_prompt 注册表：`config/agents.yaml`（forge 自有资产）。

| 阶段 | 角色 | 类型 | 产出 doc_type |
|---|---|---|---|
| Research | `requirement_researcher` | doc | `research` |
| Plan | `product_designer` | doc | `plan` |
| Design | `code_analyst` → `system_architect` → `frontend_prototype`（分步） | multi_doc | `design` |
| Build | `dev_engineer`（Claude Code CLI 直接改码） | claude_code | `build` |
| Review | `static_reviewer` → `business_reviewer`（分步） | multi_doc | `review` |
| Test | `test_architect` → `test_executor_webview`（分步） | multi_doc | `test` |

---

## 3. 目录结构

```
forge/                                  # 仓库根目录（项目名）
├── config/
│   ├── sdlc.yaml            # 阶段目录 / 默认工作流 / 引擎策略（瘦配置，不内联提示词）
│   ├── stage_content/       # 各阶段提示词正文（<id>.prompt.md / <id>.<role>.prompt.md）
│   ├── providers.yaml       # LLM 供应商注册表（连接信息，密钥一律 ${ENV} 插值）
│   ├── executors.yaml       # 外部 CLI 执行器（claude / codebuddy / trae / dsh）
│   └── agents.yaml          # 角色 system_prompt 注册表
├── forge/                   # Python 包（后端）
│   ├── server.py            # FastAPI 编配根（路由挂载、鉴权中间件、启动生命周期）
│   ├── api/                 # 路由层（17 个模块，按域拆分）：
│   │                        #   requirements / stages / stage_run / confirm / review /
│   │                        #   ledger / providers / litellm_config / overrides / users / metrics
│   ├── stage_orchestrator.py # 编排器：Mixin 组合出对外 API（各 Mixin 已是薄转发层）
│   ├── stage_context.py     # 状态归口：RunState（一次 run）/ ConfigCache（实例级）/ 台账锁
│   ├── config_service.py    # 组合式服务：阶段配置装载与台账 / 反思策略（依赖构造注入）
│   ├── pipeline_service.py  # 组合式服务：有效管道、自定义阶段、依赖图校验、编排健康度
│   ├── prompts_service.py   # 组合式服务：提示词解析与执行 / 验收方案回落
│   ├── render_service.py    # 组合式服务：占位符补全、技能预算、渲染与 token 记账
│   ├── review_service.py    # 组合式服务：评审范围（4 要素）、结论采集与采纳
│   ├── gate_service.py      # 组合式服务：七道确认门禁（上游 / 本阶段 / 台账 / 契约回归…）
│   ├── research_service.py  # 组合式服务：research 的代码事实判定
│   ├── content_service.py   # 组合式服务：上下文构造与引用注入（含两条跨系统指引文案）
│   ├── stage_*.py           # 阶段能力：pipeline / gate / prompts / content / repo /
│   │                        #   research / review / pending / runners / reflection / sections
│   ├── ledger/              # 跨系统契约台账（23 模块）：chain / scope / verdict /
│   │                        #   evidence / merge / render / mixin_*
│   ├── runners/             # 执行器：doc（自研 LLM）/ shell（外部 CLI）/ phase_graph（阶段内 DAG）
│   ├── pending/             # 「待确认事项」抽取 / 确认 / 重验
│   ├── review/              # 评审范围（4 要素）与变更采集
│   ├── store/               # ForgeDB + StageStateStore（SurrealDB 优先，本地文件兜底）
│   ├── env_expand.py        # ${ENV} 插值唯一实现（代理侧与后端共用）
│   └── litellm_config_builder.py # 由 providers.yaml 投影生成 LiteLLM 配置
├── webui/                   # React + Vite 三栏看板（dev 5173 代理 /api → 8011）
├── tests/                   # pytest（内存桩，无需真实 SurrealDB）
├── designs/、docs/          # 架构评审与设计文档
├── run_forge.py             # 启动入口（默认端口 8011）
├── run_litellm.py           # LiteLLM 代理启动入口
├── requirements.txt         # 依赖清单（pip install -e ".[dev]"）
└── docker-compose.yml       # 容器化一键启动
```

> 注：`stage_ledger.py` / `stage_runners.py` / `stage_pending.py` 是为兼容旧导入路径保留的
> 转发 shell（带 `DeprecationWarning`，计划移除）；内部代码已全部改用子包路径。

---

## 4. 运行方式

```bash
# 后端（默认 8011；SurrealDB 需在 ws://127.0.0.1:8001/rpc）
cd forge && source .venv/bin/activate
python run_forge.py

# 只作控制面（多机部署）：需要读本机代码库 / 起本机子进程的端点返回 501，
# 这些工作交给执行节点 `forge-agent`（见 §4.3）
python run_forge.py --role=control

# 前端（开发模式，另开终端）
cd forge/webui && npm ci && npm run dev   # http://localhost:5173
```

环境变量（完整清单见 `.env.example`）：

| 变量 | 作用 |
|---|---|
| `FORGE_PORT` | 后端端口（默认 `8011`） |
| `SURREALDB_URL` | SurrealDB 地址（默认 `ws://127.0.0.1:8001/rpc`，namespace/database：test/test） |
| `FORGE_LLM_KEY` | 上游 LLM 网关密钥，`providers.yaml` 以 `${FORGE_LLM_KEY}` 引用（**必需**） |
| `DEEPSEEK_API_KEY` / `DEEPSEEK_BASE_URL` | 云厂商密钥与端点（可选；留空则跳过该厂商路由） |
| `FORGE_LLM_PROVIDER` | 全局默认 LLM 供应商（默认取 providers.yaml 的 `default_provider`） |
| `FORGE_PROXY_URL` | 后端访问的 LLM 代理地址（默认 `http://127.0.0.1:4000/v1`） |
| `FORGE_ADMIN_USER` / `FORGE_ADMIN_PASSWORD` | 首次启动种子管理员（**勿留默认值**，见 §8） |
| `FORGE_ROLE` | 部署角色：`standalone`（默认，控制面+执行面同进程）/ `control`（只作控制面；等价于 `--role=control`。非法值启动即失败） |

### 4.1 Docker 快速开始

```bash
cp .env.example .env        # 填入 FORGE_LLM_KEY
docker compose up --build   # 前端 http://localhost:5173，后端 http://localhost:8011
```

> 后端默认把 LLM 请求发往 OpenAI 兼容代理 `http://127.0.0.1:4000/v1`；
> 容器内 `127.0.0.1` 不等于宿主机，可用 `FORGE_PROXY_URL` 指向宿主机或独立网关
> （见 `docker-compose.yml` 注释与 `SECURITY.md`）。

### 4.2 pip 安装（不使用 Docker）

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt    # 或 pip install -e ".[dev]"
python run_forge.py                # :8011
```

### 4.3 控制面 / 执行面分离（多机部署）

单机默认形态是 `standalone`：一个进程既管需求、模板、角色、任务队列，也负责真跑阶段
（起 CLI 子进程、读本机 git、建 worktree）。当「管流程的人」和「有代码库的机器」不是同一台时，
把它拆成两边：

```bash
# 有代码库的那台：执行节点（不暴露端口，只往外拉任务）
forge-agent            # 需要 ~/.forge/node.yaml，见方案文档 §12.2

# 不碰代码库的那台：控制面
python run_forge.py --role=control
```

控制面角色下，**必须碰本机文件 / 起本机进程 / 读本机 git** 的端点返回
`501 {"detail": "…请在执行节点（forge-agent）上执行。", "code": "requires_execution_plane", "role": "control"}`
（`detail` 是给人看的字符串，`code` 是给前端判逻辑的），包括：

| 端点 | 为什么只能在执行面 |
|---|---|
| `POST /api/stage/run/{stage}`、`/group/run`、`/cancel`、`/status`、`/stream` | 起本机执行器子进程 |
| `POST /api/stage/review/collect`、`GET /api/requirements/{id}/review-scope` | 读本机 git 历史 |
| `/api/requirements/{id}/build-sandbox*` | worktree 落在本机磁盘 |
| `/api/requirements/{id}/references/{ref}/refresh` | 本机出网抓取 |
| `POST /api/requirements/{id}/interaction-ledger/{rebuild,rejudge}` | 核验本机源码中的接口 |
| `/api/executors*`、`/api/providers*`、`/api/litellm-*` | 本机 CLI 路径、代理进程与投影文件（供应商配置事实源已是 `providers` 表，但管理端点仍归执行面） |

判断「是不是执行面」的唯一实现是 `forge/plane.py` 的规则表；新增执行面端点必须在那里登记，
`tests/test_plane_role.py` 会同时拦住「规则写错」与「新增端点忘了登记」。

前端按 `/health` 返回的 `role` 收敛入口：control 模式下隐藏 / 禁用本机执行入口
（运行 / 取消、LLM 配置、评审采集、台账重建重判、引用刷新、流程组运行等），
不让用户去点一个必然 501 的按钮。节点侧已接入 `review_collect` / `ledger_recheck` /
`reference_refresh` 三类任务，纯控制面 + 远端节点形态下这些能力照常可用。

**确认门禁也在执行面计算**：节点阶段跑完调 `evaluate_confirm_gate()` 算出完整 7 类门禁，
连输入指纹一起上报 `gate_results`；控制面的确认端点按「双轨」消费——有有效结论就用它、
无结论或指纹过期就回落服务端现算。这样既让「读本机源码 / worktree」的判据（台账核验、
构建后契约回归）跑在能碰到代码的那台，又让单机部署零回归。详见 §5.2 与方案文档。

`forge/plane.py` 的 `EXECUTION_ONLY_RULES` 是「哪些端点只能执行面用」的唯一判据（白名单，
新增端点必须登记）；确认门的单一判据源在 `forge/gate_service.py` 的
`gate_input_fingerprint` / `gate_result_fresh` / `evaluate_confirm_gate`。

---

## 5. 核心机制（进阶）

前四节是「怎么用」，本节是「它凭什么这么判」——三条机制决定了 forge 与「一堆提示词串起来的
流水线」的差别：**阶段图可编程**、**产出要过三道门**、**AI 说的话必须有代码佐证**。

### 5.1 流程编排：阶段图是需求级 DAG，不是写死的六段

阶段目录在 `config/sdlc.yaml`（`stage_catalog`），每个阶段声明 `id / kind / roles /
required_sections / ledger_mode / needs / acceptance`。实际执行的阶段序列由
`StagePipelineMixin.effective_pipeline()`（`forge/stage_pipeline.py:167`）现算：

1. 基础目录 + 需求级**自定义阶段**（`requirement_stage_overrides` / 自定义 `stage_*`）；
2. 叠加需求级**覆盖层**（执行方案、模型、提示词 key、台账参与度）；
3. 把解析后的**生效值写回** `nd["ledger_mode"]`——门禁、提示词投影、stale 传导三处只读这一份，
   不在各自逻辑里再判一套（口径分叉是这类系统最常见的静默 bug）。

依赖由 `needs` 决定 DAG 拓扑；未声明时按目录顺序线性串接。**阶段之间顺序执行**（受门禁约束），
**阶段内部的 multi_doc 子阶段并发执行**：`runners/phase_graph.py:run_phase_graph()` 按子阶段
`needs` 起 `asyncio.create_task` 并发跑（如 Review 的静态评审与业务评审互不依赖，声明
`needs: []` 即并行），正文仍按声明顺序落稿，过程事件即时交错。

> 编排类判据的硬约束：**不得依赖某个具体阶段 id 是否存在**。自定义流程可能没有 build 阶段，
> 判据若写死 `build_status == "confirmed"` 就会死锁（门禁要求确认、界面却无处可确认）。

### 5.2 三道门禁：拦的不是「没跑完」，而是「不该流下去」

| 门 | 位置 | 拦什么 | 判据 |
|---|---|---|---|
| **结构门**（章节契约） | `stage_sections.validate_required_sections()` | 阶段文档缺声明章节 / 章节空壳 | `required_sections` 声明式校验，仅声明阶段生效 |
| **事实门**（台账 + 待确认） | `ledger/mixin_gate.check_ledger_gate()`、`pending/pending_extract.get_own_pending()` | 跨系统契约未闭环 / 未定稿；本阶段「待确认事项」还有 `- [ ]` | `ledger_mode=require` 才拦（`consume` 只注入不拦）；待确认事项须逐条裁决 |
| **环境门**（运行前置） | `stage_gate.check_gate()`、`review/scope.review_scope_visible()`、`repo_state.unreliable_bindings()` | 上游未确认；评审范围（4 要素）未确认；**代码库分支与绑定不一致** | 上游确认、范围确认、`HEAD` 与绑定分支一致 |

环境门排在确认门之前，因为**环境不可信时「上游已确认」不构成推进理由**。分支判定覆盖三种情况：
检出分支 ≠ 绑定分支（`branch_mismatch`）、绑定分支不存在（`branch_missing`）、HEAD 游离
（`detached`）。命中即抛 `binding_untrusted` 事件并终止本次运行，界面给出两条出路：切到绑定分支，
或修正绑定（分支名写错时后者才是对的）。此时「查不到代码证据」只能报「没核到」，**不得**据此
判「契约写错」——这是核验类系统最容易造成冤案的地方。

以上是**运行侧**门禁（决定能不能跑）。阶段产出到手后，`draft → confirmed` 还要过
**确认门**——完整 7 类：自身 / 上游待确认事项、research 交互格式、台账闭环与时序、
构建后契约回归、章节契约、反思过期 / 未达标、上游阶段已确认。

确认门走**双轨 + 输入指纹**（B1 完全体，见 §4.3）：

- 执行节点跑完阶段时调 `GateService.evaluate_confirm_gate()` **算完整 7 类门禁**（这正是
  台账核验 / 契约回归这类「必须读本机源码」判据的归属面），把结论（passed / blockers
  含 `blocked_by` 与 entries / 评估时间 / 节点 / `config_version` / 输入指纹）上报到 `gate_results`；
- 控制面确认端点优先消费该结论：**指纹匹配**才认可（产出 / 反思 / 台账在节点跑完后又变了
  就失配 → 回落服务端现算，绝不拿旧结论放行）；**无结论**（单机部署 / 外部工具完成的 build）
  也回落服务端现算，行为与过去完全一致；
- 豁免（`exempt_reason` / `accept_regression`）与写操作（git 合入 / `state.confirm` / stale 传导）
  永远留服务端——它们依赖用户输入或本机 / DB 写权限，不是一条「结论」能替代的。

`gate_input_fingerprint` / `gate_result_fresh` 是判据唯一实现，confirm 与 UI 端点
（`GET /api/agent/gate-results` 给每条结论标 `fresh`）共用，杜绝两处口径漂移。前端据此渲染
三态徽章：无结论不显示（不编绿灯）、通过 / 有阻塞 / 已过期，且**不改变确认按钮的禁用逻辑**
（后端才是裁决者）。

门禁结论与界面可见性**同源**：门禁要求确认的事项，界面上必然存在能确认它的入口；反之亦然。

### 5.3 契约台账：把「AI 说的接口」变成可核实的承诺

跨系统需求最贵的错误不是写错代码，而是**上下游按不同的接口施工**。台账（`forge/ledger/`）
用五步把它变成机制：

1. **抽取**：Research 阶段按约定格式声明跨系统链路与交互（`flow X = A → B → C` + 交互行），
   `ledger/research.py` 解析成结构化条目；
2. **准入**：只有**双侧代码佐证**（调用方与被调方都能在绑定的代码库里找到实现）才进台账；
   单侧说法只进候选池留痕，不投影、不拦门禁。接口形态识别不出时 `verified=None`——表示
   「无从核实」，**绝不等于「杜撰」**；
3. **判定**：`ledger/verdict.py:evaluate()` 输出三态 `confirmed / pending / problem`
   （带 reason 与 action）。读一次算一次、不落库、不读侧补算；`provisional`（绑定尚未全部
   research 确认）只作为门禁的时序原因，不得压低条目结论；
4. **范围**：`ledger/chain.py:parse_chains()` 把 `flow` 声明变成链路拓扑，落在链路上的交互即
   相关；只有**没有链路声明时**才用标题特征词兜底（`ledger/scope.py:entry_scope()`）。
   同名链路按变体合并，跳数按命中变体自己的边数算——**禁止把两份节点序列首尾相接**（会造出假边）。
   判为无关（`scope=out`）的条目折叠、不计数、不投影、不拦门禁，但可人工改判并锁定（`scope_locked`）；
5. **渲染与传导**：`ledger/render.py:render_ledger_doc()` 只渲染范围内条目生成阶段文档——
   **阶段文档就是确认面**：文档里每条 `- [ ]` 都会被当成待确认项。所以忽略 / 删除条目时必须
   同步重渲染文档并重算状态，否则门禁已放行、阶段却永远确认不掉。

契约修订后会沿下游传播 stale，`ledger_mode=off` 的阶段不标脏（它不消费台账）。

**第 6 步：构建后回归核验**（`ledger/regression.py`）。前五步只保证「文档里的承诺可信」，
但确认之后代码还会变：Build 可能改名端点、删路由、换 topic，而台账条目仍是 `confirmed`，
下游照旧施工。所以改码阶段的确认口会拿**确认时快照**（`iface_verified`）与**当前代码事实**
重算一遍：

| 结果 | 含义 | 处置 |
|---|---|---|
| `regressed` | 确认时核到、构建后核不到 | **拦确认**，要求补实现或修订契约 |
| `unverifiable` | 确认时核到、现在无从核实（库不可查 / 分支不一致） | 只提示，**不得**据此定罪 |
| `implemented` | 契约声明的「新增待实现」现在核到了 | 正向信号，不拦 |
| `intact` | 仍然核到 | 放行 |

拦住时返回 `blocked_by=contract_regression` + 条目清单；确需带责放行可用
`accept_regression=true` + 理由，留痕写入阶段状态（`contract_regression_ack`）。

### 5.4 构建隔离：worktree 副本，原检出一行不动

Build 是唯一直接改磁盘的阶段。完整沙箱（容器 / 资源限额）成本太高，而 80% 的风险其实只来自
一件事——**构建过程直接写用户的工作区**。所以这里只做最薄的一层（`build_sandbox.py`）：

```
准备：git worktree add 副本（新分支 forge/<需求>-<系统>，从当前 HEAD 起）
执行：执行器只改副本；提示词里的原始绝对路径被改写成 ./<slug>（防止照旧路径绕过副本）
确认：副本提交 → 原分支 merge --ff-only → 删除副本与临时分支
驳回：丢弃副本；原件从头到尾没被改过，所以「回滚」= 删副本
```

三个边界必须知道：

- **降级可见**：非 git 目录 / 游离 HEAD / 未安装 git 时不隔离，直接改真实目录，并在运行流里
  如实提示「未隔离（原因）」——「以为隔离了其实没有」比不隔离更危险；
- **不强行合并**：原分支已前进或有本地改动时 `merge --ff-only` 失败，副本保留（改动已提交在
  临时分支上），报 `ff_failed` 与副本路径，由人处理；强合并会把冲突留在工作区；
- **基线是 HEAD**：原仓库未提交的改动物理上不在副本里，这是隔离的代价，CLAUDE.md 里会写明。

开关：`FORGE_BUILD_SANDBOX=0` 退回老行为（直接改真实目录），便于排障。状态查
`GET /api/requirements/{id}/build-sandbox`，手动合入 / 丢弃各有对应接口。

### 5.5 阶段状态与失效传导

`draft → confirmed → stale`，状态存在 `stage_states`（见 §6）。三条规则值得记住：

- **确认即固化**：`confirmed_content` 是下游唯一可读的上游产出；draft 改动不影响已确认内容；
- **编辑即降级**：已确认阶段被人工编辑后降回 draft，下游全部标 stale（宁可多跑一次，不可错读一版）；
- **重启即中断**：运行态在进程内（`RunSession` 持 `asyncio.Task`，协程栈不可序列化）。
  进程退出后，启动钩子 `run_manager.reconcile_orphans()` 把库里遗留的 `running` 标为
  `interrupted`——**只能重跑，不能续跑**。界面显示「已中断」比假装「还在跑」诚实得多。
  统计口径里 `interrupted` 单列，不进失败率分母。

### 5.6 效果度量：机制值不值的，用数说话

没有数就只能凭体感判断「门禁该松还是该紧」。`GET /api/effect-metrics` 用现有数据算五个指标，
每个都带**定义 + 分子分母 + 样本量**（`forge/effect_metrics.py`）：

| 指标 | 怎么算 | 怎么读 |
|---|---|---|
| 阶段一次通过率 | 已确认阶段中 `iteration=0` 且当前未 stale 的占比 | 低 → 查提示词与上游输入，而不是加严门禁 |
| 门禁拦截率 | 被拦 /（被拦 + 真正执行） | 只说明拦了多少，**不说明拦得对不对** |
| 拦截命中率 | 拦截后 30 分钟内同（需求, 阶段, 系统）成功重跑的占比 | 低 → 要么误拦，要么没告诉用户怎么改 |
| 返工积压率 | 已确认但当前被标脏的阶段占比（**当前积压**，非历史累计） | 高 → stale 传导后没人处理 |
| 契约核实率 / 承诺失效率 | 台账条目中「接口在代码中核到」/「确认过但已核不到」的占比 | 失效率 >0 就是构建把承诺弄丢了 |

两条口径纪律：分母为 0 返回 `null` 而不是 `0`（0 会被读成「实测为零」）；样本 < 5 标
`low_sample`。所有指标**只用于归因，不进考核**——拦截率靠调严阈值就能刷高。

### 5.7 状态收口：运行态挂在 run 上，不挂在单例上

编排器是 12 个 Mixin 的多重继承组合，方法之间靠 `self` 互调。这带来一个容易失控的副作用：
**运行态被塞进实例属性**。典型后果是「同一 codebase 的两个需求并发跑 build，`build_check`
互相覆盖」，以及「靠每轮开头 `pop(cb_key)` 手工清槽位」这种靠注释维护的约定。

现在所有状态都归口到 `forge/stage_context.py`，按生命周期分三类：

| 类型 | 归属 | 生命周期 | 隔离方式 |
|---|---|---|---|
| `RunState`（构建变更 / 构建验证 / 测试验证 / 最近构建正文） | 一次 `run_stage` | 随 run 产生与销毁 | `contextvars`，并发 run 互不可见 |
| `ConfigCache`（自定义阶段索引 / 提示词退化记录） | 编排器实例 | 进程级，跨 run 复用 | 实例级 |
| `ledger_locks`（台账写锁） | 编排器实例 | 进程级 | 按 `requirement_id` 分键 |

`self.ctx.run` 读到的是**当前这次 run** 的状态：`run_stage` 用 `ctx.enter(req, cb)` 绑定、
`finally` 里 `ctx.exit(token)` 还原。因为 async generator 各自持有自己的 context，并发 run
天然隔离，递归调用（反思自动修复会递归 `run_stage`）也是干净的栈语义。

纪律：新增运行态加进 `RunState`，新增跨 run 缓存加进 `ConfigCache`，**不要**再写
`self._xxx = {}`。`tests/test_architecture.py` 用 AST 扫描旧属性名（`_build_check_by_cb` 等）
防回退，`tests/test_stage_context.py` 断言并发隔离与作用域回收。

**去 Mixin（8 个关注点已迁移）**：业务逻辑搬进组合式服务，原 Mixin 退化为薄转发层，
**方法名与签名一字未改**，所以调用点、前端契约、测试里的实例级替换都不动。

| 关注点 | 服务 | Mixin 行数 |
|---|---|---|
| 阶段配置 / 台账策略 | `forge/config_service.py::ConfigService` | 421 → 348（其中 216 行是门禁键常量与缺省值表，实际逻辑约 132 行） |
| 有效管道 / 自定义阶段 | `forge/pipeline_service.py::PipelineService` | 653 → 108 |
| 提示词 / 执行与验收方案 | `forge/prompts_service.py::PromptsService` | 424 → 86 |
| 渲染 / 技能预算 | `forge/render_service.py::RenderService` | 219 → 65 |
| 评审范围 / 结论采纳 | `forge/review_service.py::ReviewService` | 499 → 90 |
| 七道确认门禁 | `forge/gate_service.py::GateService` | 756 → 121 |
| 调研 | `forge/research_service.py::ResearchService` | — |
| 内容产出 | `forge/content_service.py::ContentService` | — |

依赖全部从构造函数注入：`db` / `state` / `config` / `pipeline` / 回调函数。三个反复出现、
值得记住的兼容模式：

- **属性代理**：`orch.ledger_config` / `seed` / `stages` / `stage_order` /
  `reflection_reviewer_config` 改成 `property` + setter 转发到 `ConfigService`。测试里有大量
  `orch.ledger_config = {...}` 的直接赋值，若把装载结果复制一份挂到实例上，两边立刻不同步
  （曾一次红 7 例）。代理保证**存储位置唯一**。
- **可调用而非服务注入**：`RenderService` 拿的是 `skills_resolver`（可调用），不是
  `PromptsService`。因为测试用 `orch._effective_skills = fake` 做实例级替换，注入服务对象会
  绕过替换（曾红 4 例 `test_skills_budget`）。
- **现取不缓存，或在绑定变化时重建**：`_pipeline_service()` 比对 `svc.db is not forge_db`，
  不等就重建 —— 测试会用 `orch.forge_db = fake` 换存储。

收益是可测性，能拿数字说话：

- `tests/test_stage_services.py`（28 例）：四个服务独立构造，不建编排器、不连 DB / LLM。
  覆盖 `ledger_mode` 五层优先级、「`needs` 只认显式声明」、自定义阶段进共享缓存、
  `prompt_health_of` 退化检测、`effective_reviewer` 跟随 / 独立判定、`UpstreamPendingError`
  文案分流（上游阻塞 vs 本阶段门禁必须不同）。
- `tests/test_research_service.py`（21 例）：两个桩覆盖「无绑定 / 存储报错 / 单系统过滤 /
  三角判据 / 档位锁定 / 横幅纠正」全部分支；
- `tests/test_content_service.py`（28 例）：预算换算、范围声明、两条长指引文案、豁免传导、
  引用注入（含「需求记录只读一次」的计数断言）全部无需 DB / LLM。此前跨系统指引那约 100 行
  文案只能靠子串间接断言，现在是 staticmethod，可以精确校验表头列名、方向判定依据等硬约束。

`test_architecture.py` 的 `THIN_FORWARDERS` 表冻结了这 8 个 Mixin 的方法集合（表驱动 +
`parametrize`），并 AST 扫描「转发层不得写 `self._x = ...`」：业务逻辑再写回去会直接红。
无状态守卫另放行 `{"config", "pipeline"}` 两个**服务句柄** —— 它们是组合根装配出的引用，
不是业务状态。新增关注点时往表里加一行即可（顺序：先写服务 + 独立测试，再回 Mixin 补转发，
最后同步快照）。

边界判断：`StageRepo` / `PendingSeparate` / `PendingStrip` 的跨 Mixin 调用点分别是 6 / 7 / 7，
且**方法全是 static**，已经是纯函数集合（`pending_text.py` 就是它们的去处），不需要迁移。
`RunnersShell`（55 处跨调用）、`LedgerMutation`（44 处）、`RunnersDoc`（40 处）是流程本体，
硬拆只会把 `self` 调用改成一堆回调参数，收益为负。

**搬迁时揪出的真缺陷（值得单独记）**：`Path(x or "")` 在 `x` 为空时等于 `Path(".")`，
`is_dir()` 恒为 True。于是「绑定未填本地路径」被当成「代码就在进程工作目录」——
`codebase_str` 与 `realized_detection` 各写了一遍这个判断，两处都错，所以一直没人发现。
实测后果：4003 字符的 forge 自身目录树与源码被注入需求上下文，`any_hit` 还可能凭无关文件命中。
现统一走 `repo_state.local_dir()`（与 `local_state` 的 `no_path` 口径同源，先 strip 再判空），
`tests/test_content_service.py` / `test_research_service.py` / `test_repo_state.py` 三处锁住。

### 5.8 公域素材：产出里的图必须能追溯到素材库

阶段产出经常需要真实外观图（实拍、版型、结构细节）。让模型自己「想象」图片地址的结果是
一堆破图：`![正面图](placeholder_front.jpg)` 这类占位名必然取不到，读者只会以为查看器坏了。

现在的链路是「先入库，再引用」：

1. **控制面抓取**（`media_service.harvest_assets_for_stage`）：运行前按需求名检索公域图片，
   下载后过尺寸门限与 SSRF 校验，内容寻址落盘 `data/media/`，元数据进 `media_assets` 表。
2. **清单随快照下发**：执行节点不持有数据库凭据，素材清单由控制面写进快照，节点只读。
3. **正文只有一种合法写法**：`![描述（来源：host）](forge-media:<id>)`。前端 `MarkdownView`
   把 `forge-media:` 解析成 `GET /api/media/<id>`，并用 `fetch` + blob 带 Authorization
   （`<img src>` 发不出鉴权头，裸用会 401 静默无图）。
4. **开关只认阶段声明**：阶段 `skills` 里配了 `media-harvest` 才抓。不在代码里按阶段 id 或
   `kind` 推断——自定义阶段默认没有技能，任何「按用途猜」的兜底都会在用户改一次配置后静默失效。

素材池按需求共享，池内已有足够素材时不重复抓取；检索规格（检索词模板、数量、尺寸门限）
在 `config/skills/media-harvest/SKILL.md` 的 front-matter，改策略不用改代码。

---

## 6. 确认门数据模型（StageStateStore）

每条阶段记录在 SurrealDB 表 `stage_states`（无 DB 时降级本地 `data/stage_states/*.json`）：

```json
{
  "requirement_id": "requirements:xxxx",
  "stage_id": "design",
  "status": "draft | confirmed | rejected",
  "draft_content": "…阶段产出…",
  "confirmed_content": "…人工确认后固化…",
  "stale": false,
  "stale_from": "plan",
  "confirmed_at": "2026-10-09T10:33:40",
  "confirmed_by": "human"
}
```

- 运行阶段 → 写 `draft_content`，`status=draft`；自身 stale 标记解除
- 确认 → `draft_content` 固化为 `confirmed_content`，`status=confirmed`，**下游解锁**
- 驳回 → 撤销 `confirmed_content`，`status=rejected`，**下游锁回**，可重跑
- 人工编辑 draft → `PUT /api/stage/draft/{stage}` 回写；已确认阶段编辑后降回 draft，**下游全部标记 stale**

另一张表 `gate_results`（按 `requirement_id + stage + codebase_id` 取最近一次）存**执行节点上报的
确认门结论**，与产出状态正交、不改写 8 态产出状态：

```json
{
  "stage": "plan", "codebase_id": "requirement_codebases:xxxx",
  "passed": false,
  "blockers": [{"code": "interaction_ledger", "blocked_by": "interaction_ledger",
                "items": [...], "entries": [...]}],
  "evaluated_at": "2026-11-23T10:00:00", "node_id": "node-1",
  "config_version": "…", "scope": "confirm", "input_fingerprint": "…"
}
```

`scope=confirm` 表示这是「能否确认」的完整结论（区别于运行前的上游门禁）；`input_fingerprint`
是产出 / 反思 / stale / 变更文件 + 配置的规范化哈希，confirm 端点和 UI 端点都用它判断结论
是否仍有效（见 §5.2）。老记录没有 `scope` / `input_fingerprint` 两个字段 → 自动回落服务端现算。

---

## 7. API 速览

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/pipeline` | 管道阶段定义（无需 requirement） |
| GET | `/api/stages?requirement_id=` | 阶段总览（状态 / 是否可运行 / 验收标准 / stale） |
| POST | `/api/stage/run/{stage}?requirement_id=&provider=&model=` | 运行阶段（SSE 流式） |
| POST | `/api/stage/confirm/{stage}?requirement_id=` | 人工确认（双轨消费节点门禁结论，draft 固化 confirmed，解锁下游，见 §5.2） |
| GET | `/api/agent/gate-results?requirement_id=` | 节点上报的确认门结论（每条含 `fresh`：是否有效；三态 UI 用） |
| POST | `/api/stage/reject/{stage}?requirement_id=` | 驳回（下游锁回） |
| GET | `/api/stage/output/{stage}?requirement_id=&which=` | 读取阶段产出（draft/confirmed） |
| PUT | `/api/stage/draft/{stage}?requirement_id=` | 人工编辑 draft 回写（下游标记 stale） |
| GET/PUT/DELETE | `/api/stage/prompt/{stage}[/{key}]` | 阶段提示词查询 / 自定义 / 恢复默认 |
| GET/POST | `/api/requirements` | 需求管理 |
| GET | `/api/requirements/summary` | 需求进度汇总（侧栏筛选用） |
| GET/POST/DELETE | `/api/requirements/{id}/codebases[/{cb_id}]` | 代码库绑定管理 |
| GET | `/api/requirements/{id}/interaction-ledger` | 契约台账查询（条目 + 三态 + 链路 + 覆盖度） |
| POST | `/api/requirements/{id}/interaction/{entry_id}/confirm` | 人工裁决台账条目 |
| PUT | `/api/requirements/{id}/pipeline/ledger-mode` | 按需求覆盖某阶段的台账参与度（off/consume/require） |
| GET | `/api/requirements/{id}/interaction-ledger/regression` | 构建后契约回归核验报告（只算不落库） |
| GET/POST | `/api/requirements/{id}/build-sandbox[/apply\|/discard]` | 构建隔离副本状态 / 合入原分支 / 丢弃 |
| GET | `/api/effect-metrics` | 机制效果度量（一次通过率 / 拦截命中率 / 契约核实率…） |
| GET | `/api/run-metrics` | 运行口径统计（含 `interrupted`、拦截率） |
| GET | `/api/providers`、`/api/providers/{name}/models` | LLM 供应商与模型清单（事实源为 `providers` 表） |
| GET/POST | `/api/agent/tasks`、`/api/agent/tasks/active` | 执行节点任务通道：建任务 / 查任务（`/api/agent/node/*` 前缀仅节点令牌可进） |
| GET | `/api/agent/tasks/{id}/stream` | 任务事件流（SSE，浏览器查看节点执行过程） |

> 所有 `/api/` 响应带 `Cache-Control: no-store`：这些是动态状态，浏览器对「无缓存头 + 200」
> 的 GET 会走启发式缓存，写后读会拿到旧快照（表现为「界面停在库里已不存在的旧态」）。

---

## 8. 安全与密钥

- **供应商配置事实源是 `providers` 表**（`providers:<name>`）；`config/providers.yaml` 已降为
  **首启种子 + 导出产物**（`POST /api/providers/export`）。`api_key` 在库里只存 `${VAR}` 引用
  或空串，通过 API 传明文一律 **400**；`tests/test_config_security.py` 继续守卫 yaml 与
  `.env.example` 的一致性。
- **密钥只走环境变量**：配置里的 `api_key` 只允许空串或 `${VAR}`；字面量由
  `tests/test_config_security.py` 守卫（含 `sk-` 模式扫描、`.env.example` 声明一致性）。
- **插值单一实现**：`forge/env_expand.py` 是唯一实现，代理侧（`litellm_config_builder`）与
  后端（`llm_client`）共用。变量未注入时打一条去重告警——否则「密钥为空」只会表现为上游 401。
- **启动自检**：配了远程 `provider_url` 却解析出空密钥的供应商会被点名告警
  （`llm_client.audit_provider_credentials()`），本机免鉴权后端（如 Ollama）不误报。
- **默认凭据必须改**：首次启动种子 `admin / admin123`，SurrealDB 默认 `root / root`；未改时
  每次启动都会告警。暴露到不可信网络前必须通过 `FORGE_ADMIN_PASSWORD` / `SURREAL_PASS` 改强口令。

### 8.1 服务端统一网关（密钥集中，可选）

§5.3 的目标态：**默认行为不破坏单机部署**，严格模式由显式环境变量开关启用。

| 模式 | 开启条件 | 节点侧 | 代理行为 |
|---|---|---|---|
| 开放（默认） | `FORGE_PROXY_MASTER_KEY` 为空 | 各节点 `.env` 配 `FORGE_LLM_KEY` / `VLLM_API_KEY` 等，与历史一致 | 无 `master_key`，请求免鉴权；`allow_client_side_credentials` 保持原值 |
| 严格 | 服务端 `FORGE_PROXY_MASTER_KEY` 非空 | 节点改配 `FORGE_PROXY_API_KEY`（服务端签发的虚拟密钥），**不再配上游 key** | 代理要求 master_key / 虚拟密钥；同时关闭请求级动态路由与 `allow_requests_on_base_url`，堵住绕过 `/v1` 的口子 |

master_key 只经进程环境变量 `LITELLM_MASTER_KEY` 传给代理，**不写进**生成的
`.tmp/litellm_config.generated.yaml`（权限 600），更不写死在代码 / 配置里。
该投影文件由后端 lifespan 从服务层无密钥视图生成；独立启动的 `run_litellm.py`
只在文件不存在时才从种子 yaml 兜底生成一次，**不会覆盖后端已生成的文件**。

**开放 → 严格迁移步骤**

1. 服务端 `.env` 设置 `FORGE_PROXY_MASTER_KEY=<强随机值>`，重启 LiteLLM 代理
   （`run_litellm.py` 自动注入 `LITELLM_MASTER_KEY`）。
2. 签发一把节点虚拟密钥：
   ```bash
   export FORGE_PROXY_MASTER_KEY='<上一步的值>'
   python scripts/manage_proxy_keys.py issue --alias node-01 \
     --models ollama/chat,vllm/chat --out-file ~/.forge/node-key   # 文件权限 600
   ```
3. 每个执行节点把生成的值配置为 `FORGE_PROXY_API_KEY`；可移除节点上的上游 key。
4. 轮换：`python scripts/manage_proxy_keys.py rotate --old-key <旧值> --alias node-01 \
   --models ollama/chat,vllm/chat`，再更新各节点变量。
5. 回退：清空 `FORGE_PROXY_MASTER_KEY` / `FORGE_PROXY_API_KEY` 并重启代理，即回到开放模式。

`python scripts/manage_proxy_keys.py list` 可列出已签发密钥（仅别名与模型，不回显明文）。
虚拟密钥的允许模型由 `--models` 限定，别用通配；不要把签出的 key 贴到聊天 / issue / 日志。

完整安全模型与加固清单见 [SECURITY.md](./SECURITY.md)。

---

## 9. 测试与验证

```bash
# 后端（须项目 venv）
./.venv/bin/python -m pytest -q                      # 1709 passed / 1 skipped（本轮实测，0 failed）

# 前端
cd webui && npx tsc -b && npx vitest run             # 512 passed / 72 files
```

测试用内存桩替代 SurrealDB（`tests/conftest.py`），无需起库即可跑全量。除功能用例外，还有几类
**机制守卫**：`tests/test_architecture.py`（分层方向、shim 引用、MRO 顺序快照、运行态不得散落回
Mixin、转发层不得持有状态）、`tests/test_config_security.py`（明文密钥、环境变量声明、插值单一来源）、
`tests/test_stage_context.py`（并发 run 状态隔离、作用域回收）、
`tests/test_contract_regression.py` + `tests/test_build_sandbox.py`（承诺不得被实现悄悄弄丢 /
隔离副本不得污染原检出），以及确认门的
`tests/test_gate_evaluate_kernel.py`（判据内核与 confirm_stage 等价 / 只读 / 豁免分工）、
`tests/test_confirm_gate_dualtrack.py`（双轨消费：有效结论 / 四类回落 / 指纹敏感性）、
`tests/test_plane_role.py`（控制面 501 规则与实际路由双向对账）。

---

## 10. 演进路线（先跑通再优化）

1. **MVP**：六阶段管道 + 确认门 + 看板 UI（已完成）
2. 接入真实 LLM，跑通 Research→Plan→Design 全链路（已完成）；Build 需外部 CLI + 本地代码库
3. 契约回归核验：Build 改码后用 `verdict.evaluate` 复核「承诺的接口是否真的实现了」，
   把台账从「文档可信」推进到「实现可信」（已完成，见 §5.3 第 6 步）
4. 效果度量：门禁拦截命中率、契约核验命中率、stale 返工率、阶段一次通过率（已完成，见 §5.6）
5. 架构解耦三步：① 切依赖 + 建守卫（已完成）；② `StageContext` 收运行态（已完成，见 §5.7）；
   ③ 去 Mixin：8 个关注点已迁移（`config` / `pipeline` / `prompts` / `render` / `review` /
   `gate` / `research` / `content`，组合式服务 + 薄转发层 + 方法集合冻结）。剩下的是流程本体
   （`RunnersShell` / `LedgerMutation` / `RunnersDoc`），`sections` 与 `pending_*` 本就是纯函数
   模块，两者都不必再动
6. 控制面 / 执行面分离：前端按角色收敛入口、`forge-agent` 接三类本机任务、供应商事实源入库与密钥集中（已完成，见 §4.3 / §8）
7. 确认门判据搬家（B1 完全体）：节点算完整 7 类门禁 + 输入指纹，confirm 双轨消费、单机回落（已完成，见 §5.2）
8. 下一步：多人在同一需求上确认 / 裁决（权限 + 审计），`forge/ledger/` 抽成可嵌入包并暴露 MCP 工具

---

## 11. 许可证与社区

- 开源协议：[MIT License](./LICENSE)
- 贡献指南：[CONTRIBUTING.md](./CONTRIBUTING.md)
- 安全策略：[SECURITY.md](./SECURITY.md)
- 法律声明：[NOTICE](./NOTICE)
- 行为准则：[CODE_OF_CONDUCT.md](./CODE_OF_CONDUCT.md)
- 变更记录：[CHANGELOG.md](./CHANGELOG.md)
