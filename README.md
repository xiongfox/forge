# forge · AI Native SDLC 产研一体智能工作台

**把「AI 写完就算完成」变成「AI 产出必须过门、必须有证据、必须有人确认」的工作台。**

forge 不是一条写死的六阶段提示词流水线，而是一台**带确认门的产研流程引擎**：内置阶段是一份可复用的「阶段目录」，默认编排成

```
Research → Plan → Design → Build → Review → Test
```

每个阶段产出文档（draft），人工审阅 / 编辑后确认（confirmed），下游才被解锁；上游任何变更都会沿依赖图把下游标脏（stale），要求重跑再确认。在此之上，四件事决定了它与「一堆提示词串起来的脚本」的区别：

1. **流程可编程** —— 阶段图是需求级 DAG，可增删阶段、改依赖、改执行方案，不依赖某个固定阶段 id；
2. **产出要过门** —— 结构、事实、环境、结论、实现等判据层层叠加，任一不成立就拦在确认之前；
3. **AI 的话要有证据** —— 接口契约要双侧代码佐证，代码引用要能核到路径与符号，构建后还要复核承诺有没有被改丢；
4. **控制与执行可分离** —— 管流程的机器不碰代码，有代码的机器只拉任务、不暴露端口。

---

## 1. 它解决什么问题

| 痛点 | forge 的机制 |
|---|---|
| AI 一步错、步步错，越往后越难纠 | 阶段确认门：`draft → confirmed` 才解锁下游；编辑已确认产出会降回 draft 并把下游全部标脏 |
| AI 凭空写「某文件第 120 行」 | 代码事实清单：只有核到过的 `path:line:symbol` 才允许被下游引用；strict 阶段判假 |
| 上下游按不同接口施工，联调才发现 | 跨系统契约台账（下称「契约台账」）：双侧代码佐证才准入，三态判定，投影进下游提示词 |
| 文档写对了，代码实现却跑偏 | 构建后契约回归：确认时的接口快照 vs 构建后的代码事实，核不到即拦 |
| 构建把用户工作区改乱 | git worktree 副本改码，原检出一行不动；确认才 `merge --ff-only` |
| 多人共享需求，后写者静默覆盖 | 产出不可变版本链：先 append revision、再移动指针；冲突版本不覆盖、由人采用 |
| 多机部署时「控制面」被迫持有代码与密钥 | 控制面 / 执行面分离：本机端点按规则表返回 501，执行节点只往外拉任务 |
| 门禁到底有没有用，全靠体感 | 效果度量：一次通过率 / 拦截命中率 / 契约代码核实率，带分子分母与样本量 |

---

## 2. 核心特性

### 2.1 流程与门禁

| 能力 | 说明 |
|---|---|
| 需求级流程编排 | 阶段目录 + 默认工作流；需求可增删阶段、改顺序、改 `needs` 依赖、覆盖执行方案与台账参与度（见 §7.1） |
| 阶段级真并行 | 同需求不同阶段各持一把锁可同时运行；并行组 / 跨系统扇出走 Agent 任务通道；执行节点 N 路 worker（默认 2） |
| 阶段内子阶段并发 | `multi_doc` 阶段按子阶段 `needs` 起 `asyncio` 任务并发（如静态评审与业务评审 `needs: []` 并行），正文仍按声明顺序落稿 |
| 运行前置门 | 上游已确认、评审范围已确认、代码库分支与绑定一致；分支不符 / 分支缺失 / HEAD 游离一律拒绝运行（`binding_untrusted`） |
| 确认门 | 章节契约、结论值、验收反思、契约台账闭环、研究交互清单格式、构建后契约回归、构建变更一致性、代码引用完整性、待确认事项逐条确认（见 §7.2） |
| 双轨确认 + 输入指纹 | 执行节点算完整门禁并上报；控制面有有效结论就消费、无结论或指纹过期就回落服务端现算；豁免与写操作永远留服务端 |
| 结论值门禁 | 策略来自阶段定义 `verdict_policy`，不按阶段 id 硬编码；结论句句首锚定；「有条件通过」告警、「不通过」拦截；放行须带责留痕 |

### 2.2 证据与构建

| 能力 | 说明 |
|---|---|
| 跨系统契约台账 | Research 声明链路与交互 → 结构化条目 → 双侧代码佐证准入 → 三态判定 → 范围过滤 → 投影进下游；六步见 §7.3 |
| 构建后契约回归 | 改码阶段确认前重算：`regressed` 拦、`unverifiable` 只提示、`implemented` / `intact` 放行；可带责放行并留痕 |
| 代码事实清单 | 已核过的 `path:line` 白名单，物化幂等、只读投影；`off / consume / strict` 三档，design 默认 strict（见 §7.4） |
| 构建隔离 | worktree 副本 + 路径改写 + `merge --ff-only`；降级可见、不强行合并；`FORGE_BUILD_SANDBOX=0` 可退回直改 |
| 评审发现闭环 | 静态审查问题清单结构化落库，逐条「采纳修复」做范围受限改码，或「保留」留痕；不整份重跑 |
| 公域素材 | 运行前按需求检索真实图片落库，正文只允许 `forge-media:<id>` 一种写法；抓取开关只认阶段声明的技能 |

### 2.3 协作与部署

| 能力 | 说明 |
|---|---|
| 多代码库绑定 | 一个需求绑定多个 git 库（地址 + 分支 + 可选本地路径 + 负责人）——一个绑定即前端语境里的一个「系统」；Research 按库注入代码，Build 在副本里改码 |
| 多人协作 | `admin / member` 两角色；需求级协作人与服务端访问校验（非协作人 403）；用户管理、角色管理、阶段模板管理分离 |
| 需求生命周期 | `open / closed / archived`；软删除进回收站可恢复；负责人、优先级、截止时间 |
| 控制面 / 执行面 | `--role=control` 下本机端点返回 501；`forge-agent` 心跳 → 拉任务 → 执行 → 上报，结果落本地 outbox 失败可补发 |
| 多供应商 LLM | `providers` 表为事实源，`providers.yaml` 只作首启种子与导出；密钥 `${ENV}` 插值，经 LiteLLM 代理按请求路由 |
| 密钥托管（可选） | 开放 / 严格双模式：严格模式下节点只配虚拟密钥，上游 key 不下发（见 §10.1） |
| 产出留痕 | 不可变版本链 + 署名条（谁 / 哪台机器 / 哪个模型 / 第几版），元信息不进正文 |

### 2.4 体验

| 能力 | 说明 |
|---|---|
| 三栏看板 | 侧栏需求列表 ｜ 单阶段聚焦主区 ｜ 右侧流程节点步骤条，点击联动 |
| 首页工作台 | 不选需求时是值班看板：概览（总数 / 进行中 / 待确认 / 需重跑）+ 待我处理 + 最近需求 + 默认管道 |
| 系统胶囊条 | 多代码库时常驻可见「当前系统 + 各系统阶段状态」，一键切换；状态只由左侧圆点承载 |
| 刷新不丢运行 | 阶段执行与 HTTP 连接解耦：关页 / 刷新后后台继续跑并落库，重连按 cursor 补发事件 |
| 命令面板 / 专注模式 / 移动端 | ⌘K 命令面板；专注模式记忆偏好；窄屏侧栏抽屉化 |

---

## 3. 工作台一览

| 区域 / 面板 | 作用 |
|---|---|
| 首页工作台（`HomeWorkbench`） | 概览、待我处理（卡门禁 / 需重跑）、最近需求、默认管道预览 |
| 三栏看板 | 需求列表（搜索 / 筛选 / 进度 / 回收站入口）、需求面板、代码库绑定、阶段卡片、流程步骤条 |
| 阶段卡片（`StageCard`） | 8 态主状态、门禁原因、验收标准、运行 / 确认 / 驳回、模型与 token 统计 |
| 产出面板 | Markdown 渲染（Mermaid、代码块、`forge-media:` 图片、待确认勾选项）、署名条、产出历史（版本链）、全屏阅读 |
| 契约台账面板 | 条目三态、链路范围、候选池提升、合并、人工裁决与锁定、未登记交互、回归报告 |
| 代码事实面板 | 清单按 tier 分组、重建、人工 pin / 取消 pin |
| 评审发现面板 | 阻塞 / 严重 / 一般 / 建议分级，逐条采纳修复或保留 |
| 流程编排弹窗 | 阶段启停、排序、`needs` 依赖、并行组、自定义阶段、台账 / 事实参与度、重跑影响预览 |
| 管理员弹窗 | 用户管理、角色管理（人格 + 工具）、阶段模板（内容 + 执行配置）、供应商配置 |

---

## 4. 角色 → 阶段映射

角色 system_prompt 注册在 `roles` 表（`config/agents.yaml` 为首启种子，`scripts/sync_builtin_roles.py --apply` 同步内置角色）。角色是执行人设，与执行器 / 模型正交；管理员可在「角色管理」里改人格与可用工具。

| 阶段 | 角色 | 类型 | 产出 doc_type | 内置技能（节选） |
|---|---|---|---|---|
| Research | `requirement_researcher` | doc | `research` | prime-codebase、ast-grep、media-harvest |
| Plan | `product_designer` | doc | `plan` | plan-create-prd、plan-create-stories、plan-architecture、opportunity-scan |
| Design | `code_analyst` → `system_architect` → `frontend_prototype` | multi_doc | `design` | prime-codebase、prime-backend、prime-frontend、rules-check-drift |
| Build | `dev_engineer`（外部 CLI 改码） | claude_code | `build` | piv-plan-implementation、piv-implement、piv-validate、piv-commit |
| Review | `static_reviewer` ∥ `business_reviewer` | multi_doc | `review` | piv-review-changes、piv-fix-review-findings、rules-check-drift |
| Test | `test_architect` → `test_executor_webview` | multi_doc | `test` | agent-browser、drive-screen、piv-validate、system-execution-report |

> 六个阶段是**内置目录 + 默认编排**，不是硬编码。自定义阶段可内联提示词、自选角色与执行器，并参与同一套门禁与 stale 传导。

---

## 5. 目录结构

```
forge/                                  # 仓库根目录
├── config/
│   ├── sdlc.yaml            # 阶段目录 / 默认工作流 / 策略（瘦配置，提示词外置）
│   ├── stage_content/       # 阶段提示词正文（10 份：<id>.prompt.md / <id>.<role>.prompt.md）
│   ├── providers.yaml       # 供应商首启种子（事实源是 providers 表）
│   ├── executors.yaml       # 外部 CLI 执行器（claude / codebuddy / trae / dsh）
│   ├── agents.yaml          # 角色首启种子（事实源是 roles 表）
│   └── skills/              # 37 份技能方法论（SKILL.md + references）
├── forge/                   # Python 包（后端，约 5 万行）
│   ├── server.py            # FastAPI 编配根：路由挂载、鉴权、生命周期、SPA 托管
│   ├── api/                 # 18 个 router：requirements / stages / stage_run / confirm /
│   │                        #   review / ledger / code_facts / pipeline / overrides /
│   │                        #   providers / executors / litellm_config / media /
│   │                        #   stage_templates / roles / users / metrics / agent
│   ├── stage_orchestrator.py # 编排器：Mixin 组合出对外 API（Mixin 已是薄转发层）
│   ├── stage_context.py     # 状态归口：RunState / ConfigCache / 台账锁
│   ├── *_service.py         # 组合式服务：config / pipeline / prompts / render / review /
│   │                        #   gate / research / content
│   ├── ledger/              # 跨系统契约台账（27 模块）：chain / scope / verdict /
│   │                        #   evidence / endpoints / discover / flow / regression / render
│   ├── facts/               # 代码事实清单：service / verify / resolve / render / store
│   ├── pending/             # 待确认事项：extract / confirm / separate / strip
│   ├── review/              # 评审范围（四类要素）与变更采集
│   ├── runners/             # 执行器：doc（自研 LLM）/ shell（外部 CLI）/ phase_graph（阶段内 DAG）
│   ├── store/               # ForgeDB + StageStateStore（SurrealDB 优先，本地文件兜底）
│   ├── build_sandbox.py     # worktree 隔离
│   ├── executor_guard.py    # 执行器资源限额 / Seatbelt（可选）
│   ├── plane.py             # 控制面 / 执行面规则表（唯一判据）
│   ├── url_snapshot.py      # URL 引用快照（SSRF 防护）
│   ├── effect_metrics.py    # 效果度量
│   └── env_expand.py        # ${ENV} 插值唯一实现
├── forge_agent/             # 执行节点（零 DB 凭据）：client / runner / config / bootstrap
├── webui/                   # React + Vite 三栏看板（dev 5173 代理 /api → 8011）
├── tests/                   # pytest（177 个测试文件，内存桩，无需真实 SurrealDB）
├── docs/、designs/          # 方案与评审文档
├── scripts/                 # manage_proxy_keys.py / sync_builtin_roles.py
├── run_forge.py             # 后端入口（默认 8011）
├── run_litellm.py           # LiteLLM 代理入口
├── start.sh                 # 一键启动：SurrealDB + LiteLLM + 后端 + 前端
└── docker-compose.yml       # 容器化：SurrealDB + 后端 + 前端
```

---

## 6. 快速开始

### 6.1 一键启动（推荐）

```bash
cp .env.example .env          # 至少填入 FORGE_LLM_KEY
bash start.sh                 # SurrealDB :8001 / LiteLLM :4000 / 后端 :8011 / 前端 :5173
```

`start.sh` 按 `SurrealDB → LiteLLM → 后端 → 前端` 顺序启动（脚本启用 `set -euo pipefail`，关键步骤失败即中止）。SurrealDB 数据落在 `data/surreal`。

### 6.2 pip 安装

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"        # 或 pip install -r requirements.txt
python run_forge.py            # http://127.0.0.1:8011
```

前端另开终端：

```bash
cd webui && npm ci && npm run dev    # http://localhost:5173
```

要求 Python ≥ 3.10、Node 22（见 `webui/.nvmrc`）。

### 6.3 Docker

```bash
cp .env.example .env
docker compose up --build     # 前端 :5173，后端 :8011
```

> 容器内的 `127.0.0.1` 不是宿主机。后端默认把 LLM 请求发往
> `http://127.0.0.1:4000/v1`，容器部署时用 `FORGE_PROXY_URL` 指向宿主机网关
> （compose 已配 `host.docker.internal`），或指向独立 LiteLLM 实例。

### 6.4 环境变量

完整清单见 `.env.example`。常用的：

| 变量 | 作用 |
|---|---|
| `FORGE_PORT` | 后端端口（默认 `8011`） |
| `SURREALDB_URL` | SurrealDB 地址（默认 `ws://127.0.0.1:8001/rpc`，ns/db：`test/test`） |
| `SURREAL_USER` / `SURREAL_PASS` | SurrealDB 凭据（默认 `root/root`，**上线前必须改**） |
| `FORGE_LLM_KEY` | 上游 LLM 网关密钥，`providers.yaml` 以 `${FORGE_LLM_KEY}` 引用（**必需**） |
| `FORGE_PROXY_URL` | 后端访问的 LLM 代理地址（默认 `http://127.0.0.1:4000/v1`） |
| `FORGE_ROLE` | `standalone`（默认，控制面 + 执行面同进程）/ `control`（只作控制面；非法值启动即失败） |
| `FORGE_ADMIN_USER` / `FORGE_ADMIN_PASSWORD` | 首次启动种子管理员（**勿留默认值**） |
| `FORGE_BUILD_SANDBOX` | `0` 关闭 worktree 隔离（排障用） |
| `FORGE_EXECUTOR_TIMEOUT` | 外部 CLI 总时长上限（默认 1800s；另有 idle 600s） |
| `FORGE_EXEC_GUARD` / `FORGE_EXEC_SANDBOX` | 执行器资源限额 / macOS Seatbelt（默认关，见 §10） |
| `FORGE_PROXY_MASTER_KEY` | 非空即进入「严格密钥托管」模式（见 §10.1） |
| `FORGE_NODE_CONFIG` | 执行节点配置文件路径（默认 `~/.forge/node.yaml`） |
| `FORGE_NODE_ID` / `FORGE_SERVER` / `FORGE_NODE_TOKEN` | 节点身份，可覆盖 yaml（容器 / CI 注入用） |

### 6.5 控制面 / 执行面分离

单机默认形态是 `standalone`：一个进程既管需求、模板、角色、任务队列，也真跑阶段（起 CLI 子进程、读本机 git、建 worktree）。当「管流程的人」和「有代码库的机器」不是同一台时，拆成两边：

```bash
# 有代码库的那台：执行节点（不暴露端口，只往外拉任务）
forge-agent                     # 需要 ~/.forge/node.yaml

# 不碰代码库的那台：控制面
python run_forge.py --role=control
```

控制面下，**必须碰本机文件 / 起本机进程 / 读本机 git** 的端点返回：

```json
{"detail": "…请在执行节点（forge-agent）上执行。", "code": "requires_execution_plane", "role": "control"}
```

状态码 `501`。`detail` 给人看，`code` 给前端判逻辑。典型端点：

| 端点 | 为什么只能在执行面 |
|---|---|
| `/api/stage/run/*`、`/group/run` | 阶段运行 / 并行 / 扇出（执行在节点上；旧本地通道 `/run`、`/stream`、`/cancel` 已废弃返回 410） |
| `/api/stage/review/collect`、`GET /api/requirements/{id}/review-scope` | 读本机 git 历史 |
| `/api/requirements/{id}/build-sandbox*` | worktree 落在本机磁盘 |
| `/api/requirements/{id}/references/{ref_id}/refresh` | 本机出网抓取 |
| `/api/requirements/{id}/interaction-ledger/{rebuild,rejudge}`、`/code-facts/rebuild` | 核验本机源码 |
| `/api/executors*`、`/api/providers*`、`/api/litellm-*` | 本机 CLI 路径、代理进程与投影文件 |

判断「是不是执行面」的唯一实现是 `forge/plane.py:EXECUTION_ONLY_RULES`；新增执行面端点必须登记，`tests/test_plane_role.py` 会把「规则写错」与「新增端点漏登记」一起拦住。前端按 `/health` 返回的 `role` 收敛入口，不让用户去点必然 501 的按钮。

### 6.6 执行节点配置

`~/.forge/node.yaml`（不落库、不上行）：

```yaml
node_id: node_a1b2c3d4e5f6       # 由管理员在界面登记节点时生成
server: http://127.0.0.1:8011    # 控制面地址
token: fna_xxxxxxxx              # 节点令牌，只显示一次
repos:                           # 服务端「逻辑库 id」→ 本机工作区路径
  requirements:abc123: /Users/me/work/oms
max_parallel: 2                  # 同时执行的任务数（默认 2）
poll_wait: 20                    # 单次拉任务的最长等待秒数
```

```bash
forge-agent            # 常驻：心跳 → 拉任务 → 执行 → 上报
forge-agent --once     # 跑一轮就退出（排障 / cron）
forge-agent --task id  # 只跑指定任务（须已被本节点认领）
forge-agent --resend   # 只补发 outbox 未送达结果
forge-agent -v         # debug 日志
```

退出码：`0` 正常；`1` 配置 / 参数错误；`2` 存在未送达结果。`401/403` 视为节点级致命错误并整体退出；结果上传失败会落本地 outbox，由独立补发循环周期重传（多 worker 时不会重复投递）。

---

## 7. 核心机制

### 7.1 流程编排：阶段图是需求级 DAG

阶段目录在 `config/sdlc.yaml:stage_catalog`，每个阶段声明 `id / kind / roles / required_sections / ledger_mode / facts_mode / needs / acceptance / verdict_policy / writes_code`。实际执行的序列由 `StagePipelineMixin.effective_pipeline()` 现算：

1. 基础目录 + 需求级**自定义阶段**；
2. 叠加需求级**覆盖层**（执行器 / 模型 / 提示词 / 角色 / 台账与事实参与度）；
3. 把解析后的**生效值**写回 `nd["ledger_mode"]` / `nd["facts_mode"]`——门禁、提示词投影、stale 传导三处只读这一份，不在各自逻辑里再判一套。

依赖由 `needs` 决定 DAG 拓扑；未声明时按目录顺序线性串接。**阶段之间**顺序执行（受门禁约束），**阶段内部的 multi_doc 子阶段**按各自 `needs` 并发。

编排类判据有一条硬约束：**不得依赖某个具体阶段 id 是否存在**。自定义流程可能没有 build 阶段，判据若写死 `build_status == "confirmed"` 就会死锁（门禁要求确认、界面却无处可确认）。同理，`execution_mode` 不是阶段固有能力——任何「某阶段恒为 self / 恒无工具」的断言，都会在用户改一次覆盖后静默失效。

### 7.2 门禁：运行前置 + 确认门

**运行前置**（决定能不能跑）：

| 门 | 拦什么 | 判据 |
|---|---|---|
| 上游已确认 | 上游未 confirmed | 反向依赖图逐个检查 |
| 评审范围 | 四类要素（分支 / 本地路径 / 时间窗 / 关键词）未确认 | `review/scope.py` |
| 代码库可信 | 分支不符 / 分支缺失 / HEAD 游离 | `repo_state.unreliable_bindings()`，命中即终止 |

运行前置（环境）排在确认门之前：**环境不可信时，「上游已确认」不构成推进理由**。此时「查不到代码证据」只能报「没核到」，**不得**据此判「契约写错」。

**确认门**（决定能不能确认）：阶段产出到手后，`draft → confirmed` 要过完整一组判据，唯一内核是 `gate_service.evaluate_confirm_gate()`，按 `blocked_by` 归类：

| 门 | 拦什么 | 放行方式 |
|---|---|---|
| 章节契约 | 缺声明章节 / 章节空壳 / 表格不存在 | 补齐章节后重跑或编辑 |
| 结论值门禁 | 评审写「不通过」、测试通过率不足、「未执行」冒充通过 | `accept_verdict` + 理由留痕 |
| 验收反思 | `reflection_stale`（输入变了）/ `reflection_unmet`（未达标） | 重跑反思；`exempt_reason` 带责豁免 |
| 契约台账 | `ledger_mode=require` 下条目未闭环 / 未定稿 | 裁决条目或修订契约 |
| 研究交互清单格式 | 缺跨系统交互专章 / 表头不符 / 缺方向与证据 | 重跑 research 或人工修订 |
| 构建后契约回归 | 确认时核到、构建后核不到（`regressed`） | 补实现，或 `accept_regression` 带责放行 |
| 构建变更一致性 | 改动落点与技术方案 / 事实清单不符 | 修正实现或方案 |
| 代码引用完整性 | `facts_mode=strict` 下出现白名单外引用 | 修正引用，或 `accept_refs` 留痕 |
| 待确认事项 | 本阶段 / 上游仍有 `- [ ]` 未确认 | 逐条人工确认（`pending_scope` 决定归属） |

确认门走**双轨 + 输入指纹**：

- 执行节点跑完阶段时算出完整结论（passed / blockers / entries / 评估时间 / 节点 / `config_version` / `input_fingerprint`），上报 `gate_results`；
- 控制面确认端点优先消费该结论，**指纹匹配**才认可；产出 / 反思 / 台账在节点跑完后又变了就失配 → 回落服务端现算；无结论（单机部署 / 外部工具完成 build）同样回落；
- 豁免（`exempt_reason` / `accept_verdict` / `accept_regression`）与写操作（git 合入 / 状态落库 / stale 传导）永远留服务端。

门禁结论与界面可见性同源：**门禁要求确认的事项，界面上必然存在能确认它的入口；反之亦然。**

### 7.3 跨系统契约台账

跨系统需求最贵的错误不是写错代码，而是**上下游按不同的接口施工**。契约台账（`forge/ledger/`，下称「台账」）用六步把它变成机制：

1. **抽取**：Research 按约定格式声明链路与交互（`flow X = A → B → C` + 交互行），解析成结构化条目；
2. **准入**：只有**双侧代码佐证**（调用方与被调方都能在绑定代码库找到实现）才进台账；单侧说法只进候选池留痕，不投影、不拦门禁。接口形态识别不出时 `verified=None`——表示「无从核实」，**绝不等于「杜撰」**；
3. **判定**：`verdict.py:evaluate()` 输出 `confirmed / pending / problem` 三态（带 reason 与 action）。读一次算一次、不落库、不读侧补算；`provisional`（绑定尚未全部 research 确认）只作为门禁的时序原因，不压低条目结论；
4. **范围**：`chain.py:parse_chains()` 把 `flow` 声明变成链路拓扑，落在链路上的交互即相关；只有**没有链路声明时**才用标题特征词兜底。同名链路按变体合并，跳数按命中变体自己的边数算——**禁止把两份节点序列首尾相接**（会造出假边）。判为无关的条目折叠、不计数、不投影、不拦门禁，但可人工改判并锁定；
5. **渲染与传导**：只渲染范围内条目生成阶段文档。**阶段文档就是确认面**——文档里每条 `- [ ]` 都会被当成待确认事项，所以忽略 / 删除条目时必须同步重渲染并重算状态，否则门禁放行、阶段却永远确认不掉；
6. **构建后回归**（`regression.py`）：前五步只保证「文档里的承诺可信」，确认之后代码还会变。所以改码阶段的确认口会拿**确认时快照**与**当前代码事实**重算。

| 回归结果 | 含义 | 处置 |
|---|---|---|
| `regressed` | 确认时核到、构建后核不到 | **拦确认**，要求补实现或修订契约 |
| `unverifiable` | 确认时核到、现在无从核实 | 只提示，**不得**据此定罪 |
| `implemented` | 声明为「新增待实现」的现在核到了 | 正向信号，不拦 |
| `intact` | 仍然核到 | 放行 |

### 7.4 代码事实清单

台账管「跨系统的承诺」，事实清单管**单文档里的引用**。`forge/facts/` 把上游产出里已核验过的 `path:line:symbol` 冻结成一份**可引用白名单**，投影进下游提示词：

- **物化只用已核过的原料**：来源阶段引用 + 已确认契约证据，逐条过存在性与行号核验，核得到才进清单。清单里没有的名字不代表不存在（可能只是没被引用过），所以它是白名单，不是全量索引；
- **幂等靠内容签名**：来源产出 + 绑定集 + 策略合成水位线，任一变了才重算，编号不漂移；
- **判假不抛异常**：仓库读不到 / 路径太深 / 文件过大，一律退化成「这条不进清单」，不把阶段运行打挂；
- **三档参与**：`off` 不注入 / `consume` 注入不拦 / `strict` 注入并按清单核验引用。全局闸在 `policies.code_facts.gate`，阶段级可覆盖（默认只给 `design` 上强拦）；
- **存量豁免**：只判「带注入水位线的产出」（那次运行确实拿到过清单）。没料不等于造假；误杀可 `accept_refs` 带责放行，留痕在 `code_facts_ack`。

### 7.5 构建隔离：worktree 副本，原检出一行不动

Build 是唯一会写代码目录的阶段。完整沙箱（容器 / 资源限额）成本太高，而大部分风险只来自一件事——**构建过程直接写用户工作区**。所以只做最薄的一层（`build_sandbox.py`）：

```
准备：git worktree add 副本（新分支 forge/<需求>-<系统>，从当前 HEAD 起）
执行：执行器只改副本；提示词里的原始绝对路径改写成 ./<slug>（防止照旧路径绕过）
确认：副本提交 → 原分支 merge --ff-only → 删除副本与临时分支
驳回：丢弃副本；原件从头到尾没被改过，所以「回滚」= 删副本
```

三个边界：

- **降级可见**：非 git 目录 / 游离 HEAD / 未安装 git 时不隔离，直接改真实目录，并在运行流里如实提示「未隔离（原因）」——「以为隔离了其实没有」比不隔离更危险；
- **不强行合并**：原分支已前进或有本地改动时 `merge --ff-only` 失败，副本保留并报 `ff_failed`，由人处理；强合并会把冲突留在工作区；
- **基线是 HEAD**：原仓库未提交的改动物理上不在副本里，这是隔离的代价。

状态查 `GET /api/requirements/{id}/build-sandbox`，手动合入 / 丢弃各有对应接口。

### 7.6 产出不可变版本链

`stage_states.draft_content` 是**当前指针**，一次 UPSERT 就覆盖。单机单人没问题；多人共享一个需求时立刻出现两个后果：历史没了（无法回答「上一版是谁写的」），后写者静默覆盖先写者。

写入路径因此改为「**先追加不可变 revision，再移动指针**」：

```
append_stage_revision(...)  →  stage_doc_revisions:{digest}_r0003   （不可变）
                            →  stage_states.draft_content            （指针，可移动）
```

三个不变量：

1. **正文只哈希内容本身**：不含时间、不含执行人，否则「重传幂等」与「用户没改动」都识别不出来；
2. **同一内容重复写入不产生新版本**：返回 `unchanged=True`，版本号不涨；
3. **冲突不静默覆盖**：`status='conflict'` 的版本留在链上但**不移动指针**，由人在界面上决定采用哪一版（`adopt`）。采用历史版本会把阶段打回 `draft`——正文变了，之前的确认是对旧正文的确认。

署名与变更摘要**结构化存在 revision 上**，只在展示 / 导出时合成；拼进正文会污染 `content_hash`、污染下一次提示词、淹没真正的 diff。

### 7.7 阶段状态与失效传导

阶段主状态收敛为 **8 个互斥值**（`webui/src/lib/stageState.ts:deriveStageState`）：`disabled / stale / rejected / running / pending_confirm / blocked_upstream / confirmed / pending_run`，按固定优先级命中即停。任何界面一律用它取文案、色档与完成判定，不再自行拼条件。

三条规则：

- **确认即固化**：`confirmed_content` 是下游唯一可读的上游产出，draft 改动不影响已确认内容；
- **编辑即降级**：已确认阶段被人工编辑后降回 draft，下游全部标 stale（宁可多跑一次，不可错读一版）；
- **重启即中断**：运行态在进程内（协程栈不可序列化）。进程退出后，启动钩子 `run_store.mark_interrupted_runs()` 把 `stage_runs` 里遗留的 `running` 标为 `interrupted`——**只能重跑，不能续跑**。`interrupted` 单列，不进失败率分母。

### 7.8 运行与并发：连接断了，任务还在

阶段执行统一走 **Agent 任务通道**：控制面 `POST /api/agent/tasks`（`type=stage_run`）只登记任务并抢需求锁，执行节点 `forge-agent` 认领后在本地跑 `orchestrator.run_stage`，按批上报事件并一次提交结果；浏览器订阅 `GET /api/agent/tasks/{id}/stream`。客户端断开只结束这条订阅，节点上的执行与落库不受影响；刷新 / 重连按 cursor 续看。

旧的本地执行通道（`StageRunManager` + `POST /api/stage/run/{stage}`、`/stream`、`/cancel`）已下线：三个端点保留路由并返回 410 迁移指引；`GET /api/stage/run/{stage}/status` 与 `/status/all` 保留，但只读 Agent 任务表（与订阅同一事实源）。`forge/stage_run_manager.py` 仅留作历史单测工具，生产代码不再引用。

并发的三层：

| 层 | 机制 |
|---|---|
| 阶段之间 | 锁粒度默认按阶段（同需求不同阶段可同时跑）；同阶段仍去重 + 互斥；显式 `lock_scope="requirement"` 可退回整需求串行 |
| 并行组 / 扇出 | 走 Agent 任务通道逐阶段建任务，前端只订阅任务流（守住「控制面不执行」） |
| 执行节点 | N 路 worker（默认 2）；outbox 补发由独立循环独占，避免重复投递 |

并发写回必须抗 SurrealDB 事务冲突：`store/db_core._exec` 对 `read or write conflict / Failed to commit transaction` 按指数退避重试。原因是写回顺序是「先写版本链、再写指针」，冲突上抛就会「有版本、没状态」——产出在界面彻底消失、门禁按没跑过算。

### 7.9 效果度量

没有数就只能凭体感判断「门禁该松还是该紧」。`GET /api/effect-metrics` 用已有数据算**四组九项**指标，每项都带**定义 + 分子分母 + 样本量**（`forge/effect_metrics.py`）：

| 组 | 指标 | 怎么算 | 怎么读 |
|---|---|---|---|
| 运行 | 门禁拦截率 | 被拦截 /（被拦截 + 真正执行） | 只说明拦了多少，**不说明拦得对不对** |
| 运行 | 拦截命中率 | 按拦截类型分桶：预算类 30 min 内换配置重跑成功；确认门类 24 h 内重跑成功；环境类 30 min 内重跑成功 | 高 = 拦的是真问题且提示可操作；确认门桶只代表重跑，不代表门真被处理 |
| 阶段 | 阶段一次通过率 | 已确认阶段中 `iteration=0` 且当前未 stale 的占比 | 低 → 查提示词与上游输入，而不是加严门禁 |
| 阶段 | 返工积压率 | 已确认但当前被标脏的阶段占比（当前积压，非历史累计） | 高 → stale 传导后没人处理 |
| 契约 | 契约代码核实率 | (`intact` + `regressed`) / 被核验条目数 | 分母只算可核形态；「无从核实」不计入 |
| 契约 | 承诺失效率 | `regressed` / 被核验条目数 | > 0 就是构建把承诺弄丢了 |
| 代码事实 | 引用命中清单率 | 判定为「抄自清单」的引用 / 被判定引用条数 | 高 = 清单真在起作用 |
| 代码事实 | 清单漏收率 | 「仓库核到、清单没有」/ 被判定引用条数 | 高 = 该扩源，不是加严门禁 |
| 代码事实 | 引用真实率 | (清单命中 + 仓库核到) / 被判定引用条数 | 1 − 臆造率；带责放行仍计入分母 |

两条口径纪律：分母为 0 返回 `null` 而不是 `0`（0 会被读成「实测为零」）；样本 < 5 标 `low_sample`。所有指标**只用于归因，不进考核**——拦截率靠调严阈值就能刷高。

需要证明「改动有没有效果」时，先 `POST /api/effect-metrics/baseline` 打基线，之后看 `comparison.since_baseline`。基线只对比「门禁拦截率 / 拦截命中率」两个机制有效性指标，且**不许拿历史累计冒充效果**。

### 7.10 公域素材：产出里的图必须能追溯

让模型自己「想象」图片地址的结果是一堆破图。现在的链路是「先落库，再引用」：

1. **控制面抓取**：运行前按需求名检索公域图片，下载后过尺寸门限与 SSRF 校验，内容寻址落盘 `data/media/`，元数据进 `media_assets`；
2. **清单随快照下发**：执行节点不持数据库凭据，素材清单由控制面写进快照，节点只读；
3. **正文只有一种合法写法**：`![描述（来源：host）](forge-media:<id>)`。前端 `MarkdownView` 把 `forge-media:` 解析成 `GET /api/media/<id>`，并用 `fetch` + blob 带 Authorization（`<img src>` 发不出鉴权头，裸用会 401 静默无图）；
4. **开关只认阶段声明**：阶段 `skills` 里配了 `media-harvest` 才抓。不在代码里按阶段 id 或 `kind` 推断——任何「按用途猜」的兜底都会在用户改一次配置后静默失效。

素材池按需求共享，池内已有足够素材时不重复抓取；检索规格在 `config/skills/media-harvest/SKILL.md` 的 front-matter，改策略不用改代码。

---

## 8. 数据模型

### 8.1 `stage_states`（阶段状态：当前指针）

```json
{
  "requirement_id": "requirements:xxxx",
  "stage_id": "design",
  "codebase_id": "requirement_codebases:yyyy",
  "status": "draft | confirmed | rejected",
  "draft_content": "…当前草稿…",
  "confirmed_content": "…人工确认后固化…",
  "stale": false,
  "stale_from": "plan",
  "confirmed_at": "2026-12-06T10:33:40",
  "confirmed_by": "human"
}
```

### 8.2 `stage_doc_revisions`（不可变版本链）

```json
{
  "stage_id": "design", "codebase_id": "…", "revision_no": 3,
  "content": "…这一版的正文…",
  "content_hash": "9f2c1ab3d4e5f60718293a4b5c6d7e8f",
  "status": "current | superseded | conflict",
  "source": "agent | manual | fix | repair | adopt",
  "model": "chat", "actor_node": "node-1",
  "created_at": "2026-12-06T10:20:00",
  "diff": "…"
}
```

### 8.3 `gate_results`（确认门结论，与产出状态正交）

```json
{
  "stage": "plan", "codebase_id": "…",
  "passed": false,
  "blockers": [
    {"code": "interaction_ledger", "blocked_by": "interaction_ledger",
     "items": ["…"], "entries": ["C-03"]}
  ],
  "evaluated_at": "2026-12-06T10:00:00",
  "node_id": "node-1",
  "config_version": "…",
  "scope": "confirm",
  "input_fingerprint": "…"
}
```

`scope=confirm` 表示这是「能否确认」的完整结论（区别于运行前的上游门禁）；`input_fingerprint` 是产出 / 反思 / stale / 变更文件 / 人工确认痕 + 配置的规范化哈希。老记录没有这两个字段 → 自动回落服务端现算。

### 8.4 其它表

| 表 | 用途 |
|---|---|
| `requirements` | 需求正文、引用、协作人、负责人、优先级、截止、生命周期状态 |
| `requirement_codebases` | 代码库绑定（git 地址 / 分支 / 本地路径 / 负责人） |
| `requirement_stage_overrides` | 需求级阶段覆盖层（提示词 / 验收 / 执行器 / 模型 / 角色 / 参与度） |
| `requirement_custom_stages` | 需求级自定义阶段 |
| `gate_results` | 执行节点上报的确认门结论（见 §8.3） |
| `stage_runs` / `run_events` | 运行记录与事件（含 `interrupted`） |
| `requirement_locks` | 需求级运行锁 |
| `agent_tasks` / `agent_nodes` | 执行节点任务通道与节点登记 |
| `providers` / `roles` | 供应商与角色（事实源） |
| `stage_templates` / `config_snapshots` | 管理员阶段模板 / 配置指纹快照（`config_version`） |
| `review_configs` / `metric_baselines` | 评审配置 / 效果度量基线 |
| `media_assets` | 公域素材池 |
| `users` / `sessions` | 账号与会话 |

无 DB 时降级本地 `data/`（`stage_states/*.json` 等），便于单机试跑。

---

## 9. API 速览

所有 `/api/` 响应带 `Cache-Control: no-store`：这些是动态状态，浏览器对「无缓存头 + 200」的 GET 会走启发式缓存，写后读会拿到旧快照。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/health`、`/api/health` | 存活探针，返回 `{status, role}` |
| POST | `/api/auth/login` | 登录，返回 Bearer token |
| GET | `/api/requirements`、`/api/requirements/{id}` | 需求列表 / 详情 |
| POST | `/api/requirements`（新建）、`/api/requirements/from-doc`（文档一步创建） | 需求创建 |
| PUT | `/api/requirements/{id}` | 更新正文、引用、协作人、生命周期 |
| GET/POST/DELETE | `/api/requirements/{id}/codebases[/{cb_id}]` | 代码库绑定管理 |
| GET | `/api/pipeline` | 内置管道定义（无需 requirement） |
| GET | `/api/requirements/{id}/pipeline` | 需求级有效管道 |
| PUT | `/api/requirements/{id}/pipeline/order`、`/enabled`、`/needs`、`/ledger-mode`、`/facts-mode`、`/parallel` | 流程编排 |
| POST | `/api/requirements/{id}/pipeline/stages` | 新增自定义阶段 |
| GET | `/api/stages?requirement_id=` | 阶段总览（状态 / runnable / 验收 / stale） |
| POST | `/api/stage/run/{stage}` | 已废弃（410）：改用 `POST /api/agent/tasks`（`type=stage_run`） |
| GET | `/api/stage/run/{stage}/stream` | 已废弃（410）：改用 `GET /api/agent/tasks/{id}/stream` |
| POST | `/api/stage/run/{stage}/cancel` | 已废弃（410）：改用 `POST /api/agent/tasks/{task_id}/cancel` |
| GET | `/api/stage/run/{stage}/status`、`/status/all` | 阶段运行状态（只读 Agent 任务表） |
| POST | `/api/stage/confirm/{stage}` | 人工确认（双轨消费门禁结论） |
| POST | `/api/stage/reject/{stage}` | 驳回（下游锁回） |
| GET | `/api/stage/output/{stage}` | 读产出（draft / confirmed） |
| PUT | `/api/stage/draft/{stage}` | 人工编辑 draft（下游标脏） |
| POST | `/api/stage/pending/confirm` | 逐条确认待确认事项 |
| POST | `/api/stages/{stage}/re-reflect` | 重跑验收反思 |
| GET | `/api/agent/gate-results` | 节点上报的门禁结论（每条含 `fresh`） |
| GET | `/api/requirements/{id}/interaction-ledger` | 台账条目 + 三态 + 链路 + 覆盖度 |
| POST | `/api/requirements/{id}/interaction/{entry_id}/confirm` | 人工裁决条目 |
| POST | `/api/requirements/{id}/interaction/merge` | 合并重复条目 |
| GET | `/api/requirements/{id}/interaction-ledger/regression` | 构建后契约回归报告（只算不落库） |
| GET | `/api/requirements/{id}/code-facts` | 代码事实清单（按 tier 分组） |
| POST | `/api/requirements/{id}/code-facts/rebuild` | 重建清单（执行面） |
| GET | `/api/requirements/{id}/review/findings` | 评审发现清单 |
| POST | `/api/requirements/{id}/review/findings/{fid}/adopt`、`/keep` | 采纳修复 / 保留 |
| GET/POST | `/api/requirements/{id}/build-sandbox[/apply\|/discard]` | 隔离副本状态 / 合入 / 丢弃 |
| GET | `/api/agent/revisions?requirement_id=&stage=` | 版本链；另有 `/export`、`/{revision_no}`、`/{revision_no}/adopt` |
| GET | `/api/effect-metrics`、`/api/run-metrics` | 机制效果 / 运行口径 |
| POST/GET/DELETE | `/api/effect-metrics/baseline` | 打基线 / 读基线 / 清基线 |
| POST / GET | `/api/agent/tasks`（建 / 查）、`/api/agent/tasks/active` | 任务通道（浏览器侧） |
| GET / POST | `/api/agent/node/tasks`（拉取）、`/api/agent/node/tasks/{id}/{events\|result}`（上报） | 任务通道（节点侧，仅节点令牌可进） |
| GET | `/api/agent/tasks/{id}/stream` | 任务事件流（浏览器查看节点执行过程） |
| GET/POST/PUT/DELETE | `/api/providers…` | 供应商管理（管理员；含 `/export`、`/{name}/probe`） |
| PUT | `/api/admin/roles/{name}/prompt`、`/tools` | 角色人格 / 可用工具（管理员） |

---

## 10. 安全与密钥

- **供应商事实源是 `providers` 表**；`config/providers.yaml` 已降为首启种子 + 导出产物（`POST /api/providers/export`）。**LLM 配置页可直接粘贴明文密钥**：`api_key` 原样存入 `providers` 表并即时生效（读取接口返回脱敏值 `${首4}****${尾4}`）；也兼容 `${VAR}` 引用，由服务端 `.env` / 部署环境在运行时插值。
- **配置 / 导出**：`config/providers.yaml` 种子与导出产物保留 `api_key` 原值（明文或 `${VAR}` 引用）；含明文时注意文件权限、不要提交到版本库。`tests/test_config_security.py` 仍守卫代码 / 文档里不得出现 `sk-` 字面量、引用的环境变量必须在 `.env.example` 声明、占位垃圾值不得冒充可用配置。
- **插值单一实现**：`forge/env_expand.py` 是唯一实现，代理侧（`litellm_config_builder`）与后端（`llm_client`）共用。变量未注入时打一条去重告警——否则「密钥为空」只会表现为上游 401。
- **启动自检**：配了远程 `provider_url` 却解析出空密钥的供应商会被点名告警；本机免鉴权后端（如 Ollama）不误报。
- **默认凭据必须改**：首次启动种子 `admin / admin123`，SurrealDB 默认 `root / root`；未改时每次启动都会告警。暴露到不可信网络前必须通过 `FORGE_ADMIN_PASSWORD` / `SURREAL_PASS` 改强口令。
- **鉴权与授权分离**：`/api/auth/login` 之外的 `/api/` 需 Bearer token；需求级读写还要过「管理员或该需求协作人」校验，非协作人 403 而不是 404（404 会让人以为需求被删了）。
- **执行器防护（可选）**：`FORGE_EXEC_GUARD` 给子进程加 `RLIMIT_*` 资源限额；`FORGE_EXEC_SANDBOX` 尝试 macOS Seatbelt（macOS 15+ 已收紧，探测失败自动降级）。两者默认关，属「单机自用 → 企业级」的中间层，不是容器级隔离。
- **执行器看门狗**：wall（默认 1800s）+ idle（默认 600s）双形态失效分开计时，统一归 `timeout` 并以 `reason_detail` 区分；终止用 `start_new_session=True` 杀整个进程组。
- **URL 抓取防 SSRF**：引用快照只允许 http/https，解析后 IP 命中环回 / 私网 / 链路本地 / 保留段即拒；下载上限 512KB。

### 10.1 密钥托管：服务端统一网关（可选）

默认行为不破坏单机部署，严格模式由显式环境变量开关启用：

| 模式 | 开启条件 | 节点侧 | 代理行为 |
|---|---|---|---|
| 开放（默认） | `FORGE_PROXY_MASTER_KEY` 为空 | 各节点配 `FORGE_LLM_KEY` / `VLLM_API_KEY` 等 | 无 `master_key`，请求免鉴权 |
| 严格 | 服务端 `FORGE_PROXY_MASTER_KEY` 非空 | 节点改配 `FORGE_PROXY_API_KEY`（服务端签发的虚拟密钥），**不再配上游 key** | 代理要求 master_key / 虚拟密钥；关闭请求级动态路由与 `allow_requests_on_base_url` |

master_key 只经进程环境变量 `LITELLM_MASTER_KEY` 传给代理，**不写进**生成的 `.tmp/litellm_config.generated.yaml`（权限 600），更不写死在代码 / 配置里。该投影文件由后端 lifespan 从服务层无密钥视图生成；独立启动的 `run_litellm.py` 只在文件不存在时兜底生成一次，不会覆盖后端已生成的文件。

**开放 → 严格迁移**

1. 服务端 `.env` 设置 `FORGE_PROXY_MASTER_KEY=<强随机值>`，重启 LiteLLM 代理；
2. 签发节点虚拟密钥：
   ```bash
   export FORGE_PROXY_MASTER_KEY='<上一步的值>'
   python scripts/manage_proxy_keys.py issue --alias node-01 \
     --models ollama/chat,vllm/chat --out-file ~/.forge/node-key   # 权限 600
   ```
3. 每个节点把生成值配置为 `FORGE_PROXY_API_KEY`，可移除上游 key；
4. 轮换用 `rotate`，回退清空两个变量并重启代理。

虚拟密钥的允许模型由 `--models` 限定，别用通配；不要把签出的 key 贴到聊天 / issue / 日志。完整安全模型见 [SECURITY.md](./SECURITY.md)。

---

## 11. 测试与验证

```bash
# 后端（须项目 venv）
./.venv/bin/python -m pytest tests/ -q --basetemp=.tmp/pt/run1
# 实测：2158 passed / 1 skipped

# 前端
cd webui && npx tsc --noEmit && npx vitest run
# 实测：81 files / 589 passed
```

测试用内存桩替代 SurrealDB（`tests/conftest.py`），无需起库即可跑全量。除功能用例外，还有几类**机制守卫**：

| 守卫 | 防什么 |
|---|---|
| `test_architecture.py` | 分层方向、shim 引用、MRO 快照、运行态散落回 Mixin、转发层持有状态 |
| `test_config_security.py` | 代码/文档密钥字面量、环境变量声明、插值单一来源 |
| `test_stage_context.py` | 并发 run 状态隔离、作用域回收 |
| `test_gate_evaluate_kernel.py` | 门禁内核与 confirm 等价、只读、豁免分工 |
| `test_confirm_gate_dualtrack.py` | 双轨消费：有效结论 / 四类回落 / 指纹敏感性 |
| `test_plane_role.py` | 控制面 501 规则与实际路由双向对账 |
| `test_contract_regression.py` | 承诺不得被实现悄悄弄丢 |
| `test_build_sandbox.py` | 隔离副本不得污染原检出 |
| `test_api_route_signatures.py` | 路由用到 `request` 却未声明（会让端点恒 500） |
| `test_doc_meta.py` / `test_code_facts_*.py` | 版本元信息与内容哈希不变量 / 事实清单三态与判假不抛异常 |

---

## 12. 演进路线

1. **MVP**：六阶段管道 + 确认门 + 看板 UI（已完成）
2. 接入真实 LLM，跑通 Research → Plan → Design 全链路（已完成）；Build 需外部 CLI + 本地代码库
3. **构建后契约回归核验**：从「文档可信」推进到「实现可信」（已完成，§7.3 第 6 步）
4. **效果度量**：拦截命中率、契约代码核实率、返工积压率、一次通过率（已完成，§7.9）
5. **架构解耦三步**：① 切依赖 + 建守卫；② `StageContext` 收运行态；③ 去 Mixin（8 个关注点已迁移，剩余流程本体不硬拆）（已完成）
6. **控制面 / 执行面分离**：前端按角色收敛入口、节点接本机任务、供应商事实源落库与密钥集中（已完成，§6.5 / §10.1）
7. **确认门判据搬家**：节点算完整门禁 + 输入指纹，confirm 双轨消费、单机回落（已完成，§7.2）
8. **多人协作与产出留痕**：协作人、生命周期、回收站、不可变版本链、评审发现闭环（已完成，§2.2 / §2.3 / §7.6）
9. **资产化**：阶段模板、角色管理、代码事实面板（已完成，§2.3 / §2.4 / §7.4）
10. **下一步**：代码交互图（稀疏边表 + 权威数据源，先给模型当探索工具、再考虑进门禁）、`ledger/` 抽成可嵌入包并暴露 MCP 工具、容器级执行隔离

---

## 13. 许可证与社区

- 开源协议：[MIT License](./LICENSE)
- 贡献指南：[CONTRIBUTING.md](./CONTRIBUTING.md)
- 安全策略：[SECURITY.md](./SECURITY.md)
- 法律声明：[NOTICE](./NOTICE)
- 行为准则：[CODE_OF_CONDUCT.md](./CODE_OF_CONDUCT.md)
- 变更记录：[CHANGELOG.md](./CHANGELOG.md)
