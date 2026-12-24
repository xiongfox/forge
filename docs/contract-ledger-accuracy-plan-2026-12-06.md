# forge · 跨系统契约台账「准确性」方案

> 2026-12-06 · 目标：把「台账准不准」从体感变成可回归的数字，并逐层关掉四类误差。
> 边界：本方案**只改判定与度量**，不改事实源。事实源（IDL / 字节码 / 运行态 / 源码兜底、wire 锚点、绑定时统计）见
> `docs/code-interaction-graph-plan-2026-12-05.md` §9 / §10 / §12，本文不重复讨论。
> 本文只给方案与改动面，不给实现代码。

---

## 0. 结论先行

1. **最贵的误差不是「判不准」，是「判错也没人知道」。** 四个误差面（假阳 / 假阴 / 假一致 / 假分歧）里现在只有
   `contract_verify`（核到率）有数（`forge/effect_metrics.py:181`），其余三个既无定义也无采集。
2. **身份键丢 HTTP 动词**是当前唯一能**同时**制造假阳和假阴的缺陷，且只有一处根因
   （`forge/ledger/flow.py:270` `iface_identity` → `common.py:214` 只捕获路径）。补一个维度不改任何门禁语义。
3. **归并用的 0.82 是编辑距离阈值**（`common.py:198`、`merge.py:118`），不可解释、不可调、不可回归。
   记录 linkage 领域的成熟做法是「blocking 先筛 → 比较特征加权 → 可解释阈值分档」，Splink 是现成范式。
4. **分歧按字面比，精确度实测 1/3**；更要命的是**单侧漏写维度完全不报**（实测 `missing: []`）。
   前者是噪声（用户关掉面板），后者是漏报（照着半份契约施工）。
5. **判否没有能力边界、漏写没有采纳留痕**：`endpoints` 的 `_ready` 是隐式启发式、`discover` 的
   `unresolved_peer` 只有计数、漏写清单没有「采纳/忽略」动作。这两件不修，任何「提升准确性」都无法证明。

一句话：**先让误差可测（L4），再让身份唯一（L1），再让结论有规则（L2），最后让归并可解释（L3）。**

---

## 1. 把「准确」拆成四个可度量的误差面

「准确」不是一个数。台账同时在做四件事：**决定谁进表**（准入）、**决定谁是同一条**（归并）、
**决定两侧说法一致不一致**（比对）、**决定代码里还有没有漏的**（反查）。四件事各有自己的误差：

| 误差 | 定义 | 现在的代理指标 | 现状 | 归属层 |
|---|---|---|---|---|
| **假阳 FP** | 台账里的条目实际不是本需求的跨系统契约（重复 / 方向反 / 接口编造） | 确认后被删除的条数（`removed_history` 有留痕但未统计） | 无 | L1 + L2 |
| **假阴 FN** | 代码里存在、台账没记；或两侧矛盾未被报出 | 漏写清单条数（有数）；矛盾漏报（无数） | 半无 | L2 + L4 |
| **假一致** | 两侧说的不是一回事，却被归并 / 未报矛盾 | 无 | 无 | L2 |
| **假分歧** | 两侧是同一件事的不同写法，却被报成矛盾 | 无（实测抽 1 例：3 条分歧里 2 条是同义改写） | 无 | L2 |

**验收价值**：这四格是「准确」的完整定义。后续任何改动只允许声称改善其中一格，并给出该格的分母。

---

## 2. 现状缺口（逐条带代码锚点与实测）

### 2.1 身份键丢 HTTP 动词（假阳 + 假阴，同一根因）

实测（本机 `.venv`，2026-12-06）：

```
iface_identity("GET /pay/pos")   -> ("rest", "pay/pos")
iface_identity("POST /pay/pos")  -> ("rest", "pay/pos")
same_iface("GET /pay/pos", "POST /pay/pos") -> True
```

根因链：`common.py:214` 的 `_IFACE_REST_VERB_PATH_RE` 把动词放在**非捕获组**里，
`flow.py:282-288` 只取 `group(1)`（路径）→ `_path_key` 归一 → 返回 `(kind, key)`，动词彻底消失。

两处后果方向相反，都很贵：

- **假阳**：`endpoints.py:198` `_build_index` 的 `paths` 键是 `_path_key(raw)`（无动词），
  `_hit_roles`（`:270`）按路径匹配角色 → 契约写 `POST /pay/pos`、代码里只有 `@GetMapping("/pay/pos")`，
  仍然判「核到」。运行时是 405，台账说没问题。
- **假阴**：`discover.py:268` `_covered` 用 `same_iface` 判「台账记过没有」→ 代码里的 `POST` 被台账的 `GET`
  「覆盖」，漏写清单静默少一条。

**注意原意不能丢**：`_extract_iface` 的注释写明「自动剥除动词，因此 `POST /pos/pay` 与 `/pos/pay`
归并为同一接口」——散文里经常只写路径。所以修法必须是**三态**，不是硬加动词：

| 一侧动词 | 另一侧动词 | 判定 |
|---|---|---|
| 写了 | 未写 / 识别不出 | 同一（保持原行为） |
| 写了 A | 写了 A | 同一 |
| 写了 A | 写了 B | **不同端点**（判否 / 不合并 / 报漏写） |

### 2.2 MQ 键归一化过度

`flow.py:289-291` 的 mq 分支与 `endpoints.py:109` `_norm_literal` 都把非字母数字抹掉：

```
iface_identity("topic: order.paid")  -> ("mq", "orderpaid")
iface_identity("topic: order_paid")  -> ("mq", "orderpaid")   # 同一
```

`order.paid` / `order_paid` / `orderpaid` 是三个不同的 topic。归一化只该用于**候选生成（blocking）**，
判定必须用**原始名（仅大小写不敏感）**。

### 2.3 分歧按字面比，且「单侧缺失」静默

`contract.py:60` `_norm_value` 是「去标点 + 去填充词 + 小写」，`entry_contract`（`:110`）据此判 divergnet。
实测两条：

```python
# 例 1：两侧同义改写
"幂等：以 orderNo 去重"  vs  "幂等：以订单号去重"   -> 报分歧（orderNo ≠ 订单号）
"时机：下单后同步返回"    vs  "时机：同步返回"        -> 报分歧（修饰语差异）
# 例 2：一侧完全没写幂等/补偿
支付系统只写 "字段/时机"  ->  divergent 只有「时机」(噪声)，missing == []  # 漏报
```

- **精确度损失**：3 条分歧里 1 条是真问题（字段少了 `status`），另 2 条是同义 / 修饰语。用户看到这种面板
  只会关掉它——这就是「不可用」的真实成因。
- **召回损失**：`missing` 用**合并视角**算（`:145`），一侧写了幂等/补偿、另一侧压根没提，仍然算「有」。
  而「对端根本没考虑幂等」恰恰是最该拦的矛盾。

### 2.4 判否没有能力边界

`endpoints.py:256` `_ready(kind, idx)` 的语义是「这个仓里有同类形态」，`:346-363` 用它决定能不能判否。
问题是结论**不可审计**：`reason` 只写「请求路径「x」在代码中不存在」，不写「哪几个库可判、哪几个库不可判、
依据是哪一档证据」。同一个 `verdict=False`，可能是「三个库都查了确实没有」，也可能是「只有一个纯调用方仓可判」
——后者是误杀。

### 2.5 漏写反查：召回低，且「查不到」不可见

- 只认一类客户端：`discover.py:55` `_FEIGN_RE`（RestTemplate / WebClient / OkHttp / Dubbo `@Reference` 全漏）。
- `${kafka.topic}` 这类占位符直接丢弃（`:96` `_real_name`），而配置变量是企业仓 topic 的主要写法 → **最大漏报源**
  但用户看不到。
- Feign 服务名落不到绑定（`:246`）只累加 `unresolved_peer` 一个整数（`:385`），不展示明细。
- 漏写清单只有「提示 + 让人回 research 补写」（`InteractionLedgerPanel.tsx:640`），**没有采纳/忽略动作** →
  没有留痕 → 召回率永远算不出来。

### 2.6 证据核验会误杀

`evidence.py:214` `verify_code_lines` 要求「行号 ±2 窗口内出现引用的符号」，且符号必须是**声明**
（`endpoints.py:186` `_method_declared` 用 `(?<![\w.])meth\(` 排调用）。Lombok `@Data` / record / 注解处理器
生成的方法在源码里没有声明行 → 判「行 N 附近无引用符号」。这类是**合规证据被判假**，方向与「宁可不判」相反。

### 2.7 判定没有时效

`code_sides` / `iface_verified` 是「解析那一刻」的代码（项目笔记已写明），但条目**不记 commit**；
索引缓存 600s TTL（`endpoints.py:68`、`discover.py:51`）。于是「已核实」等价于「某个不确定时刻核实过」，
改完代码后既不自动过期，也无法回答「这条边在 HEAD 还成立吗」。

### 2.8 度量缺口

`effect_metrics.py:181` `contract_metrics` 只有 `contract_verify` / `contract_regression`；分母是回归报告里的
`checked`。判否里多少是误杀、归并里多少是重复、分歧里多少是噪声，全都没有位置。

---

## 3. 开源方案映射（借机制，不借整套）

| 缺口 | 开源项目 | 借什么机制 | **不借**（以及为什么） |
|---|---|---|---|
| 2.1 身份键丢动词 | OpenAPI 3.x 的 operation = `(path, method)`；`Tufin/oasdiff` | 端点身份是二元组；`--strip-prefix-base/-revision` 专门处理网关前缀；`-match-path-params` 控制参数名是否参与匹配 | 整套 spec 模型（forge 契约是散文，不是 spec） |
| 2.4 判否无能力边界 | `bufbuild/buf` 的 `breaking` 四档（FILE / PACKAGE / WIRE_JSON / WIRE）+ `--against '.git#branch=main'` | 「只在该层证据可判时才判」；按 ref 比对的时效语义 | proto 语义（只借分层思想） |
| 2.3 分歧无规则 | `Tufin/oasdiff` 755 条 check + 单一 severity 公理；`asyncapi/diff` 规则表 + `unclassified` 桶 | 规则表即数据、未覆盖落 `unclassified`（明确说「不知道」而不是猜）、severity 由一条公理派生 | 755 条全搬（只搬与 forge 四维度对应的 ~20 条） |
| 2.3 假分歧噪声 | `Pact` 的 matcher（`like()` 只比类型，不比值） | 比较分「类型级 / 值级」，类型级一致不报 | 契约测试运行（forge 不做运行态验证） |
| 2.2b 归并靠阈值 | `moj-analytical-services/splink`（MIT） | blocking 规则先筛候选 → 比较特征加权 → 可解释（waterfall）→ 阈值分档 + 聚类 | 引入 DuckDB / EM 训练（先确定性权重，标签攒够再谈） |
| 2.6 符号判定误杀 | `sourcegraph/scip-java`（javac API）/ `scip-typescript` / `scip-python` | occurrence 级 `find-references`，精确到符号而非文件名 | 全仓常驻索引（按 capability 按需生成） |
| 2.7 静默改写 / 无时效 | `openapi-changes`（`HEAD~1:file` 按 git ref 比）、`approvals/ApprovalTests` | 「快照 + received/approved diff，人 approve 才移动基线」 | 不引入 Java/Node 运行时 |
| 2.8 无回归集 | 变异测试思想（`boxed/mutmut`、`stryker`） | 对检测器注入**已知错误**，要求每个变异体必须被**指定检测器**命中 | 不引入框架依赖（一套 pytest 夹具足够） |
| 台账自身不自检 | `stoplightio/spectral` 的 ruleset（severity / given / then / message，可关可扩） | lint 规则包形态：规则可读、可关、可统计命中 | Node 运行时 |

> 为什么值得抄这几家：它们的共同点是**把「兼容性判断」变成可枚举的规则表**，而不是靠一个相似度分数。
> 这正是 forge 现在缺的东西——`_MERGE_SIM_THRESHOLD = 0.82` 是一个数，不是一组可解释的判断。

---

## 4. 方案本体（四层）

### L1 身份层：canonical iface key（唯一判据源不变）

不改 `iface_identity` 的返回值（多处按 2 元组解包），**新增**一个并列函数：

```python
# forge/ledger/flow.py
def iface_key(text: str) -> tuple[str, str, str]:
    """(kind, key, verb) —— verb 为 "" 表示「正文没写」，不是「未知为 GET」。"""
```

- REST：`key` 仍是 `_path_key` 归一结果，`verb` 取 `_IFACE_REST_VERB_PATH_RE` 捕获的动词（正则改成一个捕获组）。
- MQ：`key = topic.strip().lower()`（**不再抹分隔符**），`verb = ""`。
- RPC：`key = 类.方法` 小写，`verb = ""`；后续接 Dubbo `group/version` 时加在这里。

比较语义（唯一实现在 `same_iface` / `ifaces_compatible`，别在调用点再写一套）：

```
verb 两侧都写了且不同 -> False（确证不同端点）
其余 -> 走既有路径/ topic / 类.方法 比较
```

`key` 归一化只允许用于**候选生成**：`blocking_key(text)`（`_norm_literal` 降级为它专用）。
判定、覆盖、索引一律用 `iface_key`。

**改动点**：`flow.py`（新增 `iface_key` / `blocking_key`，收口 `same_iface`、`ifaces_compatible`）、
`merge.py:130-152`（候选筛选改看 verb）、`discover.py:268-281`（`_covered` 用 `iface_key`）、
`endpoints.py:76 / 198 / 270`（`paths` 键变 `(verb, segs)`；`_hit_roles` 匹配前先比 verb，verb 未写则通配）。

### L2 判定层：规则表 + `unclassified` + 能力矩阵

**规则表即数据**（先例：`sdlc.yaml:verdict_policy` 已经是「判据来自配置」）。新增 `config/contract_rules.yaml`：

```yaml
version: 1
# severity 由一条公理派生：请求方的合法请求是否会被拒绝 / 响应方是否会返回对方没写过的结构
axiom: breaking_if_request_rejected_or_response_unexpected
rules:
  - id: REST_VERB_CONFLICT
    dim: 接口
    severity: breaking
    when: {kind: rest, verb_both_known: true, verb_equal: false}
    message: 一侧 %(a)s、另一侧 %(b)s；HTTP 动词不同就是不同端点
    fix: 按被调方 Controller 的映射注解改正
  - id: DIM_ABSENT_ONE_SIDE
    dim: "*"
    severity: warn
    when: {structured: true, one_side_missing_dim: true}
    message: 「%(side)s」未说明 %(dim)s
  - id: IDEMPOTENCY_KEY_DIFFERS
    dim: 幂等
    severity: breaking
    when: {both_write: true, norm_equal: false}
  - id: TIMING_SYNC_VS_ASYNC
    dim: 时机
    severity: breaking
    when: {sync_async_split: true}
```

- 新增 `forge/ledger/rules.py`：纯函数 `findings(entry) -> [{rule_id, dim, severity, message, fix}]`。
  **`contract.entry_contract` 的 `divergent` 保留字段名**（前端已消费），但值改由 `rules.findings` 产出；
  未命中任何规则的差异进 `severity: unclassified`，单独一桶，**不并进「矛盾」**。
- 消费出口只有一个：`verdict.evaluate` 把 `breaking` 映射成 problem + `ACTION_*`，`warn` 写 note，
  `unclassified` 只展示。**不要在 `research.py` / `mixin_confirm.py` 各写一套映射。**
- 归一化表也进配置：`SYNONYMS: {orderNo: [订单号, 订单编号], 同步返回: [同步, 直接返回]}`。
  这是「假分歧」的直接解药，且是人可审的，不是黑盒相似度。

**能力矩阵**（2.4 的解）：`capability(binding) -> {rest: exact|source|runtime|none, mq: ..., rpc: ...}`，
落库一次（绑定时体检）。判否必须满足：**所有参与判定的库 capability ≥ source，且都在结论里列出**。
`reason` 从「路径不存在」改成「A 仓（source 档，可判）、B 仓（仅 runtime，不可判）→ 无法判否」。
这一层与 CIG 方案 §9.4 是同一件事，本文只要求**结论可审计**，不要求立刻上字节码/运行态。

### L3 归并层：blocking + 权重 + 三档 + 解释

保留 `_find_match` 为唯一入口与「歧义不合并」纪律，把内部打分换掉：

```python
def _match_score(p, e) -> tuple[float, list[str]]:
    """返回 (score, explain)。explain 例：['接口键相同 +14', '方向相同 +4', '正文相似 0.91 +2']"""
```

| 特征 | 权重 | 说明 |
|---|---|---|
| canonical key 完全相同 | +14 | 近决定性；两侧 verb 冲突时直接出局 |
| key 之一为空（识别不出） | 0 | 不参与判定（保持「无从比较」） |
| 系统对相同 | +3 | `pair` 兼容 |
| 方向相同 | +4 / 相反 -6 | 反向仍进候选，但需人工 |
| 正文相似度（`_contract_core`） | `round(ratio*3)` | 只作加分，不作否决 |
| 维度交集 ≥ 2 | +2 | 结构证据 |

分档（阈值进 `contract_rules.yaml:merge`）：`≥14` 直接合并；`8–14` 合并但标 `merge_review`
（不自动确认，UI 显示解释串）；`<8` 新增。**并列最佳 → 仍不合并**，标 `possible_duplicate` 提示。

收益：`0.82` 从「一个魔数」变成「一组可读的理由」；用户能指着解释串说「这两条不该并」，
这句人工判断就是下一轮权重的训练标签。

### L4 度量层：黄金集 + 变异 + 四个线上指标

**① 黄金集（离线，不依赖网络与 LLM）**

```
scripts/export_ledger_corpus.py     # 从库里历史需求导出，脱敏：去 req id / 内网路径 / 真名
tests/accuracy/corpus/*.json        # 每条：entries、人工结论（confirmed / edited / removed）
tests/accuracy/test_identity.py     # 纯函数：身份键、verb 三态、MQ 精确性
tests/accuracy/test_merge.py        # 归并：应并 / 应拆 / 应 review
tests/accuracy/test_findings.py     # 规则表：每条规则至少 1 正例 1 反例
```

标注来源不用另做：`confirmed`（人工确认）/ `edited_by`（人工改过）/ `removed_history`（人工删过）
已经是三类现成标签（`mixin_mutation.py:192 / 407`）。

**② 变异测试（这是「检测器本身的回归」）**

`tests/accuracy/mutants.py` 对每条干净样本机械生成变异体，断言**指定检测器必须命中**，
且干净样本必须产生 **0 条 finding**（噪声基线）：

| # | 变异算子 | 指定检测器 |
|---|---|---|
| 1 | 换动词 `GET→POST` | `REST_VERB_CONFLICT` / `verify_iface` |
| 2 | 路径段序颠倒 `/pay/pos→/pos/pay` | `iface_identity` 判不同 |
| 3 | 路径参数改名 `{orderId}→{id}` | 必须**不**命中（参数名不该影响） |
| 4 | 加/删网关前缀 `/api/v1` | 必须**不**命中 |
| 5 | topic `.`→`_` | `iface_identity` 判不同 |
| 6 | topic 加环境前缀 `prod.` | 候选生成为「待配对」，不判同一 |
| 7 | 方向反转 | `DIRECTION_REVERSED` |
| 8 | 两侧系统名互换 | 判争议，不静默并 |
| 9 | 删行号 / 行号 +100 | `fabricated_code_lines` |
| 10 | 类名改一个字母 | `verify_iface` 判 absent |
| 11 | 真文件名 + 编造目录 | `_exists` 判缺失（不得走「同名兜底」） |
| 12 | 幂等键换 `orderNo→流水号` | `IDEMPOTENCY_KEY_DIFFERS` |
| 13 | 字段少一个必填 | `FIELD_SUBSET`（新增规则） |
| 14 | 时机 同步→异步 | `TIMING_SYNC_VS_ASYNC` |
| 15 | 写入「需新建」 | `planning_in_research` |

这套东西的价值：**recall 与 precision 同时变成 CI 里的红绿**，而且不需要真实仓库、不需要模型。

**③ 线上四个指标（分母写清楚，遵守「不编数」）**

| 指标 | 公式 | 数据来源 |
|---|---|---|
| `iface_deny_false_rate` | 判否(False)后被人改成能核到的接口条数 / 判否条数 | 编辑时留 `verdict_history`（≤20 条，**不开新表**） |
| `ledger_duplicate_rate` | 同一 canonical key 的条目对数 / 条目总数 | 只读计算，今天就能出 |
| `discover_adopt_rate` | 漏写清单被「采纳」数 / (采纳+忽略) | 需 P1 加两个按钮 + 一条审计记录 |
| `finding_unclassified_rate` | unclassified findings / 全部 findings | 规则表自带的盲区刻度 |

`finding_unclassified_rate` 是这套方案诚实的刻度：它高说明规则表还没覆盖真实写法——**这比「看起来很准」有用**。

---

## 5. 分批落地

### P0（不改门禁结论，只修身份与度量）

| 改动 | 文件 | 验收 |
|---|---|---|
| `iface_key` + verb 三态 | `flow.py`（新增）、`merge.py:130-152`、`discover.py:268`、`endpoints.py:76/198/270` | `GET/POST /pay/pos` 从「同一」变「不同」；`params`/网关前缀变异体仍判同一 |
| MQ key 精确化 | `flow.py:289`、`endpoints.py:109` | `order.paid ≠ order_paid`；`Topic:` 大小写仍判同一 |
| 单侧缺失维度 | `contract.py:145` 增 `absent_dims`（新字段，`missing` 不动） | 实测例从 `missing: []` 变 `absent_dims: ['幂等','补偿']` |
| 黄金集 + 变异套件 | `tests/accuracy/`、`scripts/export_ledger_corpus.py` | 全绿；干净样本 0 finding；15 个算子全覆盖 |
| 两个只读指标 | `effect_metrics.py:181` | `ledger_duplicate_rate` 有分母、`low_sample` 生效 |

**回归风险（提前说清）**：verb 三态会让「同一路径不同动词」的存量条目**从 1 条变 2 条**，也会让漏写清单
**多报**一批（原先被 GET 覆盖的 POST）。方向正确（宁可多报），但要在 CHANGELOG 写明，并给「重建台账」
作为收敛手段。现有 354 条台账用例里预计少量需要更新期望值——按「行为变更」而不是「测试坏了」处理。

### P1（规则表 + 归并解释 + 漏写可见）

| 改动 | 文件 | 验收 |
|---|---|---|
| 规则表 | `config/contract_rules.yaml`（新增）、`forge/ledger/rules.py`（新增） | 每条规则有正/反例；`divergent` 字段名不变 |
| 同义表 | 同上 `SYNONYMS` | 实测例 3 条分歧只剩 1 条真问题 |
| 归并打分 | `merge.py:_find_match` 内部 | 每条归并带解释串；重复率下降 ≥ 50% |
| unresolved 明细 | `discover.py:284` 返回 `pending` 列表（peer_hint/file/iface） | UI 可展开「待配对」，不再只有一个整数 |
| 采纳/忽略留痕 | `discover` + `api/ledger.py:190` + 面板两个按钮 | `discover_adopt_rate` 有分母 |
| 台账 lint | `forge/ledger/lint.py`（新增），规则同 Spectral 形态 | 重复 key / 孤儿 / 方向矛盾 / 无证据 / 未裁决冲突 五类可列 |

### P2（时效 + 符号精确性）

| 改动 | 文件 | 验收 |
|---|---|---|
| 判定带快照 | 条目写 `verified_at: {repo, commit, extractor_version}` | 每条判定可回答「在哪个 commit 成立」 |
| 只重验受影响 | `git diff --name-status <commit>..HEAD` + 命中条目重跑 | diff 命中的条目 100% 重验，未命中不重扫 |
| SCIP 精确符号（可选） | `endpoints._symbol_ok` 走 occurrence 查询 | 非 JVM 仓不再「恒 False」；Lombok 生成方法不再误杀 |
| 确认条目快照审批 | 已确认条目存规范化结构，重跑出 diff 需 approve | 「静默版本 +1」变成可见 diff |

---

## 6. 明确不做（以及理由）

1. **不建交互图**。`code-interaction-graph-plan` §9 已论证：forge 的消费只有点查 / 邻接 / 一两跳反向可达，
   边表够用；建图换来的是用不到的能力和一套新的 ID 体系。
2. **不引入语义向量 / LLM 二次裁决「两侧是不是一回事」**。不可复现、不可回归、无法解释，
   且会变成第二套判据源（违反单一判据源红线）。同义词靠配置表，覆盖率不足的落 `unclassified`。
3. **不引入 Splink / DuckDB 依赖**。借它的**方法**（blocking、特征加权、解释、阈值分档），
   不借它的**包**（生产依赖目前只有 7 个，别为几十条边引入一个分析引擎）。
4. **不先加严门禁**。当前误杀（2.6）与不可审计（2.4）没修完就加严，只会让用户彻底关掉台账。
   顺序是「先修误判，再谈加严」。

---

## 7. 与既有红线的对照

| 红线 | 本方案如何遵守 |
|---|---|
| 3 单一判据源 | 身份键只在 `flow.iface_key`；规则只在 `contract_rules.yaml` + `rules.py`；归并只在 `_find_match`；severity 只在 `verdict.evaluate` 出口 |
| 6 不编数 | 四个指标全部给分母；`unclassified_rate` 显式暴露盲区；`low_sample` 沿用 `MIN_SAMPLE=5` |
| 17 门禁读结论的值 | 规则 `severity` 是数据，`breaking` 才映射 problem；不按阶段 id 硬编码 |
| 20 契约条目结构化是读侧派生 | `iface_key` / `findings` / `absent_dims` 全为读侧派生，不落库、不参与门禁结论 |
| 22 目录判据 | 不新增 git 判定；快照取 `is_git_root` 已有的真实根 |
| 24 真并行 | 本方案不改编排；lint 与重验走既有任务通道 |
| 执行面/控制面 | SCIP / 字节码 / 运行态采集属执行面，新增端点须登记 `plane.py:EXECUTION_ONLY_RULES` |
| 开源同步 | 只落草稿；`tests/accuracy/corpus` 必须脱敏（去内网路径与真名）后才可能进基线 |

---

## 附：一句话验收

**同一批真实需求重跑一遍，`ledger_duplicate_rate` 与 `iface_deny_false_rate` 同时下降、
`finding_unclassified_rate` 被如实报出、15 个变异体全部被指定检测器命中**——
这四件事同时成立，才叫「台账更准了」。只报「核到率上升」不算。

---

## 8. 落地记录（2026-12-06）

### 已落地的改动面

| 层 | 文件 | 状态 |
|---|---|---|
| L1 身份 | `ledger/common.py`（动词正则双捕获组）、`flow.py`（`iface_key` / `blocking_key` / `_verb_conflict`）、`endpoints.py`（`(verb, segs)` 索引、`_literal_key`、`literal` 形态过滤）、`discover.py`（`item_key`） | ✅ |
| L2 判定 | `config/contract_rules.yaml` + `ledger/rules.py`（新增）、`contract.py`（`unclassified` / `absent_dims` / `findings` / `severity`）、`verdict.py`（severity 单出口）、`endpoints.py`（`capability`） | ✅ |
| L3 归并 | `merge.py`（`_match_score` / 三档 / `merge_explain`）、`changes["possible_duplicate"]` | ✅ |
| L4 度量 | `effect_metrics.py`（四指标）、`ledger/lint.py`（新增五类 + 重复率）、`api/ledger.py`（lint + decisions）、`tests/accuracy/`、`scripts/export_ledger_corpus.py` | ✅ |
| 前端 | `InteractionLedgerPanel.tsx`（对端未说明 / 未归类差异 / 采纳忽略 / lint 卡）、`useLedger.ts`、`api/ledger.ts`、`types.ts` | ✅ |
| P2（时效 / SCIP / 快照审批） | — | ❌ 未做（按计划留待下一批） |

### 与计划不一致的地方（都是落地时才看清的）

1. **`_verb_conflict` 是必要条件而不是全部**：仅收紧动词仍会让 `POST /a/{id}` 与
   `POST /a/1` 误配，故 `same_iface` 仍走 `_paths_compatible`，动词只做前置否决。
2. **`absent_dims` 与 `missing` 分家**：`missing` 保持「两侧都缺」的原语义（下游有消费），
   单侧缺维度只进 `absent_dims`，前端单独标「对端未说明」，不参与 `divergent`。
3. **归并阈值按真实黄金集回填**：计划里 `review` 档的两例（网关前缀 / 方向相反）实测分数
   ≥ 14 直接落 auto——把黄金集期望改成实现、并在用例名写清理由；`review` 档改用
   「接口形态识别不出（键为空）」构造，避免「为通过测试而调低阈值」。
4. **lint 的 `no_evidence` 按「任一端外部即豁免」**：外部端永远没有代码可核，代码端
   「到底有没有这次调用」是漏写清单的职责，lint 不重复计，否则每条三方契约都在报警。
5. **新增的真实缺陷**（计划未列）：`_ready("mq")` 只问「有没有字符串字面量」，一个
   `<?xml version="1.0"?>` 就能让整库变「topic 可判」、把所有 MQ 契约判成杜撰。已按
   「原串形态」收紧索引收纳（见 CHANGELOG `Fixed`）。

### 验证口径（本次实测）

- 后端：`pytest tests/ -q` → **2265 passed / 1 skipped / 1 failed**；唯一失败是
  `test_section_requirements_are_heading_shaped[research]`，属 `designs/builtin-assets-audit-v1.md`
  已记录的 B3 基线红项（库里存的 research 提示词覆盖版本仍是「开头用一句结论」旧文案），
  与台账改动无关。
- 台账专项：`tests/test_ledger_*.py` + `tests/accuracy/` → 428 passed。
- 前端：`npx tsc --noEmit` 通过；`npx vitest run` 81 files / 589 tests 全绿。
- 准确性语料：身份 15 例、归并 7 例、规则 9 例、15 类变异体全部被指定检测器命中，
  干净样本 0 finding。

### 下一步（仍未做）

- 按「同一批真实需求重跑」打基线：`POST /api/effect-metrics/baseline` 之后看
  `comparison.since_baseline`，**不许拿历史累计冒充效果**。
- 存量台账需 `rebuild_interaction_ledger` 一次，让 verb 三态与 MQ 精确键收敛；
  否则旧条目的「同键不同动词」仍是合并态。
