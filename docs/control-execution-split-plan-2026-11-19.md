# forge 控制面 / 执行面分离改造方案

> 制定日期：2026-11-19
> 范围：`forge/`（后端 + `webui/` + `config/`）与部署形态
> 目标形态：**基础信息管理走浏览器访问服务端，阶段执行留在本地**
> 性质：把「这条形态能不能做」收敛为「怎么做 + 怎么验收」。所有判断均带代码取证（文件:行），不新增未经核实的假设。

---

## 0. 一句话方案

**管理面只存状态与配置、不算判据；执行面保留完整编排与门禁、只走 API 回传结论。**

具体落地为：`ForgeDB` 换成 `RemoteForgeDB` 适配器（读执行快照、写本地缓冲），Agent 与服务端之间只保留四条 HTTP 通道（拉任务 / 取快照 / 上报事件 / 提交结果），Agent 不持有任何数据库凭据。

**执行链（`stage_orchestrator` / `runners` / `build_sandbox` / `ledger`）一行不改**——这既是方案成立的前提，也是唯一的验收标准。

---

## 1. 背景

### 1.1 当前形态

forge 是**单进程一体化**应用：控制面（需求 / 模板 / 配置 / 权限）、执行面（CLI 子进程 / git / 代码核验）、运行态（内存 `RunSession`）全部在同一 Python 进程、同一台机器、同一份文件系统里。

```text
浏览器 ──→ FastAPI（15 个 router，8011）──→ SurrealDB（8001）
                │
                ├── orchestrator（门禁 / 台账 / 渲染）
                ├── runners（claude / codebuddy / trae / dsh 子进程）
                ├── build_sandbox（git worktree）
                └── RunSession（内存，单 worker 刻意为）
```

`run_forge.py:55` 明确注释：单 worker 是刻意设计——`run_manager` 持有运行会话的内存态（环形缓冲 / 子进程注册表 / 取消钩子），多 worker 会使状态分散而失效。

### 1.2 为什么要拆

单进程形态有三个不可回避的限制：

1. **无法多人共享**：需求库、模板、配置都在跑后端的那台机器上，别人只能远程连你的电脑。
2. **凭据与路径散落**：`requirement_codebases.local_path` 是单机绝对路径（`store/db_codebases.py:87`），换一台机器就失效。
3. **能力边界模糊**：管理类操作（改模板）和执行类操作（跑阶段、git merge）共用一套鉴权和同一份进程资源。

### 1.3 改造目标

| 目标 | 判定口径 |
|---|---|
| 管理面可服务端化 | 需求 / 模板 / 角色 / 模型 / 流程 / 用户全部通过浏览器访问服务端完成 CRUD |
| 执行留在本地 | 阶段执行、代码核验、构建沙箱只用本机文件系统与 CLI，不上传代码 |
| 单一事实源 | SurrealDB 只由服务端持有，Agent 通过 API 读写，不直连 |
| 判据不分裂 | 「能否推进」只有一处判定（执行面），服务端只存结论 |

---

## 2. 现状：能力边界

### 2.1 能力归属矩阵

| 能力 | 数据/依赖落点 | 可否服务端化 | 代码取证 |
|---|---|---|---|
| 需求编辑、文档上传 | `requirements` 表 | ✅ | `api/requirements.py`；docx/pdf 已在浏览器侧转 Markdown，后端只收纯文本 |
| 模板管理 | `stage_templates` 表 | ✅ | `store/db_prompts.py:37`；创建需求时播种快照，改版不影响在跑需求 |
| 流程编排（需求级） | `requirement_custom_stages` / `requirement_stage_overrides` | ✅ | `store/db_prompts.py:95`、`:175` |
| 流程编排（全局目录） | `config/sdlc.yaml` 的 `stage_catalog` | ⚠️ 结构字段留在文件 | 与「模板只管内容、结构由 sdlc.yaml 管控」的既有边界一致 |
| 角色管理 | `config/agents.yaml` | ⚠️ 需改造（见 §5.1） | `role_service.py:101` 写回 YAML |
| 模型配置 | `config/providers.yaml` + `.env` + LiteLLM | ⚠️ 需改造（见 §5.3） | `api/providers.py:123` 写回 YAML 后投影代理 |
| 用户 / 权限 / 协作人 | `users` / `sessions` | ✅ 已有 | `api/users.py`、`api/deps.py:75` |
| 阶段执行 | 本地子进程 | ❌ | `runners/runners_shell.py:754` `create_subprocess_exec(*cmd, cwd=cwd)` |
| 构建沙箱 | 本地 git | ❌ | `build_sandbox.py:136` `git worktree add` |
| 代码核验 / 台账证据 | 本地工作区文件 | ❌ | `repo_state.py:121`、`ledger/endpoints.py:108` `read_text` |
| 评审范围采集 | 本地 git | ❌ | `review/collect.py:5` 全部走 `subprocess` 调本机 git |
| 运行事件流 | 进程内存 | ❌ | `stage_run_manager.py:40` `RunSession` 持有 asyncio Task |

### 2.2 三处硬耦合

**① `local_path` 是单机绝对路径，写进了共享库。**
`requirement_codebases` 存 `local_path`，A 机器填的路径在 B 机器上就是 `missing`，`unreliable_bindings` 会把整个需求的代码核验标成不可信。共享需求库前必须拆成「逻辑库（共享）+ 节点路径（本地）」。

**② 配置是「文件唯一源」，服务端改了本地不生效。**
`agents.yaml` / `providers.yaml` / `executors.yaml` 是磁盘文件，`config_service` 启动装载、`role_service` 写回文件、`providers.yaml` 投影出 LiteLLM 运行时 YAML。服务端进程改的是自己那份，执行节点读的是它那份——配置分叉且无报错。

> **2026-11-22 状态**：`agents.yaml` 与 `providers.yaml` 的**内容**改由快照下发
> （角色入库见 §17，供应商元数据见 §18），节点不再读这两份；剩下的
> `executors.yaml`（CLI 路径）与 `api_key` 是刻意留在本机的部署级配置。

**③ 运行态只活在内存。**
`stage_runs` 埋点已落库（`running / blocked / done / interrupted`），可作为跨进程观测载体；但流式正文、思考、门禁事件都在 `RunSession.events` 里，进程一断就没了。

### 2.3 关键量级（决定改造工作量）

| 指标 | 数值 | 含义 |
|---|---|---|
| `ForgeDB` 公开 async 方法 | 64 个 | 适配器接口面 |
| 执行期实际用到 | 约 20 读 + 12 写 | 其余属管理面，Agent 侧应直接拒绝 |
| `forge_db.` 调用点 | 60 处 | **全部走构造注入，适配器替换后一行不改** |
| `StageOrchestrator.__init__` 硬编码 | `forge_db = ForgeDB()` 1 处 | 唯一需要加参数的签名 |
| 真实 SQL 语句 | 28 条 | 换 DB 时的迁移面（本方案不换，见 §6） |

---

## 3. 目标架构

### 3.1 分层

```text
浏览器 ──→ 管理面服务端（FastAPI 瘦身）
             ├─ 需求 / 模板 / 角色 / 模型 / 流程 CRUD
             ├─ 确认状态机 + stale 传导（只读写状态，不算判据）
             ├─ 任务队列 + 租约 + 事件聚合（SSE 下发浏览器）
             └─ 节点注册与能力缓存
                    │
                SurrealDB（唯一共享事实源，凭据只在服务端）
                    │
              ┌─────┴───── 四条 HTTP 通道 ─────┐
                    │
            ForgeAgent（本地，纯 CLI 守护进程）
             ├─ 完整 stage_orchestrator（门禁 / 台账 / 渲染）
             ├─ runners（doc / shell / claude_code）
             ├─ build_sandbox（worktree / commit / merge）
             ├─ 代码核验（repo_state / ledger.endpoints / review.collect）
             └─ RemoteForgeDB（读快照 / 写缓冲）
```

### 3.2 五条不可违反的边界

| # | 边界 | 违反后的后果 |
|---|---|---|
| B1 | **判据只在执行面算**。服务端不算「能否推进」，只存结论 | 两处判定，必然出现「服务端可确认、本地一跑就 blocked」，且 bug 长在最贵路径上 |
| B2 | **许可与能力分离**。「能不能跑」由 Agent 答，「能不能确认」由状态机答 | 混在一起会让「未验证」被渲染成「已验证」 |
| B3 | **Agent 不持有 DB 凭据、不直连 DB** | 凭据散落到每台开发机，且绕过所有审计与权限 |
| B4 | **`local_path` 不上行**，服务端只存逻辑库 | 换机器即失效，且暴露开发者目录结构 |
| B5 | **上报失败 ≠ 执行失败**，租约超时只标 `interrupted` 不假装能续跑 | 统计虚高、界面显示「还在跑」而实际不动 |

### 3.3 门禁判据归属（B1 的具体落地）

| 门禁 | 判据来源 | 归属 |
|---|---|---|
| 上游已确认 | `stage_states` | 执行面算，服务端存结论 |
| 台账闭环 / 待确认事项 | `interaction_ledger`、`pending` | 同上 |
| 章节契约 | 产出文档文本 | 同上 |
| 分支可信 | `repo_state.local_state()` 读本机 `.git/HEAD` | **只能执行面** |
| 评审范围 | `review/collect.py` 调本机 git | **只能执行面** |
| 构建沙箱 | worktree 在本机磁盘 | **只能执行面** |
| 台账代码核验 | `ledger/endpoints.py:108` 读本地源码 | **只能执行面** |

服务端 `confirm` 端点**只校验状态转移合法性**（不能重复确认、stale 后不能保留 confirmed、不能跨态跳转），不再计算门禁。UI 展示「最近一次评估结论 + 评估时间 + 节点」，节点离线时显式说「环境未验证」。

---

## 4. 关键设计

### 4.1 数据访问：`RemoteForgeDB`

`StageStateStore(forge_db=…)` 与 `StageRunStore(forge_db=…)` 已是构造注入；只需给编排器加一个参数：

```python
# stage_orchestrator.py
def __init__(self, ..., forge_db=None):
    forge_db = forge_db or ForgeDB()
    self.forge_db = forge_db
    self.state = state_store or StageStateStore(forge_db=forge_db)
```

Agent 侧注入的实现遵循**读命中快照、写进缓冲**：

```python
class RemoteForgeDB:
    """执行期数据访问：读走快照索引，写进内存缓冲，全程不出网。"""

    def __init__(self, snapshot: dict):
        self._snap = snapshot
        self._writes: dict = {}

    # ---- 读：命中快照，miss 直接报错（不允许静默回落） ----
    async def get_requirement(self, rid):            return self._snap["requirements"][rid]
    async def list_codebase_bindings(self, rid):     return self._snap["bindings"]
    async def list_stage_states(self, rid):          return self._snap["states"]
    async def list_stage_overrides(self, rid):       return self._snap["overrides"]
    async def get_state(self, rid):                  return self._snap["ledger"]

    # ---- 写：全部进缓冲，由结果提交统一落库 ----
    async def save_draft(self, rid, content):        self._writes[("draft", rid)] = content
    async def save_review_findings(self, rid, data): self._writes[("findings", rid)] = data
    async def upsert_run(self, rec):                 self._writes.setdefault("runs", []).append(rec)

    # ---- 管理面方法：Agent 侧不可达 ----
    async def create_user(self, *a, **kw):           raise PermissionError("Agent 无管理权限")

    def collect(self) -> dict:
        return self._writes
```

**为什么写缓冲而不是直写 API**：一次阶段运行原本会散落十余次 DB 写（draft / ledger / pending / findings / runs / sandbox）。逐条出网会带来三个问题——非原子（中途失败即半写）、延迟叠加、断网即中断。缓冲后一次提交，三个问题同时消失。

**读命中快照的必要性**：执行途中管理员可能改模板或角色；用快照保证「本次运行看到的输入是同一版」。miss 直接抛错而非回落「最新值」，避免出现同一份产出由两版配置拼出来的情况。

### 4.2 四条通道

```http
# ① 拉任务：拉取即认领，服务端当场写租约（不引入第二次 POST）
GET  /api/agent/tasks?node_id=N&wait=25
→ 200 [{task_id, type, requirement_id, stage, codebase_id,
        attempt_no, lease_until, params:{provider,model,mode,fix_mode}}]
→ 204 超时无任务

type ∈ stage_run | sandbox_apply | sandbox_discard
     | review_collect | ledger_recheck | reference_refresh
```

```http
# ② 执行快照：本次运行的全部输入，一次拿全，之后不再读服务端
GET  /api/agent/tasks/{task_id}/snapshot
→ {execution_id, config_version, snapshot_at,
   requirement: {id, name, body, references[], collaborators[]},
   bindings:    [{id, name, git_url, branch}],       # 无 local_path
   inputs:      {upstream_outputs:{stage:content}, ledger:{...}, pending:[...]},
   config:      {templates, roles, phase_roles, sdlc, capabilities},
   params:      {...}}
```

```http
# ③ 事件上报：seq 连续，终态强写
POST /api/agent/tasks/{task_id}/events
{execution_id, events:[{seq,type,payload}], terminal:false}
→ 202 {accepted_seq}
```

```http
# ④ 结果提交：原子、幂等（execution_id 为唯一键）
POST /api/agent/tasks/{task_id}/result
{execution_id, attempt_no, outcome:"success|failed|blocked|cancelled",
 failure_reason, reason_detail, elapsed_ms, tokens,
 writes:{ draft:{stage:content}, ledger:{...}, pending:[...],
          findings:{...}, runs:[...], sandbox:{...} },
 gate:{passed, blockers:[{code,detail}], evaluated_at, node_id, config_version}}
→ 200 {ok:true, late_upload:false}
```

### 4.3 任务模型与租约

任务表承担「分发意图」，不承担「执行许可」——**可执行性由 Agent 拿到快照后自行判定**（分支、路径、CLI 就绪），不通过即 `blocked` 回传。

| 字段 | 说明 |
|---|---|
| `status` | `pending / claimed / running / done / failed / blocked / cancelled / interrupted` |
| `lease_owner` / `lease_expires_at` | 替代原进程内 `asyncio.Lock`，防两个节点抢同一任务 |
| `attempt_no` | 复用 `store/runs_store.new_attempt_no()`，幂等键 `(requirement, stage, codebase, attempt_no)` |
| `config_version` | 任务创建时冻结，执行期间不跟随配置变更 |

`status` 是独立闭集，**不复用 `failure_reason` 的 10 值闭集**（`store/runs_store.py` 已定义），两者正交：`status=interrupted` 只表示进程消失，不指向任何失败原因。

租约超时 → `interrupted`，可观测但不续跑；节点恢复后收到同 `execution_id` 的结果按 `late_upload=true` 接受，**不覆盖已有终态**。

### 4.4 执行快照

快照是「一次运行用了什么输入」的完整存档，三个作用：

1. **一致性**：执行期间配置被改不影响本次运行
2. **可重放**：快照 + 写缓冲 = 完整输入输出，审计可追溯「跑的是哪版模板」
3. **断网可跑**：拿到快照后即使断网也能跑完，结果本地排队

体积评估：需求正文 + 上游产出 + 台账 + 配置，MB 级，单次 HTTP 请求完全可承受。

### 4.5 `local_path` 本地映射

```yaml
# ~/.forge/node.yaml（Agent 本机，不入库、不上行）
node_id: node-a1b2
server: https://forge.internal
repos:
  oms:     /Users/me/work/oms       # key = 服务端逻辑库 id
  payment: /Users/me/work/payment
cli:
  claude: /usr/local/bin/claude
```

Agent 拿到快照后在内存里合成 binding（补 `local_path`）。`repo_state.local_state()`、`build_sandbox`、`ledger.endpoints` 读到的仍是一个完整 binding，**判据代码零改动**。

配套：服务端 `requirement_codebases.local_path` 保留字段但标记 deprecated（旧数据不删，避免升级即炸）。

### 4.6 门禁结论上行

新增 `gate_results` 表，记录「谁、在哪个节点、什么时候、用哪版配置、判了什么」：

```text
gate_results:<requirement_id>_<stage>_<codebase_id>
{ requirement_id, stage, codebase_id, passed, blockers:[{code,detail}],
  evaluated_at, node_id, config_version, code_version }
```

服务端读这张表渲染「可确认 / 有阻塞 / 环境未验证」，**不做任何再计算**。三态显式区分：

- `passed=true` → 可确认
- `passed=false` + `blockers` → 有阻塞（展示具体条目）
- **无记录或超时** → 环境未验证（不用绿色，不显示为「通过」）

### 4.7 事件流

实证约束：推理模型的 thought + content 双流，**70 秒可超 5000 条事件**（`stage_run_manager.py:47` 的 `max_events=5000` 与 `:81` 的截断逻辑即为该事故而写）。

因此：

1. Agent 端节流：**300ms 或 50 条**聚合一批，`terminal` 事件强制立即发
2. 服务端按批存 `run_events`（一行一批，非一行一条）
3. 浏览器 SSE 按 `seq` 增量读，重连按 cursor 补发——语义复用 `RunSession.follow(cursor)`

**不需要 WebSocket**：Agent 单向上报 + 浏览器单向订阅，两个方向都是「读增量」，HTTP 足够；断线不丢事件（批已落库）。

### 4.8 认证与节点

```http
POST /api/agent/register     # 管理员生成一次性 token，Agent 首启绑定
→ 200 {node_id, node_token}

POST /api/agent/heartbeat
{node_id, capabilities:{cli:[...], repo_ids:[...], branch_state:{...}}}
```

`auth_middleware` 增加 subject 类型：`request.state.node` 与 `request.state.user` 并存。

节点 token 权限**闭集**：读快照 / 认领任务 / 写事件 / 提交结果 / 心跳。
**禁止**：改需求、改模板、改角色、改用户、读其它节点的任务。

心跳上报的能力**只用于 UI 提示**「哪台机器能跑」，不参与门禁判定（B1）。

### 4.9 Agent 形态

Agent **不复用 `server.py`**。`StageOrchestrator()` 无参构造、自己 new LLMClient + ForgeDB + StageStateStore，因此 Agent 可以是一个纯 CLI 守护进程：

```text
forge-agent
 ├─ 任务拉取循环（长轮询）
 ├─ 心跳 / 能力上报
 ├─ 执行：orchestrator.run_stage(...) 消费 async generator
 ├─ 事件批量上报
 └─ outbox 重传队列
```

不引 uvicorn、15 个 router、CORS、静态目录。部署从「跑一个 Web 服务」变成「跑一个常驻进程」，端口暴露面归零。

注意：`api/state.py:9` 是**导入即连库**的模块级单例（`orchestrator = StageOrchestrator()`），Agent 严禁 import 它，必须自行构造。

---

## 5. 配置服务端化

配置分三类，改造难度递增：**已在 DB** → **纯文本** → **含密钥/绑进程**。

### 5.1 角色管理

角色 id 被当作键引用了六处，决定了哪些能搬、哪些不能碰：

| 引用点 | 位置 | 处理 |
|---|---|---|
| 人格正文 + `label` | `config/agents.yaml` | **入库** |
| `allowed_tools` | `agents.yaml` → `api/overrides.py:124` | **入库，属安全字段** |
| 阶段默认角色 `roles` | `sdlc.yaml` + `stage_templates.roles` | 已在 DB（模板层） |
| 提示词文件名 | `config/stage_content/<stage>.<role>.prompt.md` | **不动**（绑文件系统） |
| 运行时取人格 | `llm_client.py:651` `self.config.get(role).system_prompt` | 改造点极小 |
| 缺省角色回退 | `doc_roles.DEFAULT_DOC_ROLE` | 不动（常量 + 测试守护） |

改造：

1. 新表 `roles`：`roles:<role_id>`，字段 `label / system_prompt / allowed_tools / version / updated_at / updated_by / builtin`
2. `role_service.list_roles()` 改读 DB；`update_role_prompt()` 改写入 DB 并递增 `version`——**删除 `_find_role_block` 那 60 行 YAML 文本块替换逻辑**
3. `agents.yaml` 降级为**首次启动种子 + 导出产物**（不能删：否则首启无角色，doc 阶段拿到空人格静默裸跑）
4. `LLMClient` 的 `self.config` 改由配置快照构造，`_system_prompt()` 签名不变，`reload_agents()` 变成「换一份 dict」
5. 执行记录带 `config_version`，可追溯「这次用的是哪版人格」

三条必须守住的边界：

- **新增角色 ≠ 改人格**：无提示词文件的新角色只能用于纯 `system_prompt` 驱动的 doc 阶段；multi_doc 阶段按 `<stage>.<role>.prompt.md` 找文件，找不到即回落。
- **`allowed_tools` 是安全边界**：build 阶段会拼成 CLI 的 `--allowedTools`，写入口必须 `_require_admin`，不能跟着人格编辑一起对普通用户放开。
- **删除角色要拦引用**：`used_by_stages` 非空即拒绝；否则 `_system_prompt` 返回空串，角色变静默裸跑。

### 5.2 模板 / 流程

已是 DB（`stage_templates` / `requirement_custom_stages` / `requirement_stage_overrides`），无需迁移。唯一例外是 `sdlc.yaml` 的 `stage_catalog`（`id / kind / order` 结构字段）——保留文件，与现有「模板只管内容、结构由 sdlc.yaml 管控」边界一致。

### 5.3 模型配置

`providers.yaml` 写回后需 `sync_runtime_config()` 投影给 LiteLLM（`api/providers.py:145`）。两种策略：

| 策略 | 做法 | 取舍 |
|---|---|---|
| **起步：只下发元数据**（推荐） | 服务端管别名 / 模型清单 / 路由，密钥仍留本地 `.env` | 密钥不上行；但每台机器要自己配 key |
| 目标：服务端做统一网关 | 本地指向服务端 LiteLLM，密钥只在服务端 | 集中计量；但必须先给代理加 `master_key` 与虚拟密钥，否则就是把开放模式暴露出去 |

`executors.yaml` 的 `bin` 路径属机器级配置，**留在节点本地**，不上行。

---

## 6. 数据库选型结论：保留 SurrealDB

### 6.1 事实

| 指标 | 数值 |
|---|---|
| 真实查询语句 | 28 条，全部在 `forge/store/` |
| 用到的方言 | `SELECT` / `CREATE` / `UPDATE … MERGE` / `UPSERT … CONTENT` / `DELETE` / `DEFINE TABLE` / `DEFINE INDEX` / 2 处 `FETCH` |
| 未使用 | `RELATE`、`LIVE SELECT`、图遍历、`GROUP BY`、`COUNT`、显式事务、聚合子查询 **均为 0 处** |
| 版本 | `surrealdb==2.0.0` + server 2（rocksdb） |

结论：SurrealDB 在这里被当成「带 record-id 的文档 KV」使用，独有能力（图、实时订阅、内置权限）一个都没用。

### 6.2 决策：短期不换

- 迁移成本不是改连接串，是重写 `store/` 下 9 个 `db_*.py` mixin（`StorageBackend` 抽象只覆盖 `stage_state` 一层）+ `RecordID` 语义 + `parse_records` 双形态兼容 + 1164 个测试回归。
- 收益接近于零：QPS 个位数到几十，写入是「一次运行覆盖写三行」，数据量 MB 级。换 DB 不会让阶段更快，也不会让门禁更准。
- `AsyncSurreal(ws://…)` 天然支持远程多客户端——但**本方案已明确 Agent 不直连 DB**，这条优势不再相关，也不构成换的理由。

### 6.3 触发换库的四个信号

1. 服务端需要多实例高可用（SurrealDB 单机 rocksdb 不支持多写节点；TiKV 后端运维成本陡增）。注：执行态放本地后服务端是无状态 CRUD，此信号被架构绕开。
2. 需要合规审计 / 最小权限。现在是 `root/root` 直连、`SCHEMALESS` 无权限规则；PG 的角色、行级安全、`pg_dump` / PITR 是现成的。**这是最硬的一条。**
3. 出现跨需求统计分析且数据量上来（现在 0 处 `GROUP BY` / `COUNT`）。
4. 团队无人维护 SurrealQL，或 SDK 大版本升级无法控（1.x→2.x 有过破坏性变更）。

### 6.4 若换，换 PostgreSQL

- `stage_states.data` → `jsonb`；`UPSERT … CONTENT` → `INSERT … ON CONFLICT DO UPDATE`；`UPDATE … MERGE` → `jsonb ||`
- `RecordID` → 直接 `text` 主键存 `table:id`（`safe_rid` 已保证格式统一，**业务层 id 一个都不用改**）
- 不建议 MongoDB：访问模式全是「按 requirement_id 列表 + 按 id 取单条」，典型关系型，换过去同时丢掉 SQL 可读性与约束
- 不建议 SQLite：多人共享必须 client-server，放共享盘会锁冲突
- DuckDB 是分析型，OLTP 写并发不行

### 6.5 降低锁定的三件事（不换也要做）

1. 新查询只走 `_q` 常量字符串 + 参数绑定（`db_core.py:89` 已是这个纪律，守住）
2. 业务层禁止直接依赖 `RecordID` 对象，`record_id_to_str` 是唯一归一化点
3. 给 `store/` 加一组「查询契约测试」，换后端时靠测试兜底而非人眼比对

---

## 7. 表结构

```text
# 节点
agent_nodes:<node_id>
{ label, token_hash, status:active|revoked, last_seen,
  capabilities:{cli:[], repo_ids:[], branch_state:{}},
  created_at, created_by }

# 任务（一次执行意图）
agent_tasks:<task_id>
{ type, status, requirement_id, stage, codebase_id, attempt_no,
  params:{}, config_version,
  lease_owner, lease_expires_at, claimed_at,
  created_by, created_at, finished_at,
  outcome, failure_reason, late_upload }

# 事件（一批一行，非一条一行）
run_events:<execution_id>_b<batch_no>
{ execution_id, seq_from, seq_to, events:[{seq,type,payload}], terminal, at }

# 门禁结论（只存结论，不存判据）
gate_results:<requirement_id>_<stage>_<codebase_id>
{ requirement_id, stage, codebase_id, passed, blockers:[],
  evaluated_at, node_id, config_version, code_version }

# 角色（新增，取代 agents.yaml 作为运行时事实源）
roles:<role_id>
{ role_id, label, system_prompt, allowed_tools:[], version,
  updated_at, updated_by, builtin }

# 配置快照（按 version 去重，供重放与审计）
config_snapshots:<version>
{ version, created_at, sdlc:{}, roles:{}, stage_templates:{} }
```

---

## 8. 分阶段实施

> 落地进度见 §12（M1 已完成；M2 的通道与任务化基础设施已完成，3 类本地操作与前端切换未做）。

### M1 数据访问隔离（不改变任何行为）

- 给 `StageOrchestrator.__init__` 加 `forge_db` 注入参数（1 行）
- 实现 `RemoteForgeDB`（读快照 + 写缓冲 + `collect()`）
- 服务端新增 `api/agent.py` 的通道 ②④（快照 / 结果）
- 关闭条件：一次 `stage_run` 在 Agent 上跑通闭环，服务端看得到 draft 与 `stage_runs`

### M2 任务化

- 通道 ①③（拉任务 / 事件上报）+ `agent_nodes` 认证
- 6 类本地操作从「同步 API」改为「建任务 + 返回 task_id」：
  `sandbox_apply` / `sandbox_discard` / `review_collect` / `ledger_recheck` / `reference_refresh` / `stage_run`
- 关闭条件：服务端不存在任何「需要本地文件才能完成」的同步端点

### M3 门禁结论上行

- `gate_results` 表 + `confirm` 端点去掉门禁计算，只留状态机校验
- UI 三态区分：可确认 / 有阻塞 / 环境未验证
- 关闭条件：`gate_service` 的判据代码只在执行面被调用（可用 import 边界测试守护）

### M4 配置服务端化

- 角色入库（§5.1）+ `config_snapshots`
- 模型配置元数据化（密钥仍留本地）
- 关闭条件：服务端改角色人格，Agent 下次拉快照即生效，`agents.yaml` 不再被写

### M5（可选）换 PostgreSQL

仅在 §6.3 任一信号成立时启动；此时 `store/` 重写一次，表结构一并定稿。

---

## 9. 验收标准

| # | 标准 | 判定方式 |
|---|---|---|
| V1 | 执行链零改动 | `runners/`、`build_sandbox.py`、`ledger/`、`repo_state.py` 的 diff 为空 |
| V2 | Agent 无 DB 凭据 | Agent 进程环境变量不含 `SURREALDB_URL`；网络层无法连通 8001 |
| V3 | 判据单点 | 全仓只有执行面调用 `gate_service` / `repo_state.unreliable_bindings` |
| V4 | 原子写回 | 断网执行一次阶段，恢复后一次提交，服务端无半写记录 |
| V5 | 不虚假续跑 | 杀 Agent 进程后任务转 `interrupted`，界面不显示「运行中」 |
| V6 | 上报失败不误判 | 断网导致上报失败时，本地状态为 `result_pending_upload` 而非 `failed` |
| V7 | 无路径上行 | 抓包核对：任何请求体不含 `/Users/`、`/home/`、盘符路径 |
| V8 | 快照一致 | 执行中途改模板，本次运行的 `config_version` 不变，产出与快照一致 |

---

## 10. 风险与不做的事

### 风险

| 风险 | 缓解 |
|---|---|
| 为 UI 顺滑在 confirm 时顺手判一下门禁 → 退回两处判定 | V3 用 import 边界测试守护；`confirm` 只允许调用状态机 |
| 事件逐条写库 → 写放大 | 强制批写 + 终态强写；压测单次运行的写入行数上限 |
| 多节点抢同一任务 | DB 租约 + `attempt_no` 幂等键；租约超时回收 |
| draft 并发写覆盖 | 加 `content_version` 乐观锁，冲突拒绝而非覆盖 |
| 密钥集中到服务端后暴露面扩大 | 起步只下发元数据；要吃集中网关就先给 LiteLLM 加鉴权 |

### 明确不做

- **不做**「服务端也执行一遍用于预览」——会产生两份不一致的判据
- **不做**「Agent 直连 DB + 只读账号」——凭据仍是散落，且绕过审计（本轮已排除）
- **不做**「本地镜像 DB 定期同步」——双写必然分叉，违反单一事实源
- **不做** 多实例服务端（在 SurrealDB 单机 + 内存态前提下）——需要先完成 M5 或把运行态外移

---

## 11. 一句话收尾

这个方案能成立的全部前提只有一句：**服务端永远不许算「能不能推进」，只许存「谁在什么时候判了什么」。**

守住它，执行链一行不用改；守不住，之后每个难查的 bug 都会长在「两处判定」的裂缝里。

---

## 12. 实施记录（2026-11-19）

本节记录**已经落地**的部分，与上文方案逐节对应；未落地的明确标注，不含「大概做了」。

### 12.1 已完成

| 方案条目 | 落地物 | 说明 |
|---|---|---|
| §4.1 数据访问隔离 | `forge/remote_db.py` | `RemoteForgeDB`（读快照 / 写缓冲 / `collect()`）+ `RemoteRunStore`；管理面方法经 `__getattr__` 一律 `PermissionError` |
| §4.1 注入点 | `stage_orchestrator.__init__(..., forge_db=None)` | 唯一硬编码点改为可注入，默认仍是 `ForgeDB()` |
| §4.4 执行快照 | `forge/agent_snapshot.py` | 需求 / 绑定（剥 `local_path`）/ 状态 / 覆盖 / 自定义阶段 / 模板 / 评审发现与范围 / `config_version` |
| §4.2 通道 ②④ | `forge/agent_result.py` + `api/agent.py` | 快照下发与结果提交（原子、幂等、越界拒绝、晚到接受） |
| §4.2 通道 ①③ | `api/agent.py` + `store/db_agent.py` | 拉任务（拉取即认领 + 长轮询 + 租约）/ 事件成批上报 |
| §4.8 认证 | `api/agent.py:_require_node` + 中间件放行 | 节点令牌 → 库内哈希比对；明文令牌只在登记时返回一次 |
| §7 表结构 | `store/db_agent.py` + `db_core.ensure_schema` | `agent_nodes` / `agent_tasks` / `run_events` / `gate_results`（`roles` / `config_snapshots` 属 M4，未建） |
| §4.9 Agent 形态 | `forge_agent/` | `forge-agent` CLI：`--once` / `--task` / `--resend`；outbox 先落盘再上传 |
| §6.5 去重 | `store/common.py` | 新增 `stage_state_rid` / `review_scope_rid` / `review_findings_rid` / `jsonable`，rid 与序列化各只留一处 |

执行链（`runners/`、`build_sandbox.py`、`ledger/`、`repo_state.py`）**零改动**——V1 达成。

### 12.2 怎么跑起来

```bash
# ① 管理员登记节点（令牌只显示一次）
curl -s -X POST localhost:8011/api/agent/nodes \
  -H "Authorization: Bearer <admin-token>" -H 'Content-Type: application/json' \
  -d '{"label":"我的 Mac"}' 
# → {"node_id":"node_xxxx","node_token":"fna_..."}

# ② 节点本机配置（不入库、不上行）
cat > ~/.forge/node.yaml <<'YAML'
node_id: node_xxxx
server: http://127.0.0.1:8011
token: fna_...
repos:
  requirements:abc123: /Users/me/work/oms   # 服务端逻辑库 id → 本机路径
YAML

# ③ 起节点（常驻；--once 只跑一轮，--resend 只补发结果）
forge-agent -v
```

发起一次运行（当前入口是任务接口，UI 切换属于 §12.3 的待办）：

```bash
curl -s -X POST localhost:8011/api/agent/tasks \
  -H "Authorization: Bearer <user-token>" -H 'Content-Type: application/json' \
  -d '{"type":"stage_run","requirement_id":"abc123","stage":"product_design"}'
```

节点跑完后，`stage_states` 由服务端写入，**现有界面无需改动即可看到产出**；
需要实时看流式正文才需要接事件通道（`GET /api/agent/tasks/{id}/events?after_seq=`）。

### 12.3 还没做（明确边界）

| 项 | 现状 | 影响 |
|---|---|---|
| `review_collect` / `ledger_recheck` / `reference_refresh` | 节点侧未接入，提交时返回 `failed` 并说明原因 | 这三类操作仍需在服务端进程内执行（即服务端必须能访问代码库） |
| 前端切换 | 仍走原 SSE 端点（进程内执行） | 单机模式不受影响；多人共享时需把「运行」按钮指向任务接口，并订阅事件 |
| `gate_results` 的 UI 三态 | 接口已就绪（`GET /api/agent/gate-results`），前端未接 | 界面尚未区分「可确认 / 有阻塞 / 环境未验证」 |
| 角色配置入库（M4） | **已完成**（2026-11-22，见 §17） | 节点不再读 `agents.yaml`（角色随快照下发） |
| 模型配置下发（§5.3 起步策略） | **已完成**（2026-11-22，见 §18）；密钥未上行 | 节点只读下发的元数据（别名/清单/后端地址），`api_key` 与 `executors.yaml` 仍本机 |
| `run_forge --role=control` | 未做 | 服务端仍挂载需要本地文件的端点，靠「没人调用」而非「不可达」保证安全 |

### 12.4 验证记录

- `pytest`：**1302 passed / 1 skipped**；仅剩 2 个既有失败（`config/providers.yaml:134` 的明文 `api_key`，为更早排障所写，未动）。
- 新增用例覆盖：适配器读写语义（16）、快照一致性 / 路径不上行 / 指纹（7）、结果幂等与越界（11）、租约认领与超时（6）、节点鉴权与令牌只存哈希（15）。
- **真实 SurrealDB 自检**（一次性脚本）：节点登记 → 建任务 → 条件更新认领 → 二次认领为空 → 续租 → 事件批写与增量读 → 门禁结论 → 租约超时收敛 `interrupted`（不写 `failure_reason`）→ 吊销后令牌立即失效，13 项全过。
- **真实需求快照**：52 KB、无 `/Users/` 路径、`json.dumps` 通过；用该快照驱动 `StageOrchestrator` 的读路径（`effective_pipeline` / `list_states` / `check_gate`）全部命中，证明读面已闭合。

### 12.5 实施中发现的真问题（值得记住）

1. **`RecordID` 不能直接 JSON 序列化**。真实库一跑就炸在快照构建上——而快照是开跑前置，等于整次运行起不来。已用 `store.common.jsonable` 收口，并留了回归用例。
2. **评审范围 rid 有两套拼法**。`_sys_suffix` 会把非字母数字换成 `_` 并截断 32 字符，若快照侧自己拼，key 会对不上，表现为「本地判成范围未确认」而白跑一次评审。已抽成 `review_scope_rid` 单一生成点。
3. **`gate_results` 的 rid 不能拼 `{mid}_{stage}_{sys}`**。`safe_rid` 限定 id 段 ≤64 字符，三者相加很容易超，超了直接抛错（表现为「确认时 500」）。改用固定长度摘要，查询走 `requirement_id` 字段。
4. **写端点授权门禁会拦节点端点**。`tests/test_write_endpoint_auth.py` 只认 `_require_admin` / `_require_requirement_access`；节点端点用 `_require_node`（更严格：令牌哈希比对 + 吊销即时失效），已把该守卫纳入认可集合，而不是给它加一个假的 admin 判断。

---

## 13. 实施记录（2026-11-19 第二轮：团队协作三问）

控制面/执行面拆开之后，剩下的问题不再是「能不能在本地跑」，而是**多人共用一个需求时会不会互相破坏**。
本轮按用户提出的三问落地，顺序即依赖顺序：先让产出不可覆盖（版本链），再让同一需求不可并发（锁），
最后才把它显示出来（占用条 / 版本面板 / 署名条）。

### 13.1 三问的结论

| 问题 | 结论 | 关键取舍 |
|---|---|---|
| 产出如何共享且不被静默覆盖 | 服务端保存**不可变版本链** + 一个可移动指针 | 不做「后写覆盖」；冲突时**不移动指针**，旧版标 `conflict` 留档 |
| 同一需求如何控制并发 | **需求级互斥锁落库**（`requirement_locks`），单机 SSE 与 Agent 通道共用同一把 | 锁不落库则多节点必然同时跑；进程内 `asyncio.Lock` 只在单进程有效 |
| 产出如何标注执行人 / 变更日志 | 元信息与正文**分离**，展示与导出时合成 | 不把署名拼进 AI 正文：会污染 `content_hash`、污染下一次提示词、污染 diff |

### 13.2 落地物

| 关注点 | 落地物 | 说明 |
|---|---|---|
| 版本链存储 | `forge/store/db_revisions.py`（`RevisionsRepoMixin`） | `append_stage_revision` / `list_stage_revisions` / `get_current_revision` / `set_revision_status`；新版本置 `current` 时旧版降级 `superseded` |
| 版本语义 | `stage_doc_revisions` 表（`db_core.ensure_schema`） | `status ∈ {current, superseded, conflict}`，**全局只有一版 current** |
| 纯函数（无 IO） | `forge/doc_meta.py` | `content_hash`（只哈希正文）/ `diff_summary`（`difflib`，不调 LLM）/ `front_matter` / `render_change_log` / `render_export` |
| 结果提交 | `forge/agent_result.py` | 四条规则：幂等 → 晚到接受 → **冲突检测** → 指针移动；冲突时整条不落库（避免「草稿是旧的、反思是新的」拼接态） |
| 乐观锁基准 | `forge/agent_snapshot.py` 的 `base_revisions` | 快照带 `{stage|codebase: revision_no}`，结果提交回传；查不到就不写 key（**不写 0**） |
| 需求锁 | `forge/store/db_agent.py` | `acquire/renew/release/force_release/expire/list`；`CREATE` 抢占 + `CAS` 条件更新；TTL 1800s |
| 锁的接入 | `api/agent.py`（建任务）、`stage_run_manager.py`（单机运行） | 两通道同一把锁；运行结束 / 失败 / 取消**都必须释放**（`add_done_callback`，不在 4 个返回点各写 finally） |
| 署名 | `stage_states.last_*` + `requested_by` | 执行人取 `agent_nodes.owner_user`（**不信节点自报**），显示名再查 `users` |
| 人工编辑也入链 | `api/stages.py:update_draft` | 追加 `source="manual"` 版本后再合并署名，`_persist` **一次**（两次落库时间戳会不一致） |
| 删除需求的清理 | `store/state_store.py` 的 `_REQ_SCOPED_TABLES` | 版本链与锁都按需求清理，否则删需求留孤儿数据 |
| 导出 | `GET /api/agent/revisions/export` | `PlainTextResponse` + `filename*=UTF-8''`；front-matter + 末尾变更记录表 |
| 采用历史版本 | `POST /api/agent/revisions/{no}/adopt` | 置 `current`、其余 `superseded`、状态回 `draft`、`reflection_stale=true`、下游标脏 |

### 13.3 不变量（改动前请先确认还成立）

1. **指针唯一**：`stage_states.draft_content` 永远指向被标 `current` 的那一版；任何写入路径不得绕过版本链直接改草稿。
2. **冲突不覆盖**：服务端当前版本 > 提交的 `base_revisions` → 新版本落库但标 `conflict`、**不移动指针**、返回 `conflicts[]`（不是整体 409，避免连执行记录一起丢掉）。
3. **内容没变不涨版本号**：同 `content_hash` 且末版非 `conflict` → 返回该版并标 `unchanged`。
4. **锁必须落库**：进程内锁只能防单进程；`_skip_lock` 仅用于「同系统并行组」——那是用户显式要求的并发，不能去抢同一把需求锁。
5. **CAS 比较必须带 `status`**：写死 `WHERE status='active'` 会让**已释放的锁永远抢不到**（见 13.6-①）。
6. **署名不进正文**：元信息只在展示/导出时合成；`content_hash` 只哈希正文，否则「重传同一份内容」识别不出幂等。
7. **rid 长度**：`safe_rid` 限 id 段 ≤64 字符，`mid(32)+stage(20)+sys(32)` 必超——版本链与锁一律用 sha1 摘要（20/24 位）。

### 13.4 前端（口径与入口）

| 组件 / 模块 | 职责 | 唯一性约束 |
|---|---|---|
| `components/DocMetaBar.tsx` | 署名条：第几版 / 执行人 / 节点 / 模型 / 时间 | 无版本记录时明说「尚无版本记录」，**不显示第 0 版** |
| `components/RevisionPanel.tsx` | 版本列表 / 正文 / 采用 / 导出 | 状态用「文字 + 颜色」双编码（当前 / 历史 / 待决） |
| `components/LockBanner.tsx` | 需求占用条（谁 / 何时 / 哪台机器 + 重试 + 管理员强制释放） | 同一屏只允许一条；文案**只用后端 `lock_message` 给的句子** |
| `lib/lockView.ts` | 占用条「显不显示 / 显示什么」的唯一判据 | 显式 409 优先于轮询；自己占着不提示自己 |
| `hooks/useRequirementLock.ts` | 选中需求期间低频轮询占用（15s），管理员强制释放 | 不做乐观更新；采集失败保留上一次结果 |
| `lib/sse.ts` | 两类 409 分流 | `requirement_locked` → 停手上报；`stage_running` → 改订阅续看 |

**两类 409 必须分开处置**（本轮修掉的语义混用）：后端 `POST /api/stage/run/{stage}` 的 409 现在带
`detail.code`：

- `requirement_locked`：需求被**别人的执行**占着，本机没有可订阅的会话。旧实现把它当「本机已在跑」，
  前端于是去 `GET /stream` → 404 静默返回 → 表现为「点了运行什么也没发生」。
- `stage_running`：本机同一 (需求, 阶段, 系统) 在跑 → 前端按原逻辑改订阅续看，行为不变。

### 13.5 验证

- 后端：**1335 passed / 1 skipped**（新增 `test_requirement_lock` 9 例、`test_doc_meta` 8 例、`test_agent_result` +5 例、`test_lock_409` 3 例）；仍只有 2 个既有失败（`config/providers.yaml:134` 明文 key，未动）。
- 前端：`tsc -b` 干净；**493 passed / 69 文件**；`npm run build` 通过。
- **真实 SurrealDB 自检 17/17**：抢锁 / 二次抢锁回报持有者 / 不能替别人续租 / 不能释放别人的锁 / 已释放可重抢 / 强制释放写审计 / r1 为 current / 同内容 `unchanged` / 新内容 → r2 且指针移动 / 旧 current 降级 / `conflict` 不移动指针 / 按版本号取回正文 / 按系统独立成链 / 超长 rid 仍受控。

### 13.6 本轮踩到的真问题（值得记住）

1. **CAS 条件写死 `status='active'` 会让已释放的锁永久占位**。`acquire_requirement_lock` 的更新条件原为
   `WHERE status='active' AND holder_task_id=$old`，于是 `released` / `expired` 的记录再也抢不到——
   表现为「一个早就结束的任务把需求锁死到管理员来释放」。改为 `status = $old_status`（读到的那个状态），并留回归用例 `test_released_lock_can_be_taken_over`。
2. **JS 的 `split(sep, limit)` 里 `limit` 是数组最大长度**。`"users:alice".split(":", 1)[1]` 恒为 `undefined`
   （Python 习惯的坑），署名条的 `shortId` 因此直接崩溃。改用 `indexOf` + `slice`。
3. **`text-[10px]` 会被 `designTokens.test.ts` 拦下**。字号白名单只有 11/12/13…；新组件一律 ≥11px。
4. **`RecordID` 不能直接 JSON 序列化**（上轮已记）：快照与版本链的返回值都要过 `jsonable()`。
5. **同一事实的文案有四处出口就会漂移**：单机通道原本说「当前在 本机」、Agent 通道说「尚未被节点认领」，
   描述的是同一把锁。已收敛到 `stage_run_manager.lock_message`（`_lock_message` 只做委托）。

### 13.7 明确的边界（仍未做）

| 项 | 现状 | 影响 |
|---|---|---|
| 前端切换到任务通道 | 前端仍走进程内 SSE（`/api/stage/run/{stage}`） | 单机与多人共享**都**能用（锁已共用）；但执行仍在服务端进程内 |
| 事件增量订阅 | `GET /api/agent/tasks/{id}/events?after_seq=` 已就绪，前端未接 | 节点执行的实时正文尚不可见，只能等结果落库后刷新 |
| 冲突的可视化处理 | `conflicts[]` 已返回、`conflict` 版本在列表里可见 | 尚无「以我的版本为准 / 以服务端版本为准」的一键取舍（当前走「采用历史版本」） |
| 变更摘要 | `diff_summary` 只算行数与章节增删 | 不做语义级摘要（不调 LLM，避免「编造改动」） |

---

## 14. 执行器口径修正（2026-11-19 第三轮：trae 信任检查 + dsh 产出质量）

用户反馈两件事：① dsh 执行质量比自研差（同一个局域网模型）；② trae 报
`Reading additional input from stdin... / Not inside a trusted directory and --skip-git-repo-check was not specified.`。
两者都不是模型问题，而是**适配层口径不对**。

### 14.1 trae：临时目录被 Codex 信任检查硬拦

- **根因**：traecli 是 Codex 系，`exec` 要求 cwd 在可信目录（git 仓库）或显式传 `--skip-git-repo-check`。
  forge 文档阶段 cwd 是 `tempfile.mkdtemp(prefix="forge_shell_")`、multi_doc 是 scratch 目录，
  **都不是 git 仓库** → 每个文档/设计阶段必撞。
- **修复**：`--skip-git-repo-check` 放进 trae 执行器描述符的 `extra_args`（不是 `executors.yaml`）——
  根因是 forge 的 cwd 策略，所有机器一致；写机器级配置则换台机器又犯。
- **stdin 提示**：`create_subprocess_exec` 不传 stdin 时子进程继承后端 stdin，traecli 检测到
  "有 stdin 但非 tty" 就打印提示并等输入 → 卡住。四个执行器 prompt 全走参数，统一显式 `stdin=DEVNULL`。
- yaml 里那条 `extra_args: ["--skip-git-repo-check"]` 示例注释同步更新为「已内置，勿重复加」。

### 14.2 dsh：正文提取与上下文预算两处口径错

**① 正文提取（首要）**
- 原状：`output_mode="text"` + `clean_text_mode=True`，runners_shell 把 **stdout 每一行都收进草稿**；
  且 `elif doc_mode and not clean_text_mode` 使 dsh 整个绕过「只取最终交付物」逻辑。
  harness 的中间轮 text / 推理片段全混进产出。
- 查证：dsh 官方 README 明确 `--json` 按行事件流 = session / status / text / thinking / tool_call /
  final；**final.text 是无损最终答案**，且不 lim 长。实测事件形状确认。
- 修复：dsh 描述符改 `extra_args=("--json",)` + `output_mode="stream-json"`。复用现有
  `parse_stream_event`：`final` 事件 → 正文；text/thinking/tool_call → 过程事件，不进草稿。
  命令顺序实测正确：`dsh --profile headless --patch <path> --json <prompt>`。

**② 上下文固定开销（真 bug）**
- 发现 `content_service.skills_budget` / `repo_budget` 用写死的 `CLI_FIXED_OVERHEAD_TOKENS`（17k），
  **完全没读执行器描述符的 `fixed_overhead_tokens`**——就算给 dsh 描述符改了小开销，预算仍按
  Claude 的 17k 扣，技能正文与仓库素材被压到下限。同一个模型，dsh 拿到的上下文明显更少。
- 修复：`repo_budget` / `skills_budget` 增可选参数 `cli_overhead`，薄转发层 `stage_content` 只透传不加
  逻辑；runners_shell 四处调用点传 `ex.fixed_overhead_tokens`。dsh 描述符单独标定
  `fixed_overhead_tokens=6000`（无工具 schema，仅 harness persona + 系统提示；约 Claude 的 1/3）。
- 三处仍是单一判据源：开销值只在 `cli_executors.py` 描述符定义一次，预算服务只是消费方。

### 14.3 验证

- 后端 **1340 passed / 1 skipped**（新增 5 例：trae skip-git、dsh --json、dsh overhead < Claude、
  两处预算按执行器 overhead 生效）；仍只有 2 个既有失败（`providers.yaml:134` 明文 key，未动）。
- 前端 `tsc -b` 干净、493 passed / 69 文件（本轮未改前端，仅回归确认）。
- 命令参数顺序真实拼装验证：dsh `--patch` < `--json` < prompt；trae `-c` < `--skip-git-repo-check` < prompt。

### 14.4 仍需你操作

- **重启 8011**：执行器描述符与 runner 改动不热载（`run_forge.py reload=False`）。
- dsh 的 `--json` 与网关 patch 叠加后，建议实跑一个 doc 阶段确认 final.text 落地干净。
- native 模式（未开 use_gateway）的 dsh 仍由自身 profile 决定模型；本轮只修口径，不碰模型路由。

---

## 15. 网关默认开启（2026-11-19 第四轮）

### 15.1 变更

`use_gateway` 的默认值从 **false 反转为 true**：支持网关的执行器（codebuddy / trae / dsh）
在 `config/executors.yaml` **不写这个字段时默认走 forge 的 LiteLLM 代理**，模型统一取
`providers.yaml`。claude 恒走代理不变（不依赖这个开关）。

- **动机**：native 模式下各 CLI 用自带账号 / 自带模型，与局域网模型不一致——正是 dsh
  「同一个模型却质量差」抱怨的来源之一。统一出口后，新机器开箱即用，不必逐台记得写
  `use_gateway: true`。
- **逃生口**：仅显式假值（`false` / `0` / `no` / `off`，含布尔 False）关闭，给「已登录且
  要用自己账号」留退路。未配置 / 空值 / 未知值一律按默认开启。
- **唯一判定口仍是 `uses_gateway()`**（`requires_proxy or gateway_enabled()`）——本轮只改
  `gateway_enabled()` 的默认值，没有新增第二处判据。

### 15.2 改动面

| 层 | 文件 | 改动 |
|---|---|---|
| 判定 | `cli_executors.py:gateway_enabled()` | `raw is None → True`；显式假值集合才关；字符串真值仍兼容 |
| 配置 | `config/executors.yaml` | 删掉三处冗余 `use_gateway: true`，注释改「默认 true / 显式 false 为逃生口」 |
| 注入 | `runners/common.py:_build_cli_env` | 注释：native + 走网关是默认，显式 false 才不注入 |
| 模型清单 | `executor_models.py` | 网关提示文案去掉「已开启 use_gateway」字样 |
| 前端 | `api.ts` / `StageCard.tsx` / `CliModelSelect.tsx` | 注释同步默认反转；**逻辑未动**（后端返回 `gateway_enabled` 变 true，前端判断自然跟随） |
| 测试 | `test_executor_gateway.py` | `gateway_off` 改显式 false；新增默认开启 + 假值集合用例 |
| 测试隔离 | `test_cli_executors.py` / `test_executor_models.py` | autouse fixture 从 `lambda: {}` 改为「三者显式 false」，否则 native 路径被测成网关路径 |

### 15.3 验证

- 后端 **1342 passed / 1 skipped**（新增 2 例）；仍只有 2 个既有失败（`providers.yaml:134` 明文 key，未动）。
- 前端 `tsc -b` 干净、**493 passed / 69 文件**（本轮仅改注释，回归确认）。

### 15.4 操作提示

- 重启 8011 后生效（`gateway_enabled()` 读的是配置缓存，且新默认值在代码里）。
- 若某台机器需要回到 CLI 自带账号，在该执行器 override 下显式写 `use_gateway: false`。

---

## 16. 三个 CLI 执行器接入思考过程（2026-11-19 第五轮）

用户要求：trae / codebuddy / dsh 执行时把**模型思考过程**接入前端思考面板。

### 16.1 链路与根因

全链路本来是通的：runner yield `{"type":"thought"}` → orchestrator 转发（`stage_orchestrator.py:617/642/666`）→ SSE `data:` → 前端 `onThought` → `streamThought` → `ThoughtPanel`。断点在**解析器拿不到思考事件**：

| 执行器 | 旧状态 | 根因 |
|---|---|---|
| dsh | 思考全部丢失 | `--json` 把推理投影成**顶层** `{"type":"thinking","text":...}`，而 `parse_stream_event._content_blocks` 只从 `message.content`/`content`/`output[].content` 取块——取不到顶层事件 |
| codebuddy | 嵌套 thinking 能认，顶层 reasoning 丢 | 同上；网关默认开后模型是 Qwen3 / DeepSeek-R1 等推理模型，顶层思考更常见 |
| trae | 只有「过程日志伪装成 thought」 | 旧用 `--output-last-message`：`stdout` 每行以 `src=cli_stdout` 当 thought 流出，**模型真正的 reasoning 根本没采集**（Codex 系推理不在 stdout） |

### 16.2 改动

| 层 | 文件 | 改动 |
|---|---|---|
| 解析器 | `cli_parsers.py` | 新增 `_thinking_text()`（兼容 text/thinking/reasoning_content/reasoning/content 字段名）；`parse_stream_event` 加 **1.4 Codex JSONL 分支**（`item.completed` 的 reasoning→thought、agent_message→正文、command_execution 忽略，`turn.completed`→usage）与 **1.5 顶层思考分支**；嵌套 thinking block 也改用 `_thinking_text` |
| trae 描述符 | `cli_executors.py` | `output_mode: last-message-file → stream-json`，`extra_args` 加 `--json`（保留 `--skip-git-repo-check`），去掉 `final_file_flag`；note 同步 |
| 通用 runner | `runners_shell.py` | `output_mode` 保留 `last-message-file` 通用分支（未来其他 CLI 可能用），只更新注释：trae 已不用该模式；env_kind 注释补「默认走网关」 |

**关键口径**：`src` 区分两类 thought——`thinking`（模型推理）只作过程展示，`assistant_text`（中间轮文本）在 doc_mode 下会被兜底累加进草稿正文。新增的思考事件一律标 `src=thinking`，**永不进正文、不污染 `content_hash`**。

**traecli 事件形状**（查证 codex-rs 协议 + traecli 二进制 + 官方文档确认）：`{"type":"item.completed","item":{"type":"reasoning","text":"..."}}` 是推理，`agent_message` 是正文，`turn.completed` 带 usage。本机 traecli 未登录，端到端用 stub 验证。

### 16.3 验证

- 后端 **1347 passed / 1 skipped**（新增 5 例：顶层 thinking 四形状参数化、Codex reasoning/agent_message/命令/usage、dsh+trae+codebuddy 三个端到端 thought 分流）；仍只有 2 个既有失败（`providers.yaml:134` 明文 key，未动）。
- 前端 `tsc -b` 干净、**493 passed / 69 文件**（本轮前端仅改一处 mock 数据 + 注释，回归确认）。
- 真实命令/事件验证：dsh `--json` 顶层 thinking 字段（`block.type=reasoning → type:thinking,text` 见其 json-stream 源码）；traecli `--json` 为 codex-rs 标准 JSONL。

### 16.4 操作提示

- 重启 8011 后生效（描述符与解析器改动不热载）。
- 思考面板只在「本次运行归属阶段」显示；切阶段/切需求会清空。模型是否真的产出 reasoning 取决于上游供应商（推理模型有、普通模型可能没有）——没有思考事件时面板为空是正常现象，不是故障。

---

## 17. 实施记录（2026-11-22 第六轮：M4 配置服务端化）

M4 只做 §5.1 的角色部分（模板/流程本就在 DB；`providers.yaml` 走「只下发元数据」起步策略，
密钥不上行）。目标是把「配置分叉且不报错」这条静默失效关掉。

### 17.1 事实源搬家

| 项 | 之前 | 之后 |
|---|---|---|
| 人格正文 / `label` / `allowed_tools` | `config/agents.yaml`（磁盘文件） | `roles` 表（`roles:<id>`） |
| `agents.yaml` | 运行时事实源 | **首启种子 + 导出产物**（`seed_if_empty` / `export_yaml`） |
| 状态模板 / 自定义阶段 / 覆盖 | 已在 DB | 不变 |
| `sdlc.yaml` 的 `stage_catalog` | 文件 | 不变（结构字段由 git 管，与「模板只管内容」边界一致） |

`roles` 记录字段：`role_id / label / system_prompt / allowed_tools / version / builtin /
created_at / updated_at / updated_by`。写入用 `UPSERT $rid CONTENT $data` 一句话完成新建与更新
（避免「先查再决定 CREATE/UPDATE」之间被另一个写者插进来），字段走闭集白名单。

新增 `config_snapshots:<version>`：`config_version` 只回答「是不是同一版」，回答不了
「那一版长什么样」。要能重放某次产出就得留当时的角色人格与模板正文。**同 version 只认
第一次写入**（覆盖写只会在哈希碰撞或口径被改时静默抹掉历史证据）。

### 17.2 谁读库、谁不读（本轮最容易写错的一处）

- **控制面**：`StageOrchestrator.sync_roles()` 是唯一装载入口。启动时 `seed=True`
  （表空则播种），每次角色写库后再调一次。
- **执行节点**：`StageOrchestrator(roles=...)` 传了角色即冻结，`sync_roles()` 变成空操作，
  执行期**一次都不读库**（B3：节点没有 DB 凭据）。角色随快照下发，空字典按「未下发」处理
  → 节点回落本地 `agents.yaml` 并告警（冻结到空注册表会让所有角色变空人格裸跑，比回落更糟）。
- **装载失败不换空**：沿用当前内存副本（构造时来自种子文件）。换成空 = 把全系统变成
  「无系统消息裸跑」，比用旧人格更危险。

`LLMClient.reload_agents()`（重读文件）已删除，改为 `apply_roles(dict)` **整体替换**。
保留文件重载会让「编辑器里刚保存的人格被一次运行悄悄回退」——因为库里才是新的那份。

### 17.3 `config_version` 的口径修正

- `agents.yaml` 移出指纹文件清单（它已不是事实源；把文件算进指纹会让一次无关导出
  改变版本号，而真正的人格改动反而漏算）。角色改为按**正文**入指纹，不是按 `version`
  ——同一个 version 在两个环境里可能是两份不同正文（有人直接改库）。
- **建任务时不再计算 `config_version`**。此前 `api_create_task` 用 4 个参数算了一份
  （漏掉 roles）并写进任务，而快照端点优先采用任务上的值 —— 结果是「改了人格，
  `config_version` 一模一样」，事后完全无法区分两次产出。现在只在取快照时算一次，
  再回写到任务上冻结（重取必得同版）。
- 同一件事只该有一处计算：这一处是 `agent_snapshot.build_snapshot`。

### 17.4 删除角色必须拦引用（三个来源）

`LLMClient._system_prompt()` 取不到角色时返回空串，角色就变成「无系统消息裸跑」：
模型照跑、产出照存，只是不再守任何人格约束。这类失效没有异常、没有日志，只能靠
删除前的引用检查兜住：

1. `sdlc.yaml` 内置阶段 `roles`；
2. `stage_templates` 的 `roles` / `phase_roles`（模板覆盖，优先级高于阶段定义）；
3. 需求级自定义阶段 `roles` / `phase_roles`。

只查第 1 个是最容易犯的错——模板与自定义阶段都改了引用，删除照样放行。
命中即 409，文案里带上引用来源（`模板:plan` / `自定义:cs1`）。

### 17.5 改动面

| 层 | 文件 |
|---|---|
| 存储 | 新增 `store/db_roles.py`（`RolesRepoMixin`）；`db_core` 建两张表；`forge_db` 组合根 10 仓储 |
| 服务 | 重写 `role_service.py`（播种 / 注册表 / 引用统计 / 版本 / 导出；删掉 60 行 YAML 文本块替换逻辑） |
| 运行时 | `llm_client.apply_roles`、`stage_orchestrator.__init__(roles=)` + `sync_roles()` + `role_ids()` |
| 快照 | `agent_snapshot`：`roles` 入快照、`config_snapshot_record()`、指纹口径修正 |
| 通道 | `forge_agent/runner` 注入 `roles`；`api/agent` 落 `config_snapshots`、建任务不算版本 |
| 端点 | `api/roles`：列表 / 改人格 / 改工具白名单 / 新增 / 删除 / 导出；`api/stage_templates` 角色校验改用 `orchestrator.role_ids()`（与运行时同源，不再读文件） |
| 启动 | `server.py` lifespan：`sync_roles(seed=True)`（必须在校验阶段角色之前） |
| 前端 | `RoleAdminDialog`：文案改「写服务端角色库」、展示版本号；`RoleInfo` 增 `version/updated_at/updated_by` |

### 17.6 验证

- 后端 **1566 passed / 1 skipped**（新增 60 例：存储 SQL 契约 28、服务与端点 39、
  运行时接管 7、快照角色与留档 4；另改写 11 例原「写回 agents.yaml」用例为 DB 语义）。
  仍只有 2 个既有失败（`config/providers.yaml:134` 明文 key，未动）。
- 前端 `tsc -b` 干净、**499 passed / 70 文件**。
- **真实链路自检**（SurrealDB 8001 + 后端 8011 + 节点令牌）：空表播种 11 个角色 →
  `GET /api/roles` 带 `version` → 改人格 `v1→v2`（同值再存 `changed=false` 且版本不虚增）→
  删除被引用角色 **409**（文案带 `design`）→ 导出 YAML 可被 `yaml.safe_load` 读回 →
  登记节点 / 建任务 / 认领 / 取快照：快照带 11 个角色与库里的 v2 正文 →
  `config_snapshots` 落 `d6d93b81dc2bf32d` → 再改人格 `v2→v3` → 新快照 `cf2ba4b6cbf952e8`
  **版本确实变了** → 重取同一任务快照仍是 `cf2ba4b6…`（冻结生效）→ 任务上 `config_version`
  与留档一致。验证用的需求 / 节点 / 人格改动已全部还原。

### 17.7 踩到的真问题（值得记住）

1. **「已同步过」≠「不许再同步」**。第一版把「来源是快照」和「已经装载过」合成一个
   `_roles_frozen` 标志，并被 `sync_roles` 置位 —— 结果管理员改完人格，后续同步全部空转，
   界面上「保存成功、版本 +1」，运行时还是旧人格。拆成 `_roles_from_snapshot`（构造时定死）
   后修复；`test_roles_runtime.test_control_plane_resync_picks_up_later_changes` 守住。
2. **写端点授权门禁是 AST 静态扫描**。把 `_require_admin(request)` 藏进 `_actor(request)`
   辅助函数会被判「缺守卫」。这不是门禁太笨，而是它刻意不允许「间接授权」——已内联到
   每个写端点函数体。
3. **测试编排器必须带 `llm`**。`conftest.make_orchestrator` 用 `__new__` 绕过构造，原本
   没有 `llm`，`role_ids()` 一调就 AttributeError（表现为 7 个模板用例全红）。补了
   `RolesOnlyLLM`（只带角色表、不发请求）。「免 LLM」不等于「少一个不变式」。
4. **`jsonable` 只对快照整体做一次**。角色注册表进快照时不需要单独处理 RecordID，
   但它在 `snapshot` 里，仍要走同一个出口——别在局部再 json 一遍（会出现两份口径）。

### 17.8 明确的边界（仍未做）

| 项 | 现状 | 影响 |
|---|---|---|
| `providers.yaml` / `executors.yaml` 服务端化 | 元数据下发**已完成**（§18）；密钥集中与 `executors.yaml` 未做 | 节点已不读 `providers.yaml` 的模型字段；`api_key` 与 CLI 路径仍是本机配置 |
| 前端角色管理的新增 / 删除 / 工具白名单入口 | 端点已就绪，界面只做了「改人格 + 看版本」 | 新增 / 删除角色目前只能用 API |
| 前端运行入口切任务通道 | 未做 | 单机仍是进程内执行——**B1 的隔离在默认部署下并未真正生效** |
| 节点侧 3 类任务（`review_collect` / `ledger_recheck` / `reference_refresh`） | 未接 | 这三类仍要求服务端能访问代码库 |
| `run_forge --role=control` | 未做 | 服务端仍挂载需要本地文件的端点 |

---

## 18. 实施记录（2026-11-22 第七轮：供应商元数据下发，§5.3 起步策略）

§5.3 给了两条路：「只下发元数据」与「服务端做统一网关」。这轮走前者——
后者的前置条件（代理加 `master_key` + 虚拟密钥）没做，直接集中密钥等于把
开放模式暴露出去。

### 18.1 下发什么、不下发什么

| 字段 | 下发 | 理由 |
|---|---|---|
| `model_aliases` / `default_model` / `models` | ✅ | 决定「`chat` 落到哪个模型」，两边必须一致 |
| `provider_url` / `litellm_provider` | ✅ | 决定请求被转发到哪个真实后端 |
| `context_limit` / `max_tokens` / `max_output_tokens` / `timeout` | ✅ | 预算算错会截断产出或超时，属配置不属部署 |
| `label` / `category` / `type` | ✅ | 纯展示与协议类别 |
| `api_key` | ❌ | 密钥不上行、也不下发（§5.3 起步策略）；各节点用自己的 `.env` |
| `base_url` / `proxy_url` / `route` | ❌ | 「本机怎么找到网关」的部署级寻址。下发给远端节点，只会让它把自己的 localhost 当网关 |
| `executors.yaml` 的 `bin` | ❌ | 机器级路径（本来就是节点本地） |

白名单而非黑名单（`llm_client.PROVIDER_METADATA_FIELDS`）：黑名单的失效方式是
「新增一个字段 → 忘了加进排除列表 → 静默泄露」，白名单只会漏功能，不会漏密钥。

### 18.2 节点接管的三个判断

1. **密钥保留、路由覆盖**。`apply_provider_metadata()` 只写白名单字段，本机
   `api_key` / `proxy_url` 原样不动；覆盖后立刻跑一次 `audit_provider_credentials()`，
   让「元数据来了但本机没配密钥」变成启动期告警，而不是运行到一半 401。
2. **本机没这家要补齐，不能忽略**。补齐成 `api_key=""` 的条目并告警：静默跳过等于
   「服务端说用 A，节点找不到就悄悄换成别的」——正是要消灭的那类静默分叉。
3. **任务显式选的供应商优先**。`StageOrchestrator(provider=…)` 表达的是「用户当场选的」，
   不能被「服务端默认」冲掉；但该供应商必须真实存在于下发清单里，否则只留一个指向
   不存在条目的 `default`，会在离原因很远的第一次调用处炸。

### 18.3 `config_version` 再进一个维度

供应商元数据入指纹（`compute_config_version(..., providers=)`）。理由同角色：
「换了个模型」和「换了个模板」一样会改变产出，必须能从版本号上分辨。哈希的是
**下发的那份元数据**（无密钥），所以本机密钥轮换不会让版本号漂移——这点有测试守着
（`test_config_version_ignores_provider_secrets`）。

⚠️ 副作用：本轮上线后 `config_version` 会与历史记录全部不同（指纹输入多了一维）。
这是口径修正而不是配置变更，历史记录仍在 `config_snapshots` 里可查（旧记录
`providers` 为 `null`）。

### 18.4 改动面

| 层 | 文件 |
|---|---|
| LLM 层 | `llm_client`：`PROVIDER_METADATA_FIELDS`、`provider_metadata()`、`apply_provider_metadata()` |
| 快照 | `agent_snapshot`：`build_snapshot(providers=)`、`config_snapshot_record` 带 `providers`、指纹新维度 |
| 通道 | `api/agent`：取快照时注入 `orchestrator.llm.provider_metadata()`（失败不阻断） |
| 编排 | `stage_orchestrator.__init__(providers=)`：装载 + 保留任务指定的 provider |
| 节点 | `forge_agent/runner`：`providers=snapshot.get("providers")`，未下发时告警并回落本地 |

### 18.5 验证

- 后端 **1576 passed / 1 skipped**（新增 10 例：元数据出/入 7 + 快照与指纹 3），
  仍只有 2 个既有失败（`config/providers.yaml:134` 明文 key，未动）。
- **真实链路**（8001 + 8011 + 节点令牌）：建需求 → 登记节点 → 建任务 → 认领 →
  取快照：`providers` 带 4 家（ollama / claude_litellm / deepseek / vllm）、
  `ollama.model_aliases.chat = qwen3:14b`、`default_provider = vllm`；
  整份快照里 **`api_key` / `proxy_url` / `sk-` 一个都不出现**；
  `config_version = f7514c5e6a15e758`，`config_snapshots` 留档带完整元数据。
- **节点接管语义**（进程内，喂真实快照 + 一份「停在旧清单」的本地 providers.yaml）：
  `chat` 从 `stale-model` 纠正为 `qwen3:14b`、本机 `api_key` 保留、缺失的三家按元数据
  补齐并逐条告警、默认供应商以服务端为准。
- 验证用的需求 / 节点 / 任务锁已全部清理，需求列表归零。

### 18.6 仍未做

| 项 | 现状 | 影响 |
|---|---|---|
| 服务端统一网关（密钥集中） | 未做 | 每台节点要自己配 key；缺 key 会在 audit 里告警 |
| `providers.yaml` 入库 | 未做 | 事实源仍是「服务端文件 + 内存热载」；节点侧已改读下发，故不构成分叉 |
| 前端展示「本次用的是哪版元数据」 | 未做 | 只能从 `config_snapshots` 查 |
| 前端新增/删除角色、前端切任务通道、节点侧 3 类任务、`--role=control` | 未做 | 同 §17.8 |

### 18.7 顺手清掉的一笔旧账：`vllm.api_key` 明文

`config/providers.yaml` 里 vllm 那条 `api_key` 一直被写成 `sk-` 字面量（更早排障时写进去的），
而它上面三行注释写的是「密钥只经环境变量注入，**不得写字面量**」——注释和代码自相矛盾，
`test_config_security` 因此长期有 2 例红着。

**没有「顺手换成 `${FORGE_LLM_KEY}`」**：两把 key 指纹不同（`d8839d1b50a8` vs `e2186dbdb1bb`，
长度 35 vs 9），换过去等于悄悄改掉 vllm 走的密钥。做的是**等价搬运**：

- 值原样搬进 `.env`（`VLLM_API_KEY=…`，`.gitignore` 已忽略）；
- `providers.yaml` 改成 `api_key: "${VLLM_API_KEY}"`，注释同步改名；
- `.env.example` 声明该变量并注明「与 `FORGE_LLM_KEY` 不是同一把」。

验证：改后 `LLMClient` 解析出的 key sha 仍是 `d8839d1b50a8`（值没变），`has_api_key=true`；
`test_config_security` **9/9 通过**，全量 **1578 passed / 0 failed** —— 项目第一次全绿。

---

## 19. 实施记录（2026-11-23 第八轮：`--role=control`，B1 的最后一块）

§12.3 与 §17.8 都记着同一件事：**服务端仍挂载需要本地文件的端点，靠「没人调用」而非
「不可达」保证安全**。那不是边界，是约定。这轮把它变成机制。

### 19.1 不做「按 router 挂载/不挂载」，做「按端点判据拦截」

第一直觉是 `control` 模式下少 `include_router` 几个。这条路有两个问题：

1. **router 粒度过粗**。`ledger` router 里既有「读库查台账」（控制面该有），也有
   「重建/重判」（要读本机源码）；`requirements` router 里既有需求 CRUD，也有
   `build-sandbox` 与 `review-scope`。整块摘掉会连带砍掉控制面必须的能力。
2. **不挂载 = 404**。排查时「是不是版本不对/路由改名了」会先冒出来；而真实原因是
   「这台机器不执行」。错误码本身就该携带这个信息。

所以改成**规则表 + 中间件**：路由照常注册，请求进来先过 `forge/plane.py` 的判据。

### 19.2 三个刻意的选择

| 选择 | 理由 |
|---|---|
| 规则是「必须碰本机」的**白名单式清单**，不按 router 一把抓 | 白名单的失效方式是「漏登记某项 → 该端点仍可用」，能用测试兜；黑名单的失效方式是「新端点默认放行 → 静默可用」，兜不住 |
| 拦截放在**鉴权之后** | 未登录访执行面端点仍是 401。否则 501/404 的差异会变成免鉴权的「这台机器有哪些能力」探测面 |
| 返回 **501 + 顶层 `code: requires_execution_plane`**，`detail` 是字符串 | 404 把排查引向版本；501 直接说「这个实例不做这件事，去执行节点」。`detail` 刻意不用 409 那种结构化对象——前端有几条 `new Error(body.detail)` 的路径会把对象渲染成 `[object Object]`；机器判定走顶层 `code`，文案给人看 |

非法角色值（如 `FORGE_ROLE=executor`）**启动即抛错**，不静默回落 `standalone`——
「运维以为关掉了执行面、实际照常可用」是最坏的失效方式。

### 19.3 端点归属

| 归属执行面 | 判据 |
|---|---|
| `/api/stage/run/{stage}`、`/group/run`、`/cancel`、`/cancel/all`、`/fanout`、`/status`、`/status/all`、`/stream` | 起本机 CLI 子进程；`status`/`stream` 读的也是本机 `run_manager` 内存态 |
| `POST /api/stage/review/collect`、`GET /api/requirements/{id}/review-scope` | 按绑定采集本机 git 的 commit/diff |
| `/api/requirements/{id}/build-sandbox`（含 `apply` / `discard`） | worktree 副本在本机磁盘 |
| `POST /api/requirements/{id}/references/{ref}/refresh` | 本机出网抓取（SSRF 保护也在本机） |
| `POST /api/requirements/{id}/interaction-ledger/{rebuild,rejudge}` | 接口存在性核验要读本机源码 |
| `/api/executors*`、`/api/providers*`、`/api/litellm-config`、`/api/litellm-status` | 本机 bin 路径 / 本机 `providers.yaml` 与密钥 / 本机投影文件与代理进程 |

**仍留在控制面的**（易误判，故列出）：`stage/confirm`、`stage/reject`、`stage/draft`、
`stage/output`、`stage/pending/confirm`、`stages/{stage}/re-reflect`、`review-scope/confirm`、
`interaction-ledger/ingest`、`interaction/merge`、`/api/agent/*` 全部、`/api/roles`、
`/api/pipeline`、`/api/config`。

> `re-reflect` 仍留控制面：它只需要产出正文（在库里）+ 一次 LLM 调用，不碰本机文件。
> 这与 §3.2 B1「判据只在执行面算」尚有距离（反思结论本质是判据），但把「判据搬家」
> 与「能力可达性」混在一轮做，会让回归面失控。本轮只解决后者。

### 19.4 改动面

| 层 | 文件 | 内容 |
|---|---|---|
| 判据 | `forge/plane.py`（新增） | `EXECUTION_ONLY_RULES` 规则表、`resolve_role()`（非法值抛错）、`execution_block_reason()`、`blocked_payload()` |
| 服务端 | `forge/server.py` | 模块级 `ROLE = resolve_role()`（fail fast）、`/health` 返回 `role`、`_auth_guard` 末尾加闸门 |
| 启动 | `run_forge.py` | `--role` / `--port` 参数；`--role` 写 `FORGE_ROLE` 环境变量（命令行优先于 `.env`） |
| 配置 | `.env.example` | 登记 `FORGE_ROLE` 并注明「非法值启动即失败」 |
| 文档 | `README.md` §4 / §4.3 | 启动示例、变量表、多机部署说明与当前限制 |
| 测试 | `tests/test_plane_role.py`（新增 71 例） | 角色解析 / 28 条必拦路径 / 20 条必放路径 / 10 条规则与真实路由对账 / 端点级 501 与 401 优先级 |

### 19.5 验证

- `tests/test_plane_role.py`：**71 passed**。
- 后端全量：**1649 passed / 1 skipped / 0 failed**（1578 + 71，仍全绿）。
- 规则与真实路由**双向对账**：每条规则必须命中至少一条已注册路由（防打错字静默失效）；
  `MUST_BLOCK` 清单逐条断言被拦（防新增执行面端点漏登记）；`MUST_ALLOW` 清单逐条断言
  不被拦（防误伤控制面）。
- 真实链路：`FORGE_ROLE=control` 启动 → `/health` 返回 `role: control`；未登录访问
  `POST /api/stage/run/x` 得 401（鉴权优先），带 token 得 501 且 `code=requires_execution_plane`；
  `GET /api/stages`、`GET /api/roles` 照常 200。

### 19.6 仍未做

| 项 | 影响 |
|---|---|
| 前端按 `/health.role` 隐藏执行面入口 | control 模式下点「运行」会看到 501 文案，不会静默失败，但入口仍然可见 |
| 节点侧 3 类任务（`review_collect` / `ledger_recheck` / `reference_refresh`） | 纯控制面 + 远端节点形态下这三类不可用（端点是 501，节点也没有对应任务类型） |
| `providers.yaml` 入库 / 密钥集中（§5.3 目标态） | 控制面看不到供应商配置属预期；但「多机共用一个模型清单」仍需各自维护文件 |
| 判据搬家（B1 完全体） | `confirm` / `re-reflect` 仍在本机算判据；本轮只保证「不能执行」的端点不可达 |

---

## 20. 实施记录（2026-11-23 第九轮：providers 入库与密钥集中）

§18 走的是 §5.3 的「只下发元数据」起步策略，本轮补上目标态的另一半：**服务端事实源入库** +
**密钥集中到统一网关**。硬前提是默认行为不破坏现有单机部署（开放模式、
`FORGE_PROXY_URL=http://127.0.0.1:4000/v1`、节点各自配 key），故严格模式用显式开关启用。

### 20.1 事实源搬家：三种视图严格分离

`providers.yaml` 与 `agents.yaml` 同款降级为**首启种子 + 导出产物**，运行时事实源是
`providers:<name>`（配套 `provider_settings:default_provider` 存全局默认）。不能删种子：
首启表空时 `LLMClient` 同步构造仍需它起步，否则 `LLMClient._load_providers()` 直接抛错。

最容易写错的是「谁拿哪份数据」。本轮明确三份，互不混用：

| 视图 | 产出 | 密钥形态 | 给谁 |
|---|---|---|---|
| `provider_service.config_view()` | 库记录的闭集白名单投影 | `api_key` 仍是 `${VAR}` 引用字面量（**无明文**） | LiteLLM 投影 / YAML 导出 / API 写后同步 |
| `provider_service.load_registry()` | `llm_client.normalize_provider()` 的运行时结构 | `api_key` 已由 `env_expand` 插值成真实值，含派生 `base_url`/`route` | 仅 `LLMClient.apply_providers()`，**只活在内库内存** |
| `LLMClient.provider_metadata()` | `PROVIDER_METADATA_FIELDS` 白名单 | 根本没有 `api_key` 字段 | 随快照下发节点、入 `config_version` 指纹 |

第 2 份之所以不复用 `LLMClient._load_providers()`，是因为它读种子文件；种子与库若各归一化
一次，重启时路由会静默漂移。故把归一化收口为模块级 `llm_client.normalize_provider()`，
两条装载路径共用同一个实现。

`api_key` 落库前有两道拦截：服务层 `provider_service._check_key_ref()` 与仓储层
`db_providers.save_provider()`。API 传明文直接 400；仓储层独立守一道，绕过服务层也写不进明文。

### 20.2 运行时热更新（LLMClient 保持同步构造）

与 §17 角色同款：构造时同步读种子起步，DB 就绪后由 `server.py` lifespan
`seed_if_empty → load_registry → llm.apply_providers() → sync_runtime_config(providers_view=...)`。
**没有把 LLMClient 改成 async**（会牵动全项目调用点）。

- `LLMClient.apply_roles()` 旁边新增 `apply_providers(providers, default_provider)` 整体替换；
  空注册表按「未下发」跳过（沿用当前内存），避免整机无供应商。
- 删掉 `LLMClient.update_provider/add_provider/delete_provider/reload_providers` 四个方法
  及 yaml 块内替换逻辑（约 300 行）——写路径已收口到服务层，保留文件重载会让库里的改动
  被一次运行悄悄回退（§17.2 的同款理由）。
- 三个写端点改成「写库 → `apply_providers()` → `sync_runtime_config(providers_view=...)`」；
  投影源不再是 `providers.yaml`。新增 `POST /api/providers/export` 作为显式导出入口。
- `run_litellm.py` 独立进程不能连库：若 `.tmp/litellm_config.generated.yaml` 已存在则**直接加载，
  不从种子 yaml 重新生成覆盖**（否则启动一次代理就把库里的改动冲掉）；只在文件不存在时
  兜底生成一次。`write_runtime_config()` 的幂等纪律不变（硬约束 16）。

### 20.3 密钥集中：默认开放 + 显式开关严格模式

| 模式 | 开关 | 代理配置 | 节点侧 |
|---|---|---|---|
| 开放（默认） | `FORGE_PROXY_MASTER_KEY` 为空 | `dangerously_permit_weak_or_unset_master_key: true`、`allow_requests_on_base_url: true`、`allow_client_side_credentials` 保持原值 | 各节点 `.env` 配 `FORGE_LLM_KEY` / `VLLM_API_KEY`，行为与历史完全一致 |
| 严格 | `FORGE_PROXY_MASTER_KEY` 非空 | 不写 master_key（只经 `LITELLM_MASTER_KEY` 进程变量注入）；关闭 `allow_client_side_credentials` 与 `allow_requests_on_base_url`，堵住绕过 `/v1` 别名鉴权的口子 | 节点配 `FORGE_PROXY_API_KEY`（服务端签发的虚拟密钥），不再配上游 key；`llm_client` 的 `proxy_auth` 每次现读该变量，轮换无需重启 |

节点侧改的是原 `run_agent_stream()` / `list_models()` 里恒为空的 `proxy_auth`：未设新变量时
仍为空串，不发 `Authorization` 头，单机部署零变化。

虚拟密钥签发/轮换入口：`scripts/manage_proxy_keys.py issue|rotate|list`，直接调 LiteLLM
`/key/generate`、`/key/delete`、`/key/list`；master_key 只从环境变量读取，不写死字面量，
`--out-file` 写权限 600，签发时用 `--models` 限定可用模型。迁移步骤写进 README §8.1 与 SECURITY.md。

### 20.4 改动面

| 层 | 文件 | 内容 |
|---|---|---|
| 存储 | 新增 `store/db_providers.py` | 闭集白名单 / `UPSERT $rid CONTENT $data` / name 与 api_key 双重校验 / 配套 settings |
| 存储 | `store/db_core.py`、`store/forge_db.py` | 注册 `providers` + `provider_settings` 两张表；组合根加 `ProvidersRepoMixin` |
| 服务 | 新增 `provider_service.py` | 播种 / 三视图 / 管理列表 / 写入 / 默认切换 / 删除引用拦截 / 导出 |
| 运行时 | `llm_client.py` | 模块级 `normalize_provider` 共用；`apply_providers()`；删四个写 yaml 的 method；`proxy_auth` 读网关密钥 |
| 投影 | `litellm_config_builder.py`、`proxy_runtime_service.py` | `providers_view` 无密钥投影源 + 不传时种子兜底；两种模式 `general_settings` |
| 启动 | `server.py` lifespan | 播种 → 热替换 → 首次投影（都在 `ensure_schema()` 之后） |
| 端点 | `api/providers.py` | 三写端点改库 + 热替换 + view 投影；新增导出端点；明文 key 400 |
| 独立进程 | `run_litellm.py` | 已有投影文件直接加载不覆盖；按开关注入 `LITELLM_MASTER_KEY` |
| 运维 | 新增 `scripts/manage_proxy_keys.py` | 虚拟密钥签发 / 轮换 / 列表入口 |
| 配置文档 | `.env.example`、`README.md` §8.1、`SECURITY.md` | 两种模式、迁移步骤、密钥治理边界 |
| 测试 | 新增 `test_db_providers.py` / `test_provider_service.py` / `test_provider_gateway.py`；改写 `test_provider_window_config.py` | 入库 / 播种 / 三视图 / 删除拦截 / 投影幂等 / 两种模式 / 密钥不外泄 |

### 20.5 原测试调整逐条说明（事实源搬家，语义等价，未删安全断言）

只有 `tests/test_provider_window_config.py` 必须调整：它原本直接调
`LLMClient.update_provider/add_provider` 断言**写回 yaml 文本**，而这些写方法已删除
（写路径收口到服务层）。逐条映射：

| 原用例 | 为什么改 | 新断言（语义等价） |
|---|---|---|
| `test_update_window_writes_plain_int` | 断言对象从 `LLMClient` 写文件变成服务层写库 | 库中预算是 `int`（不是字符串）+ 导出 yaml 仍是裸整数 + 重新 `load_registry` 读得到 |
| `test_update_window_zero_clears_field` | 同上 | 0 写 `None`（未配置），重新装载读不到预算 |
| `test_update_window_none_keeps_existing` | 同上 | 只改 label 不动预算 |
| `test_add_provider_with_window` / `test_add_provider_rejects_nonpositive_window` | 新增入口从 LLM 方法换到 `provider_service.add_provider` | 预算读写与非正数拒绝语义不变 |
| `test_update_max_output_tokens_*` / `test_update_self_budget_leaves_exec_output_intact` | 同上 | 执行器输出上限与自研 `max_tokens` 互不干扰，语义不变 |
| `test_list_providers_exposes_window` | 列表入口换到 `provider_service.list_providers` | 预算可见；**额外**断言不回显 `api_key` |

其余指定测试**未改一行**：`test_config_security.py`（白名单与 `sk-` 扫描继续守护 yaml）、
`test_provider_metadata.py`（下发白名单与本机 key 保留）、`test_proxy_runtime_service.py`
（投影幂等，新参数向后兼容）、`test_litellm_config_builder.py`（无 `providers_view` 时走种子
兜底，路由规则不变）、`test_agent_snapshot.py`（指纹仍只哈希下发元数据）。其中
`test_config_version_ignores_provider_secrets` 继续证明密钥轮换不漂移版本号。

### 20.6 验证

- 相关测试：**96 passed**（4 个新增/改写文件 + 5 个原有指定文件一起跑）。
- 后端全量（`./.venv/bin/python -m pytest --basetemp=/tmp/forge-providers -q`）：
  **1696 collected / 1695 passed / 1 skipped / 0 failed**。
- 前端本轮未改动（无 `.tsx` / `.ts` / `sse.ts` / `useStageActions.ts` 变更），按约定不跑 `tsc/vitest`。
- 新增测试覆盖：record id 白名单与 `UPSERT`/参数绑定（21 例）、播种与引用字面量落库、
  三视图隔离（投影视图无真实 key / 运行时视图才插值 / 下发白名单无 key）、导出可读回且无明文、
  删除拦默认与三来源引用、投影 view 与 yaml 等价、幂等与文件权限 600、
  开放/严格两种 `general_settings`、master_key 不落配置、`apply_providers` 整体替换与空表保护。

### 20.7 仍未做

| 项 | 现状 | 影响 |
|---|---|---|
| 前端「LLM 配置」页对明文 key 的提示 | API 传明文直接 400，但页面仍允许输入并会收到 400 | 需把输入框文案改成「填 `${VAR}` 引用，真实值在服务端 .env」 |
| 供应商管理新增/删除/导出入口的 UI | 端点已就绪（`POST/DELETE /api/providers`、`POST /api/providers/export`） | 前端暂未接，目前只能走 API |
| 默认供应商切换的 API | 服务层有 `set_default_provider()`，未暴露端点 | 切换默认仍需 API/直接改库 |
| `executors.yaml` 服务端化 | 未做 | `bin` 路径属机器级配置，按 §5.3 留节点本地 |
| 虚拟密钥自动分发到节点 | 只提供签发脚本 + 节点手工配 `FORGE_PROXY_API_KEY` | 大规模节点需接部署系统自动分发 |
| 判据搬家（B1 完全体）、节点侧 3 类任务、前端按 `/health.role` 隐藏入口 | 同 §19.6 | 本轮未涉及 |

---

## 21. 实施记录（2026-11-23 第十轮：前三项落地 + 判据搬家的前置依赖判定）

### 21.1 本轮完成

承接 §19.6 / §20.7 的下轮候选，本轮交付三项（均已全量回归 + 同步开源基线）：

| 项 | 落地内容 | 验证 |
|---|---|---|
| 前端按 `/health.role` 收敛执行面入口 | `lib/plane.tsx` 的 `PlaneProvider` / `usePlane`；App 顶部全局 banner；StageCard 运行/取消、AppHeader LLM 配置、useProviders 执行器清单、台账重建/重判、引用刷新、流程组运行等入口在 control 模式下隐藏或禁用；运行类 hook 加执行面前置守卫 | 前端 507 passed（新增 8 例） |
| 节点侧三类任务 | `forge_agent/runner.py` 接入 `review_collect` / `ledger_recheck` / `reference_refresh`；`RemoteForgeDB` 写缓冲扩 reviewer/review-scope/runs 之外的结果段；`agent_result.py` 落 `task_results` 与引用快照；`api/agent.py` 建任务类型校验放开 | 后端新增 `test_agent_local_tasks.py` |
| providers 入库与密钥集中 | 见 §20（事实源入库、三视图分离、默认开放 + 显式严格模式网关、虚拟密钥脚本） | 后端 1695 passed |

开源基线本轮按白名单同步 55 个文件，并补齐历轮遗漏（`db_roles.py` / `agent_event_view.py` / 角色与快照测试 / `forge_agent/` 目录首次纳入——`pyproject.toml` 与 README 早已声明该 CLI）。配置种子文件 `config/providers.yaml`、`config/executors.yaml` 保持基线脱敏版本，不同步草稿的本机值；测试 mock 中的真实内网 IP 改为占位域名 `gateway.internal.example`。基线：后端 1694 passed / 2 skipped，前端 507 passed，0 failed。

### 21.2 判据搬家（B1 完全体）：本轮判定为「未满足前置依赖，不实施」

用户要求「全做」，但经代码级核查，判据搬家**不能安全落地**。记录理由，避免下一轮重复踩坑。

**目标态（§3.3）**：服务端 `confirm` 只校验状态转移合法性，门禁结论取执行面上报的 `gate_results`；无结论则 UI 显示「环境未验证」，不渲染成可确认。

**现状核查（三条事实）**：

1. 执行面 `GateService.check_gate()`（`forge/gate_service.py:137-174`）**只算一条门禁**：同系统上游阶段是否 `confirmed`（`input_doc_types` 全部 confirmed 即 ok）。
2. 控制面 `confirm` 走的是 `GateService.confirm_stage()`（`:326-470`），算的是**完整 7 类门禁**：上游待确认事项、research 交互格式、台账闭环/时序、构建后契约回归、章节契约、反思过期/未达标、以及本阶段自身待确认。其中「构建后契约回归」读本机 worktree（`check_contract_regression` → `compare_contracts` + `sandbox_path`）、台账代码核验读本地源码——正是 B1 定义的「只能执行面」判据。
3. 链路已具备的部分：节点 runner 执行完会调 `check_gate()` 并把结论上报 `gate_results`（`forge_agent/runner.py:221-233`、`forge/agent_result.py:316-329`），服务端有只读端点 `GET /api/agent/gate-results`（`forge/api/agent.py:517-530`）。**但前端尚未读取该端点**，且上报结论只有第 1 条门禁的覆盖范围。

**结论**：若本轮把 `confirm` 改为「只读 gate_results 结论、移除服务端判据」，等于让第 2–7 类门禁全部失效——用户会在台账未闭环、契约回归失败、反思未达标时仍能确认，这是门禁安全回退，不是架构演进。若只做前端三态展示而服务端仍算判据，则「绿灯」只代表 1/7 门禁通过，用户会被误导为全部通过，违反「不编数 / 可见性必须与门禁同源」两条硬约束。

**前置依赖（按顺序，留给后续轮次）**：

| 步骤 | 内容 | 说明 |
|---|---|---|
| P1 | 把 `confirm_stage` 的完整门禁集实现到执行面 `check_gate()`（或其扩展 `check_gate_full()`） | 必须在节点侧能取得等价输入：台账条目/绑定随快照下发、契约回归读节点 worktree、反思状态随快照下发。**这是主体工作量** |
| P2 | 节点执行完上报**完整**门禁结论（含 blockers 明细 + 评估时间 + 节点 + config_version），`gate_results` 结构相应扩展 | 现有 `save_gate_result` 只存 passed/blockers/node，需评估是否够用 |
| P3 | 前端读 `gate-results` 落地三态，且仅在 P1/P2 完成后才把 passed 渲染为「可确认」 | 在此之前渲染绿灯即误导 |
| P4 | `confirm` 端点移除服务端门禁计算，只留状态转移合法性校验（重复确认 / stale / 跨态跳转） | 15 个 confirm 门禁测试文件需重写为「结论消费」语义；同步更新硬约束 9 的「可见性同源」口径 |

**保持不变**：本轮 `confirm` _endpoint 与 `gate_service` 判据代码一行未改，15 个门禁测试继续守护现有语义。这是刻意选择——宁可留着 B1 的一段距离，也不交付一个表面达标、实际漏判的确认门。

### 21.3 判据搬家的更好切入形态（给决策者）

若后续要启动 P1，建议不要直接改 `check_gate()`（它被运行门禁依赖，改动回归面大），而是新增 `check_gate_for_confirm()` 只服务于确认结论上报，与运行门禁解耦。这样 P1 可以独立测试、灰度，不影响现有运行链路。是否需要启动，请用户决策。

---

## 22. 实施记录（2026-11-23 第十一轮：判据搬家 P1/P2 落地，P4 决策点）

用户确认启动 P1。本轮完成前置依赖的前两步，P4 因产品行为决策暂停待批。

### 22.1 P1：判据内核抽取（已落地，零语义漂移）

`gate_service.py` 把 `confirm_stage` 的门禁计算段（7 类门禁 + 豁免 + build 门禁，原 344–528 行）
**原样**抽成 `evaluate_confirm_gate()`：返回 `{pending, stage, state, exemptions, regression_ack}`，
不含任何写操作。`confirm_stage` 改为调用它后继续写操作——服务端与节点共用同一份判据代码，
杜绝「搬出去后判据漂移」。

- `stage_gate.py` 加薄转发（同步更新 `test_architecture.py` 的 `THIN_FORWARDERS` 冻结集）。
- `tests/test_gate_evaluate_kernel.py`（6 例）锁定三件事：
  ① **等价性**——内核与 confirm_stage 对同一场景抛的 pending 逐项相等；
  ② **只读性**——调用内核前后阶段状态不变；
  ③ **豁免分工**——节点不传豁免保留反思门阻塞，服务端传理由放行。
- 门禁测试 142 passed 零漂移；全量 **1701 passed / 1 skipped**。

### 22.2 P2：节点上报完整门禁结论（已落地）

`forge_agent/runner.py` 在 stage_run 成功后调用 `evaluate_confirm_gate()`（节点不传豁免参数），
把 pending 转成结构化 `blockers`（含 `code` / `blocked_by` / `items` / `entries` /
`upstream_stage`），加 `scope="confirm"` 与运行前门禁区分，覆盖 `gate` 字段写入 `gate_results`。

- 失败/被拦的产出不重算门禁（无可确认产出），保留运行前结论。
- 门禁计算本身抛异常 → fail-safe 返回 None，不误伤执行结果（B5 同款纪律）。
- `save_gate_result` 的 `blockers: List[dict]` 本就能承载结构，**无需改 DDL / 签名**。
- 新增 3 例节点上报测试（pending→blockers 映射 / 全通过 / 异常降级）。

### 22.3 P4 暂停：需要产品行为决策

目标态（§3.3）是 confirm 端点只读 gate_results、移除服务端判据。但有三个未决问题，
贸然实施会改变现有行为，故暂停待批：

| 问题 | 现状 | 决策选项 |
|---|---|---|
| **无节点结论时怎么办** | 单机部署 / `confirm_without_run`（外部工具完成的 build）从来没有 gate_results | A) 有结论用结论、无结论回落服务端算（双轨，过渡态）；B) 无结论即拒绝确认并提示「环境未验证」（纯 B1，但破坏单机/外部完成路径） |
| **结论时效性** | 节点跑完上报的结论，在用户点确认前产出/台账可能已被改动（stale） | 需给 gate_results 加「输入指纹」（产出 hash + reflection + ledger 版本），confirm 时校验指纹，过期则要求重跑。否则用户拿到旧结论放行 |
| **豁免与状态转移归属** | exempt_reason / accept_regression 依赖用户输入，confirm 时才知道；git 合入 / state.confirm / stale 传导是服务端写操作 | 这些必须留服务端；confirm 消费结论后仍要做豁免处理 + 写操作，不能真的「只存结论」 |

**建议**：采用选项 A（双轨过渡）+ 输入指纹。即 confirm 优先用 gate_results，
无结论时回落服务端判据（保单机可用），有结论时校验指纹防过期；前端三态只在
「有结论且指纹有效」时显示绿灯。这样 B1 在集群形态生效，单机不回归。

是否按此推进 P4 / P3，请用户决策。

---

## 23. 实施记录（2026-11-23 第十二轮：B1 完全体 P4 + P3 落地）

用户选择「双轨过渡 + 输入指纹」（§22.3 选项 A）。P4 / P3 本轮全部落地并通过全量回归。

### 23.1 指纹与单一判据源

`gate_service.py` 新增两个纯函数，节点 / confirm / UI 三处共用同一套判据，杜绝口径漂移：
- `gate_input_fingerprint(states, config_version)`：对门禁依赖的全部 state 切片（产出 / status /
  reflection / stale / changed_files）+ config_version 做 canonical JSON 的 sha256（前 32 位）。
  sort_keys + 记录分隔符保证节点与服务端对同一份状态算出同一指纹。
- `gate_result_fresh(result, states)`：**结论是否仍有效**的唯一判据——scope=confirm、带指纹、
  指纹与当前状态一致；任一不满足或异常 → False（fail-closed，宁可回落服务端现算也不拿旧结论放行）。

`confirm.py` 的 `_validated_gate_pending()` 改用 `gate_result_fresh()`（消除重复校验）；
`agent.py` 的 `GET /api/agent/gate-results` 给每条结论附 `fresh` 字段，供前端三态使用。

### 23.2 P4：confirm 双轨消费结论（服务端判据仍在，作为回落）

- `gate_service.evaluate_confirm_gate()` 增加 `pending_override` 参数：提供则跳过服务端判据计算，
  直接进入豁免 + build 门禁 + 写操作；不提供则走原判据。`confirm_stage()` 同步透传。
- `db_agent.save_gate_result()` 增 `input_fingerprint` 字段（可选、向后兼容），
  `agent_result.py` 透传；新增 `get_gate_result(requirement_id, stage, codebase_id)` 精确读取。
- `api/confirm.py` 端点：确认前先调 `_validated_gate_pending()`——
  **有效结论** → 用其 pending 作 override（跳过服务端判据，B1 生效）；
  **无结论 / scope 不符 / 指纹失配 / 无指纹 / 读取异常** → override=None，回落服务端现算（单机不回归）。
- 豁免（exempt_reason / accept_regression）、git 合入、state.confirm、stale 传导仍留服务端——
  这些依赖用户输入或本机/DB 写权限，不是「结论」能替代的。
- 15 个门禁测试 + 8 例双轨测试（`tests/test_confirm_gate_dualtrack.py`）守护：
  有效消费 / 四类回落 / 指纹敏感性（产出 / reflection 变化即失配）/ override 跳过判据 / fresh 判据同源。

### 23.3 P3：前端三态（可见性，不改确认行为）

- `api.ts` 的 `GateResult` 加 `fresh`，新增 `getGateResults(requirementId)`。
- `App.tsx` 并行拉 gate-results（失败独立回落为空，不影响主链路），按 `${stage}|${codebase_id}` 索引传给 StageCard。
- `StageCard.tsx` 在确认按钮旁渲染门禁徽章，三态：
  无结论 / scope≠confirm → **不显示**（不编绿灯）；
  fresh && passed → 「节点门禁·通过」(ok)；
  fresh && 未通过 → 「节点门禁·N 项阻塞」(warn，title 列前 3 项)；
  指纹失配 → 「门禁结论已过期」(neutral)。
  状态带符号（✓/⚠/○）+ 文字，不只靠颜色。**不改变确认按钮禁用逻辑**——后端才是裁决者，
  前端只让静默的节点结论变可见（硬约束 4 / 9）。
- `StageCard.gateState.test.tsx` 5 例锁定三态 + 不显示场景。

### 23.4 效果与边界

B1 在集群形态（节点跑过、结论新鲜）生效：confirm 直接消费节点完整门禁结论，服务端不再重算 7 类门禁。
单机 / 外部工具完成（无节点结论）或结论过期时，自动回落服务端现算判据，**零行为回归**。
指纹失配时前端显示「已过期」而非绿灯，避免「绿灯但点击被 409 拦」的误导。

全量：草稿后端 1708+ passed / 1 skipped，前端 512 passed / 72 文件，均 0 failed。
