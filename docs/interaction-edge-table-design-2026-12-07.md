# 跨系统交互边表（interaction_edge）设计展开

> 2026-12-07 · 对 `docs/code-interaction-graph-plan-2026-12-05.md` §9.3 的细化。
> 原文只给了 schema 与存储位置；本文补四件原文没定的东西：**边怎么产生、置信度怎么合成、
> 门禁怎么读、和台账条目怎么对齐**。
> 不改原文的结论：**不建图，边是台账行，不是图节点。**

---

## 0. 一句话

边表把「两个系统各有一条记录」变成「一条记录同时持有两侧的位置」。
后者才是「关联上」；前者只是「两边各自登记过」。

---

## 1. 它补的是哪个洞（用实测说）

`docs/semgrep-adoption-analysis-2026-12-07.md` §1.2 的实测：3 份台账、7 条记录，
`admission=bilateral` 为 **0**，`code_sides` 两侧角色互补为 **0**。

现有条目里最接近「一条边」的记录长这样：

```
id       = K-04b9c886
iface    = POST /pay（PayController）
caller   = 订单系统   caller_id = requirement_codebases:33788f395ec7
callee   = 支付系统   callee_id = requirement_codebases:5fd01044c9bc
code_sides = { 支付系统: ["role:controller"] }      # ← 只有一侧
admission  = single
```

它回答了「支付系统里有个 `/pay` 的 Controller」，没有回答「订单系统的哪个调用点调了它」。
`code_sides` 的值是 `role:controller`——一个**角色标签**，不是位置。

边表要产出的记录是：

```
key        = (订单系统, 支付系统, rest, "POST /pay")
sides      = {
  caller: "t_order_client/.../PayClient.java:31(invoke)",   # ← 新增的一侧
  callee: "t_payment_api/.../PayController.java:127(pay)",
}
state      = resolved
confidence = heuristic
```

差别不在字段多少，在**「两侧各自有位置」这件事被结构强制了**：
`sides` 是一个必须两键都有的字面量（`caller` / `callee`），缺一个就只能是 `dangling`。
现有 `code_sides` 的 `{system: [role]}` 结构允许只有一个键，所以「没关联」在数据上看起来是正常的。

---

## 2. 数据模型（逐字段）

原文 §9.3 的 schema：

```
interaction_edge
  key        = (caller_sys, callee_sys, kind, iface_key)
  sides      = {caller: evidence, callee: evidence}
  attrs      = {verb, path, topic, group, dto_fields[]}
  sources    = [S1, S1', S2, S3]
  confidence = exact | derived | heuristic | runtime
  state      = resolved | dangling | unreadable
  built_at / extractor_version / evidence[]
```

逐字段说明「为什么在，去掉会怎样」：

| 字段 | 为什么必须 | 去掉会怎样 |
|---|---|---|
| `caller_sys` / `callee_sys` | **同名路径不同服务**是常态（订单有 `/pay`，支付也有 `/pay`） | 只按 `iface_key` 建键，两个不同服务会被认为「同一条边」，重演 `order.paid` / `order_paid` 那类事故 |
| `kind` | REST / RPC / MQ 的匹配规则完全不同（路径段兼容 vs 类.方法 vs topic 精确） | 混在一张表里，`/pay` 会被拿去和 `topic: pay` 比 |
| `iface_key` | 已归一（`flow.iface_key`），三态动词 | 退回字符串相等，`GET/POST` 又会被当成同一条 |
| `sides` | **这是「关联上」的定义本身**：两侧各有位置 | 退回今天的 `{system: [role]}`，等于没关联 |
| `attrs` | 字段 diff / 幂等检查的输入；也是 UI 展示所需 | 只有身份没有内容，`payload_diff` 无从算 |
| `sources` | 一条边可被多档证据交叉验证（IDL + 字节码 + 运行态） | 无法回答「这条边凭什么成立」，也无法在证据升级后只重算受影响部分 |
| `confidence` | 决定这条边能不能支撑门禁结论（见 §4） | 一条正则猜的边和一条字节码证的边被判成一样重 |
| `state` | 区分「没找到」与「没能力找」 | `unreadable` 被当成 `dangling`，用户会去补一个不该补的对端 |
| `built_at` / `extractor_version` | 回答「在哪个 commit、用哪版抽取器算的」 | 改完代码后边不会过期，也无法解释结论漂移 |

**边的唯一键为什么是四元组**：`(caller_sys, callee_sys, kind, iface_key)`。
少了系统对，1:N 关系表达不了——一个支付端点被订单、售后、POS 三个系统调用，是三条边，不是一条。

---

## 3. 边怎么产生：五步 join（原文没写，这里定）

原文 §3.5 给了「Resolve / Join」的五个动作，但没给顺序。**顺序是这套方案成败的关键**，
因为它和现有 `verify_bilateral` 的顺序相反。

### Step 0 事实归一

两侧各自产出 `InteractionFact`（§10.5 的 IR）：

```python
InteractionFact(
    key=IfaceKey(kind="rest", verb="POST", path="/pay"),
    side="caller",                    # 由 adapter 声明，不由平台正则推断
    system_hint="pay-service",        # Feign name / 域名 / proto package
    evidence="t_order_client/.../PayClient.java:31",
    source="syntax",
    confidence="heuristic",
)
```

`side` 必须由 adapter 给。上一轮 Semgrep 实测已经证明：同一条 `$R.$M($P, ...)` 规则
会同时命中 Go 的 `r.POST("/pay/:id")`（服务端）和 `c.R().Post("/pay/1")`（客户端），
**引擎自己分不出角色**。谁声明 side，谁负责。

### Step 1 系统归属（先做，不是最后做）

`system_hint` → `binding_id`，三级优先：

1. 注册中心元数据（Nacos/Consul 的 service → git 仓信息）；
2. 仓库名 / 别名（复用 `binding_aliases`）；
3. 人工映射表（落库，可审计）。

**映射不到不许猜**：边保留为 `dangling` + `peer_hint`，与 §3.5 一致。

### Step 2 方向配平

只允许 `caller` 侧 fact 与 `callee` 侧 fact 配对，且 `caller_sys != callee_sys`。
同一系统内的 client + controller（BFF 自转发、网关内部调用）**不产边**——
它不是跨系统契约，硬配会把内部调用算成外部依赖。

### Step 3 键匹配（宽松分桶，严格判定）

- 分桶用 `blocking_key`（抹非字母数字），只为把候选缩到可比较的规模；
- 判定用 `iface_key` + `same_iface`（动词三态、路径段兼容、topic 精确），**复用现有函数，不新写一套**。

### Step 4 消歧（并列不合并）

一个 caller fact 命中多个 callee fact 时，按顺序比：

1. 系统归属是否 `exact`（注册中心给的 vs 人工表猜的）；
2. 路径是完全相等还是段兼容；
3. `dto_fields` 交集大小；
4. 两侧证据档位。

**并列第一 → 不合并**，两条都留，标 `ambiguous`，进人工确认。
这条纪律与 `merge._find_match` 的「歧义不合并」一致。

### Step 5 定边

```
confidence = min(两侧 confidence)      # 不是平均，不是最大
state =
  resolved   两侧都有 evidence 且 side 互补
  dangling   只有一侧（含外部系统永远没有 callee 侧）
  unreadable 某侧 capability 不足，根本没能力产 fact
```

**为什么置信度取 min**：一条边的强度由最弱一环决定。callee 是字节码 `exact`、caller 是正则
`heuristic`，整条边只能 `heuristic`。取平均会把「猜的一侧」洗成「还行」，取最大更糟。

---

## 4. 门禁怎么读（三态 × 置信度）

这是边表与现有判定语义的接缝，必须写死，否则又会变成第二套判据源。

| state | confidence | 可判 True | 可判 False | 用在何处 |
|---|---|---|---|---|
| `resolved` | 两侧 ≥ `derived` | ✅ | ✅（仅当两侧都覆盖全仓且同一 commit） | `bilateral` 准入、接口存在性 |
| `resolved` | 任一侧 `heuristic` | ✅ | ❌ | 只能作正向证据 |
| `dangling` | — | ❌ | ❌ | 只提示「疑似漏配」，进 `pending` |
| `unreadable` | — | ❌ | ❌ | 必须出现在 `capability`，不得静默 |

**硬规则：边表能证真，不能单独证假。** 理由：边表可能漏抽（动态路由、AOP、组合注解、APT 生成），
「表里没有这条边」与「代码里没有这个端点」是两件事。判否仍要满足现有的
「所有参与判定的库 capability ≥ source 且都查过」，边表只是**多一个正向证据源**，
不是替代品。

这条与 `endpoints.py:11` 的纪律原文一致：「只有所有绑定库都可查，且每一处都查不到才判 False」。

---

## 5. 和台账条目、漏写清单的三方对齐

边表真正的价值在这一节：它把「关联」和「漏写」变成同一张表的两个方向。

| 情况 | 含义 | 现有归口 | 新动作 |
|---|---|---|---|
| 条目有、边有 | 声称与代码一致 | `admission=bilateral` | 条目自动补 `sides` 与 `confidence` |
| 条目有、边无 | 声称了但代码里没有 | `external` / `designed` / `unverifiable` | 保持「正式但未关联」，UI 明确标 `declared_only` |
| 边有、条目无 | 代码里有但没人写 | `discover` 漏写清单 | 从「扫全仓」变成「查边表差集」，`_FACT_CACHE` 可退役 |
| 边无、条目无 | 两边都没有 | — | 无动作 |

对齐键：`(kind, iface_key)` + 方向（`direction` 与 `caller_sys/callee_sys` 互相校验）。
一个端点被多个系统调用时，条目可以一条对多条边——**这是允许的**，因为条目是「一条契约」，
边是「N 个调用方」。不要为了 1:1 把边合并。

这样 `discover_adopt_rate`（accuracy plan 的指标）才有分母：漏写清单的每一条，都能指到
一条具体的 `dangling` 边或一个 `observed_only` 差集项。

---

## 6. 七个坑（每条都会静默出错）

| # | 坑 | 表现 | 处理 |
|---|---|---|---|
| 1 | 同名路径不同服务 | 订单 `/pay` 与支付 `/pay` 被配成一条边 | 键含系统对；Step 1 先消解服务名 |
| 2 | 一个端点多个调用方 | 只建一条边，漏掉另外两个系统 | 键是四元组，1:N 合法 |
| 3 | 网关前缀 | caller 写 `/api/v1/pay`，callee 注册 `/pay` | 复用 `_GENERIC_PATH_SEGS` 剥离；网关改写另记 `rewrite`，且**网关边不参与判否**（§10.7①） |
| 4 | MQ 环境前缀 | `prod.order.paid` vs `order.paid` | 只剥环境前缀，**不剥业务分隔符**（与 accuracy plan §2.2 一致） |
| 5 | 外部系统 | `ext:xxx` 永远没有 callee 侧 | `dangling` 是**合法终态**，不是缺陷；UI 不提示「补代码」 |
| 6 | 双向契约 | A→B 与 B→A 是两条边 | 不合并；方向由 Step 2 决定 |
| 7 | 动态路由 / AOP | `r.Any(prefix+"/*path")`、`PathPattern` | 只能出 `heuristic`，永不出 `exact`（§10.7④） |

补充一个不是坑但容易误判的：**同一系统内 client + controller 同时存在**（网关/BFF 转发）。
Step 2 直接排除，不要靠角色标签去猜。

---

## 7. 存储、失效、查询

### 7.1 存储（P0 文件，P1 表）

- P0：`data/interactions/<repo>/<commit>.json` + 指针文件。理由与 `stage_doc_revisions` 同：
  **产出只 append，指针才移动**；`build_sandbox` 的 worktree 路径每次都变，只有 `(repo, commit)` 稳定。
- P1：SurrealDB `interaction_edges`，`DEFINE INDEX ... UNIQUE` 于四元组。
  **不建关系表、不做图遍历**——三种查询都是 `WHERE` + 两次 join。

### 7.2 失效

- 键里带 `commit` + dirty 指纹（§11.4），不用 TTL 猜；
- 失效唯一入口仍是 `evidence.invalidate_bindings()`（红线 15），内部追加 `edges.invalidate(roots)`，
  **不新增第二个「记得清」的地方**；
- 边界条件：边不存「结论」，只存「在哪个 commit、用哪档证据算的」。结论永远由读侧派生
  （红线 20）。

### 7.3 查询

```python
edges_between(a, b)                 # 邻接
resolve_iface(iface, direction)     # 点查
impact(sys, depth=2)               # 两跳反向可达
observed_only(requirement_id)      # 边表 - 台账条目 = 漏写
declared_only(requirement_id)      # 台账条目 - 边表 = 未关联
```

给模型的是**工具**不是整图（§3.7），整图塞提示词既贵又稀释注意力。

---

## 8. 落地切片（比 §9.6 更细）

| 刀 | 范围 | 产出 | 验收 |
|---|---|---|---|
| 第 1 刀（3 天） | 只做「同一需求的两个绑定之间」，Java only，S3 语法层 | 边表 JSON + `edges_between` + `admit_iface` 读边 | 同一批需求从 0/7 到「至少 1 条 resolved 且两侧都有 file:line」 |
| 第 2 刀（1 周） | 接 S1′（字节码 / IDL），confidence 升级 | 同一批边 confidence 从 `heuristic` 升到 `derived`/`exact` | 升级后的边数与升级前一致（只升置信度，不新增误报） |
| 第 3 刀（1 周） | `discover` 换边表 | `observed_only` 差集 | 漏写清单每条可点到边；`_FACT_CACHE` 退役 |
| 第 4 刀 | 外部系统 / 网关 / 多语言 | `dangling` 明细 + `rewrite` | `ext:xxx` 不出现在「待补代码」提示里 |

**第 1 刀的验收必须能证伪**：如果边表接上后 `resolved` 仍是 0，说明问题不在「没有边表」，
而在 Step 1（服务名映射）或 Step 2（角色判定）——那就先修映射，不要继续加解析器。
这是这套方案唯一能自我证伪的地方，别跳过。

---

## 9. 与红线的对照

| 红线 | 本设计如何遵守 |
|---|---|
| 3 单一判据源 | 边只是事实；判定仍走 `verdict.evaluate` / `same_iface`；不在边层写 severity |
| 6 不编数 | `dangling` / `unreadable` 分开计；`resolved` 必须两侧有位置，不用「疑似」凑数 |
| 15 唯一失效入口 | `invalidate_bindings()` 内追加，不新开清理路径 |
| 20 读侧派生 | 边不存结论，`state` / `confidence` 是抽取时的事实属性，不是判定结果 |
| 22 目录判据 | 边按 `(repo, commit)` 定位快照，沿用 `is_git_root` |
| 执行面/控制面 | 建边（读源码 / 产物 / HTTP）属执行面，登记 `EXECUTION_ONLY_RULES` |

---

## 附：一句话判断

**边表不是「多加一张表」，是把「关联」从形容词变成字段。** 现在的台账可以合法地不关联
（四类正式准入里三类不要求），边表的意义是让「没有关联」这件事**在数据上可见、可计数、可收敛**——
这恰好是 accuracy plan 四个误差面一直缺的分母。
