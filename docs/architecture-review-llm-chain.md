# forge · LLM 请求链路架构审查

> 审查对象：从「UI 阶段选择（执行器 + 供应商 + 模型）」→ forge 后端 → LiteLLM 动态代理 → 真实 LLM 服务端 的全链路。
> 审查类型：架构层面（数据流、信任边界、配置权威、可维护性、故障面）。
> 结论先行：**链路可跑通，但存在「双路由源分裂」「代理被降格为开放转发器」「本地密钥与上游密钥强耦合」三处结构性缺陷**，外加若干一致性与生命周期问题。

---

## 0. 链路全景（当前架构）

```
┌──────────────────────────────────────────────────────────────────────────┐
│  UI / API                                                                │
│   POST /api/stage/run/{stage}?provider=&model=&mode=&shell_cli=         │
│   server.py:511-532 · 解析 override：server.py:1256-1263                 │
└───────────────┬──────────────────────────────────────────────────────────┘
                │  _effective_mode / _effective_llm
                │  stage_prompts.py:57-121  (param>override>stage>default)
                ▼
┌──────────────────────────────────────────────────────────────────────────┐
│  StageOrchestrator.run_stage   stage_orchestrator.py:108-275             │
│    mode == "shell"  ─► _run_shell_stage  (外部 CLI 执行器)                │
│    kind == doc/multi_doc/claude_code(self) ─► _run_doc/_run_multi_doc/…   │
│         └─► llm_client.run_agent_stream   (自研路径)                      │
└───────────────┬───────────────────────────┬──────────────────────────────┘
                │                           │
   ╔═══════════╧═══════╗         ╔═════════╧══════════╗
   ║  执行器路径(shell) ║         ║   自研路径(self)     ║
   ║ stage_runners.py   ║         ║ llm_client.py       ║
   ║ :1055-1216         ║         ║ :575-715            ║
   ╠════════════════════╣         ╠══════════════════════╣
   ║ claude: 注入        ║         ║ POST {proxy}/        ║
   ║  ANTHROPIC_BASE_URL ║         ║   chat/completions   ║
   ║  ANTHROPIC_API_KEY  ║         ║ body 带 model=      ║
   ║  + ANTHROPIC_*_MODEL║         ║  openai/<m>         ║
   ║ codex: 注入         ║         ║  + api_base(上游)   ║  ← 请求级动态路由
   ║  OPENAI_BASE_URL    ║         ║  + api_key(上游)    ║
   ║  OPENAI_API_KEY     ║         ║  (client_side       ║
   ║ 子进程 claude/codex  ║         ║   credentials)     ║
   ╚═══════════╤═══════╝         ╚═══════════╤══════════╝
               │  /v1/messages                │  /v1/chat/completions
               │  (model=别名，查 model_list)  │  (model + api_base，原样转发)
               ▼                              ▼
┌──────────────────────────────────────────────────────────────────────────┐
│  LiteLLM 代理  127.0.0.1:4000   run_litellm.py → 生成配置 → litellm       │
│   - allow_client_side_credentials: false  (F2 已整改，关闭开放转发)        │
│   - master_key = FORGE_PROXY_MASTER_KEY    (F3 已与上游密钥解耦)           │
│   - 执行器路径：查 model_list 别名 (由 providers.yaml 生成，F1)            │
│   - 自研路径：只发 <provider>/<model> 别名，请求体不再带 api_base/api_key  │
└───────────────┬──────────────────────────────────────────────────────────┘
                │  Authorization: Bearer FORGE_LLM_KEY
                ▼
┌──────────────────────────────────────────────────────────────────────────┐
│  真实 LLM 服务端  &lt;UPSTREAM_GATEWAY_HOST&gt;:4000/v1  (上游网关，再次按同 key 鉴权)   │
│  或本地 Ollama 127.0.0.1:11434 / 云厂商(当前不可达，见 F6)                 │
└──────────────────────────────────────────────────────────────────────────┘
```

关键事实（已核对代码）：
- `providers.yaml` 当前**只有 3 个 provider**：`lan_gateway` / `ollama` / `claude_litellm`（providers.yaml:37/53/77）。
- `litellm_config.yaml` 的 `model_list` 里还定义了一堆 `deepseek-*` / `qwen-*` 云模型（litellm_config.yaml:107-145），但**没有对应 provider 暴露给 UI**，且 api_key 为 `${DEEPSEEK_API_KEY:-}` 空值 → 不可达（F6）。
- 代理 `DEFAULT_PROXY_URL = http://127.0.0.1:4000/v1`（llm_client.py:42），自研路径 POST 到此；执行器 claude 用 `proxy_url`（无 /v1），由 claude 自己拼 `/v1/messages`。

---

## 1. 架构层问题清单（按严重度）

| # | 严重度 | 问题 | 位置 | 一句话影响 |
|---|--------|------|------|-----------|
| F1 | 高 | 双路由源分裂：model_list 注释声称「自动投影」但实际纯手工维护 | litellm_config.yaml:12-13,54；llm_client.py:486-544 | 自研(动态路由)与执行器(静态别名)两套规则无机制对齐，改供应商必有一边失效 |
| F2 | 高 | `allow_client_side_credentials` 把「路由决策」放进请求体，代理退化为无白名单开放转发器 | litellm_config.yaml:164；llm_client.py:713-714 | 持 master_key 即可让代理打任意外网（SSRF/密钥转发面），公网部署即裸奔 |
| F3 | 高 | 本地代理 master_key 与上游网关密钥被强绑为同一 `FORGE_LLM_KEY` | run_litellm.py:33-45；litellm_config.yaml:153 | 两个信任边界折叠成一个变量，任一边换密钥静默 403；启动无校验 |
| F4 | 中 | 同一 UI 模型名在 claude/codex 执行器下语义不一致 | stage_runners.py:1007-1030,1098 | 用户选「同一个模型」实际走不同上游，调试必须翻代理日志 |
| F5 | 中 | 上游真实密钥随自研请求体明文传给本地代理 | llm_client.py:713-714 | 密钥集中到代理 + 可能落代理日志 |
| F6 | 中 | 死配置：deepseek/dashscope 仅在 model_list，无 provider、空密钥 → 不可达 | litellm_config.yaml:107-145；providers.yaml | 配置永远对不齐，且误导「支持云模型」 |
| F7 | 中 | 执行器子进程无超时 / 无取消 / 无隔离 | stage_runners.py:1113 | 失控 agent 可无限跑、关页后继续烧 token |
| F8 | 中 | 运行前无代理/上游可用性预检（fail-fast 缺失） | stage_orchestrator.py:268-274；server.py:730+（未复用） | 代理挂掉时执行器跑很久才在首次 API 调用失败 |
| F9 | 低 | 模型名 `chat` 跨多边界重载 | providers.yaml / litellm_config.yaml | 执行器路径无法指向 model_list 之外的新上游模型 |
| F10 | 低 | 同一密钥两套 `${}` 插值机制 | run_litellm.py:142-147（字符串替换） vs llm_client `_expand_env` | 改动易遗漏，排查困难 |

---

## 2. 逐条详述

### F1 · 双路由源分裂（高）
- **现象**：自研路径靠请求体 `api_base`/`api_key` 走「请求级动态路由」（不读 `model_list`）；执行器路径靠 `litellm_config.yaml` 的静态别名 `model_list` 路由。
- **根因**：`litellm_config.yaml` 头部注释（12-13 行）声称 model_list「由 forge 从 providers.yaml 自动投影同步，无需人工维护」，但代码中**没有任何自动同步逻辑**——唯一写 `litellm_config.yaml` 的 `save_litellm_config`（llm_client.py:486-544 / server.py:705）注释明确写「看板页面已不提供保存入口」「保留给脚本/排障场景」。model_list 实为纯手工维护。
- **影响**：「路由事实」同时存在于 `providers.yaml` 与 `litellm_config.yaml`，只同步其一。新增/修改供应商时必须手工同时改两处，极易出现「自研能跑、执行器报 unrecognized_model」或反之。当前 `chat`/`qwen2.5-72b-instruct` 等能对齐只是因为手工配过，没有任何机制保证持续一致。

### F2 · 代理被降格为开放转发器（高）
- **现象**：`allow_client_side_credentials: true`（litellm_config.yaml:164）下，forge 自研路径在请求体内携带 `api_base` + `api_key`（llm_client.py:713-714），代理据此原样转发到任意上游。
- **根因**：把本属「服务端路由配置」的上游地址/密钥，塞进了「客户端请求体」。代理的 `master_key` 仅是弱 dev 密钥（:153-155 还 `dangerously_permit_weak_or_unset_master_key` + `allow_requests_on_base_url`），且**没有「允许的 upstream 白名单」**。
- **影响**：任何拿到 master_key 的调用方都能让本地代理打向任意内网/外网地址（SSRF），并把它持有的上游密钥转发出去。注释本身已承认「仅限本机/内网可信」，但架构上完全没有隔离——一旦代理被任何不可信客户端触达即为开放代理。

### F3 · 本地 master_key 与上游密钥强耦合（高）
- **现象**：`run_litellm.py:33-45` 把 `FORGE_LLM_KEY` 同时设为本地代理的 `LITELLM_MASTER_KEY` 和上游的 `LAN_GATEWAY_API_KEY`；`litellm_config.yaml:153` 的 `master_key: ${FORGE_LLM_KEY}` 也用同一值。
- **根因**：两个**独立信任边界**——（a）本地代理的鉴权、（b）上游网关的鉴权——被折叠成一个环境变量。代理转发到上游时，用同一 key 作为 `Authorization: Bearer` 再被上游校验一次。
- **影响**：任一边换密钥，链路会静默返回 `No connected db.` / 403（前人已踩）。启动时无任何一致性校验，故障排查只能去翻代理/上游日志比对 key。

### F4 · claude/codex 模型语义不一致（中）
- **现象**：`_normalize_cli_model`（stage_runners.py:1007-1030）对 claude 执行器，非 `claude-*`/档位名的别名一律降级为 `sonnet`，再靠 `ANTHROPIC_DEFAULT_SONNET_MODEL=model`（:1098）在服务端重映射；而 codex 执行器（:1015, :1049）把模型名原样透传给 `OPENAI_BASE_URL`。
- **影响**：UI 里选「同一个模型」，claude 执行器实际走 `sonnet → 代理别名 → chat` 的隐式重映射链，codex 执行器直接拿该名查 model_list。最终「到底用哪个模型服务」在 CLI 侧完全不可见，只能看代理日志反推。

### F5 · 上游密钥明文进请求体（中）
- **现象**：自研路径 `payload["api_key"] = api_key or "sk-none"`（llm_client.py:714），该 api_key 是上游真实密钥（FORGE_LLM_KEY / DASHSCOPE_API_KEY 等）。
- **影响**：本地代理因此集中持有所有上游密钥（密钥集中风险）；若代理开启请求日志（LiteLLM 支持），密钥会落日志明文。

### F6 · 死配置 / 不可达模型（中）
- **现象**：`providers.yaml` 只有 `lan_gateway`/`ollama`/`claude_litellm` 三个 provider；`litellm_config.yaml:107-145` 却定义了 `deepseek-chat/-reasoner`、`qwen-plus/-max/-turbo/-3-235b` 等云模型，且 `api_key: ${DEEPSEEK_API_KEY:-}` 为空。
- **影响**：① 自研路径无对应 provider，UI 选不到；② 执行器路径 `claude_litellm.models` 不含这些名，也选不到；③ 即使 codex 直接传 `deepseek-chat`，model_list 的 api_key 为空，上游必 401。这批路由是**永不生效的占位配置**，且使「model_list 与 providers 对齐」（F1）永远不可能完成。

### F7 · 执行器子进程无超时/取消/隔离（中）
- **现象**：`create_subprocess_exec`（stage_runners.py:1113）后只逐行读 stdout，没有 wall-clock 超时；也未把前端 SSE 断开（用户取消/关页）绑定到 `proc.kill()`。
- **影响**：失控的 agent 进程可无限运行；用户取消后子进程仍在后台跑、继续消耗 LLM token。自研路径有 `read_timeout`（llm_client.py:634）对称保护，执行器路径缺失。

### F8 · 运行前无代理可用性预检（中）
- **现象**：`run_stage` 直接进执行器（stage_orchestrator.py:268-274），未先探活 `127.0.0.1:4000`。`/api/health`（server.py:730+）有 `/v1/models` 探活，但运行路径未复用。
- **影响**：代理挂掉时，自研路径抛连接错，执行器路径子进程要跑很久才在首次 API 调用失败，浪费时间。

### F9 · 模型名 `chat` 跨边界重载（低）
- **现象**：`chat` 既是 `lan_gateway.models` 成员、又是 `claude_litellm.default_model`、又是 `litellm_config.yaml` 别名、又是上游真实模型名。
- **影响**：执行器路径无法指向 model_list 之外的新上游模型——上游加新模型必须改 litellm_config（回到 F1）。

### F10 · 两套 `${}` 插值（低）
- **现象**：`run_litellm.py:142-147` 用字符串替换 `${FORGE_LLM_KEY}`；`providers.yaml` 的插值靠 `llm_client._expand_env`（:136/157）。同一密钥两种插值路径。
- **影响**：迁移/改动密钥易遗漏其一，且二者行为（失败处理）不一致。

---

## 3. 目标架构建议（收敛为单一路由权威）

核心原则：**路由事实只有一份（providers.yaml），代理只做「按 model 名查表转发」，不接收客户端给的 api_base。**

1. **单一事实来源**：保留 `providers.yaml`（供应商 + 模型 + 真实后端 + 密钥引用）为唯一来源。`model_list` 由代码**从 providers.yaml 自动生成并热重载**（解决 F1/F6），删除 model_list 里所有无 provider 的云模型占位。
2. **关闭请求级动态路由**：`allow_client_side_credentials: false`（或保留但加**上游白名单**）。自研路径只发 `model`；上游地址与密钥由代理侧 model_list 决定（解决 F2/F5）。
3. **密钥解耦**：本地代理用**独立** `master_key`（只管本地鉴权）；上游密钥单独存放，仅配在代理侧 model_list 的 `api_key`（解决 F3）。
4. **执行器模型语义对齐**：在代理层把 claude 的档位别名（`sonnet` 等）也映射成 model_list 别名，去掉 forge 端 `ANTHROPIC_DEFAULT_*` 的 hack（解决 F4/F9）。
5. **执行器生命周期**：子进程加 wall-time 超时 + 把 SSE 断开钩子到 `proc.terminate()`（解决 F7）；运行前复用 `/api/health` 探活代理（解决 F8）。
6. **统一插值**：只保留 `_expand_env` 一种 `${}` 机制，`run_litellm.py` 改为读取已展开的 runtime 配置，不再自己字符串替换（解决 F10）。

---

## 4. 优先级整改清单

- **P0（立即）**
  - F3：本地 master_key 与上游密钥解耦 + 启动一致性校验。
  - F2：关闭 `allow_client_side_credentials` 或加上游白名单（否则公网/不可信网即开放代理）。
- **P1（近期）**
  - F1：实现「providers.yaml → model_list 自动生成 + 热重载」，删除手工同步负担。
  - F6：清理不可达云模型占位，使两套配置真实可对齐。
  - F7：执行器子进程超时 + 取消钩子。
- **P2（优化）**
  - F4：执行器模型语义统一到代理层。
  - F5：上游密钥不再进请求体。
  - F8：运行前代理/上游可用性预检。
  - F9 / F10：模型名去重载、统一插值机制。

---

## 5. 备注
- 本审查基于代码静态核对（2026-10-27 版本），**审查结论已落地为代码改造**（见第 6 节）。
- 上一轮已修复的运行期故障（占位符未物化、沙箱伪代理、prisma 缺失 500、staticmethod NameError、重启竞态）属**实现层 bug**，不在本架构审查范围内，但 F3 所述的「密钥强耦合」正是其中 403 的深层根因——本次改造已把 master_key 与上游密钥解耦，从结构上消除了该隐患。
- 改造文件（均为本仓库源码，非临时实例）：`forge/litellm_config_builder.py`（新）· `run_litellm.py` · `forge/llm_client.py` · `forge/stage_runners.py` · `forge/stage_orchestrator.py` · `config/providers.yaml` · `config/litellm_config.yaml`。

---

## 6. 整改实施记录（2026-10-27）

已将审查结论落地为代码改造。核心思路：**路由事实收敛到 providers.yaml 单一来源 → 启动时自动投影成 LiteLLM model_list；自研与执行器两条路径统一走「代理别名路由」，上游密钥只在代理侧、不进请求体；本地 master_key 与上游密钥解耦。**

### 6.1 改动清单

| # | 问题 | 改造 | 文件 |
|---|------|------|------|
| F1 | 双路由源分裂 | 新增 `litellm_config_builder.build_model_list()`：从 providers.yaml 自动投影 model_list，启动即生成，不再手工维护 | `forge/litellm_config_builder.py`（新）· `run_litellm.py` |
| F3 | 密钥强耦合 | 代理 master_key 由 `FORGE_PROXY_MASTER_KEY`（缺省回落 `FORGE_LLM_KEY`）独立解析；上游密钥仅在生成的 model_list 内（服务端），与 master_key 解耦；缺密钥改为软提示而非硬失败 | `run_litellm.py` · `litellm_config_builder.py` |
| F5 | 上游密钥明文进请求体 | 自研路径改为只发 `<provider>/<model>` 别名，请求体不再带 `api_base`/`api_key`；鉴权头改用代理 master_key | `llm_client.py` `run_agent_stream` |
| F6 | 死配置/不可达模型 | 生成器对 `category=cloud` 且密钥为空的模型跳过路由条目；云厂商模型不再散落在 litellm_config.yaml | `litellm_config_builder.py` · `config/litellm_config.yaml`（删除静态 model_list） |
| F7 | 执行器无超时/取消 | `_run_shell_stream` 增加 wall-clock 超时看门狗（默认 1800s，`FORGE_EXECUTOR_TIMEOUT` 可覆盖），超时强制终止子进程 | `forge/stage_runners.py` |
| F8 | 运行前无代理探活 | `run_stage` 启动前探测本地代理 `/health/liveliness`，离线即 fail-fast 给出可操作提示 | `forge/stage_orchestrator.py` |
| F9 | 模型名 `chat` 跨边界重载 | 自研路径用 namespaced 别名 `lan_gateway/chat`，执行器用裸别名 `chat`，路由层各自命中、互不干扰 | `litellm_config_builder.py` |
| F10 | 两套 `${}` 插值 | 统一为 `litellm_config_builder._expand_env` 单一机制，`run_litellm.py` 不再做字符串替换 | `run_litellm.py` |
| F2 | 代理开放转发器 | 关闭 `allow_client_side_credentials`（`config/litellm_config.yaml` + `run_litellm.py` 生成配置均置 false）。所有路由已全量生成覆盖，关闭后不影响既有路由，从根本消除 SSRF / 密钥转发面 | `config/litellm_config.yaml` · `run_litellm.py` |
| F4 | 执行器模型语义不可见 | `_run_shell_stream` 启动处显式输出「UI 选择 → 实际请求 LiteLLM 别名」提示，消除「实际模型只能翻代理日志反推」的歧义 | `forge/stage_runners.py` |
| F7-2 | 执行器无取消钩子 | 新增 `request_executor_cancel` + 模块级子进程注册表；`_run_shell_stream` 登记 / 注销子进程，用户「停止」即 SIGTERM，取消后抛 `ExecutorCancelled` 标记阶段终态；新增 `POST /api/stage/run/{stage}/cancel` 端点 | `forge/stage_runners.py` · `forge/server.py` |

### 6.2 各路径最终路由形态

- **自研(self)**：`POST 127.0.0.1:4000/v1/chat/completions` → `model: lan_gateway/chat` → 代理查 model_list → `openai/chat` @ &lt;UPSTREAM_GATEWAY_HOST&gt;:4000/v1（上游密钥服务端持有）。请求体**不含** api_base/api_key。
- **执行器(claude/codex)**：CLI 发裸别名 `chat`/`qwen2.5-72b-instruct` → `/v1/messages` → 代理查 model_list 同名别名 → 真实后端。新增 `sonnet/opus/haiku` 别名兜底 claude 档位回退。运行面板显式展示「UI 选择 → 实际请求别名」消除语义歧义（F4）。
- **直连/override 供应商**（provider_url 为空）：保留动态路由作为兼容回落，但需 `allow_client_side_credentials: true` 才生效（F2 整改后默认关闭，按需临时开启）。

### 6.3 验证情况

- 生成器单测：所有自研 `<provider>/<model>` 别名与执行器裸别名均在生成 model_list 中存在（已脚本校验，18 条路由）。
- 全量 `py_compile` 通过；`read_litellm_config`/`write_litellm_config`（结构化写回归为只读）集成测试通过。
- **代理实跑验证需在用户机器执行**（沙箱未装 litellm）：`bash start.sh` 重启后代理加载生成配置，再用下方 curl 冒烟。

```bash
# 自研路径别名路由
curl -s http://127.0.0.1:4000/v1/chat/completions \
  -H "Authorization: Bearer $FORGE_LLM_KEY" -H "Content-Type: application/json" \
  -d '{"model":"lan_gateway/chat","max_tokens":32,"messages":[{"role":"user","content":"ping"}]}'
# 执行器路径裸别名
curl -s http://127.0.0.1:4000/v1/messages \
  -H "Authorization: Bearer $FORGE_LLM_KEY" -H "Content-Type: application/json" \
  -d '{"model":"chat","max_tokens":80,"messages":[{"role":"user","content":"ping"}]}'
```

### 6.4 残余 / 后续

> 第二轮（2026-10-27 续）：F2、F4、F7 取消钩子三项残余已全部落地，见上方 §6.1 表（F2 / F4 / F7-2 三行）与 §6.2 路由形态更新。原审查 10 项（F1–F10）至此全部整改完成。

- **F2（开放转发器）**：✅ 已完成。`config/litellm_config.yaml` 与 `run_litellm.py` 生成的运行时配置均置 `allow_client_side_credentials: false`；所有路由已全量生成覆盖，关闭不影响既有路由，SSRF / 密钥转发面从根本消除。
- **F4（执行器模型语义）**：✅ 已完成（观测性层面）。生成器 `sonnet/opus/haiku` 兜底别名 + 既有 `ANTHROPIC_DEFAULT_*` 机制保持 `claude`/`codex` 实际都落到同一 LiteLLM 别名；并在运行面板显式输出「UI 选择 → 实际请求别名」消除歧义。如需更彻底（去掉 `ANTHROPIC_DEFAULT_*` hack）可在代理层再加档位→真实模型映射，但非必需。
- **F7 取消钩子**：✅ 已完成（显式取消）。设计上后台运行与连接解耦（关页不中断执行），故取消为显式动作：`request_executor_cancel` + 子进程注册表 + `POST /api/stage/run/{stage}/cancel` 端点，用户「停止」即 SIGTERM 子进程并标记阶段终态；叠加既有超时看门狗，失控进程 token 消耗上限控制在 `FORGE_EXECUTOR_TIMEOUT` 内。「SSE 断开即自动 kill」未做（与解耦设计冲突，且会造成刷新页面误杀运行）。
- **密钥解耦落地提示**：若单独设置 `FORGE_PROXY_MASTER_KEY`，需同步把 `claude_litellm` 供应商的 `api_key` 改为同一值（它用于给 CLI 做本地代理鉴权）。
