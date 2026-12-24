# forge · 代码交互图（Code Interaction Graph）方案

> 2026-12-05 · 目标：把 forge 对「跨系统交互（REST / RPC / MQ）」的理解，从**事后正则核对**升级为**事前可查的图 + 事后可举证的边**。
> 本文只给架构、数据模型、接口约定与落地路径，不给完整实现代码。

---

## 0. 结论先行

1. **瓶颈不在「解析 Java」，在「把两侧接起来」。** 现有 `ledger/endpoints.py` 已经能认 Spring 注解、能判角色（client/controller/producer/consumer）、能做双侧准核；它缺的是**符号级消解**（常量拼接、配置占位、接口→实现、Feign name→注册中心服务名）、**跨跳传播**（A→B→C）、**载荷字段**（消息体 DTO 对不上）。
2. **推荐的骨架是「tree-sitter 做语法层 + 自建 resolver + 本地不可变快照 + SurrealDB 存关系」，不要拿 Joern / CodeQL / Kythe 当主干。** 它们给你「程序事实库」，不给你「服务语义」；而 forge 真正稀缺的是后者（服务名映射、topic 跨仓配对、契约字段 diff）。
3. **CodeGraph 类工具（`colbymchenry/codegraph`、`codegraph-ai/CodeGraph`、`code-graph-rag`）的正确用法是「给模型用的探索工具」，不是「给平台用的判定依据」。** 借它的 MCP/CLI 提效 research 阶段读码，但别把它的单仓符号图接进门槛判据——那会引入第二套 ID、第二套缓存失效、第二套「查不到≠不存在」的口径。
4. **图的权限必须是「能证真，不能单独证假」。** 这与 `endpoints.py` 现有纪律一致（`ready` / `unindexed` 三态、`verdict=None` 不判）；任何「图里没有 → 判杜撰」的用法都会把动态路由、AOP、配置驱动的网关打成幻觉，直接违反「宁可不判，不可误杀」。
5. **索引构建必须落在执行面。** 读本机源码、起解析进程，按 `plane.py:EXECUTION_ONLY_RULES`（`forge/plane.py:74`，台账 rebuild 已在 86 行登记）属于执行面能力；控制面只读快照。

> **修订（同日追问后）**：§9 给出更贴合 forge 的**方案 B**——不建图，只建「稀疏边表 + 权威数据源（IDL / 字节码 / 运行态 / 源码兜底）」。**结论以 §9 为准**；§1–§8 是方案 A（全量交互图），保留作对照与远期扩展。

---

## 1. 现状盘点：forge 已经有四层「代码理解」，各管一段

| 能力 | 实现 | 判据 | 回答的问题 | 明确不回答 |
|---|---|---|---|---|
| 文件/行号存在性 | `ledger/evidence.py` | 路径可解析 + 该行有符号 | 「这个引用是真的吗」 | 符号之间的调用关系 |
| 接口存在性 + 双侧角色 | `ledger/endpoints.py`（`_CodeIndex` L73、`_build_index` L198、`verify_bilateral` L377） | Spring 映射注解 + 字面量 + 类声明 + 角色正则 | 「这条契约的两侧在代码里各就各位吗」 | 端点拼接、载荷字段、间接链路 |
| 反向漏写反查 | `ledger/discover.py`（`_scan_rest` L121、`_resolve_bound_system` L246） | Feign 注解 / MQ 监听器 / 模板发送 | 「代码里有、台账没记的交互」 | 服务名≠仓库名、常量拼接、topic 只有一侧时的后续 |
| 可引用事实清单 | `forge/facts/`（`CodeFactsService` + `verify.py` 三态） | 已核过的 path:line:symbol 白名单 | 「下游能抄什么真引用」 | 结构关系、跨系统语义 |

四层合起来是一套**审计链**：模型自己读码 → 产出 → 平台反查是否编造。
缺的是**供给链**：先把代码结构建成可查询的事实，再喂给模型与门禁。

### 1.1 现有实现的上限（不是 bug，是形态决定的）

- `endpoints.py:_endpoint_paths`（L132）只取**字符串字面量**：`@PostMapping(API_PREFIX + "/pay")`、`@RequestMapping(path = "${api.base}/pay")` 一律取不到；取不到就落进 `_ready()` 的「该仓无同类形态」分支 → `verdict=None`，只能不判。
- 类级 `@RequestMapping` 只取第一个字面量作前缀（L150），多值映射 `{"/a","/b"}` 组合会丢。
- `discover.py:_resolve_bound_system`（L246）用 `binding_aliases` 归一化比对 Feign 的 `name`；`name` 与仓库名/别名不一致（Nacos 服务名 ≠ git 仓名，或一个仓暴露多个服务）就落不到唯一他系统 → 不报。
- 两侧**载荷**完全不看：跨系统线上事故的大头（字段改名、金额单位、时区、必填新增）在这套判据里没有位置。
- 无**跨跳**：A 调 B、B 调 C，`flow` 声明来自模型正文（`ledger/flow.py:parse_flow_declarations`），不是代码事实；`system_pair_coverage` 只看直接边。
- 无**时点**：缓存按 root 路径 + 600s TTL（`endpoints.py:68`、`discover.py:51`），回答不了「这条边在 base commit 成立吗 / 改完还成立吗」——影响分析做不了。

---

## 2. 目标形态：CIG 数据模型

### 2.1 节点

| 节点 | 关键字段 | 来源 |
|---|---|---|
| `System` | binding_id、显示名、别名集 | 绑定表 |
| `RepoSnapshot` | repo_id、commit、extractor_version、built_at | 构建产物 |
| `Module` | 构建模块（maven module / gradle project） | 构建文件 |
| `Type` / `Method` | fqname、签名、注解、可见性 | 语法层 |
| `Endpoint` | verb + 归一化路径（复用 `flow._path_key`） | 映射注解 |
| `RpcInterface` | 接口 fqname、方法、协议（Feign/Dubbo/gRPC） | 注解 + 引用 |
| `Topic` | 原始名、归一化键 | 注解 / 配置 / 模板调用 |
| `Route` | 网关路由（断言 + 目标服务 + 前缀剥离） | 网关配置（yml / DB） |
| `Payload` | DTO fqname、字段列表（名/类型/必填/序列化名） | 语法层 |

### 2.2 边（每条边都是一条「带证据的假设」）

```
EXPOSES        Method  → Endpoint        被调方视角：谁暴露了这个端点
CALLS_HTTP     Method  → Endpoint        调用方视角：Feign/RestTemplate/WebClient/HttpClient
PROVIDES_RPC   Impl    → RpcInterface    服务端实现
CALLS_RPC      Method  → RpcInterface    引用方（Feign/Dubbo/@Reference）
PUBLISHES      Method  → Topic
CONSUMES       Method  → Topic
ROUTES_TO      Route   → Endpoint        网关/Ingress 路由
CARRIES        Endpoint|Topic → Payload   载荷契约
SERVICE_NAME   System  → service name     注册中心名 ↔ 绑定系统
IMPORTS/EXTENDS/IMPLEMENTS               符号消解用（不进契约视图）
```

**边的必备字段**（缺一不可，否则这条边不能参与判定）：

| 字段 | 取值 | 用途 |
|---|---|---|
| `evidence[]` | `{file, line, commit, extractor, extractor_version}` | 门禁/台账「证据」列直接抄；审计可回溯 |
| `confidence` | `exact` / `derived` / `heuristic` / `runtime` | 决定它能干什么（见 2.3） |
| `side` | `caller` / `callee` / `both` | 双侧准核的最小单位 |
| `state` | `resolved` / `dangling` / `unreadable` | dangling = 对端不在绑定库（可能外部系统）；unreadable = 没索引/没 clone |
| `attrs` | verb、path、topic、method、prefix… | 比对与展示 |

### 2.3 权限矩阵（关键：图能做什么、不能做什么）

| 判据 | 允许的 confidence | 说明 |
|---|---|---|
| 判「存在」（`verdict=True`） | exact / derived / runtime | 有证据就能证真；runtime 边还能盖住配置驱动路由 |
| 判「不存在」（`verdict=False`） | **仅 exact，且该 repo 全部 indexed** | 与现有 `_ready` + `unindexed` 纪律一致；heuristic 边永不能支撑否定 |
| 准入 `bilateral` | 两侧各至少一条 exact/derived，且 `System` 不同 | 保持 `admit_iface` 的语义，只是证据升级到 file:line |
| 载荷契约（字段 diff） | derived | 只报「发现分歧」，不自动判定谁对 |
| 影响分析 | 任意（按 confidence 分级展示） | 提示性质，不拦门禁 |

> 一句话：**图是更强的「真」的来源，不是「假」的来源。** 这条写死，后面所有消费点都按它派生权限。

---

## 3. 构建管线

```
绑定仓库 ──► Discover(Profile) ──► Extract(L0..L3) ──► Resolve/Join ──► Snapshot ──► Query
                                          │                 │
                                    语法/语义/运行态    服务名映射/topic配对/端点拼装
```

### 3.1 L0 骨架（近零成本）

`repo_state.local_dir()` + `is_git_root()` 取真实根（红线 22），`git rev-parse HEAD` 取 commit；读 `pom.xml` / `build.gradle` / `settings.gradle` 得模块与源根；产出 `RepoProfile{language, modules, frameworks[]}`。缓存键 = `(repo_id, commit, extractor_version)`。

### 3.2 L1 语法层（tree-sitter，覆盖 100% 仓库）

- 语言优先级按实际仓库定：Java 优先，Kotlin/Scala 次之，TS/Python 备选。
- 查询目标：类/方法声明、注解及其参数（**结构化的 name/value 树，不是文本**）、字符串常量声明、常量拼接表达式、字段声明（载荷）。
- 这一步解决 `endpoints.py` 全部「字面量取不到」问题：`API_PREFIX + "/pay"` 能解析成「常量引用 + 字面量」，再进行常量折叠；折叠不了就记 `derived(未消解常量 X)`，而不是整条丢掉。
- 容错性是选 tree-sitter 的核心理由：语法错误也能出部分 AST，企业仓库常年存在编译不过的分支。

### 3.3 L2 语义层（可选，只给关键系统）

| 手段 | 得到什么 | 代价 |
|---|---|---|
| `scip-java`（Apache-2.0） | 精确的符号定义/引用/实现关系（SCIP 索引，跨仓可 join） | **必须能编译**：私有依赖、离线仓库、Lombok/APT 都会让索引失败 |
| Joern `javasrc2cpg` / `jimple2cpg`（Apache-2.0，v4.x 需 JDK21） | CPG：AST+CFG+PDG，能答「这个入参流到了哪」 | Scala 生态、内存重、要自己写查询把框架语义映射成服务边 |
| `javac` + semanticdb（scip-java 内部就是这条路） | 同上，精度最高 | 同「必须能编译」 |

结论：L2 只作为 **P2 的 confidence=exact 增强档**，不进主链路。索引失败必须如实记 `unreadable`，不允许降级成「不存在」。

### 3.4 L3 运行态（补静态永远看不到的那部分）

| 源 | 拿到什么 | 为什么必须 |
|---|---|---|
| Spring Actuator `/actuator/mappings` | 实际注册的映射（含 auto-config、`RouterFunction`） | 静态解析认不出函数式路由与自动装配 |
| springdoc `/v3/api-docs` | 端点 + 请求/响应 schema | 载荷字段的权威口径 |
| Nacos / Consul 服务清单 | 服务名 ↔ 实例 ↔ 元数据 | Feign name 与仓库名对不上的唯一解 |
| 网关路由表（t-gateway 配置在 DB） | 前缀、断言、目标服务、strip 规则 | **网关边在代码里根本不存在**，只能从配置来 |
| MQ 管理端（topic / consumer group 列表） | topic 是否存在、谁在消费 | 区分「代码声明了但没部署」与「真的在用」 |

运行态边记 `confidence=runtime`：可证真（实际流量/实际注册），但快照有时效，必须带采集时间。

### 3.5 Resolve / Join（forge 的差异化所在，也是唯一必须自己写的部分）

1. **端点拼装**：类级前缀 + 方法级路径 + `server.servlet.context-path` + `spring.mvc.servlet.path`；网关前缀按 `flow._path_key` 的 `_GENERIC_PATH_SEGS` 剥离。
2. **服务名映射**：`SERVICE_NAME` 边优先级 = 注册中心元数据（含 git 仓信息最好）> 仓库名/别名（复用 `binding_aliases`）> 人工映射表（落库，可审计）。映射不到 → 边保留为 `dangling` + `peer_hint`，**不猜**。
3. **topic 配对**：同名 topic 的 `PUBLISHES` / `CONSUMES` 跨系统配对；只有一侧 → 保留 `dangling`（这与 `discover.py`「只有一侧不报」一致，但线索留在图里，供人工补录）。
4. **RPC 接口→实现**：`@DubboService` 实现类 vs `@DubboReference` 引用；Feign 接口的方法 ↔ 被调方 Controller 路径（**这一步才能把 RPC 形态和 REST 形态对上**，`flow.ifaces_compatible` 目前只能返回 True/False，不能给出对应关系）。
5. **载荷字段**：两侧 DTO 字段集 diff（名 / 类型 / 必填 / `@JsonProperty` / 日期格式 / 金额精度）。只报分歧 + 两侧证据，不判谁对。

### 3.6 Snapshot / 存储

- **不可变快照**：`data/code_graph/<repo>/<commit>.json`（gzip），外加 `pointer.json` 指向最新；与 `stage_doc_revisions` 同思路——「产出只 append，指针才移动」。
- **为什么要快照而不是只留最新**：影响分析要 base vs head 对比；构建走 `build_sandbox.py` 的 worktree 副本（路径每次都变），用 `(repo_id, commit)` 作键才稳定。
- **何时进库**：跨需求共享 + 需要图遍历时，再把 `code_node` / `code_edge` 落 SurrealDB（2.0 支持关系表与 `->` 遍历）。P0 用文件 + 进程内 LRU 即可，避免过早引入第二套存储。
- **失效**：唯一入口扩到 `evidence.invalidate_bindings()`（`forge/ledger/evidence.py:442`）→ 内部追加 `codegraph.invalidate(roots)`；不新增第二个「记得清」的地方（红线 15）。commit 变化天然触发新快照，不需要 TTL 猜。

### 3.7 查询 API（给内部消费，不直接对模型）

```python
# forge/codegraph/query.py —— 纯函数、无 IO 副作用、结果必带 evidence 与 state
resolve_iface(iface, bindings) -> {checked, verdict, kind, key, sides[], evidence[], unreadable[]}
edges_from(system_id) / edges_between(a, b) -> [Edge]
paths(src, dst, max_hops=3, kinds=...) -> [[Edge]]
impact(target, depth=2) -> {systems, endpoints, topics, contracts, evidence}
payload_diff(endpoint_or_topic) -> {fields_only_in_caller, ... , evidence}
subgraph(requirement_id) -> {nodes, edges}      # UI / 提示词注入用
```

对模型暴露的是**工具**（`codegraph.find_callers` / `trace_flow` / `impact_of`），不是整图：整图塞提示词既贵又稀释注意力；工具调用可按需展开，和 forge 现有的 skill / agent 工具通道（`api/agent.py`、`forge_agent`）天然契合。

---

## 4. 消费点（价值落点）

| 消费点 | 用哪个 API | 落点文件 | 行为 |
|---|---|---|---|
| research 事前供给 | `subgraph` + `edges_between` | `config/stage_content/research.prompt.md` 新增 `{code_graph}` 投影块 | 契约表从「自由文本」变成「从图里选边 + 补维度」 |
| 接口存在性门禁 | `resolve_iface` | `ledger/endpoints.py:verify_iface` 优先走图，`_CodeIndex` 降为兜底 | 三态不变，精度提升 |
| 准入判定 | `resolve_iface` 的 `sides[].evidence` | `ledger/endpoints.py:admit_iface` | `bilateral` 直接带两侧 file:line |
| 漏写反查 | `edges_from` + `same_iface` | `ledger/discover.py`（`_FACT_CACHE` 退役） | 从「扫一遍」变成「查一下」 |
| 契约维度补全 | `payload_diff` + `entry_contract` | `ledger/contract.py:entry_contract` 增加 `observed` 段 | 正文没写字段时给出「代码里实际是什么」 |
| plan / design 影响面 | `impact` | `config/stage_content/plan.prompt.md` | 「改动点」附带受影响系统与契约 |
| review / test | `subgraph` 的边 | 对应提示词 | 测试用例按边生成（字段/幂等/重试） |
| 一致性度量 | `subgraph` 统计 | `effect_metrics.py` | 「图里有边但台账无条目」的比例，作为采纳断点指标 |
| UI 全景图 | `subgraph` | `webui`（P2） | 边按 confidence 着色，点边看 file:line |

新增门禁 `payload_contract`（P1）：默认 `warn`，连续两个需求零命中再考虑 `block`——先攒证据，别一上来拦人。

---

## 5. 开源选型对比

### 5.1 程序事实库 / 图引擎

| 项目 | 许可 | 给什么 | 代价 | 对 forge 的结论 |
|---|---|---|---|---|
| **tree-sitter** | MIT | 容错 AST，40+ 语言，增量解析 | 不做类型消解，要自己写 query 与 resolver | ✅ **主干（L1）** |
| **ast-grep** | MIT | 基于 tree-sitter 的结构化搜索/规则（forge 已有 skill 正文 `config/skills/ast-grep/`） | 同样是语法层，无跨文件解析 | ✅ **L1.5 快速抽取 + 给模型的定位工具**，一周可落地 |
| **SCIP / scip-java** | Apache-2.0 | 精确跨仓符号引用（Java/Scala/Kotlin，走 Maven/Gradle） | 必须能编译；私有依赖常失败 | ⚠️ P2 精确档，不进主链路 |
| **Glean（Meta）** | BSD | 类型化事实库 + Angle（Datalog 派生），可导入 SCIP | 运维重、Java 侧仍靠 SCIP；查询语言要学 | ⚠️ P2 候选，替代自建图存储时再看 |
| **Kythe（Google）** | Apache-2.0 | 精确交叉引用图 + Datalog verifier | 构建体系要求高、部署重 | ❌ 收益/成本不划算 |
| **CodeQL** | QL 库 MIT，**引擎专有** | 关系型程序事实，查询极强 | 私有代码需 GitHub Advanced Security / Code Security 许可（官方 CLI 文档明示） | ❌ 许可直接挡住私有仓库 |
| **Joern** | Apache-2.0（v4.x 需 JDK21） | CPG（AST+CFG+PDG）、数据流、污点 | 安全分析导向；服务语义要自己映射；Scala 栈、内存重 | ⚠️ 只在需要「字段从入参流到哪」时局部用 |
| **Semgrep OSS** | LGPL-2.1 | 语义模式匹配，30+ 语言 | **跨文件/过程间分析在付费 Semgrep Code（Pro Engine）**，OSS 是单函数级 | ❌ 做不了跨仓交互；规则引擎价值也有限 |

### 5.2 CodeGraph 类（单仓符号图 + MCP）

| 项目 | 许可 | 形态 | 适合 | 不适合 |
|---|---|---|---|---|
| `colbymchenry/codegraph` | MIT | tree-sitter → SQLite+FTS5，MCP，30+ 语言 | 给模型「一次调用拿到入口点/相关符号」，省 token | 单仓；无服务名映射/topic 配对/载荷 diff；无「不判」语义 |
| `codegraph-ai/CodeGraph` | 见仓库 | Rust 单二进制，tree-sitter 38 语言，MCP+LSP，RocksDB，影响分析 | 本地探索、CI 侧影响分析 | 同上；且是另一套 schema，接进来要写适配 |
| `code-graph-rag` | MIT | tree-sitter → 图（默认内嵌 SQLite，可接 Neo4j/Memgraph），自然语言转 Cypher，MCP | 多语言 monorepo 的图问答 | 同上；Cypher 依赖外部图库时运维上升 |

**结论**：这三类工具解决的是「模型找代码慢/贵」，forge 的问题是「平台判契约准不准」。前者可以借（作为执行节点上的探索工具，直接降 research 的 token 与轮次），后者必须自建 resolver。**别把工具当判据。**

### 5.3 运行态拓扑（补静态盲区）

| 项目 | 许可 | 能力 | 备注 |
|---|---|---|---|
| Apache SkyWalking | Apache-2.0 | Java 生态服务图 + 链路 | 企业里常已部署，优先复用 |
| DeepFlow | Apache-2.0 | eBPF 零侵入服务地图 | 能直接覆盖「网关配置路由」这类静态看不到的边 |
| Pixie | Apache-2.0 | eBPF 观测 | K8s 环境友好 |

---

## 6. 分阶段落地

### P0（1–2 周，最小闭环）

1. `forge/codegraph/` 骨架：`model.py` / `extract/java_ts.py` / `resolve/join.py` / `store/snapshot.py` / `query.py`。
2. 抽取范围：REST（映射注解 + 常量折叠）、MQ（监听器 + 模板发送）、RPC（Feign/Dubbo 注解）、`SERVICE_NAME`。
3. `query.resolve_iface` 接进 `endpoints.py:verify_iface`，`_CodeIndex` 保留为兜底（图不可用即回退，行为不回退）。
4. 快照 + `invalidate_bindings` 扩展；执行面新增 index 任务类型（`plane.py:EXECUTION_ONLY_RULES` 登记，参照 86 行台账 rebuild）。
5. **验收口径**（不编数，按实测填）：取 2–3 个真实仓库（支付/订单/售后），跑全量 → 输出边数、`resolved/dangling/unreadable` 分布、与现有 `endpoints.py` 判定的一致数/不一致数（逐条人工复核 30 条边的 file:line）、`verdict=False` 的误杀数必须为 0。

### P1（2–4 周）

1. 载荷字段 diff + `payload_contract` 门禁（`warn`）。
2. `impact()` 接进 plan/design 提示词；`subgraph` 接进 research。
3. `discover.py` 的 `_FACT_CACHE` 退役，改为图查询；漏写反查从「扫」变「查」。
4. 度量：`graph_edges_total` / `dangling_ratio` / `ledger_missing_ratio`，进 `effect_metrics` 基线口径。

### P2（按需）

1. 关键系统接 `scip-java` 或 `javasrc2cpg`，出 `confidence=exact` 的符号/数据流边。
2. 运行态融合（Actuator / springdoc / Nacos / 网关路由表），`confidence=runtime`。
3. UI 系统交互全景图（边着色 = confidence，点边展开证据）。
4. 把 CodeGraph 类工具装到执行节点，作为 research 的 MCP 探索工具（**不影响判据**）。

---

## 7. 风险与权衡

| 风险 | 具体表现 | 缓解 |
|---|---|---|
| 精度幻觉 | tree-sitter 不做类型消解，同名重载、接口→实现、动态代理（MyBatis Mapper、Dubbo 代理）接不上 | 边带 `confidence`；`derived` 只增信不判否；接口→实现单独一轮消解 |
| 静态≠运行 | 网关配置路由、AOP 改路径、SpEL 条件、动态注册 | 权限矩阵写死「图不能单独证假」；P2 用 runtime 边补 |
| 成本失控 | 百万行 JVM 仓全量解析分钟级，快照几十 MB | 按绑定仓 + 按 commit；先只抽「含交互注解」的文件，其余按需 |
| 解析器升级导致新旧不可比 | extractor 版本变了，证据口径变了 | `extractor_version` 进快照与证据；升级必须重跑基线并记录 |
| 第二套真值源 | 图与 `endpoints.py`/`discover.py` 结论打架 | 单一判据源原则：`query.resolve_iface` 是唯一口径，旧实现只做兜底；不一致必须能在日志里定位到某条边 |
| 组织成本 | 服务名映射、网关路由需要人维护 | 映射表落库 + 变更留痕；映射不到保持 dangling，不猜 |

---

## 8. 待确认（需要你拍板）

1. 绑定仓库的技术栈分布：Java/Spring 占绝对多数吗？有没有 Go/Node 服务需要一起进图？
2. 运行态数据可达性：注册中心（Nacos/Consul）清单、网关路由表（t-gateway 的 DB）、Actuator 端点，在生产/测试环境能取到哪几个？
3. 索引构建的位置：允许 standalone 模式（控制面同机）跑全量解析吗？还是必须只在执行节点跑？
4. 是否接受「图只证真、不单独证假」这条权限约束（我建议接受，且写进判据注释）？
5. P0 是否就把图查询以工具形式开给阶段模型（省 token vs 增加工具面复杂度）？

---

## 附：与既有红线的对照

| 红线 | 本方案如何遵守 |
|---|---|
| 3 单一判据源 | `query.resolve_iface` 唯一；`_CodeIndex` 仅兜底，不并行判 |
| 6 不编数 | `dangling/unreadable` 如实分列；分母 0 显示「—」 |
| 12 事实源在库 | 服务名映射表、人工映射落库，不写 YAML |
| 13 部署角色 | 索引任务登记 `EXECUTION_ONLY_RULES`；控制面只读快照 |
| 14 执行面零直连 DB | 索引产物走 outbox 上行 |
| 15 唯一失效入口 | `evidence.invalidate_bindings()` 内部扩展 |
| 18 超时/失效 | 解析任务同样受 watchdog（wall/idle）约束 |
| 22 仓库判据 | 统一走 `repo_state.is_git_root` / `local_dir`，快照键用 `(repo_id, commit)` 规避 worktree 路径漂移 |

---

## 9. 方案修正 B：不建图，换事实源（推荐）

### 9.1 为什么方案 A 对 forge 是过度设计

1. **消费决定结构。** forge 对代码的消费只有三种：点查（这条 iface 两侧成立吗）、邻接（这个系统有哪些边）、反向可达（改动波及哪些边）。前两个是表操作；第三个通常 1–2 跳，两次 join 足够。真正的图遍历只在「跨 3 跳以上的链路推理」有用——而台账本来就是**逐边确认**，跨跳对判定没有增益。
2. **数量级不匹配。** 一个百万行的仓，跨系统交互通常只有几十到几百条；代码符号是 10⁴–10⁵。用图数据库存几十条边，是拿错了结构：解析成本、schema 维护、第二套 ID 体系全上去，换来的能力用不到。
3. **权威性排序变了。** 现状把「正则扫源码」当第一证据源，但它恰恰是最弱的一档：常量拼接取不到、`${}` 取不到、meta-annotation 不展开。IDL 与编译产物都比它强，运行态更贴近「现状」——而这三档都不需要建图。
4. **改动面差一个量级。** 方案 A 要新模块 + 新存储 + 新失效路径；方案 B 只换 `endpoints._build_index` / `discover._scan_repo` 的**数据源**，三态、双侧、准入的判定语义一行不动。

一句话：**forge 的核心资产是契约台账，边是台账行，不是图节点。**

### 9.2 证据源分层（按权威性 × 成本排序）

| 档 | 源 | 拿什么 | 成本 | 权威性 | 失效条件 |
|---|---|---|---|---|---|
| **S1** | IDL：Dubbo api jar / protobuf / `openapi.json` | 方法签名、路径、topic、字段与必填 | 近零（读 jar / json） | 最高（契约定义本身） | jar / 文档版本变 |
| **S1′** | 编译产物 `target/classes` 或 CI 产物 jar，用 ClassGraph（MIT，4.8.184）扫 | `@RequestMapping` 等**注解值（编译期已折叠常量）**、类层次、字段、泛型 Signature | 秒级；需要产物 | 高（javac 已消解） | commit / 构建变 |
| **S2** | 运行态：Actuator `/actuator/mappings`、springdoc、Nacos/Consul、网关路由表、MQ admin | 实际注册端点、服务名↔实例、路由前缀、topic 是否在用 | 低（HTTP/JSON），需权限 | 高（就是现状） | 部署变；必须记采集时间 |
| **S3** | 源码语法层：tree-sitter / ast-grep | 兜底；无产物无 IDL 时 | 中；只扫含交互注解的文件 + 本次 diff 文件 | 中（语法层，不消解） | commit 变 |

**为什么 S1′ 比 AST 更准（这是关键的技术理由）**：JLS 要求注解元素值是常量表达式，`javac` 在编译期就把 `API_PREFIX + "/pay"` 折叠成 `/pay` 写进 class 文件；字段常量在 `ConstantValue`，泛型在 `Signature` 属性。也就是说——**正则和 tree-sitter 拿不准的那部分，字节码里是确定的**。这正好命中现状 `_endpoint_paths` 的死角。

**S1′ 的诚实边界**：`@AliasFor` 组合注解（如自定义 `@MyGetMapping`）需要 Spring `MergedAnnotations` 才能展开，ClassGraph 不做合并 → 要么在 Java 侧引入 `spring-core` 做一次合并，要么把未展开的标 `confidence=derived`，不许当 exact。

### 9.3 边表（替代图）

```
interaction_edge
  key        = (caller_sys, callee_sys, kind, iface_key)      # kind: rest | rpc | mq | route
  sides      = {caller: evidence, callee: evidence}           # file:line，或 runtime 端点/服务名
  attrs      = {verb, path, topic, group, dto_fields[]}
  sources    = [S1, S1', S2, S3]                              # 这条边被哪几档证据支持（可交叉验证）
  confidence = exact | derived | heuristic | runtime
  state      = resolved | dangling | unreadable
  built_at / extractor_version / evidence[]
```

- 存储：SurrealDB 普通表 + 唯一键索引（`store/db_interactions.py`），或 P0 先用 `data/interactions/<repo>/<commit>.json`。**不需要关系表、不需要图遍历。**
- 查询就是：`WHERE caller_sys = ? AND kind = ?`、`WHERE iface_key = ?`、两跳 `JOIN`。`impact()` 用两跳实现即可。

### 9.4 接入体检（`binding_capability`）——方案 B 的枢纽

绑定系统时跑一次体检，把结果落库：**这个系统有 S1 吗？有 S1′ 产物吗？Actuator 可达吗？网关路由可读吗？** 之后所有判定按「该系统实际可达的档位」降级：

| 可达档位 | 判 True | 判 False |
|---|---|---|
| S1 或 S1′ | ✅ | ✅（产物覆盖全 + 同一 commit） |
| 仅 S2（运行态） | ✅ | ⚠️ 只能写「运行态未注册（可能未部署）」，不判杜撰 |
| 仅 S3（源码） | ✅ | 沿用现有 `ready` + 全索引才判否 |

这把现有 `_ready / unindexed` 从「临时启发式」升级成**显式能力矩阵**：结论可解释（「这个系统只有源码档，所以这条只能不判」），也不会因为一个系统缺产物就把整批判成不可判。

### 9.5 改动面（比方案 A 小一个量级）

| 位置 | 改动 |
|---|---|
| `ledger/endpoints.py:_build_index` | 换成 `sources.build_index(binding, capability)`；`verify_iface / verify_bilateral / admit_iface` **签名与语义不变** |
| `ledger/discover.py:_scan_repo` | 换同一后端（Feign / Listener / Producer 从注解、配置、IDL 来），`_FACT_CACHE` 随之退役 |
| `ledger/evidence.py:invalidate_bindings` | 增加按 `(repo, commit)` 清产物/IDL 缓存；**唯一入口不变** |
| 新增 | `forge/factsources/{idl,bytecode,runtime,source}.py` + `edges.py` + `capability.py`；**不建 `model.py` 的节点体系** |
| 执行面 | 新增「采集」任务（读 jar / 产物 / HTTP），登记 `EXECUTION_ONLY_RULES` |

### 9.6 修订后的 P0（2 周内可验收）

1. 接入体检 + `binding_capability` 落库（含 UI/API 展示「这个系统可达哪档」）。
2. S1′：ClassGraph 扫 `target/classes` 或 CI 产物 jar → 端点、topic、Feign/RPC 注解、DTO 字段；需要编译产物的系统**按需触发一次构建**，失败即降级并如实记。
3. S1：有 Dubbo api jar / protobuf / openapi.json 的直接读，零解析。
4. 边表 + 点查 API；`endpoints.verify_iface` 切后端，S3 正则保留为兜底（S3 不可用即回退，行为不回退）。
5. 验收：同一批真实仓库，对比「新后端 vs 旧正则」的 `checked` 覆盖率提升、`verdict=False` 零误杀、每条边都有 file:line 或 runtime 端点；`capability` 缺失的系统必须显式出现在 `unreadable`。

### 9.7 代价（诚实列出来）

- **依赖产物**：research 阶段很可能没有 `target/`，要么取 CI 产物，要么按需编译一次（可能失败）。这条决定了 S1′ 永远只能覆盖「能构建」的系统。
- **覆盖率不齐**：无 IDL 的老系统、外部三方（`ext:xxx`）只能到 S2/S3，必须按系统标覆盖，不能整体当成「判不了」。
- **运行态时序**：判定要写明「基于 T 时刻的运行态」，部署变了结论就过期。
- **组合注解**：不展开就只能是 derived，不能支撑否定判定。

### 9.8 什么时候才该退回方案 A

只有出现下面三类需求之一，图的成本才合理：

1. 回答「改这个私有方法会波及哪些内部模块/类」（非契约级影响面）；
2. 数据流问题（字段从入参流到 SQL、流到消息体）；
3. 跨 3 跳以上的链路追踪。

这三类都不是 forge 当前的产品目标（门禁有效性 / 采纳断点），所以**先不做**；真要做，也只在单个关键系统局部引入 Joern CPG，而不是全仓建图。

---

## 10. 方案修正 C：语言无关的 wire 锚点（B 方案的多语言修订）

### 10.1 B 方案藏了 Java 前提，而且是三处硬编码

方案 B 说「只换数据源、判定语义一行不动」——这句话在多语言下不成立。核对代码，判据本身就长在 Java 语法上：

| 位置 | 现状 | 跨语言后果 |
|---|---|---|
| `endpoints.py:41` | `_SCAN_EXTS = (".java",".kt",".kts",".scala",".xml",".yml",".yaml",".properties")` | `.go` / `.ts` / `.py` / `.php` / `.rs` 的源码**一个字节都不读** |
| `endpoints.py:100` `_ROLE_PATTERNS` | `@FeignClient` / `@RestController` / `@KafkaListener` / `KafkaTemplate` | 角色判据全是 Spring 注解；Go 的 `r.GET`、NestJS 的 `@Controller`、FastAPI 的 `@router.get` 全部判不出 caller / callee |
| `endpoints.py:132` `_endpoint_paths` | `@RequestMapping` 家族 + 类级前缀拼接 | Go/Node/Python 的路径注册语法完全不同，抽不出任何端点 |
| `endpoints.py:189` `_symbol_ok` | `idx.classes` 只由 `_SCAN_EXTS` 建 | 对非 JVM 仓**恒为 False**；而 L367/L416 用它参与否定 → 跨语言契约会被判成「方法不存在」 |
| `discover.py:_scan_rest` | 只认 `@FeignClient` | Go 的 `resty`、Node 的 `axios`、Python 的 `httpx` 一条都反向扫不出来 |

最要命的是 `_ready`（L256）自己写的注释：

> 扫描器只认 Spring 映射注解 / 字符串字面量 / 类型声明。纯库仓、**非 Java 技术栈**、网关配置驱动的路由都可能一条都扫不到——此时「查不到」并不等于「不存在」，必须退回 `None`（不判）。

也就是说：**Go / Node / Python 仓库现在不是漏判，是整批静默退回「不判」**。门禁在 Java 仓上生效、在非 Java 仓上形同虚设，而用户完全看不到这个差别（三态里 `unreadable` 和"没这条接口"在界面上长得一样）。多语言不是增强项，是**现有判据的盲区必须补**。

### 10.2 锚点必须下沉到 wire 层，不能是符号

上一版 `iface_key` 隐含「类.方法」这种符号身份。跨语言立刻崩：

- Java 侧：`PosPayController.singlePay`；
- Node BFF：`payController.create`；
- Go：`handler.Pay`；
- proto：`payment.v1.PayService/Create`。

符号永不相等，而它们在说同一件事。双方**都写在代码里**、且语言无关的唯一共同点，是 wire 上的东西：

| 交互 | wire 锚点（`IfaceKey`） |
|---|---|
| REST | `(verb, normalized_path)` |
| gRPC | `(proto_package.Service/Method)` |
| Dubbo / Thrift | `(interface, group, version)` + method |
| MQ | `(broker, topic, routing_key\|tag\|"")` |
| WS | `(path, subprotocol\|"")` |

**纪律：`IfaceKey` 只许由 wire 标识派生。符号名只能作为 `optional_symbol` 附加核验，永不参与「不存在」判定。** 这条同时修掉 `_symbol_ok` 在非 JVM 仓的恒 False 问题——同语言且该语言有符号索引（exact）才允许符号否定。

### 10.3 三处归一化（不做，跨语言匹配率接近 0）

**① 路径参数语法**。同一个 "id 占位" 有六种写法：

| 框架 | 写法 |
|---|---|
| Spring / FastAPI / Laravel | `/users/{id}` |
| Go chi / OpenAPI | `/users/{id}` |
| Gin / Echo / Express / axum / Rails | `/users/:id` |
| Django | `/users/<int:pk>` |

`normalize_path`：`{[^}]*}`、`:[A-Za-z_]\w*`、`<[^>]*>` → 统一为 `{}`；**原始形态留在 `attrs.raw_path` 供展示**，不许只存归一化结果（人要看到底写的什么）。注意配置型占位 `${api.base}` 不是路径参数，必须在归一化**之前**剔掉，否则会被误当 `{}`。

**② 命名风格**。proto 字段 `lower_snake`，Java DTO `camelCase`，Go tag 可能任一，TS 是 `camelCase`，kebab 也常见。字段 diff 前必须过 `norm_field`（去 `_`/`-` + 小写）双向比对，否则每条边都报"字段全不匹配"。

**③ 一个方法多个 wire 标识**。gRPC 最典型：`google.api.http` 把 `payment.v1.PayService/Create` 映射成 `POST /v1/pay`（grpc-gateway）。同一个能力被 REST 客户端和 gRPC 客户端各调一次——若 `IfaceKey` 是单值，这两条边接不到同一个服务端事实。所以 `InteractionFact.aliases: tuple[IfaceKey, ...]`，**匹配时任一别名命中即命中**，但展示仍用它自己那条。

### 10.4 事实源重排：按「语言公平性」而非「权威性」

B 方案的 S1′（ClassGraph + 字节码常量折叠）是 Java 独占的加速档，不能当主干。重排：

| 档 | 源 | 语言相关性 | 拿什么 | 备注 |
|---|---|---|---|---|
| **T1** | 契约文件：`.proto` / `openapi.{json,yaml}` / `asyncapi` / GraphQL SDL / Dubbo api jar 内 `META-INF/dubbo/*` | **零** | 方法、路径、topic、字段与必填 | 多语言下唯一「既权威又便宜」的一档，**应作为第一优先** |
| **T2** | 运行态：`/openapi.json`、`/v3/api-docs`、gRPC reflection、Nacos/k8s service、网关路由表、MQ admin | **零** | 实际注册端点、服务名↔实例、路由前缀 | 只看服务能不能被问，天然公平；必须记采集时刻 |
| **T3** | 构建元数据：`go.mod` / `package.json` / `pyproject.toml` / `pom.xml` / `build.gradle` / `Cargo.toml` / `composer.json` / `*.csproj`；k8s manifest、helm values、compose | **低** | 不给交互，给「这个目录是什么语言、服务名叫什么、端口多少」 | 这是 resolver 的输入，也是自动选 adapter 的依据 |
| **T4** | 语法层：tree-sitter，per-language adapter | **高（成本随语言数线性增长）** | 兜底；无 IDL 无运行态时 | 可插拔、可缺省 |
| **T5** | JVM 字节码：ClassGraph（MIT 4.8.184） | **Java only** | 注解常量、类层次、泛型 Signature | 降级为 T4 的 Java 加速档，不再是主干 |

关键判断：**T1/T2/T3 增加语言几乎不增加成本，只有 T4 随语言数线性增长。** 因此架构上必须让 T4 可缺省——缺某语言 adapter 时，该仓降级到 T1/T2 判定并显式标 `capability.degraded`，**不是整批不判**。

### 10.5 统一 IR（语言只从 `source` 看出来）

```python
@dataclass(frozen=True)
class IfaceKey:
    kind: Literal["rest", "rpc", "mq", "ws"]
    verb: str = ""           # rest
    path: str = ""           # 已 normalize_path
    service: str = ""        # rpc: package.Service
    method: str = ""         # rpc
    broker: str = ""         # mq: kafka|rabbit|rocketmq|nats|pulsar
    topic: str = ""
    route_key: str = ""      # mq: routing_key / tag

@dataclass(frozen=True)
class InteractionFact:
    key: IfaceKey
    aliases: tuple[IfaceKey, ...]        # gRPC↔HTTP 映射等多标识
    side: Literal["caller", "callee"]
    system_hint: str                     # 服务名 / 域名 / proto package，可空
    payload_ref: str                     # DTO 名 / proto message / $ref，可空
    payload_fields: tuple[str, ...]      # 已归一命名，可空
    evidence: str                        # rel/path:line
    source: Literal["idl", "runtime", "meta", "syntax", "bytecode"]
    confidence: Literal["exact", "derived", "heuristic"]
```

**纪律：`ledger/` 与 `facts/` 下不许出现语言名。** 语言只体现为 `source` 取值与 adapter 注册表项；任何 `if lang == "go"` 出现在判定层就是设计错误的信号。

`side` 由 **adapter 自己声明**，不由平台正则推断——这保持了 `_CALLER_ROLES / _CALLEE_ROLES`「两侧各就各位」的原有纪律，只是把判据从「注解正则」换成「adapter 的抽取语义」（Go 的 `r.GET(...)` 天然是 callee，`resty.R().Get(...)` 天然是 caller）。

### 10.6 adapter 矩阵：语言由 T3 自动探测，不靠人填

单仓多语言（monorepo：`services/order/pom.xml` + `apps/bff/package.json`）必須按**子目录分区**跑，facts 带 `subtree`，否则两个语言的抽取器会互相污染。

| 语言 | 探测标志 | REST 服务端 | REST 客户端 | RPC | MQ | 默认优先级 |
|---|---|---|---|---|---|---|
| Java/Kotlin | `pom.xml` `build.gradle` | Spring `@*Mapping`（升级 tree-sitter） | Feign / `RestTemplate` / `WebClient` | Dubbo 注解 | `@*Listener` / `*Template` | P0 |
| Go | `go.mod` | gin `r.GET` / echo `e.GET` / chi `r.Get` | `resty` / `http.NewRequest` | gRPC `pb.NewXClient` | `kafka.Consumer` / `sarama` / `nsq` | P0（语法规整，最易写） |
| TS/JS | `package.json` | NestJS `@Get` / Express `app.get` / Fastify `fastify.get` | `axios` / `fetch` / `ky` | `@grpc/grpc-js` | `kafkajs` `consumer.subscribe` | P1 |
| Python | `pyproject.toml` / `requirements.txt` | FastAPI `@router.get` / Flask `@app.route` / Django `urls.py` | `requests` / `httpx` | grpcio | `confluent_kafka` / `pika` | P1 |
| PHP | `composer.json` | Laravel `Route::get` | Guzzle | — | `php-amqplib` | P2 |
| Rust | `Cargo.toml` | axum `.route("/x", get(h))` / actix | `reqwest` | tonic | `rdkafka` | P2 |
| .NET | `*.csproj` | `[HttpGet]` | `HttpClient` | gRPC | `IHostedService` | P2 |

**排序依据不是流行度，是「抽取稳定性」**：Go 的路由注册是显式函数调用、无注解魔法，最不容易漏；Python 是动态语言（`getattr` 拼路径、`include_router` 前缀叠加）最容易漏，所以放 P1 但必须配 T1/T2 兜底。

### 10.7 跨语言特有的五个坑（每条都会静默失效）

1. **网关 / BFF 改写路径**。Node BFF 调 Java 后端，路径前缀在网关被剥离或重写（`/api/order/**` → `/order/**`）。这种边**在双方代码里都不存在**，只能从 T2（网关路由表）/T3（ingress 注解）拿。→ 边必须带 `rewrite: {strip_prefix, replace}`，且**网关边不许参与 `verdict=False`**（它不是任何一侧的代码事实）。
2. **gRPC 双标识**（见 10.3③）。不实现 `aliases`，gRPC 服务端事实接不到 REST 客户端边。
3. **MQ 只配对 topic 是不安全的**。Kafka 同名 topic 可能被多个消费者组用不同 payload 消费。`(broker, topic)` 只能支撑「存在」，**payload 一致性必须靠 schema 指纹**（proto message 全名 / Avro schema hash / JSON Schema `$ref`）；拿不到就标 `payload_ref=""` 并降级 `confidence=derived`，**不许据此判 False**。
4. **动态路由无法静态判定**。Go 的 `r.Any(prefix+"/*path")`、Spring 的 `PathPattern` 通配、Express 的 `app.use('/api', router)` 挂载点。T4 只能出 `heuristic` 边，永不出 exact——这与 `flow.same_iface` 现有的「严格版」语义一致。
5. **大小写与拼写差异不是错误**。`/order/create` vs `/Order/Create` 在某些框架大小写敏感、某些不敏感。归一化只做 `{}` 占位与尾斜杠，**不做大小写折叠**（会引入假阳性），大小写不一致时标 `derived` 并在提示里说明。

### 10.8 落地顺序（多语言版）

- **P0（2 周）**：`forge/factsources/` 骨架 + IR + `normalize_path` / `norm_field` + T3 语言与服务名探测 + 边表 + `verify_iface` 切后端；adapter **只做 Java（tree-sitter 替正则）与 Go**；T1（proto / openapi）先于 T4。验收：`verdict=False` 零误杀；`_ready` 不再把非 JVM 仓整批退回 None（改为标 `capability.degraded` 或 `unindexed` 并说明缺什么）。
- **P1**：TS/JS + Python adapter；字段 diff（含命名归一）；`source` 与 `capability` 进 UI（这条边靠哪档定的、还差哪档）；`discover._scan_repo` 换同一后端。
- **P2**：gRPC reflection、网关路由融合、`aliases` 完整支持、PHP/Rust/.NET、全景图。

### 10.9 新增红线（与既有 42 条同等级）

1. **`ledger/` 与 `facts/` 不许出现语言分支**；语言只体现为 `source` 值与 adapter 注册表。
2. **`IfaceKey` 只许 wire 标识**；符号名仅作 `optional_symbol`，且只在「同语言 + 该语言有 exact 符号索引」时才允许参与否定。
3. **缺 adapter / 缺档位的系统降级判，不许判 False**（延续「宁可不判，不可误杀」）。
4. **网关改写边、通配/heuristic 边、`payload_ref` 为空的 MQ 边，一律不进 `verdict=False`**。

### 10.10 代价

- **T4 成本随语言数线性增长**，必须靠 T1/T2 兜底，否则长尾语言永远无判定能力。
- **T2 有时序**：运行态是「T 时刻现状」，部署一变结论过期，判定文案必须带采集时间。
- **monorepo 分区**：同一仓多语言需按子目录跑，`subtree` 一漏就会把 Go 的 `handler.Pay` 匹配到 Java 的同名类。
- **归一化必然有损**：`{}` 折叠后 `/users/{id}` 与 `/users/{name}` 视为同一端点——这是刻意的（参数名不构成接口身份），但要在展示层保留原始写法，否则人会以为平台看错了。

---

## 11. 方案修正 D：绑定即建基（bind-time baseline）

### 11.1 结论

方向对，而且比 §10 的「判定时换后端」**落点更准**——但要精确成一句话：

> **绑定时建「仓级基线快照」（与需求无关），research 在快照上做「需求级投影」（与需求有关）。**

不是「绑定时把 research 要的东西全算完」。两者的分界线是：**「这个仓里有什么」可以缓存，「这份需求关心哪些」不能缓存**——需求正文在 research 之前还会改，按关键词挑文件的结果天然是时变的。

### 11.2 现状：绑定一个字节代码都不读，research 每次重走全树

**绑定**（`api/requirements.py:262 add_codebase`）只做三件事：写 `requirement_codebases` 表、`_drop_evidence_index()` 清缓存、`mark_all_stages_stale(requirement_id, "codebase")`。没有任何仓库读取、校验或探测。

**research** 每次重跑都走 `realized_detection`（`research_service.py:168`）→ `self._walk(p, tokens)` → `StageRepoMixin._walk_feature`（`stage_repo.py:159`），而它的注释明确写了：**`limit` 只限条数，不中断遍历**。也就是说每个绑定仓、每次 research、每个阶段重跑，都是一次完整的 `os.walk` + 排序 + 打分。`repo_context`（`stage_repo.py:320` 附近）还要再走一遍取目录树/README/源码片段。

两个后果：
1. **成本随「仓数 × 重跑次数」线性叠加**，而重跑在 forge 是常态（反思过期、绑变更全部标 stale、驳回重跑）。
2. **`all_sources` 有 `sources_limit=4000` 硬上限且静默截断**——大仓的第 4001 个源码文件永远不进候选集，模型看不到，于是臆造。绑定时冻结快照正好能把这个上限变成**显式事实**（「本仓 12,340 个源文件，候选集取前 4000，已截断」），而不是背后悄悄丢。

### 11.3 三层切分（这是方案能不能成立的关键）

| 层 | 内容 | 依赖 | 何时算 | 能否缓存 |
|---|---|---|---|---|
| L1 仓级结构 | 是否 git 根、语言栈、monorepo 分区、模块/包布局、`all_sources`、关键类与角色、入口文件定位 | 只依赖仓 | **绑定时** | ✅ 按 `(repo, commit, dirty)` 跨需求复用 |
| L2 交互事实 | 端点、客户端调用、topic、服务名、载荷字段 | 只依赖仓 | 绑定时出「注册入口集中的那部分」，其余首跑补 | ✅ 同上 |
| L3 需求投影 | 哪些类/文件与本需求相关、已实现清单、特征包 | 依赖**需求正文 + tokens** | **research 时** | ❌ 不缓存 |

现状把 L1/L2 也塞进了 L3 的执行路径（每次 research 现算），这是要改的地方。**L3 必须留在 research**，否则需求正文一改，快照就失真。

### 11.4 快照键必须带 dirty 指纹，不能只用 commit

只用 `(repo_id, commit)` 会被一个已知事故打穿：**build 阶段的产物与新增文件不改变 commit**。`evidence.invalidate_bindings`（`evidence.py:442`）的 docstring 就是为这个坑写的：

> forge 后端是长驻进程，而 build 阶段会新增文件——不失效的话，这时再跑 research 或台账准入核验，新建的真实文件会被当成「臆造路径」而拦下。

所以键是 **`(repo_id, commit, dirty_fingerprint)`**，其中 `dirty_fingerprint` = `git status --porcelain` 的规整 hash + 未跟踪文件清单摘要（不含内容，只含路径与 mtime 量级）。这样：
- 纯切分支 → commit 变 → 新键；
- build 增文件 → dirty 变 → 新键；
- 什么都没动 → 命中旧快照，零成本。

代价：每次 research 要跑一次 `git status`（毫秒级，且第 8 条要求 `await asyncio.to_thread`）。这比重新 walk 全树便宜三个数量级。

### 11.5 权限：绑定点在控制面，分析必须下执行面

`plane.py:EXECUTION_ONLY_RULES` 是唯一判据：读本机源码、起解析进程属执行面，控制面命中返 501（第 13 条红线）。绑定接口在 `api/requirements.py`，是控制面。

因此**不能**在 `add_codebase` 里同步跑分析，必须：
1. 绑定写入成功 → 立刻返回（保持现有响应结构，前端无感）；
2. **派发一个「基线采集」任务到执行节点**（Agent 任务通道，第 24 条；禁回退本地 `run_manager`，否则前端订阅不到）；
3. 状态落 `repo_baseline` 表：`queued / running / ready / partial / failed / skipped`；
4. 前端绑定卡片显示这一格（`ready` 附带「识别 Go 服务 order-service，42 个端点」；`failed` 附带原因）。

**不许同步阻塞**：一个百万行 JVM 仓全量语法层可能几十秒到几分钟，绑定表单会超时，而且第 1 点到第 2 点之间用户会以为卡死。

### 11.6 两段式：绑定时只做「快」的那半

路由声明是**集中**的（Spring 的 Controller、Go 的 `router` 注册、Nest 的 `@Controller` 文件），客户端调用是**分散**的（散落在 service 里）。所以：

| 时机 | 做什么 | 预期耗时 | 用户可见 |
|---|---|---|---|
| 绑定（第一段） | git 根校验、T3 语言/服务名探测、T1 契约文件（proto/openapi）、**定位入口文件并只解析入口** | 秒级 | 「已识别：Go · order-service · 42 端点 · 依赖 3 个上游」 |
| research 首跑（第二段） | T4 全量补全（所有 client 调用、MQ 生产/消费）、T2 运行态采集 | 分钟级 | 「交互事实补全中」 |
| 后续 research | 直接查快照 + L3 投影 | 毫秒级 | — |

这条切分让**绑定的等待成本可接受**，同时保留 research 的全量能力。反过来说：如果绑定时就做 T4 全量，用户每次绑 5 个仓要等十几分钟，方案会被实际使用劝退。

### 11.7 绑定即校验：这是方案最大的即时收益

现在绑错路径没有任何反馈——不是 git 根、绑了父目录、绑了空目录、绑了已删的 worktree、绑了 monorepo 根（实际要绑子目录），全都要等到 research 门禁失败，甚至**不会失败**，只是静默落进 `_ready → None`（不判）。

绑定时分析天然能把 `repo_state.is_git_root` / `local_dir`（第 5、22 条）的判定前移成**绑定卡片的即时状态**：

| 校验 | 现有行为 | 绑定时 |
|---|---|---|
| 不是 git 根 | 无反馈 | 绑定卡片红标「该目录不是 git 仓库根，请绑到仓库根或子模块根」 |
| monorepo 根 | 全仓混算，语言探测混乱 | 「检测到 3 个模块（pom.xml / go.mod / package.json），请选择或按模块分绑」 |
| 目录已删 / 无权限 | 静默 unreadable | 「路径不可读」并**不阻断绑定**（可能还没 clone） |
| 分支与 HEAD 不符 | 无反馈 | 「绑定分支 feat/x，实际 HEAD 在 main」 |

这条比「省 CPU」重要得多：它把一类**只能靠事后翻日志才能发现**的错误变成绑定时的即时提示。

### 11.8 失效链：与既有唯一入口合流，不新开一条

第 15 条红线要求缓存失效只走 `invalidate_bindings()`。新快照必须挂在同一条链上，且**不能清得太狠**（跨需求复用的价值就没了）：

| 触发 | 动作 |
|---|---|
| 绑定增 / 删 / 改路径 | `invalidate_bindings(bindings)` 清**内存**索引（现状）＋ 不删快照（快照按 repo 存，别的需求还在用） |
| build / 改码 结束 | `(commit, dirty)` 变了 → 下次查自动 miss 并重建，**不主动删** |
| 显式「重建基线」 | 删该 repo 全部快照 + 重新派任务（人工出口，面板上要有） |
| 解绑 | 快照保留，按「无绑定引用 + 超过 N 天」后台清理 |

**关键：快照按 `repo_id` 存，不按 `binding_id` 存。** 同一个仓被 5 个需求绑，只算一次——这是方案真正的杀手级收益，也是「绑定即建基」优于「判定时现算」的根本原因：**成本从「判定次数」变成「仓 × commit」**。

### 11.9 落点表

| 位置 | 改动 |
|---|---|
| `api/requirements.py:262 add_codebase` | 写入成功后派发基线任务（**不 await 完成**）；响应加 `baseline_state` 字段（前端可选展示，老前端无感） |
| `api/requirements.py:288 delete_codebase` | `_drop_evidence_index()` 保持；快照不删 |
| 新增 `forge/baseline/{probe,snapshot,service}.py` | `probe` = git 根/语言/分支校验；`snapshot` = L1/L2 落盘与读取；`service` = 任务编排 |
| 新增 `store/db_baseline.py` | `repo_baseline` 表：`(repo_id, commit, dirty)` 唯一键 + 状态 + 计数 |
| `research_service.py:168 realized_detection` | `_walk(p, tokens)` → `baseline.project(repo_id, tokens)`；**L3 打分逻辑保留在快照的 `all_sources` 上跑**，语义不变 |
| `stage_repo.py:159 _walk_feature` | 保留为**兜底**（快照缺失时回退，行为不回退）；新增快照命中分支 |
| `evidence.py:442 invalidate_bindings` | 追加「按 repo 清内存基线句柄」；唯一入口不变 |
| `plane.py:EXECUTION_ONLY_RULES` | 登记「读本机仓建基线」端点/任务（参照 L86 台账 rebuild） |

`verify_iface / verify_bilateral / admit_iface` 的**判定签名与三态语义不动**——基线只是把它们的取数从「现扫」换成「查快照 + 未命中回退」。

### 11.10 风险（诚实列）

1. **白做**：绑了但需求没走到 research（取消、只做文档）。缓解 = 按仓复用 + 两段式（绑定只做秒级那半），最坏成本是「一次 git status + 一次目录扫描」。
2. **快照过期但不报**：必须让 `repo_baseline` 带 `commit/dirty`，research 取快照时比对当前 HEAD，不一致**必须**标 `stale` 并按配置重建或降级，不许静默用旧快照判 False。
3. **多需求并发触发同一仓**：任务要去重（同 `(repo_id, commit, dirty)` 只跑一次），否则 3 个需求同时 research 会起 3 个全量解析把执行节点打满（第 24 条的 worker 数是 2，很容易被吃光）。
4. **绑定分支字段与真实 HEAD 不符**：以 HEAD 为准建快照，同时把分支不一致写进 `repo_baseline.warnings`，别拿 `branch` 字段当事实（第 12 条「事实源在库不在 YAML」的同类纪律）。
5. **monorepo 子目录绑定**：`repo_id` 要区分「仓根」与「绑定子树」，否则同一仓的两个子模块互相污染（与 §10.6 的 `subtree` 是同一个问题）。

### 11.11 新增红线

1. **L1/L2 只依赖仓，L3 只依赖需求**；把需求 tokens 灌进基线快照 = 快照不可复用 + 需求改一次就失真。
2. **快照键必须含 dirty 指纹**；只认 commit 会在 build 增文件后误杀真实路径。
3. **绑定接口不许同步做重活**；分析一律派执行面任务，绑定响应时间不得随仓大小增长。
4. **快照按 `repo_id` 存，不按 `binding_id` 存**；按绑定存等于放弃跨需求复用，成本回到「判定次数」量级。
5. **baseline 未命中或 stale 时回退现有现扫路径**，不许因为快照缺失就退化成「不判」。

### 11.12 验收

- 绑 5 个真实仓（含至少一个非 Java），绑定响应 **p95 < 500ms**，且卡片在 30s 内出「语言 / 服务名 / 端点数 / 上游数」。
- 同一仓被 2 个需求绑 → 第二次绑定**零解析**（`repo_baseline` 命中）。
- build 阶段新增文件后立刻 research → **不出现**「文件不存在」误判（dirty 指纹生效）。
- research 阶段 `_walk` 调用次数降为 0（快照命中）/ 兜底才 1（未命中），且 `all_sources` 截断信息在提示词里显式可见。
- 绑一个非 git 根目录 → 绑定卡片立即红标，**不影响绑定成功**（允许先绑后 clone）。

---

## 12. 绑定时统计口径（§11 的范围收窄）

### 12.1 范围：明确成六格，否则只做了一半

「接口（rpc, rest）及 mq（生产、消费）」展开就是 **2 类 × 2 侧 + 1 类 × 2 侧 = 6 格**。只做「暴露侧」是最常见的漏项，因为台账是**双边**的（`_CALLER_ROLES` / `_CALLEE_ROLES` 就是为这个存在的），而 `discover` 的全部产出都在调用侧。

| # | 格 | 含义 | 对端可解析性 |
|---|---|---|---|
| 1 | REST 暴露 | 本工程提供了哪些 HTTP 端点（Controller / handler / 路由注册） | 不需对端 |
| 2 | REST 调用 | 本工程调了谁（Feign / `RestTemplate` / `resty` / `axios` / `httpx`） | **需服务名**，单库常解不出 → 待配对 |
| 3 | RPC 暴露 | 本工程暴露了哪些 RPC 服务（Dubbo `@DubboService` / gRPC `XxxServiceImplBase` / proto service 实现） | 不需对端 |
| 4 | RPC 调用 | 本工程引用了谁（`@DubboReference` / gRPC stub） | **需接口全限定名**，通常可解析（比服务名可靠） |
| 5 | MQ 生产 | 本工程发了哪些 topic | 不需对端 |
| 6 | MQ 消费 | 本工程收了哪些 topic | 不需对端 |

### 12.2 现状：六格里能抽的有四格，RPC 两格是 0

| 格 | 现有实现 | 判定 |
|---|---|---|
| REST 暴露 | `endpoints._endpoint_paths`（L132） | ⚠️ 只认 Spring 注解 + 字符串字面量；非 Java 与 `${}` 拼接均取不到 |
| REST 调用 | `discover._scan_rest`（只认 `@FeignClient`） | ⚠️ Feign 以外（`RestTemplate`/`WebClient`）与非 Java 全无 |
| **RPC 暴露** | **无**。`_ROLE_PATTERNS` 只用它给路径打角色标签，从未抽出服务名/方法名 | ❌ 缺 |
| **RPC 调用** | **无**。`@DubboReference` 只作为 client 角色正则出现 | ❌ 缺 |
| MQ 生产 | `discover._PRODUCER_RE`（`*Template/*Producer.send("topic")`） | ⚠️ 只认第一个字符串实参 + 模板类名，重命名变量漏 |
| MQ 消费 | `discover._LISTENERS`（`@KafkaListener`/`@RocketMQMessageListener`/`@RabbitListener`/`@JmsListener`） | ⚠️ 只有 Spring |

**结论：这一刀不是「精简现有能力」，而是要先补 RPC 抽取器（两格从 0 到 1），并把 MQ/REST 的 `${}` 解开。**

### 12.3 最大的漏报源：`${}` 配置变量（MQ 尤其致命）

`discover._real_name` 明确排除含 `${}` 的值：

```python
return bool(v) and len(v) >= 4 and not any(ch in v for ch in "${}")
```

于是下面这种**企业里最常见的写法**一条都不算：

```java
@KafkaListener(topics = "${order.created.topic}")
public void onCreated(String msg) { ... }
```

`endpoints._build_index` 确实扫了 yml/properties 的字符串，但只把它们塞进 `literals` 做「字面量存在性」判断，**没有建立「变量名 → 真实值」的映射**。后果不是漏一条，而是：

- MQ 统计数严重偏低 → 用户读到「我们只用了 3 个 topic」，实际 40 个；
- REST 路径 `"${api.base}/pay"` 取不到 → 暴露侧少一堆端点；
- 而这些数字恰恰是用来判断「绑对没绑」的，低得离谱会让人误以为绑错了仓。

**必须做的配置解析**（绑定时一次性，成本秒级）：
1. 收集 `application*.yml/yaml/properties`、`bootstrap*.yml`、k8s ConfigMap、helm values 里的 `key: value`；
2. 建立 `变量名 → 值` 表，支持 `@KafkaListener(topics = "${order.created.topic}")` 与 `@Value("${a.b}")` 两种引用形态；
3. 代码侧的 `${x}` 用该表替换；替换成功的标 `confidence=exact`，查不到的**保留原占位符**并标 `unresolved`，**单独计数、不混进业务数**。

不做替换、只丢掉的写法必须被禁止——那等于把「我们解不出来」伪装成「这个工程没有」。

### 12.4 排除清单（口径要写进 API 文档，否则数字对不上没人信）

**不计入业务接口数，但单独列一格：**
- `/actuator/**`、`/health`、`/metrics`、`/swagger-ui/**`、`/v3/api-docs`、`/favicon.ico`、静态资源（`/static/**`、`/**/*.css|js|png`）
- 测试代码里的端点与 mock：`src/test/**`、`*Test.java`、`*_test.go`、`*.spec.ts`、`conftest.py`

**完全不统计：**
- 进程内方法调用、Spring Bean 之间的 `@Autowired` 调用（不是跨系统）
- protobuf 生成类本身（`*_pb2.py`、`*.pb.go`、`*Grpc.java`、`*OuterClass.java`）——**但它们里面的方法要算到调用侧**，否则 gRPC 调用侧又变 0
- 注释与字符串里的示例代码

**必须算，容易被漏的：**
- gRPC 服务端：`extends XxxServiceImplBase` 并 `@Override` 的方法（暴露侧）
- gRPC 客户端：`XxxGrpc.newBlockingStub(chan)` / `newStub(...)` 之后的调用（调用侧）
- Dubbo 2.7+：`@DubboService`（暴露）/ `@DubboReference`（调用）
- Dubbo ≤2.6：`@Service(...)` 只有**带 Dubbo 特有属性**（`version` / `interfaceClass` / `group`）时才算暴露 —— **裸 `@Service` 是 Spring bean，不能认**（认了会把每个 Service 类都算成 RPC 暴露，数字直接失真）

### 12.5 单库统计必然产出「待配对」事实，不许丢

单库视角下，调用侧对端解析不出来是**常态**而非异常：Feign 的 `name` 可能不等于仓库名，Nacos 服务名可能和 git 仓名无关，`@DubboReference` 可能只写了接口名没写应用名。

现有 `discover._scan_rest` 的处理是 `if not _real_name(hint): continue`——直接丢。绑定时统计**必须反过来**：

- 对端解析成功 → `peer_system = <服务名>`，`state = matched`
- 对端解析失败 → `peer_hint = <原始串>`，`state = dangling`，**保留**

理由：用户第二次补绑对端系统时，第一条边只能靠这条 dangling 事实接起来。丢了就永远接不上，而用户看到的是「明明两边都有代码，台账里一条都没有」。

### 12.6 覆盖率自评：宁标「可能不完整」，不给漂亮数字

一个 Java 仓只扫到 3 个端点，几乎必然是解析失败而不是真的只有 3 个。所以每格都要带自评：

| 自评字段 | 取值来源 |
|---|---|
| `adapter` | 哪个语言的抽取器出的（`spring` / `gin` / `nest` / `fastapi` / `unknown`） |
| `coverage` | `full`（有 T1 契约或产物） / `syntax_only`（只语法层） / `partial`（有 unresolved `${}` 或未识别技术栈） |
| `unresolved` | 解不出占位符 / 解析失败的条数（**必须非零就让 `coverage=partial`**） |
| `scanned_bytes` / `truncated` | 是否撞到 80MB 上限 / 4000 文件上限 |

界面上直接显示「38 个 REST 端点（语法层，**3 处路径含配置变量未解析**）」。这比「38」诚实，也让人知道该不该信。

### 12.7 存储：`repo_interaction_fact` 按仓存，不按绑定存

```
repo_interaction_fact
  repo_key   = (repo_id, commit, dirty)          # 与 §11.4 同键
  kind       = rest | rpc | mq
  side       = expose | call | produce | consume
  iface      = "POST /pos/pay" / "com.x.PayService:pay" / "topic: order.created"
  peer       = {system: "", hint: "", state: matched|dangling}
  evidence   = "rel/path:line"
  source     = idl | runtime | meta | syntax | bytecode
  confidence = exact | derived | heuristic | unresolved
  adapter    = spring | dubbo | grpc | gin | nest | fastapi | unknown
```

绑定卡片只读这张表的聚合（`GROUP BY kind, side`），**不现扫**。research 与台账准入用同一张表（`verify_iface` 未命中再回退现扫）。

### 12.8 与 §11 的关系：这一刀更干净，但有件事它替代不了

**更干净**：接口/MQ 清单是**与需求无关的确定性事实**，正是最适合绑定时算的东西。§11 里「仓画像」的说法太宽（语言、模块布局、关键类、README），收窄到六格后验收指标可量化，也不会踩「按需求 tokens 挑文件」那个不可缓存的雷。

**替代不了**：research 的 `realized_detection` 靠的是**关键类 + 源码候选集**（`_walk_feature` 返回的 `feature_classes` / `all_sources`），用来判「这个功能是不是已经实现了」。这是 L3（依赖需求关键词），**不在六格里**。所以：

> 绑定时统计接口，**不等于** research 不用再走一次仓库遍历。

不冲突的解法：**同一次 `os.walk` 顺手收集两样东西**——六格事实是正式产出（有验收指标），`all_sources` 是附带产物（有就用，没有就 research 时补，不阻塞绑定）。遍历本身才是瓶颈，多收集一份路径列表几乎不增加成本。

### 12.9 验收

- 六格计数逐格人工抽样 20 条对 file:line，**误报为 0**（漏报允许，但必须落在 `unresolved` 里可查）。
- 构造一个含 `${order.created.topic}` 的样例工程：解析后 MQ 消费数 = 配置里的真实值，`unresolved = 0`。
- 一个非 Java 仓（Go 或 TS）：六格里至少 `rest.expose` 非空，且 `adapter` 不是 `unknown`。
- 一个只写 `@Service`（无 Dubbo 属性）的 Spring 工程：`rpc.expose = 0`（不能把 bean 算成 RPC）。
- 对端解析失败的条数全部出现在 `dangling`，**不出现在丢弃计数里**。

### 12.10 新增红线

1. **六格缺一格 = 统计不完整**；只做暴露侧会让「单库统计」退化成「半个台账」。
2. **`${}` 必须尝试解析，不许直接丢**；解不出标 `unresolved` 并拉低 `coverage`，不许把「解不出」伪装成「没有」。
3. **裸 `@Service` 不算 RPC 暴露**；Dubbo 暴露只认 `@DubboService` 或带 `version/interfaceClass/group` 的 `@Service`。
4. **对端解析失败的事实必须保留为 `dangling`**；丢弃等于永久放弃跨系统配对。
5. **生成代码本身不计入暴露侧，但其调用要计入调用侧**（否则 gRPC 调用侧恒为 0）。
