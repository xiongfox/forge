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
| 多供应商 LLM | `config/providers.yaml`：ollama / deepseek / qwen，OpenAI 兼容协议，环境变量插值密钥 |
| 阶段提示词可维护 | 看板内联 + 顶栏全局入口；自定义提示词保存 SurrealDB，运行即生效 |
| 多代码库绑定 | 需求可绑定多个代码库（git 地址 + 分支 + 可选本地路径）；Research / Plan 做现状分析，Build 对有本地路径的库直接改码 |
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
│   ├── providers.yaml       # LLM 供应商注册表（连接信息，密钥走环境变量插值）
│   └── agents.yaml          # 角色 system_prompt 注册表
├── forge/                       # Python 包（后端）
│   ├── server.py            # FastAPI 编配根（路由挂载，~253 行）
│   ├── api/                 # FastAPI 路由，按域拆分：
│   │                        #   requirements / stages / stage_run / confirm /
│   │                        #   review / ledger / providers / litellm_config /
│   │                        #   overrides / users
│   ├── stage_*.py           # 阶段产出/门禁/台账/反思（Mixin 组合进 StageOrchestrator）
│   ├── stage_orchestrator.py # 工作流编排器（有效管道/确认门/上下文构造/Build 工作区）
│   ├── stage_store.py       # ForgeDB + StageStateStore（SurrealDB 优先，本地文件兜底）
│   ├── llm_client.py        # 多供应商 OpenAI 兼容流式调用
│   └── litellm_config_builder.py # 由 providers.yaml 投影生成 LiteLLM 配置
├── webui/                   # React + Vite 三栏看板（前端，dev 5173 代理 /api → 8011）
├── tests/                   # pytest（内存桩，无需真实 SurrealDB）
├── run_forge.py             # 启动入口（默认端口 8011）
├── run_litellm.py           # LiteLLM 代理启动入口
├── requirements.txt         # 依赖清单（pip install -e ".[dev]"）
└── docker-compose.yml       # 容器化一键启动

> 注：`.venv/`（本地虚拟环境，`.gitignore` 排除，不入库）与可选单文件原型
> `web/board.html`（未纳入本仓库发布）均不在版本库中。
```

---

## 4. 运行方式

```bash
# 后端（默认 8011；SurrealDB 需在 ws://127.0.0.1:8001/rpc）
cd forge && source .venv/bin/activate
python run_forge.py

# 前端（开发模式，另开终端）
cd forge/webui && npm ci && npm run dev   # http://localhost:5173
```

环境变量：
- `FORGE_PORT`：后端端口（默认 `8011`）
- `SURREALDB_URL`：SurrealDB 连接地址（默认 `ws://127.0.0.1:8001/rpc`，namespace/database：test/test）
- `FORGE_LLM_PROVIDER`：全局默认 LLM 供应商（默认取 providers.yaml 的 `default_provider`）
- 云厂商密钥：`DEEPSEEK_API_KEY` / `DASHSCOPE_API_KEY`（providers.yaml 中以 `${VAR}` 插值引用）
- `FORGE_LLM_KEY`：上游 LLM 网关主密钥（providers.yaml 以 `${FORGE_LLM_KEY}` 引用；通过 `.env` 注入，详见 SECURITY.md）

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

---

## 5. 确认门数据模型（StageStateStore）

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

---

## 6. API 速览

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/pipeline` | 管道阶段定义（无需 requirement） |
| GET | `/api/stages?requirement_id=` | 六阶段总览（状态 / 是否可运行 / 验收标准 / stale） |
| POST | `/api/stage/run/{stage}?requirement_id=&provider=&model=` | 运行阶段（SSE 流式） |
| POST | `/api/stage/confirm/{stage}?requirement_id=` | 人工确认（draft 固化 confirmed，解锁下游） |
| POST | `/api/stage/reject/{stage}?requirement_id=` | 驳回（下游锁回） |
| GET | `/api/stage/output/{stage}?requirement_id=&which=` | 读取阶段产出（draft/confirmed） |
| PUT | `/api/stage/draft/{stage}?requirement_id=` | 人工编辑 draft 回写（下游标记 stale） |
| GET/PUT/DELETE | `/api/stage/prompt/{stage}[/{key}]` | 阶段提示词查询 / 自定义 / 恢复默认 |
| GET/POST | `/api/requirements` | 需求管理 |
| GET | `/api/requirements/summary` | 需求进度汇总（侧栏筛选用） |
| GET/POST/DELETE | `/api/requirements/{id}/codebases[/{cb_id}]` | 代码库绑定管理 |
| GET | `/api/providers`、`/api/providers/{name}/models` | LLM 供应商与模型清单 |

---

## 7. 演进路线（先跑通再优化）

1. **MVP**：六阶段管道 + 确认门 + 看板 UI（已完成）
2. 接入真实 LLM，跑通 Research→Plan→Design 全链路（已完成）；Build 需 Claude Code CLI + 本地代码库
3. 并行分支 / 阶段回退 / 多需求对比看板

---

## 8. 许可证与社区

- 开源协议：[MIT License](./LICENSE)
- 贡献指南：[CONTRIBUTING.md](./CONTRIBUTING.md)
- 安全策略：[SECURITY.md](./SECURITY.md)
- 法律声明：[NOTICE](./NOTICE)
- 行为准则：[CODE_OF_CONDUCT.md](./CODE_OF_CONDUCT.md)
- 变更记录：[CHANGELOG.md](./CHANGELOG.md)
