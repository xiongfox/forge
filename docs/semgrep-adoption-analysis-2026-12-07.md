# forge 引入 Semgrep 的可行性分析

> 2026-12-07 · 焦点：**Semgrep 能否解决「跨系统台账」的问题**。
> 结论口径：只回答「能 / 不能 / 能到哪一格」，不给「引入一个更强的工具」这类正确但无用的判断。
> 证据：本机实测 Semgrep **1.188.0**（`--metrics=off --disable-version-check`，全离线）+ 现有代码逐处核对。

---

## 0. 结论先行

1. **不能。** 台账的本质是**跨仓 join**（把 A 仓的调用方事实与 B 仓的被调方事实按 wire 身份接起来），
   Semgrep 的本质是**单 target 内的模式匹配**。它没有「系统」概念、没有「服务名 → 绑定」映射、
   没有「调用方 / 被调方」的角色语义，也没有「两侧是否同一件事」的判定。这四件事恰好是台账的全部难点。
2. **它能碰到的只有一段**：`endpoints._build_index` / `discover._scan_repo` 里「从源码里抽出交互形态」
   这个动作（`docs/code-interaction-graph-plan-2026-12-05.md` §10.4 的 **T4 语法层**）。
   而这一段在台账准确性的排序里排在最后——`contract-ledger-accuracy-plan-2026-12-06.md` 的 L1–L4
   （身份 / 判定 / 归并 / 度量）它一格都不贡献。
3. **真正适配的位置不是「台账」，是「契约执法」**：给定已确认的契约，检查代码有没有照着做
   （调用方 Feign 方法签名是否带 `orderNo`、是否有幂等/重试 annotate）。
   这是台账的**下游消费**，是一个新门禁，不是台账准确率的解药。

一句话：**Semgrep 是「执法工具」，不是「推导工具」；forge 缺的是推导。**

### 0.1 「forge 缺推导」这句话的可操作定义与依据

「推导」在这里不是修辞，指抽取之后的三步运算，缺一不可：

1. **身份判定**：两段描述是不是同一个端点 / 同一个 topic（`flow.iface_key` + `same_iface`）；
2. **跨仓配对**：哪一侧是调用方、哪一侧是提供方、分属哪个 binding（`verify_bilateral:551`）；
3. **语义比对**：两侧对同一维度的说法一致不一致（`contract.py` + `rules.findings`）。

这三步都**以抽取结果为输入**，且都**不是抽取**。依据有四条：

**依据一：verb 从来不是「抽不到」，是「抽到了被丢掉」。**
`_endpoint_routes`（`endpoints.py:192`）早就返回 `(verb, path)` 二元组，`_build_index` 原先却只拿 path
建键。这不是抽取能力问题，是表示层把已有信息丢了。代码注释自己写了这个来龙去脉（`:84`
「原先只按路径建索引」）。**同一份抽取结果，改表示与判定，误报就消了**——这是「瓶颈在判定」的自证。

**依据二：四个误差面的根因全部定位在判定侧。**
`contract-ledger-accuracy-plan` §2 逐条给了根因：假阳是 `iface_identity` 丢动词、假阴是 `_covered`
用 `same_iface` 把 `POST` 判成「已被 `GET` 覆盖」、假一致是 MQ 键抹分隔符、假分歧是 `_norm_value`
没有同义表。**四条没有一条是「正则认不出这种写法」。** L1 落地后「`missing: []` 变
`absent_dims: ['幂等','补偿']`」，抽取代码未动，结论就对了。

**依据三：团队自己的检测器回归集，0 条测「抽取宽度」。**
`tests/accuracy/` 的 15 个变异体里，只有 #10（类名改字母）、#11（真文件名 + 编造目录）与「存在性」
相关，且都是**证据文件**的存在性，不是交互形态抽取；其余 13 条全部在身份 / 方向 / 归并 / 比对 /
行号 / 阶段纪律上。如果抽取宽度是真瓶颈，变异集里应该有「注解写法变体 / 多语言 / 框架差异」——一条都没有。
**风险面是团队自己定义的，它没把抽取列进去。**

**依据四：配对的输入有一半不在代码里。**
`verify_bilateral:551` 的判据是 `c["id"] != e["id"]`，这个 `id` 来自绑定库表，不来自源码。
Semgrep 的 finding 只有 `path`。所以即使抽取 100% 正确，「配对」这一步的输入仍然缺一半——
这是作用域问题，不是能力问题。

**反证（如果这句话错了，应该看到什么）**：若 forge 真缺抽取，那么只改判定层时核心指标应当不动。
事实相反——L1 把 verb 改成三态后，`GET/POST /pay/pos` 从「同一」变「不同」、漏写清单多报一批
（`contract-ledger-accuracy-plan` §5.P0「回归风险」已预告这一点），而抽取一行没改。

**这句话在什么情况下失效（三条边界）：**

| 条件 | 那时缺的是什么 | Semgrep 有用吗 |
|---|---|---|
| 要支持非 Java 栈（Go / TS / Python 仓） | 方案确实变成「缺抽取」 | 有用，但 ast-grep 更划算 |
| 问题从「这条边成不成立」变成「这条边有没有被正确实现」 | 契约执法（新能力） | **这才是它的主场** |
| 需要解 `${order.created.topic}` 这类配置占位符 | 配置解析，不是模式匹配 | 无用（实测前后解析率不变） |

**结论的准确表述**：不是「forge 不会从代码里找东西」，而是「forge 现有的抽取（Java 单栈）已经够用，
甚至信息有冗余；它缺的是抽取之后那三步，而 Semgrep 只做抽取」。若嫌「推导」这个词空，
可以直接替换成「身份判定 + 跨仓配对 + 语义比对」，全文结论不变。

---

## 1. 先把「跨系统台账的问题」拆成五段

不看代码容易把问题说成「正则太弱」。逐处核对后，台账实际是五段流水线，每段的问题性质不同：

| # | 环节 | 实现 | 问题性质 | 是「找代码」吗 |
|---|---|---|---|---|
| 1 | 身份归一 | `flow.iface_key`（`flow.py:298`）把散文里的 `POST /pay/pos` / `topic: order.paid` 归成 `(kind, key, verb)` | 文本归一 + 三态动词 | ❌ 纯文本 |
| 2 | 存在性核验 | `endpoints.verify_iface`（`:451`）逐仓建索引，按 `(verb, segs)` 命中；`_ready`（`:334`）决定「这个仓可不可判」 | **抽取** + 能力边界 | ✅ 是 |
| 3 | 双侧准核 | `verify_bilateral`（`:502`）要求「一侧 client/producer、另一侧 controller/consumer，且分属不同 binding」 | **跨仓 join** + 角色 | ⚠️ 一半 |
| 4 | 漏写反查 | `discover`（`_FEIGN_RE:57` / `_LISTENERS:60` / `_PRODUCER_RE:70`）扫代码，`_resolve_bound_system`（`:243`）把服务名落到绑定 | **抽取 + 名称消解** | ⚠️ 一半 |
| 5 | 比对 / 归并 | `contract.py` 拆 `字段/时机/幂等/补偿` 五维，`rules.py` + `config/contract_rules.yaml`（6 条规则）判矛盾，`merge.py` 判是否同一条 | **自然语言语义** | ❌ 完全不是 |

`contract-ledger-accuracy-plan` 的四个误差面（假阳 / 假阴 / 假一致 / 假分歧）分别落在 1/2/3/5 上，
**没有一个落在「正则写得不够好」上**。这是判断 Semgrep 价值的基准线。

### 1.1 台账是 join，不是 search

现有代码里最能说明问题的是 `verify_bilateral` 的配对条件（`:551`）：

```python
pair = next(((c, e) for c in callers for e in callees if c["id"] != e["id"]), None)
```

这一行要求两侧的 binding id **不同**。也就是说：即使 Semgrep 把两侧的 `@PostMapping("/pos/pay")`
和 `@FeignClient` 都百分之百抽对了，**把它们配成一条边仍然是 forge 自己的代码**。
Semgrep 的输出是「某文件某行匹配了某规则」，不是「A 系统的这条调用等于 B 系统的那个端点」。

---

### 1.2 现阶段实测：0 条达到 `bilateral`

「跨系统台账没有关联上」不是推断，可以用 forge 自己的准入判据 + 库里的数据说清楚。

**判据（唯一来源）**：`admit_iface`（`endpoints.py:576`）把「正式契约」定义为四种准入之一：

| admission | 是否正式 | 是否要求两侧关联 | 原文 |
|---|---|---|---|
| `bilateral` | ✅ | **是** | 「双侧角色一致命中——最强证据」 |
| `designed` | ✅ | **否** | 「本轮才要建的接口，代码里当然还没有」 |
| `external` | ✅ | **否** | 「对端是外部系统（无代码可核），只能人工确认」 |
| `unverifiable` | ✅ | **否** | 「识别不出接口形态，核不了」 |
| `single` / `unreadable` / `absent` | ❌ 候选 | — | 「证据不足以称为契约」 |

**四类正式准入里，三类不要求两侧关联。** 这是制度层面的定性：台账在设计上允许「未关联」成为正式状态。

**数据（本机副本，2026-12-07 14:2x）**：10 个需求 → 3 份台账（其中 1 份 `bound_systems=null`、`entries=[]`），
有内容的 2 份共 **7 条记录**（3 条 entries + 4 条 candidates）：

| 指标 | 实测 | 说明 |
|---|---|---|
| `admission=bilateral` | **0 / 7** | 没有一条达到「双侧角色互补」 |
| `code_sides` 两侧都非空 | **1 / 7** | 唯一一条（`K-133bb6cc`）两侧都是 `role:controller`，按 `verify_bilateral:514` 的口径「证明不了这是一条跨系统契约」，故判 `single` |
| `code_sides` 为空或只有一侧 | **6 / 7** | 代码侧事实只有单边 |
| `iface` 含「待确认」占位符 | **2 / 3** entries | `POST <对端路径待确认>`、`topic: <对端Topic待确认>` |
| `peer_unresearched=true` | **7 / 7** | 对端从未调研 |
| `evidence_sides` 只覆盖申报侧 | **7 / 7** | 证据路径全部落在 `source` 那一侧 |

**结构**：条目 schema 里没有「调用点 ↔ 端点」的配对字段。`code_sides` 只到
`{binding_id: ["role:client"]}`，`evidence_sides` 只到 `{binding_id: [路径字符串]}`。
也就是说，**即使 UI 说「两侧各就各位」，也点不到「A 仓第 42 行的 Feign 方法 ↔ B 仓第 17 行的 Controller 方法」**——
这条边在数据结构里不存在，不是展示层没做。

**可直接引用的结论句**：

> 按 forge 自身的准入判据，跨系统契约的成立条件是 `admission=bilateral`（同一接口在两个不同绑定里
> 分别以调用方 / 提供方角色命中）。当前库内 3 份台账、7 条记录中，达到该条件的为 **0 条**；
> `code_sides` 两侧角色互补的为 **0 条**。因此现阶段「跨系统契约台账」在数据上等价于
> 「单侧登记 + 对端待调研」，其中 `external` / `unverifiable` 两类属于**制度允许的未关联状态**。

**定性：这不是 bug，是当前设计的边界。** 台账从 research 正文 ingest（`sync_ledger_from_research`），
一侧事实来自人写的正文，另一侧只能靠「同 iface 在另一个仓里命中」补——出向模型下对端不申报，
就必然停在单侧。要真正「关联上」，需要的是「调用点 → 端点」的显式边（CIG 方案 §9 的边表），
而不是更强的模式匹配。

---

## 2. Semgrep 的真实能力边界（实测，不是转述）

### 2.1 版本与许可（先排除合规风险）

| 项 | 事实 | 对 forge 的含义 |
|---|---|---|
| 引擎 | Semgrep CE **LGPL-2.1** | 以**独立子进程**调用（`semgrep scan`）可随 MIT 项目分发，但 NOTICE 需声明并提供源码获取方式 |
| 跨文件 / 跨函数 | **Pro Engine**（专有），需 `semgrep login` + `semgrep install-semgrep-pro` | 开源版用户装不了；商业许可按人计费 |
| Registry 规则（`semgrep-rules`） | **Semgrep Rules License v1.0**：仅限内部业务使用，**禁止分发、禁止作为服务提供** | ⚠️ **不能把官方规则打包进 forge 仓库**，只能自写规则 |
| Pro 的 interfile 语言 | C/C++/C#/Go/Java/JS/TS/Kotlin/Python | 覆盖够，但要付费 |
| 降级行为 | 跨文件扫描 >5GB 内存或 >3h 超时 → **静默回退单文件** | 判定依据会「不知情地变浅」，对门禁是硬伤 |

### 2.2 实测：CE 到底能做到哪一步

样本：4 个 Java 文件（Controller / Feign / KafkaListener / 常量类）+ 1 个 yml，6 条规则。

```java
@RestController
@RequestMapping(Constants.API_PREFIX + "/pay")   // 跨文件常量
public class PayController {
    private static final String SUB = "/pos";    // 同文件常量
    @PostMapping(SUB + "/single")  ...           // 同文件拼接
    @GetMapping(Constants.PAY_TAG + "/query") ...// 跨文件拼接
    @PostMapping("/plain") ...
}

@FeignClient(name = "pay-service", path = "/pay")
public interface PayClient { @PostMapping("/single") String singlePay(); }

@KafkaListener(topics = "${order.created.topic}")
```

结果（`semgrep scan --config rules/java.yml repo --json`，`total_time 0.318s` / `max_memory 104MB`）：

| 规则 | 期望 | 实际 | 说明 |
|---|---|---|---|
| `@PostMapping("/pos/single")` 命中 `SUB + "/single"` | 命中 | ✅ **命中** | CE 的**同文件**常量传播有效 |
| `@GetMapping("/pos/query")` 命中 `Constants.PAY_TAG + "/query"` | 命中 | ❌ **未命中** | **跨文件常量 CE 不折叠**（官方文档：CE 仅 intrafile） |
| `@KafkaListener(topics = "order.created.v1")` | 命中 | ❌ **未命中** | Semgrep 不读 yml，`${}` 原样保留 |
| `@FeignClient(name=$N, path=$P)` | 抽取 | ✅ 命中，`name="pay-service"` | 服务名抽得出，**落到哪个绑定仍要 forge 自己做** |
| `@RequestMapping($P)` | 抽取 | ✅ 命中，但值是原文 `Constants.API_PREFIX + "/pay"` | metavariable 给的是源码文本，不是折叠后的值 |
| 跨函数 taint（`run() → src() → sink()`） | 命中 | ❌ **未命中**（只命中同函数的 `sameFunc`） | CE 的数据流不跨函数；官方把 interprocedural 归给 Pro |

多语言实测（同一批规则加 `languages: [go]` / `[ts]`）：

```go
r.POST("/pay/:id", payHandler)   // 服务端注册
c.R().Post("/pay/1")             // 客户端调用
```

一条 `$R.$M($P, ...)` **同时命中这两行**。也就是说：**Semgrep 认得出「有人在用这个路径」，
认不出「谁是调用方、谁是提供方」**。而 `verify_bilateral` 的全部价值就在这个区分上
（否则「双方都引用了同一个 DTO」就会被当成契约成立，见 `endpoints.py:514` 的注释）。

### 2.3 能力的准确表述

> **CE = 单文件、语法层、可含同文件常量传播与同文件污点；跨文件靠 Pro（专有）；不论哪一档，都不做「跨仓库的身份 join」与「两侧语义一致」。**

这不是版本不够新——是产品定位：Semgrep 的消费者是 AppSec（在**一个仓库**里找漏洞），
forge 的消费者是架构治理（在**多个仓库之间**对齐契约）。

---

## 3. 逐格对照：九个环节，Semgrep 能碰几个

判定口径：✅ 能替代现有实现；⚠️ 只能改善一段；❌ 无关。

| 台账环节 | 现状 | Semgrep | 判定与理由 |
|---|---|---|---|
| 身份归一（动词三态 / topic 精确键） | `flow.iface_key` | 不做 | ❌ 这是散文 → 键，Semgrep 只认代码 |
| 端点抽取（REST 暴露） | `_endpoint_paths` 正则 + 字面量 | 规则匹配 + **同文件**常量折叠 | ⚠️ 有真实增量：`private static final String SUB` 这类能折叠；`Constants.X` 与 `${api.base}` 仍要自己解 |
| 自定义组合注解 | 正则认不出 `@MyGetMapping` | 直接写 `@MyGetMapping($P)` 即可 | ⚠️ 真实增量（比 ClassGraph 的 `@AliasFor` 限制更省事） |
| 角色判定（caller / callee） | `_ROLE_PATTERNS`（`:101`） | **实测区分不了** Go 的 `r.POST` 与 `c.R().Post` | ❌ 要类型约束，CE 的类型信息不足 |
| 双侧准核 | `verify_bilateral` | 无系统 / 绑定概念 | ❌ 这是 join，Semgrep 的输出不是事实 |
| 漏写反查（Feign / MQ） | 三个正则 + `${}` 直接丢 | 抽取面更宽（多语言、多框架），但 **`${}` 仍解不出** | ⚠️ 只改善「宽度」，不改善最大漏报源 |
| 服务名 → 绑定 | `_resolve_bound_system` + `binding_aliases` | 不做 | ❌ 这是组织映射，不是代码模式 |
| 契约维度比对 / 归并 | `contract.py` / `rules.py` / `merge.py` | 不做 | ❌ 自然语言，零关系 |
| 判否的能力边界 | `_ready` + `capability` + `unindexed` | 只有「匹配到 / 没匹配到」 | ❌ 反而更危险：Semgrep 的「没匹配」同样不能等于「不存在」 |
| 时效（在哪个 commit 成立） | 缓存 600s，条目不带 commit | `--baseline-commit` 可借 | ⚠️ 唯一值得单独借的机制 |
| 度量（四个误差面） | `effect_metrics.contract_metrics` | 不做 | ❌ 无关 |

**能替代现有实现的：0 格。能改善一段的：4 格。无关：6 格。**

---

## 4. 三个看起来能、其实不能的误判

### 4.1 「Semgrep 规则表可以当 `contract_rules.yaml` 用」

不能。两者形态像（`id / severity / message / pattern`），**匹配对象完全不同**：

- `contract_rules.yaml` 判的是**两份自然语言契约**（`幂等：以 orderNo 去重` vs `幂等：以订单号去重`）；
- Semgrep 规则判的是**代码 AST**。

把语义判断换成 AST 匹配，等于把「两侧说法一致吗」偷换成「代码长这样吗」，
正好违反 `contract-ledger-accuracy-plan` §6.2「不引入第二套判据源」。

### 4.2 「把两个仓一起传给 Semgrep 就能跨系统」

不能，三层原因：

1. **符号会撞**：两个仓常共用包名（`com.x.pay` 在 pay-api 与 pay-web 里都有），Pro 的 interfile
   把文件放进同一解析上下文时，同名类会互相遮蔽——诊断信息里无法区分「A 仓的 PayService」
   与「B 仓的 PayService」。
2. **没有系统归属**：Semgrep 的 finding 只有 `path`。要变成「这条边属于 caller=订单、callee=支付」，
   需要 forge 自己的 `binding → local_path` 映射，而这条映射来自**库表**，不在代码里。
3. **没有角色语义**：见 §2.2 的 Go 实验，同一条规则同时命中服务端与客户端。
   `side` 必须由 adapter 声明（`code-interaction-graph-plan` §10.5 已写死这条纪律）。

### 4.3 「Semgrep 扫不到，就可以判这条接口是杜撰」

这是最危险的一条，直接撞 forge 的核心纪律「宁可不判，不可误杀」。

Semgrep 的「没匹配」至少有五种成因，且**都不报错**：动态路由（`r.Any(prefix+"/*path")`）、
AOP 改路径、`@AliasFor` 组合注解、APT/Lombok 生成的方法、规则没覆盖该框架。
现有 `_ready`（`:334`）的注释已经把这件事写清楚了：

> 扫描器只认 Spring 映射注解 / 字符串字面量 / 类型声明……此时「查不到」并不等于「不存在」，必须退回 `None`。

换引擎不改变这条；**换引擎只会让人误以为「更准了」而放松 `capability` 的约束**——这是引入 Semgrep
最大的组织风险，比技术风险更贵。

---

## 5. 真正适配的两个位置

### 5.1 位置 A：`factsources` 的 T4 adapter（抽取）

落点：`forge/factsources/source.py`（方案 B 预留的位置），输出转成统一 IR：

```python
InteractionFact(
    key=IfaceKey(kind="rest", verb="POST", path="/pay/pos"),
    side="callee",                # 由 adapter 声明，不由规则推断
    system_hint="",               # Semgrep 给不出，留空 → 交给 _resolve_bound_system
    payload_ref="", payload_fields=(),
    evidence="pay-web/.../PayController.java:42",
    source="syntax",
    confidence="derived",         # 语法层永不 exact
)
```

**但这里有一个更划算的替代**：forge 已经带了 `config/skills/ast-grep/`，ast-grep 同样是
tree-sitter + YAML 规则 + metavariable + JSON 输出，单二进制、MIT、无 Python 依赖。

| 维度 | 现有正则 | ast-grep | Semgrep CE | Semgrep Pro |
|---|---|---|---|---|
| 依赖 | 0 | Rust 单二进制 | Python + core（~100MB） | + 账号 + 商业许可 |
| 规则许可 | — | 自写 | 自写（registry 规则禁分发） | 同 |
| 语法级匹配 | 弱 | 强 | 强 | 强 |
| 同文件常量折叠 | ❌ | ❌ | ✅ | ✅ |
| 跨文件常量 | ❌ | ❌ | ❌ | ✅ |
| 跨函数数据流 | ❌ | ❌ | ❌（实测） | ✅（实验性） |
| 多语言 | ❌ | 30+ | 30+ | 30+ |
| 项目已有基础 | 是 | **有 skill 正文** | 无 | 无 |
| 纯离线 | 是 | 是 | 是 | 否（需 login） |

结论：**要做「多语言抽取」，先做 ast-grep，不要先上 Semgrep。** Semgrep 相对 ast-grep 的独占能力只有
「同文件常量折叠」与「CE 的 taint」——而 taint 在台账里没有消费点（forge 不追污点传播），
常量折叠可以先按「同文件 `static final` 表」用几十行 Python 补掉。

### 5.2 位置 B：契约执法（这才是 Semgrep 的主场）

这是本次分析里唯一「值得为 Semgrep 单独引入」的结论，且它不是台账的修补，是新能力：

| 契约里已确认的事 | Semgrep 能做的执法 | 落点 |
|---|---|---|
| `POST /pay/pos` 必带 `orderNo` | 规则：调用方 `@PostMapping...` 方法的参数里必须有 `orderNo` | 新增门禁 `contract_enforcement` |
| 幂等键 = `orderNo` | 规则：实现方方法上必须有 `@Idempotent` / 手写去重分支 | 同上 |
| 同步返回 | 规则：不得出现 `@Async` / `CompletableFuture` 返回 | 同上 |
| 不得直连对端库 | 规则：`jdbc:` 里出现对端 schema 名 | 同 forge 已有的 `db-direct` 类检查 |

这条能力的价值：**台账把「说好的」沉淀下来，执法把「做到的」核出来**，两者相加才是闭环。
但它有一个硬边界——CE 只能做「单文件签名级」检查；「调用点有没有真的传」需要跨文件，要 Pro。

**诚实的定位**：如果只买 CE，执法只能做到「接口定义处」，做不到「每个调用点」。
这仍然有价值（签名是契约的入口），但不要对用户承诺「全链路合规」。

---

## 6. 如果要做，最小 POC（1–2 人日）

### 6.1 范围

- 2 个真实仓：1 个 Java（Spring + Feign + Kafka）、1 个 Go（gin + resty）。
- 6 条规则：REST 暴露 / REST 调用 / Feign 声明 / MQ 消费 / MQ 生产 / 自定义组合注解。
- **不接判定**，只产出 `InteractionFact` 落 JSON，与现有 `_build_index` 结果做对比。

### 6.2 验收（缺一条就算失败）

1. 六格（REST 暴露/调用、RPC 暴露/调用、MQ 生产/消费）逐格抽样 20 条对 `file:line`，**误报 = 0**；
   漏报允许，但必须落在 `unresolved` 里可查（沿用 §12.6 的 coverage 自评）。
2. `${order.created.topic}` 这类占位符：**Semgrep 前后解析率不变**（因为它不读配置）——
   这一条是「别把 Semgrep 当万能」的对照项，故意留着。
3. 同一批契约重跑 `verify_iface`：`verdict=False` 数量与误杀数**零变化**（新引擎只许加「真」，不许加「假」）。
4. 耗时：单仓全量 ≤ 现有正则的 5 倍；只扫「含交互注解的文件」时 ≤ 2 倍。

### 6.3 改动面（如果 POC 通过）

| 位置 | 改动 |
|---|---|
| 新增 `forge/factsources/semgrep_adapter.py` | 调 CLI（`--json --metrics=off --disable-version-check`），parser 输出 → `InteractionFact` |
| 新增 `forge/factsources/rules/*.yml` | **自写**规则；禁止 vendor `semgrep-rules`（许可） |
| `ledger/endpoints.py:_build_index` | 保留正则作兜底；adapter 可用时优先，不可用即回退（行为不回退） |
| `ledger/discover.py:_scan_repo` | 同上，`_FACT_CACHE` 继续保留 |
| `plane.py:EXECUTION_ONLY_RULES` | 登记「起 semgrep 子进程」为执行面能力（红线 13） |
| `Dockerfile` / 执行节点镜像 | 增加 semgrep 依赖；`semgrep --version` 进健康检查 |
| `docs` / `CHANGELOG` | 锁版本；引擎升级必须重跑基线（`extractor_version` 口径） |

---

## 7. 成本与风险（诚实列）

| 风险 | 具体表现 | 缓解 |
|---|---|---|
| **许可** | 引擎 LGPL 可分发，但 **registry 规则禁分发**；Pro 专有 | 只自写规则；子进程调用；NOTICE 声明；POC 阶段就找法务确认 |
| **静默降级** | Pro 的 interfile 在 >5GB/3h 时回退单文件 | 若用 Pro，必须把「本次是否 interfile」写进结果元数据，否则判定依据不可审计 |
| **版本漂移** | 引擎升级改变匹配行为，历史「已核实」不可比 | 锁版本 + `tests/accuracy/` 变异体回归；版本进证据 |
| **性能** | 实测 4 文件 0.32s（含 0.1s 配置加载），常量开销 ~0.2–0.3s/次 | 一次进程扫全仓，不要按文件调用；先正则粗筛文件 |
| **与 ast-grep 重叠** | 两者都是 tree-sitter 系，能力 80% 重合 | 二选一；先 ast-grep，Semgrep 只在需要常量折叠/taint 时补 |
| **组织风险（最贵）** | 上了新引擎 → 大家以为「台账准了」→ 放松 `_ready` 与 `capability` → 误杀回归 | 在 `CHANGELOG` 与 UI 上明确：`source=syntax` 仍只证真，不证假 |

---

## 8. 最终建议

分三档，按「目标」选，不要混着谈：

| 目标 | 建议 | 理由 |
|---|---|---|
| **让台账更准** | ❌ **不要引入 Semgrep** | 准确性卡在 L1–L4（身份/判定/归并/度量），Semgrep 一格不贡献；引入只会增加第二套语法层与解释成本 |
| **让抽取支持多语言** | ⚠️ **先 ast-grep，后 Semgrep** | 项目已有 ast-grep skill、单二进制、MIT；Semgrep 的唯一独占优势（同文件常量折叠）可先用「小函数自实现」补 |
| **让契约能被执法** | ✅ **Semgrep 是合适工具** | 这是新能力（`contract_enforcement`），与台账判据正交；CE 可做签名级，Pro 才做调用点级 |

如果只允许一句话回答原问题：

> **Semgrep 解决不了 forge 跨系统台账的问题——台账缺的是「把两侧接起来并判断是否一致」，
> 而 Semgrep 只会在单侧、单文件里告诉你「代码长这样」。它能做的是台账之后的事：契约执法。**

---

## 附：与既有红线的对照

| 红线 | 本方案如何遵守 |
|---|---|
| 3 单一判据源 | Semgrep 只产 `InteractionFact`（`source=syntax`），不进 `iface_key` / `rules.findings` / `_find_match` |
| 6 不编数 | 六格计数带 `coverage` / `unresolved`；`verdict=False` 零误杀是硬验收 |
| 13 部署角色 | 起 semgrep 子进程登记 `EXECUTION_ONLY_RULES`，控制面只读产物 |
| 15 唯一失效入口 | adapter 缓存挂在 `invalidate_bindings()` 下，不新开清理路径 |
| 20 契约结构化是读侧派生 | `InteractionFact` 为读侧派生，不落库、不参与门禁结论 |
| 21 `execution_mode` 不是固有能力 | adapter 按「仓的实际技术栈」注册，不按阶段 id 假设 |
| 开源同步 | 本文件只落草稿；规则与语料脱敏后才可能进基线；**不 vendor registry 规则** |
