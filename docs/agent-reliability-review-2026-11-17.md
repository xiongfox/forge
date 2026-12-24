# forge Agent 工作台「跑偏 / 中途失败」根因诊断与改造方案

> 诊断日期：2026-11-17　范围：`forge/`（104 py，29,030 行）+ `webui/src` + `config/`
> 方法：代码级取证（文件:行）+ 数据库实测 + 配置实测，四人分工（内核 / 运行时 / 模型 / 评测）交叉验证，六轮对齐后冻结结论
> 结论性质：**这是架构问题，不是提示词问题，也不是模型问题**

---

## 0. 一句话结论

forge 的每个「阶段」实际上只是**一次单轮补全**（`llm_client.py:660-663`，`messages=[system, user]`，无工具、无多轮、无自查），却承担了本该「先取证 → 再判断 → 再自查」的任务；同时**失败域没有分层**——异常时整段丢弃、部分失败伪装成功、子阶段挂了只发一条会消失的提示。于是同一套代码同时产出两种极端：**白跑**和**假成功**，用户感受就是「跑偏或中途失败」。

更上游还有一条：**需求正文实测 7 / 8 / 10 / 38 / 160 个字符**（库里 5 个需求），而阶段产出是万字文档。输入信息在整条 prompt 里占比 <1%，模型没有业务事实只能编——这是「跑偏」的第一性原因，任何提示词优化与模型升级都救不了。

---

## 1. 根因链（按上游 → 下游，6 条）

### R0｜信息赤字：需求是「一个标题」，产出是「万字文档」

| 证据 | 说明 |
|---|---|
| 实测 5 个需求正文长度 | 7 / 8 / 10 / 38 / 160 字符，且需求名即全部信息（如「某购物卡支付」「支付系统代码巡检」） |
| `stage_content.py:23-27` | `_requirement_content()` 就是把 `name + content` 拼进提示词 |
| `runners_doc.py:86-92` 的 `[diag]` 分段口径 | 单次 prompt 中模板 + 技能正文 + 输出规范占比 >95%，需求信息 <1% |
| eval 实测 | research 的**固定注入地板 9,176 tokens**（模板 7,280 + 输出规范 806 + 待确认格式 1,090） |

**传导**：模型只能靠猜业务规则 → 产出与用户心智不符 = 跑偏；下游 6 个阶段全部继承这份猜出来的前提。
**关键含义**：`llm_client.py:714-732` 报错时建议「精简需求原文」——方向是错的，需求本来就只有 100 个 token，省不出任何东西。

---

### R1｜执行架构：把「单轮补全」当 Agent 用，所有补丁都在给这一条打补丁

| 证据 | 说明 |
|---|---|
| `llm_client.py:660-663` | `messages = [system, user]`，无 tools、无 tool_use 循环、无第二轮 |
| `stage_research.py:101-130` | 模型结论写错档位时，用正则**替换正文里的结论行** |
| `stage_repo.py:98-102`、`stage_research.py:81-85/111-114` | 通用层里硬编码客户业务角色名：`调度任务（定时入口）`、`编排服务（拉取→分类→转换→落库）`、`数据转换器` |
| 全仓 grep | 「兜底 / 强制覆盖 / 模型可能 / 模型偶尔 / 避免误判」命中 **126 处** |

**判定（内核侧结论）**：F8 的结论替换、F7 的正则扒 checklist、F10 的「只修格式类」，**全部是给 R1 打的补丁**——没有第二轮纠正，只能在字符串层纠正。
**F8 更危险**：用确定性错误（硬编码业务角色）掩盖随机性错误（模型误判），并且把一个客户的业务结构写进了通用层。

**单轮够用 vs 必然跑偏的判定条件**（内核侧给出，可直接当设计准则）：

- 单轮够用（须全满足）：① 输出结构可被确定性契约枚举；② 输入 < 窗口 30%；③ 结论不依赖「去查才知道」的事实；④ 重跑代价 ≈ 1 次调用。
- 必然跑偏（任一成立）：① 结论依赖需检索事实的真伪；② 目标输出 > max_tokens 70%；③ 需多轮收敛；④ 输入 > 窗口 50%。

现状：research/plan 满足 ②③④ 但**不满足 ①** → 该上**契约**，不该上 loop；design/review/test 已经天然是多子阶段结构 → 问题不在缺 loop，而在于**每个子阶段仍是「全量灌注 + 一次定稿」**。

---

### R2｜失败域：全丢 + 伪装成功，两种极端并存

| 机制 | 证据 | 用户看到 |
|---|---|---|
| 异常 → 整段丢弃 | `stage_orchestrator.py:706-712` `full = ""`；`:713-715` 按 `if full:` 决定落库；全仓**唯一** `save_draft` 在 `:756`（阶段末，无任何中间持久化） | 跑了 8 分钟，红字「未保存草稿」，文档区依旧空 —— **白跑** |
| 部分失败 → 标成功 | `stage_orchestrator.py:613-624` 只有 `run_error and not full` 才发 `run_failed` | 看板绿色「完成」，文档里夹着错误段 —— **假成功** |
| 子阶段挂了 → 继续跑 | `phase_graph.py:183-243` `except Exception` 注释「单子阶段失败不应中断整阶段」，只记 `incomplete`、`ctx_out[role]=""`；收口只 `yield notice` | 多子阶段文档缺一整块，下游在「上游为空」下继续生成 |
| 30 字符即算完成 | `phase_graph.py:51` `MIN_PHASE_CHARS = 30` | 偏薄判据形同废弃 |
| 截断当产出 | `llm_client.py:906-911` `finish_reason=="length"` 只 yield 一条 error，正文照常返回 | 文档断在半句/半张表，用户以为完成 |
| 成本记 0 | `stage_orchestrator.py:777` `_record_token_usage` 在 `if full:` 内 | 失败运行的成本被系统性记为 0，永远算不出浪费 |

---

### R3｜判据：只查形态不查事实，且唯一改码的阶段零门禁

| 证据 | 说明 |
|---|---|
| `stage_sections.py:94-98` | 只判「标题命中 + 有表格 + must_contain 正则」，**不判结论对错** |
| 实测 `config/sdlc.yaml` | `research 3 / plan 1 / design 5 / build 0 / review 4 / test 3` —— **build 是唯一真实改码的阶段，`required_sections` 为 0** |
| `stage_reflection.py:156` | 注释明写「反思是检查而非门禁：不影响草稿保存、不阻塞运行」 |
| `stage_orchestrator.py:149-150` | 自动修复仅在**全部未达标项都是格式类**时触发；质量类一律「需人工修复」 |
| `stage_constants.py:53-59` | 待确认项靠正则扒 `- [ ]` / `- [x]`，格式一漂移就解析不到 → 下游卡「待确认」 |

**传导**：错误结论可一路确认到下游；最贵的 build 阶段连形态门禁都没有。

---

### R4｜运行时：超时/重试/取消三项缺失

| 问题 | 证据 | 后果 |
|---|---|---|
| 零重试 | `llm_client.py:734-742` 只对 `max_tokens` 400 减半重试；429/5xx/ReadTimeout 直接 return | 一次瞬时抖动 = 整个阶段作废 |
| 无 idle 检测 | 唯一边界是 `runners_shell.py:724` 的 1800s wall-clock | 「卡住」与「在跑」不可区分，用户干等半小时 |
| 取消不进终态 | `stage_run_manager.py:376` 只有 `except Exception`；`CancelledError` 是 `BaseException` 子类 → `_mark` 永不调用 | 会话永久 `running` → 之后每次运行 409「正在运行中」——**「点过停止就再也跑不动」的成因** |
| 并发子阶段共用一个进程键 | `_EXEC_PROCS` 键 = `(req, stage, codebase_id)`；multi_doc 并发子阶段共享 | 后者覆盖前者，先完成者 pop 掉 → 只能杀一个，**孤儿 CLI 继续改代码库** |
| 工作区键不含 stage | `runners_workspace.py:27` 键 = `(req, codebase_id)`；`:38-39` 进入即 rmtree | 阶段并行时互删工作区 |
| ANSI/回车不清理 | `_parse_claude_result`（`common.py:212-225`）只看 `result`，**不读 `is_error` / `subtype`** | `subtype=error_max_turns` 且 result 空时，`full = final_result or streamed_text` 回落到**中间轮 assistant 叙述文本** —— 这是「文档跑偏」最直接的机制 |

**F5 核实结论（运行时侧独立取证）**：`stage_run_manager.py:329` 用 `ensure_future` 建独立 task，`:255-268` 的 `t.cancel()` 只取消 `follow.__anext__` 的 future，全路径**无一处 `session.task.cancel()`** → 主路径「与连接解耦」**成立**。但同一条承诺在 review 采纳修复路径**是假的**：`api/review.py:251-274` 直接 `async for` 跑 `run_finding_fix`，SSE 生成器**就是**执行体 → 客户端断开即关闭整条 await 链，而 `stage_review.py:459-460` finally 会删掉正在被 CLI 使用的工作区。

---

### R5｜模型：档位塌陷 + 预算算术导致尾部截断

| 证据 | 说明 |
|---|---|
| 代理别名表（实测生成配置） | `ollama/qwen2.5-72b-instruct → ollama_chat/qwen3:14b`；`sonnet`/`opus`/`haiku` 三档全部指向同一个后端 —— **模型名在说谎** |
| `providers.yaml` | vllm：`context_limit 262144` / `max_tokens 32000` / `timeout 1800`；ollama：`32768` / `9000` / `1800` |
| 三条触发路径 | ① 需求级 override 优先于阶段配置（`stage_prompts.py:148`）；② `FORGE_LLM_PROVIDER=ollama` 时 build 发裸别名 `chat`，由代理按 default_provider 解析；③ 页面直接选 ollama |
| 静默截断 | `llm_client.py:714-732` 预检**只估 prompt、不预留 max_tokens**。ollama 下 prompt 32000 过检 + 输出 9000 = 41000 > 32768 → 服务端「keep 头尾丢中间」静默截断，**且不产生 `finish_reason=length`** → 截断率被系统性低估 |
| 不可归因 | `stage_states` 只落 `token_usage`，全仓**无 served provider/model 字段**；`api/stages.py:210` 返回的是**配置值**而非实际值 |

**传导**：research 固定注入 ≈18k，14B 窗口 32768 → 预检直接判超限（中途失败）；即使不超，14B 在「表格契约 / 证据行」这类硬约束上断崖 → 缺章节 → 验收失败 → auto_fix 重跑（跑偏）。
**延迟算术**（模型侧自纠后口径）：用 `providers.yaml:52-56` 的 14B 实测锚点（prefill 91 tok/s、decode 9.7 tok/s）→ 12k prompt TTFT≈132s，8k 出≈824s，单次≈956s ≈ 16 分钟。代理与 supplier 两跳 timeout 都是 1800s，所以**单次调用能过**——它不会干脆地失败，而是：① 占用 worker 近 16 分钟，同队列的并行子阶段被拖成排队；② 与「重试后换到同款后端」的请求竞速；③ 中途断流时留下半截草稿（见下方第四条静默路径）。**「拖死」比「超时报错」更隐蔽，这才是 14B 路径的真实代价。**

### R5.5｜拆 F8 必须成对，否则是把「确定的错」换成「无人知晓的错」

现行做法：检测到「模型判缺口、但代码里其实已实现」时，**正则改写模型结论**（`stage_research.py:107-130`）。这是用确定性错误掩盖随机性错误，该拆。

但**不能裸删替换**：

- 只计数不替换 → 错结论**原样进草稿**、被用户确认、并被下游 design/build 当作上游事实读取；
- 而矛盾计数只进指标，用户在产出里看不到任何提示。

净效果 = 把「确定性错误覆盖随机性错误」换成「随机性错误无人知晓」。这正是本报告主线里最反对的一类：**失败被吞**。

所以拆除是**成对动作**：「改写正文」可以删，「矛盾提示」不能删。在 L1/L2 断言表落地前，用固定小节 + `notice` 事件做过渡；之后降级为结构化投影。

### R6｜预算不是从真实后端算出来的（静默截断的统一根因）

两条看似无关的静默截断，其实是同一个病：

| 路径 | 现象 | 代码 |
|---|---|---|
| self | 过检后服务端截断，**不产生 `finish_reason=length`** | `llm_client.py:729` 只比 `ctx_limit`，不扣 `:704` 的 `base_max` |
| 执行器 | 回落 32768 后端时仍按 262144 放行 → **任务描述在末尾被整段丢掉**（模型反问用户「请提供需求」） | `runners_shell.py:624` 的 `ctx_limit` 写死 262144，与 `default_provider` 解耦 |

**根因**：窗口/预算参数没有从「这次请求实际会打到哪个后端」推导出来，而是作为常量散落在代码与阶段契约里。该处注释自己记录过 32768 → 262144 的漂移——**靠注释提醒已经失效过一次**。

**因此立一条契约规则**（比修两处更重要）：

> 凡与路由相关的预算/窗口参数，不得作为常量出现在代码或阶段契约里，必须由 `_build_backend_registry` 解析后的后端推导；每个字段带 `budget_source ∈ {registry, hardcoded}`，`hardcoded` 直接视为契约违规。

并配三条单测防漂移：① 断言不存在未经 registry 解析的 `context_limit` 常量；② `budget_source` 无 `hardcoded`；③ **`/v1/models` 里每个 model_name 的 resolved backend 必须与 `providers.yaml` 声明的 tier 一致**——这条是防别名塌陷复发的回归测试。前提：`tier → 期望 model` 的对照**必须来自 `providers.yaml` 的显式声明，不能写死在测试里**，否则测试自己维护第二份映射，等于把漂移搬进测试。理由很直接：`ollama` 段的 `model_aliases` 至今还留着「临时回落」注释与「上游恢复后删掉本段」的待办，**别名塌陷用注释兜已经失败过一次，得用测试兜**。

### R7｜第三个投影是「修复动作自己会造出来的」——阶段级 `max_tokens` 必须 clamp

诊断到此，同一类错误（「预算不从真实后端算」）共有**三个投影**，必须一次修全，否则修完两个会以为修完：

| # | 投影 | 位置 | 症状 |
|---|---|---|---|
| 1 | self 预检不扣 `max_tokens` | `llm_client.py:729` | 静默截断、无 `length`、指标不可见 |
| 2 | shell 的 `ctx_limit` 硬编码、与 `default_provider` 解耦 | `runners_shell.py:624` | 回落时按 262144 放行 40k → 任务描述整段丢失 |
| 3 | **阶段级 `max_tokens` 未 clamp** | **尚不存在**——本方案的 tier 表会引入 | 落 32k 后端时 `prompt_budget` 变负数 |

第 3 条值得单独写进报告：**它是修复动作本身引入的新洞**。把 `max_tokens` 从 provider 级下沉到阶段级，等于复制了 `ctx_limit` 的同一个错误模式——同一份报告里既指出漂移、又亲手制造下一次漂移，是最容易发生也最难自查的事。

因此 tier 表只声明「该阶段**想要**的档」，落哪个后端由 registry 决定：

```
effective_max_tokens = min(stage_tier_max_tokens, backend_max_tokens)   # 一等：clamp 防越界
prompt_budget        = ctx − effective_max_tokens − safety(max(500, 3%·ctx))
if prompt_budget < floor_tok(该阶段实测固定下限):                       # 三等：直接拒跑
    → reason = ctx_exceeded，不进降级链
```

**第三级不能省**：没有它，负预算会往降级链里钻，一路裁到「输出规范 / 验收标准」，正好踩 P1-2 自己定的「绝不裁」红线——**保护机制反过来吃掉被保护的东西**，这类自噬 bug 在降级链里最常见。`floor_tok` 用实测值（research 9,176 / plan 4,005），不用拍的。

不加这条 clamp，research 的 40000 落到 9000 的后端上就是 `32768 − 40000 − 983 < 0`。

---

## 2. 先分三类：你说的「跑偏或中途失败」其实是三种不同故障

这是本次诊断最重要的一条组织原则。三种故障在界面上高度混淆，如果混在一起修，会**修错方向**：

| 体感 | 你会怎么说 | 运行时信号 | 真实归因 | 修法 |
|---|---|---|---|---|
| **挂** | 「转圈不动，等到超时」 | 字节流长时间**无增长** | 僵尸请求堵队列 / 上游掉线 / 首包永不到 | 分层 idle 超时 + provider 冷却 |
| **慢** | 「一直在出字，但太久了」 | 字节**持续增长**，但 `elapsed` 超 p95 | 模型太弱 / 上下文过大 | 换模型、缩预算——**调超时无效** |
| **弱·能力** | 「很快就出完了，但内容不对」 | 断言**证据路径缺失**；`served_by.actual != planned` | 档位塌陷（跑到 14B）/ 思考预算被吃 / max_tokens 截断 / 子阶段被吞 | 删别名塌陷 + 换档 + 预检 + 结构校验 |
| **弱·信息** | 同上，但你心里知道「我没说清楚」 | 断言证据**不**缺失，但 `assumption` 条数高 | 信息赤字：输入 7-160 字符 | **澄清轮。换模型没用** |

两个关键判断：

- **「挂」和「慢」在 UI 上是同一个 spinner**，唯一能区分它们的信号是「字节是否还在增长」——这是本次诊断里性价比最高的单一信号，也是 idle watchdog 的副产物。
- **「弱」的症状最像成功**：跑得快、不报错、界面绿色。只有内容校验能抓。所以「把失败率降下来」这件事，如果不先补 P0-1/P0-4，连分子都数不出来。

- **「弱」必须再切两刀，否则修法会互相掩护。** 弱·能力要换模型，弱·信息要补输入。混在一起时，团队会同时试「换更大的模型」和「精简提示词」，两个都不见效，然后归因为「提示词玄学」。R5（档位塌陷，路由问题）和 R0（信息赤字，产品流程问题）看着都像「跑偏」，是整份诊断里最容易混淆的一对。
  这两刀的判别字段（断言证据路径命中率、`assumption` 条数）**现在取不到值**——当前产出是自由 Markdown，`validate_required_sections` 只校验章节标题存在性，不解析断言证据、也不统计假设条数。所以上面的分类是**待度量口径**，须等 P1-4 的 L1/L2 结构化契约落地后才能算，现在**不许对外承诺这两个数字**。

  **当前可测的「弱·能力」三条信号**（都不依赖结构化契约）：

  | # | 信号 | 取数位置 | 现状 |
  |---|---|---|---|
  | 1 | build 变更数为 0 但正文声称「已完成」 | `runners_verify.py:46-72` 的 `git status` 是权威源 | 现在没统计，但数据已在 |
  | 2 | `served_by.actual != planned` | P0-5 落地即得（最小埋点，非契约） | 待 P0-5 |
  | 3 | **事实检测与模型结论矛盾**：`_realized_detection` 算出 `any_hit=true` 且主体链路覆盖，但模型判「缺口 / 可实现」 | `stage_research.py:75-100` 已在算 `all_roles` / `any_hit` | **现在就能加，只要一行计数** |

  第 3 条有个额外好处：它把 F8 的拆除变成"一个改动做两件事"。`_realized_detection` 现在的结果被用来**正则替换模型结论**；改成**只计数、不替换**，既停掉了「确定性错误掩盖随机性错误」，又白得一个不依赖新契约的度量。

  **「弱·信息」目前完全不可测**：`assumption` 条数依赖澄清轮，证据率依赖断言表，两者都未落地。对外只能说"待度量"，不许给数字。

> 反例提醒：把「弱」当「慢」去调大 timeout（无效，反而更慢）；把「慢」当「弱」去换模型（浪费，钱花了还是慢）；把弱·信息当弱·能力去换更大的模型（最贵的一种错，因为换完之后输入还是 160 字符）。
> **如果这份报告只能落一条建议，是这一条**：只有「慢」不该靠调参修。14B decode 9.7 tok/s 下 8k 输出就是 824s——用户会认为系统在正常工作，实际是选错了档，这是唯一一个「看起来在动，所以没人去查」的类别。

### 2.1 逐条现象 → 机制对照


| 你看到的现象 | 大概率机制 | 证据 |
|---|---|---|
| 「生成到一半就断了，像被截断」 | `finish_reason=length` 只提示不续写，残稿照样当草稿保存 | `llm_client.py:906-911` |
| 「文档缺了一整章」 | 某子阶段抛异常被吞，`ctx_out=""`，阶段仍标完成 | `phase_graph.py:183-243` |
| 「跑了很久，最后什么都没留下」 | 中途异常 → `full=""` → 不落库 | `stage_orchestrator.py:706-712` |
| 「显示完成了，但内容明显不对/是过程叙述」 | CLI 解析未命中 → 回落到中间轮 assistant 文本；或 `subtype=error_max_turns` 未识别 | `common.py:212-225` + `runners_shell.py:816` |
| 「昨天还好，今天同一个需求效果差很多」 | 请求已静默落到 14B（别名塌陷 / override / 环境变量），UI 仍显示原模型 | 代理别名表 + `stage_prompts.py:148` |
| 「点了停止，之后一直提示正在运行中」 | `CancelledError` 不进终态 → 会话永久 running | `stage_run_manager.py:376` |
| 「同时跑两个系统，其中一个的产出被清掉」 | 工作区键不含 stage，进入即 rmtree | `runners_workspace.py:27,38-39` |
| 「评审明明有未完成子阶段，还是让我确认」 | `MIN_PHASE_CHARS=30`，30 字符即算完成；`incomplete` 只发 banner | `phase_graph.py:51,281-296` |
| 「模型老把可行结论判错」 | 需求信息 <1%，模型只能猜；系统用正则**改写**结论 | `stage_research.py:101-130` |
| 「同样的话重跑一次结果完全不同」 | 无 `seed`、无 `top_p`、全局 temp 0.3 | `llm_client.py:645,774-782` |

### 2.2 「弱」这一类里有四条静默路径，只有一条能被现有代码看见

这是本轮最值得记住的结论。四条都会产出「看起来正常、实际不对」的文档：

| # | 静默路径 | 归谁判 | 现状 |
|---|---|---|---|
| 1 | `finish_reason=length`（尾部断章） | 编排侧 | 有信号，但只当 warning |
| 2 | **reserve 洞**（prompt 过检但 prompt+max_tokens 超窗 → 服务端 keep 头尾丢中间，**不产生 `finish_reason`**） | 契约侧（表现为 `contract_unmet`） | **完全无信号** |
| 3 | **流中断**（`RemoteProtocolError`/`ReadError` → 半截正文照样保存） | 运行时侧 | 两层代理都只在首 chunk 前重试，中断后无重试 |
| 4 | **降级运行**（实际跑了 14B 却显示大模型） | 模型侧 | 无 `served_by`，全仓无实际模型字段 |

**跨层结论**：四条里有两条（2、4）**运行时侧根本判不了**——这是分层边界的必然结果，不是漏做。所以 `failure_code` 的枚举必须允许「归因到非本层」，否则会给运行时的 `ok` 打上假标签。

---

## 3. 交叉验证中被推翻 / 修正的判断（说明结论可信度）

| 原判断 | 谁提出 | 修正后 | 依据 |
|---|---|---|---|
| 上下文预算按 32k 窗口校准 | 内核侧 | **作废**，真实 `default_provider` 是 vllm 262144；改为「绝对 token 下限 + 上限」 | `providers.yaml:35,134` |
| 用 `2.5× token` 做止损线 | 内核侧 | **否决**，`token_usage` 是跨运行累加且失败不记 → 基线单调递增永不触发 | `runners_render.py:185-191` + `:777` |
| 落库前剥离 `⚠️`/`❌` 前缀行 | 内核侧 | **撤回**，review 的正常结论里本来就满是 `❌ 未通过` | 运行时给反例 |
| 用 `asyncio.shield` 保护 finally 落库 | 内核侧 | **加强**，shield 只挡第二次 cancel；改「游离 task + 强引用 + `attempt_no` 幂等」 | 运行时 |
| 「与连接解耦」整体成立 | 我的初判 | **部分成立**，review 采纳修复路径不成立 | 运行时独立取证 |
| build 检查点用文本 diff 快照 | 内核侧 | **改正**，文本 diff 无法重建工作区；改 `git update-ref refs/forge/attempt/<no>/<repo>`，且不能用「HEAD 未变」判续跑 | 内核侧自纠 |
| `truncated` 一律判 degraded | 内核侧 | **分裂**，加 `recoverable`，续写成功不得自判失败 | 双方对齐 |
| 「代理 600s 硬超时 → 14B 路径数学上不可能完成」 | 我方初判 | **撤回**，两跳 timeout 实际都是 1800s，单次 956s 能过；真正代价是「拖垮并行队列 + 中途断流留半截草稿」 | 模型侧按 `providers.yaml:64` 复核 |
| 「预检 reserve 洞是全局问题」 | 模型侧初判 | **收窄**，`runners_shell.py:628-630` 本来就把输出算进去了 → 只需改 `llm_client` 一处 | 模型侧自纠 |
| 「5xx 重试 3 次」 | 运行时初版 | **改 2 次**，`llm_client:898-903` 表明 5xx 重试会叠加在代理的 3 次之上；同时「首包前只重试 1 次」的简化是错的，要按「首 chunk 前可重试，之后一律进 partial」重写 | 模型侧源码取证 |
| `git stash create` 做 build 快照 | 内核侧 | **否决**，会漏掉未跟踪文件，而 build 新建文件正是常态；改 `add -A` → `commit-tree` → 压成独立裸仓 | 运行时侧 |
| 「快照可回滚 / 可续跑」 | 内核侧 | **加限定**，「可回滚」限请求范围（工具范围外改码不负责），「可续跑」用于归因与重试而非时间旅行 | 运行时侧 |

---

## 4. 改造方案

### 4.0 两个共用基准（所有条目都依赖，先定死）

**状态机七态**（替换现有 `draft`/`confirmed`/`rejected` 三态）：

| 态 | 含义 | 可确认 | 计入失败率 |
|---|---|---|---|
| `running` | 执行中 | 否 | — |
| `complete` | 全子阶段 ok + 契约通过 | 是 | 否 |
| `partial` | 部分子阶段 ok 或缺章，但断言齐全 | 是（二次确认） | 否 |
| `degraded` | 有子阶段失败但有内容，需点「接受降级」 | 是（须显式接受） | 否 |
| `blocked` | 门禁拦截，未真正执行 | 否 | 否 |
| `cancelled` | 用户主动停止 | 否 | **否**（这是基线口径，不许并进 failed） |
| `failed` | 零产出或不可恢复 | 否 | 是 |

终态判定改 **`terminal ⟺ status != running`**（黑名单而非 allowlist）。现在 `stage_run_manager.py:30` 与 `:294` 两处写死三态，导致 `cancelled` 的会话既不结束订阅（`follow()` 永久阻塞）、也不被 prune 回收。
前端必须消费三个字段：`outcome ∈ 七态` / `needs_review` / `confirmable`——否则「黄条 + 须人工接受降级」在界面上不存在。`done:true` 从此只表示「会话结束」，不再表示成功。

**取消的对外文案**：不要写「已终止」。真实语义是「**已停止派发，上游可能仍在收尾**」——客户端断开只断 SSE，服务端 `session.task` 继续跑（`stage_run_manager.py:329`），这正是「与连接解耦」的设计。

**逐档模型基准**（research 用 `chat-nothink`，40k；其余按下表，`context_limit` 跟随真实后端）：

| 阶段 | 建议 max_tokens | 依据 |
|---|---|---|
| research | 40k（+ `chat-nothink`） | 256k 窗口下安全；思考与正文共享预算已被证明会截断 |
| plan | 24k | nothink + 表格 |
| design 3 子阶段 | 各 16k | 子阶段独立计预算，合并只会互相挤 |
| review 2 子阶段 | 各 8k | 结论型，长只会注水 |
| test 2 子阶段 | 各 16k | 用例表格长 |
| build(CLI) | 16k 维持 | 已是 `max_output_tokens` |

`ollama` 段**不能删**：`_repo_budget`（`stage_content.py:29-60`）靠 `context_limit` 反算注入量，删了会按 256k 预算注入、然后在 32k 后端炸掉。

**前缀稳定规则**（决定 prefix cache 能不能命中，也决定硬约束会不会被稀释）：system 里的硬约束块必须**零需求插值**——所有需求相关内容一律在 user 侧，system 只放「格式/纪律/禁止项」。这不是审美问题：同一阶段多次运行共享同一 system 前缀，缓存命中率靠它；一旦往 system 里插需求名，每个需求都是冷启动。



### 4.1 P0（不做则后续任何优化都无法证明有效）

| # | 动作 | 具体内容 | 验证 |
|---|---|---|---|
| **P0-1** | 失败语义闭环 | ① 解析读 `is_error`/`subtype`，`exit 0 但 is_error=true` 也算失败；② 非零退出映射 `status=error`；③ `run_error` 与 `full` 解耦——有正文也要标 degraded 而非 done；④ 解析未命中（`bytes>0 && lines_parsed==0`）即失败，不许回落中间轮叙述 | 人为让 CLI 退出码 1：阶段必须红，正文标「不可确认」 |
| **P0-2** | 取消一致性 | ① `_run` 补 `except asyncio.CancelledError: _mark("cancelled"); raise`；② 终态判定改 `terminal ⟺ status != running`（黑名单，一次解决 `:30` 与 `:294` 两处写死三态）；③ `create_subprocess_exec` 加 `start_new_session=True` + `os.killpg`；④ 注册表键加 role 唯一段；⑤ `api/review.py:251-274` 并入同一原则 | 停止后 2s 内会话进 `cancelled`；再点运行不再 409；`ps` 无孤儿 claude |
| **P0-3** | 检查点与部分产出 | ① 异常不清空 `full`（改 `:712`），partial 落 draft + 标不完整；② 子阶段完成即落 `partial_output`（不覆盖 draft）；③ 落盘顺序「先落库、后发终态事件」；游离 task + 强引用 + shutdown hook | 注入 ReadTimeout：partial 保留率 100%，续跑 token −60% |
| **P0-4** | 可观测性底座：attempt 三态回写 | 新增 `stage_runs`（一次运行一行），按 `attempt_no` **覆盖写三次**：① `start()` → `status=running` + `planned` + `tier` + `prompt_est` + `prompt_budget` + `ctx_limit` + `max_tokens`；② **预检拒绝** → `status=failed` + `reason ∈ {ctx_exceeded, eta_exceed}`（必须带上 `prompt_est` 与 `prompt_budget` 的实际数字）；③ 终态 → `success/partial/degraded/cancelled/failed` + `served_by.actual`。`failure_reason` 共 **10 值**（运行时 6：`timeout/cancelled/nonzero_exit/parse_miss/truncated/upstream_error`；编排 4：`zero_output/contract_unmet/ctx_exceeded/eta_exceed`）。写入点必须在 `finally` **且 `if full:` 之外**；门禁拦截（`blocked`）同样要落记录。**统计口径**：`ctx_exceeded`/`eta_exceed`/`blocked` 落 `failed` 但**不计入失败率分母**，按 reason 分流，单列「被拦截率」；并配**正向指标**防止「拦得越多越好」：拦截后 30 分钟内同 (requirement, stage) 是否以其它配置成功重跑——高=拦得对；低=拦得对但没给够可操作性。分母用 `拦截数/(拦截数+成功执行数)`，别用总请求数（会被探活/重试污染）。**但这两个指标只用于诊断归因，不进考核**——拦截率靠「把阈值调严」就能刷高，而体验上是纯损失；一旦成为优化目标，行为必然跑偏。——不新增第八个状态（它们与门禁拦截同性质：未执行、无产出、可立即处置） | 注入 ReadTimeout、预检拒绝、门禁拦截各一次：三者都必须在库里留下可查的记录，且失败率分母不含后两者 |
| **P0-5** | 模型留痕与解塌陷 | ① `stage_states` 增 `served_by{planned,actual,fallback_from,ctx_limit,max_tokens,tier}`，其中 `actual` **从首个 SSE chunk 的 `model` 字段取**（`llm_client.py:838` 解析处）；**不要改读 usage 块**——usage 只在流末尾到达，超时/中断时拿不到，而这正是最需要归因的场景；再加 `actual_source ∈ {first_chunk, usage_late, unknown}`，缺省 `unknown` 即「实际没测到」而非默认等于 planned；② `fallback_from` 记 **model 级**（同 provider 换模型同样要留痕），配 `degraded_reason ∈ {provider_unreachable, model_missing, tier_mismatch, manual_override, env_override}`；③ `api/stages.py:210` 返回 actual + `degraded:true`；④ 阶段卡片常驻「模型已降级：planned → actual」；⑤ 删除 72B/sonnet 等名不副实别名，禁跨档降级；⑥ **`tier` 标成 `F` 的档位禁止用于 research/plan/design**——32k/9k 对这三档是「能过检但必错」：过检靠的是固定注入 ≈9.2k 恰好没超，长需求一来必超，不超也做不到契约 | 人为把 override 指 ollama，UI 必须显示降级；`/v1/models` 每个名字的后端互不相同；断流场景下 `actual` 仍能读到值 |
| **P0-6** | 截断治理（**四条**静默路径，不是一条） | ① 预检口径改 `prompt_budget = context_limit − max_tokens − safety`，`safety = max(500, 3%×ctx)`（`llm_client.py:729` 只比 `est > ctx_limit`，没扣 `:704` 的 `base_max`）→ 大窗口 256k/32k 得 223.8k、中窗口 128k/16k 得 109.3k、小窗口 32k/9k 得 21.6k。**此洞只在 self 路径**：`runners_shell.py:628-630` 已是 `est_total = overhead + est_prompt + max_output`，本来就把输出算进去了 → 修补范围仅 `llm_client` 一处，不动 shell（这也解释了为什么 build 阶段很少抱怨「跑偏」——它的预检一直是对的）；② research 改 `chat-nothink`、`max_tokens` 40k；③ `length` 触发续写而非重跑；④ **流中断**（`RemoteProtocolError`/`ReadError`）也会留下半截草稿，须标 `truncated`；⑤ **降级运行**本身就是第四条静默路径，靠 P0-5 的 `served_by` 才可见 | 构造 `est ∈ (limit−max_tokens, limit)` 用例必须被预检拦下；四类各造一个回归用例；shell 路径回归须确认行为不变 |
| **P0-7** | F8 拆除必须**成对**：计数 + 显式呈现 | ①摘掉 `_prepend_verdict_banner`（不再改写结论行）；②注入块从「🔒 必须锁定档位」降级为「请逐条核对并给出判定」；③删 `_class_role` 里的客户业务语义标签；④保留 `_realized_detection` 只计数不替换，计数入 P0-4；⑤**同一次改动里必须补上显式呈现**：矛盾命中时在草稿末尾追加固定小节「⚠️ 系统校验：本节 N 条结论与本机代码事实不一致，已按模型原文保留，请人工复核」，并发 `notice` 事件推前端 | 构造「模型判缺口但代码已实现」用例：正文**不得被改写**，且必须出现校验小节 + notice；矛盾计数可查 |
| **P0-8** | 配置一致性：`ctx_limit` 不得写死 | `providers.yaml:97` 的 `claude_litellm.context_limit: 262144` 是执行器路径预检（`runners_shell.py:633`）唯一依据，但它实际路由到哪个后端由 `default_provider: vllm` 决定，两者**没有任何绑定关系**。当前恰好一致；一旦回落到 ollama（`providers.yaml:56` 自己记着这个场景），预检仍按 256k 放行 → 40k 提示词进 32768 窗口 → 服务端静默截断**从消息末尾开始丢**，而任务描述恰在末尾 → 模型只看到 system 后反问用户。该值历史上已漂过一次（32768 → 262144）。改：按 R6 的契约规则，`ctx_limit` 由 `_build_backend_registry` 解析后的后端推导，禁止硬编码，并加 `budget_source` 标记与单测 | 把 `default_provider` 临时指向 ollama：预检必须立刻按 32768 拒跑，而不是放行 |

### 4.2 P1（上线前）

| # | 动作 | 要点 |
|---|---|---|
| P1-0 | **先归零代理侧重试** | 已用源码钉死、无需实验：litellm 1.106.0 `router.py:1219` → `openai.DEFAULT_MAX_RETRIES=2` → `for current_attempt in range(num_retries)` ⇒ **每次 forge 请求会打 3 次上游**。必须先把它置 0，**再**上 `llm_client` 的重试；否则 3×3=9 个在途请求，超时被放大成账单事故。这一步不做，P1-1 不许上线 |
| P1-1 | 分层超时 + 重试 | 连接 5s / 首 token 90s（本地 14B 180s）/ idle 60s（**现状完全缺失**）/ 自研阶段 600s / **执行器 1800s 维持现值**（`FORGE_EXECUTOR_TIMEOUT`）。**重试判据按「哪一层墙钟先到」判，不按异常类判**——同一个 `ReadTimeout` 可能来自 90s 首包，也可能是 1800s 整调用，成本差 20 倍，用异常类判必然错配：① 连接层失败 → 最多 2 次（1s 退避）；② 首包层失败（90s 内无首 chunk）→ 最多 2 次（2/5s）；③ idle 层（60s 无新 chunk）→ 最多 1 次；④ 整调用层（1800s）→ **不重试**，直接 `timeout`；429 单列（3 次，1/2/4s，优先 `Retry-After`）；5xx 只 2 次。不可重试：400 参数错、401/403、404 model、`finish_reason=length`、解析未命中。**全局护栏：一次运行的「重试额外墙钟」累计 ≤ min(300s, 阶段预算×10%)**，防止四层叠乘把 1300s 烧掉。阶段预算的分母按 **DAG 关键路径**算，不能用 `Σ子阶段 ETA`——`run_phase_graph` 支持 `needs: []` 并行（`phase_graph.py:218-229`），并行时墙钟是最长路径，Σ 会把额度估高 1.5~2 倍。**代理只在「首个 chunk 之前」失败才重试**，所以流中断在两层都不会被重试——只能置 `run_error` + `partial` 走 `degraded`；首包前抖动只剩一次机会，故退避必须保守。**重试只放在一处**（见 P1-0） |
| P1-2 | 上下文预算硬约束 | 预算改**绝对 token 下限 + 上限**（实测地板：research 9,176 / plan 4,005 tok），不写成窗口百分比——vllm 262144 与 ollama 32768 差 8 倍，百分比必然算错；降级顺序：参考资料 → 技能正文 → 代码库摘要 → 需求原文；**末级若连「骨架 + 验收标准」都放不下，直接拒跑并说明差多少 token**，绝不裁到刚好能跑；硬约束挪 system 通道，与 `required_sections` **同源生成**。**ETA 门要两处实现**：执行器路径完全不经过 `llm_client`，它走 `runners_shell.py:600-648` 自己那套预算（`est_prompt` + `CLI_FIXED_OVERHEAD_TOKENS` + `ctx_limit`）——只做 self 侧等于没拦，照样跑 956s 拖垮 `OLLAMA_NUM_PARALLEL=1` 的队列。同一公式两处落，共用 `prefill_tok_s` / `decode_tok_s` 两个 yaml 字段（14B 实测 91 / 9.7；vllm 无实测则留 `null`、不下结论、不启用该门）。**冷却期口径统一为 `max(DecodeETA × 2, 10min)`，且按 `resolved_model` 记**（不能按别名——72B 与 14B 是两个后端）；判冷却中直接拒跑时，提示必须带预估耗时与建议动作（换模型 / 拆需求），否则用户只看到「被拒」。**ETA 的两个输入口径必须分开**：提示词侧用 `overhead + est_prompt`（含 17k 工具 schema），输出侧用 `min(max_output, p90_completion)`；`est_total` 只用于窗口预检（那里必须用上限防截断），**绝不能拿去做 ETA**——否则按 9.7 tok/s 算 16000 输出 = 1837s > 1800×0.8，会把每个能跑完的请求都误拒。冷却期挂点已定：**挂 `/api/stages` 顶层 `limits`（按 `resolved_model` 聚合 + `stage_limits` 映射到阶段），不挂 `/status`**——cooldown 是模型级不是阶段级，挂阶段 status 会让同一模型下出现「A 阶段可跑、B 阶段冷却」的不一致；前端用同一份数据驱动「按钮禁用 + 倒计时 + 顶部提示」 |
| P1-3 | 子阶段语义 | 废掉 `MIN_PHASE_CHARS=30`，改「章节契约 + 断言表」判完成；子阶段失败必须进状态而非 banner |
| P1-4 | 契约三层（Markdown 版） | L1 结构（标题 + **表头列名逐字匹配**，非「有表格」）/ L2 断言（每节附「断言 \| 依据类型 \| 依据位置」，须匹配 `[\w/-]+\.(java\|py\|ts):\d+`）/ L3 引用（路径/接口名 ∈ 代码扫描事实集合，拆 a 位置存在 / b ±3 行窗口含标识符 / c 否定性断言须附搜索范围+零命中）。全部本地正则，**0 token** |
| P1-5 | 漂移处置表 | missing → 只重生该节 1 次；malformed → 只重生表格 1 次；断言无依据 → 重试 1 次后降级为待确认项；**引用不在事实集合 → 不重试，直接转人工**（重试只会换个编法）；length → 续写 2 次（非重跑） |
| P1-6 | build 门禁 + 快照 | 给 build 补 `required_sections`。快照必须用 `git add -A` → `git commit-tree`（**含未跟踪文件**），`git stash create` 会漏掉新建文件，而 build 阶段新建文件正是常态；再压成独立裸仓 `git bundle`/`--mirror` 存 `data/snapshots/<req>/<attempt>.git`。**`update-ref` 不能单独做存储**：dangling commit 不写 reflog，`gc --prune=now` 就没了。续跑判据 `git merge-base --is-ancestor`（不能用「HEAD 未变」，claude 会自己 commit）。回滚默认不自动执行，只给「快照 + 清单 + 二次确认」 |
| P1-7 | intake 澄清轮 | 生成前用 ≤5 题补齐事实（验收点/边界/数据来源），每题带建议值，跳过项标 `assumption` 并在结论区显式列出。**三条约束**：不强制（跳过键与主键同级）；从 docx/pdf 建的需先抽取预填（题目降到 0-2）；不进状态机（不参与门禁、不产生待确认项） |

**冷却器的持久化与崩溃语义（P1-2 的实现细则，不可省）**：冷却不能只在内存里放一个 `cooldown_until`——进程重启即清零，等于给「崩溃—重启—再崩」开了一条绕过 breaker 的环路。落一张很小的 `provider_health` 表即可（按 `resolved_model` 聚合，字段 `state ∈ {closed, open, half-open}` / `cooldown_until` / `half_open_inflight` / `last_observed`），顺带让评测侧直接出可用率曲线。

其中最容易被漏掉的是 **half-open 探测在飞行中进程崩溃**：这一次的结论是**未知**，既不能记成功也不能记失败。重启后必须回到 `open`，且**沿用原来的 `cooldown_until`——不重置、不翻倍**。记成功会让 breaker 过早闭合、坏后端继续被打；记失败并把冷却翻倍，则是把一次崩溃放大成指数级误伤；两者都是把「未知」伪装成「已知」，正是 R2 要拆的失败域分层。`half_open_inflight` 在重启时不能清零为「没有在飞」，要置为 unknown 并按 open 处理。

验证：half-open 探测在途时 `kill -9` 后端，重启后查 `provider_health`，`state` 必须是 `open`，`cooldown_until` 与崩溃前完全相同（既不前移也不后延）；下一次请求仍走冷却拒跑，而不是直接全放行。

### 4.3 P2（可延后）

- 章节级分段生成：先出「大纲 + 断言表」，再按章并行，拼装后做一致性校验。调用次数 1 → 1+1+N，token +30~50%，换「截断风险归零、失败只损单章」。
- 最小 loop（**仅 design/review**）：R0 受控检索（由要素清单驱动 grep/读文件）→ R1 起草 → R2 **只喂断言表**做自查（逐条给依据位置或标「无依据」）。增量 **+5~12%**（每子阶段 +1 次小调用，断言表 1-2k tok），关键在**loop 停在断言级而非文档级**——对照「全文重跑」的 +100%，这是同一收益的十分之一价格。落地后若子阶段重跑率仍 <20%，缩到只上 design 的 api_contract / data_model 两处。
- F8 处置第二步（P1）：注入块改成「事实断言表」+ 确定性投影——只注入子集（id/方法/路径/字段名），模型不得改写，只能标注相关/无关。前提是 intake 澄清轮已能产出路由参数与接口清单，否则投影会是空表。
- 移除 F8 硬编码结论替换与客户业务角色名（需模型侧定新判定口径，且**必须先有 research 准确率基线**）。
- prefix cache（同阶段固定前缀 α≈0.6 时 input 成本降 15~32%）、`top_p=0.9` + `seed`（可复现）、判定型调用用 `response_format=json_object`。
- trace/span、judge 一致率校准、A/B。

---

## 5. 明确不要做的事

| 不要做 | 原因 |
|---|---|
| **先做「根因可视化面板」** | 在 `failure_code` 存在之前，它只能显示成功/失败二值，等于把「伪装成功」固化进 UI |
| 快照机制落地前做「build 失败自动重跑」 | 重复改码，且无归因 |
| 「取消即回滚代码库」 | 用户同期可能自己改过码，静默回滚 = 数据丢失。改「快照 + 清单 + 二次确认一键回滚」 |
| 靠降温度治截断 | 截断是预算算术（prompt + max_tokens > 窗口），不是采样问题 |
| 用调大 max_tokens 掩盖超窗 | 治得了截断，治不了 14B 能力断崖 |
| 为 research 微调模型 | 训练数据里没有业务信息，只会固化模板腔 |
| 运行期剥离 `⚠️`/`❌` 前缀行 | review 正常结论里满是 `❌ 未通过`，宽匹配等于删结论。改为**源头治理**：告警走 `notice` 事件，正文通道只放真实产出 |

---

## 6. 建议的实施顺序（按「改动面 × 收益」）

```
第 0 步（半天，纯配置，零代码风险）
  代理侧 num_retries 2 → 0、别名表去掉名不副实项（72B→14B、sonnet/opus/haiku 同后端）
       ↑ 必须在任何代码重试之前；否则 3×3=9 个在途请求，超时变账单事故

第 1 批（约 3 人日，3-4 个文件 ~150 行）
  P0-1 失败语义闭环  →  P0-4 可观测性底座
       ↑ 直接消灭「跑偏被当完成」，性价比最高；且 P0-4 是后续一切验证的分母

第 2 批（约 4 人日）
  P0-2 取消一致性  →  P0-3 检查点/部分产出  →  P0-5 模型留痕

第 3 批（约 3 人日）
  P0-6 截断治理（预检 reserve + research 预算）  →  P0-7 F8 投影化第一步
            
第 4 批
  P1-0/1-1 超时重试  →  P1-2 预算  →  P1-3 子阶段语义  →  P1-4/1-5 契约
  P1-6 build 门禁与快照（快照先于任何 build 自动重跑）
  P1-7 intake 澄清轮（R0 的唯一解，且是 F8 投影化的前提）

之后按埋点数据定参：P1 其余项的参数（止损阈值、预算比例）一律先留可配置默认值，
等 3 天 `stage_runs` 数据回来再定值——现有日志文件实测 0 个，token 分布与失败频率
都无法用真实数据回答，任何按分布定的阈值现在定都是拍脑袋。
```

---

## 7. 需要你拍板的三件事

1. **默认模型档位**：research 是否强制走大上下文档（现在 research 用思考型 `chat`，1.5 万字 + 思考 3-8k token 共享 `max_tokens`，必然触 length）。建议 research 单独配 `chat-nothink` 且 `max_tokens 40k`，并 clamp 到后端实际上限——注意 48k 是早期口径，已由模型侧自纠为 40k（思考预算从最长文档上摘掉后，补齐值要收回）。
2. **intake 澄清轮要不要做**：这是唯一能拆掉 R0 的手段，但会给用户多一次交互。建议做，且只对「正文 <200 字符」的纯标题型需求出满 5 题。
3. **是否允许跨档降级**：建议 research / design 的 api_contract、data_model / review 结论档位**宁失败不降级**；plan 措辞、test 用例扩写可降级。

---

## 8. 一个尚未覆盖的面

`runners_shell.py:841` 会把 CLI 的 **stderr 原文**（最多 500 字符）追加进正文，而正文会被保存为阶段草稿、可下载、下游阶段会引用。stderr 可能包含内部路径、环境变量、上游地址。这条由内核侧与运行时侧各自独立发现，但**安全评审（`ai-security-engineer`）尚未做**——未列入 P0 清单，建议上线前单独过一遍。

---

## 9. 一条方法论（本轮踩了两次，值得留档）

本轮诊断里，先后有两处数字被成员自己推翻：

| 错误 | 错在哪 | 谁纠正 |
|---|---|---|
| 「代理 600s 硬超时 → 14B 路径数学上不可能完成」 | 没核实两跳 timeout 实际都是 1800s | 模型侧复核 `providers.yaml:64` |
| 「阶段基准 = Σ(子阶段 ETA)」 | 默认了全串行，而 `phase_graph.py:218-229` 支持 `needs: []` 并行 | 运行时侧指出关键路径 |

两次是**同一类错误**：在没确认前提（是否串行 / 是否含输出上限 / 两跳超时是否同值）的情况下套了公式。

**可复用的纪律**：
1. 任何「因此必然失败 / 数学上不可能」的论断，必须先把每个常量回到配置里逐个核实，再算。
2. 任何 Σ 型的预算/时延公式，先确认调度器是否支持并行；支持就必须用关键路径。
3. 任何「这个指标能不能测」的判断，先去看解析器实际解析了什么——`validate_required_sections` 只校验标题存在性，不看内容，这一条差点让报告承诺两个拿不出来的数字。


---

## 附：诊断过程中确认的两条环境事实

- 全仓 `**/*.log` 实测 **0 个文件**（历史 `forge.log` 为 0 字节）：`server.py:73` 的 `logging.basicConfig` 无 `FileHandler`，`runners_doc.py:86-92` 的 `[diag] 提示词分段` 一直在打但**没有任何地方接收**。所有历史失败现场已永久丢失。
- 运行会话（`RunSession`）全内存，进程重启即丢；阶段状态只有 `draft` / `confirmed` / `rejected` 三态，**无 error 态**——「失败」与「从未运行」在库里同形，无法 group by。
