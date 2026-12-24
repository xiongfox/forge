# forge Agent 工作台优化方案 v1

> 制定日期：2026-11-18
> 输入：`docs/agent-reliability-review-2026-11-17.md`（四成员交叉验证六轮的诊断结论，R0–R7 + P0/P1/P2）
> 性质：把诊断里的「建议 / 候选方案」收敛为「决策 + 路线图」。**不新增技术判断**——每条均可追溯到诊断报告对应条目（括号内编号）。
> 决策范围：三项拍板、优先级、依赖顺序、负责人、验收口径。具体技术参数沿用诊断结论；429 恢复后由对应成员逐项复核签字（见 §7）。

---

## 0. 一句话方案

**先让失败看得见（M1），再让失败不发生（M2–M3），最后让产出可控可验（M4）。** 不做「先上多智能体 / 先做可视化面板 / 先微调模型」这类绕过底座的捷径——诊断已证明它们只是在给「单轮补全」打补丁（R1）。

---

## 1. 优化目标（可验收）

| 目标 | 判定口径 | 达成时点 |
|---|---|---|
| 失败可观测 | 100% 的运行（成功/失败/取消/预检拒绝/门禁拦截）在 `stage_runs` 留痕，写入点在 `finally` 且 `if full` 之外 | M1 |
| 假成功归零 | `exit 0 但 is_error=true`、解析未命中、`bytes>0 && lines_parsed==0` 三种情形一律不标 `complete` | M1 |
| 白跑归零 | 任何中断的运行都留下可恢复的 `partial_output`，异常不再清空 `full` | M2 |
| 截断可见 | 四条静默路径（`length` / reserve 洞 / 流中断 / 降级运行）各有信号，不再有「无信号静默截断」 | M3 |
| 跑偏可查 | 事实检测与模型结论矛盾有计数 + 显式提示，正文不被正则改写 | M3 |
| 成功率基线 | **本方案不承诺数字**——待 M1 埋点满 3 天 + M4 契约落地后定基线（诊断 §2 / §6） | M4 后 |

---

## 2. 三项拍板（确定结论）

诊断 §7 的三个待定项定死。每项「建议」来自成员，此处只做采纳决策。

| # | 决策 | 采纳的成员建议（诊断依据） | 不适用场景 / 撤销条件 |
|---|---|---|---|
| **D1** | **采纳**：research 强制 `chat-nothink`，`max_tokens=40k`，clamp 到后端实际上限；不再用思考型 `chat` 跑 research | §7.1：思考型 chat 下 1.5 万字正文 + 思考 3–8k 共享 `max_tokens`，必然触 `length` | 若后端实际窗口 < 40k + 9.2k 固定注入，按 P0-6 三级预算直接拒跑（`ctx_exceeded`），不硬塞 |
| **D2** | **采纳**：纳入 intake 澄清轮（≤5 题、带建议值），仅对正文 <200 字符的标题型需求出满 5 题；docx/pdf 建的先抽取预填（降到 0–2 题）；不进状态机 | §7.2 + P1-7：这是拆掉 R0 信息赤字的唯一手段 | 用户跳过即继续（跳过键与主键同级），不阻塞；若实测题目命中率低，收敛为 research 前只出 2–3 题 |
| **D3** | **采纳**：research、design 的 api_contract/data_model、review 结论档位**宁失败不降级**；plan 措辞、test 用例扩写可降级。同时删除名不副实的 72B/sonnet 别名，禁跨档降级 | §7.3 + P0-5⑥：F 档（32k/9k）对前三档是「能过检但必错」 | 降级必须留痕（`served_by.fallback_from` + `degraded_reason`）且 UI 常驻提示，否则视为违反本决策 |

---

## 3. 优化路线图（关键路径）

```
M0 止血 ──► M1 看得见 ──► M2 不白跑/不假成功 ──► M3 不截断/不跑偏 ──► M4 上线前 ──► M5 增强
(纯配置)    (可观测底座)    (取消+检查点+留痕)      (截断+F8+配置)       (超时+契约+intake)   (P2)
   ↑零代码风险  ↑所有验证的分母  ↑依赖 M1            ↑依赖 M1/M2          ↑依赖 M0~M3        ↑依赖 M4
```

两条铁律：
- **M1 未完成前，M2–M5 的任何「效果验证」都不成立**——没有 `stage_runs`，失败率、保留率、降级率都算不出来（诊断 §6 第 1 批）。
- **M0 必须在 M4 的分层重试之前完成**，否则代理侧 3 次 × 自研 3 次 = 9 个在途请求，超时被放大成账单事故（诊断 P1-0，litellm 1.106.0 `router.py:1219` → `openai.DEFAULT_MAX_RETRIES=2`）。

---

## 4. 里程碑详情

### M0 止血（纯配置，零代码风险，半天）

| 项 | 来源 | 动作 | 负责 | 验收 |
|---|---|---|---|---|
| M0-1 | P1-0 | 代理侧 litellm `num_retries` 2→0（每次 forge 请求实打 3 次上游） | model-inference-engineer | 配置落库；压测确认单次请求只打 1 次上游 |
| M0-2 | P0-5⑤ / D3 | 删除 72B→14B、sonnet/opus/haiku 同后端等名不副实别名 | model-inference-engineer | `/v1/models` 每个名字解析到互不相同的后端 |

### M1 看得见（可观测 + 失败语义，约 3 人日，3–4 文件 ~150 行）

| 项 | 来源 | 动作 | 负责 | 验收 |
|---|---|---|---|---|
| M1-1 | P0-1 | 解析读 `is_error`/`subtype`；非零退出→error；`run_error` 与 `full` 解耦；解析未命中即失败，不回落中间轮叙述 | tooling-runtime-engineer + agent-core-architect | 人为 CLI 退出码 1：阶段红、正文标「不可确认」 |
| M1-2 | P0-4 | 新增 `stage_runs`，按 `attempt_no` 覆盖写三次（start / 预检拒绝 / 终态）；`failure_reason` 10 值；写入点在 `finally` 且 `if full` 外；门禁拦截同落记录；拦截率不进考核 | eval-data-engineer + platform-infra-engineer | 注入 ReadTimeout / 预检拒绝 / 门禁拦截各一次，三者均可查，失败率分母不含后两者 |

### M2 不白跑、不假成功（约 4 人日）

| 项 | 来源 | 动作 | 负责 | 验收 |
|---|---|---|---|---|
| M2-1 | P0-2 | `_run` 补 `except CancelledError: _mark("cancelled"); raise`；终态改 `terminal ⟺ status != running`；`start_new_session` + `killpg`；注册表键加 role 唯一段；review 采纳修复路径并入同一原则 | tooling-runtime-engineer + agent-core-architect | 停止后 2s 内 `cancelled`；再运行不再 409；`ps` 无孤儿 claude |
| M2-2 | P0-3 | 异常不清空 `full`；子阶段完成即落 `partial_output`；先落库后发终态；游离 task + 强引用 + shutdown hook | agent-core-architect + platform-infra-engineer | 注入 ReadTimeout：partial 保留率 100%，续跑 token −60% |
| M2-3 | P0-5 | `served_by{planned,actual,fallback_from,...}`，`actual` 取首个 SSE chunk 的 `model` 字段（**非 usage 块**）；`actual_source` 缺省 `unknown`；`/api/stages` 返回 actual + `degraded`；UI 常驻降级提示；F 档禁用于 research/plan/design | model-inference-engineer | override 指 ollama 时 UI 显示降级；断流场景 `actual` 仍可读 |

### M3 不截断、不跑偏（约 3 人日）

| 项 | 来源 | 动作 | 负责 | 验收 |
|---|---|---|---|---|
| M3-1 | P0-6 + D1 | 预检改 `prompt_budget = ctx − max_tokens − safety`（**仅 self 路径**，shell 侧已正确）；research 改 nothink + 40k；`length` 续写；流中断标 `truncated`；降级运行靠 `served_by` 可见 | model-inference-engineer + agent-core-architect | 构造 `est ∈ (limit−max_tokens, limit)` 必须被拦；四类各一回归用例；shell 行为不变 |
| M3-2 | P0-7 | F8 **成对拆除**：摘 `_prepend_verdict_banner`、删客户业务角色标签、`_realized_detection` 只计数不替换，**同时**补固定小节 + `notice` 显式呈现 | agent-core-architect + product-experience-designer | 矛盾用例：正文不被改写、出现校验小节 + notice、计数可查 |
| M3-3 | P0-8 | `ctx_limit` 由 `_build_backend_registry` 推导，禁硬编码，加 `budget_source` 标记与单测 | platform-infra-engineer + model-inference-engineer | `default_provider` 临时指 ollama：预检立刻按 32768 拒跑 |

### M4 上线前

| 项 | 来源 | 动作 | 负责 | 验收 |
|---|---|---|---|---|
| M4-1 | P1-1 | 分层超时 + 重试（连接 5s / 首包 90s / idle 60s / 阶段 600s / 执行器 1800s）；按「哪层墙钟先到」判重试；重试额外墙钟 ≤ min(300s, 预算×10%)；预算按 DAG 关键路径；重试只放一处 | tooling-runtime-engineer + platform-infra-engineer | 四层各造失败用例；确认无 9 请求叠乘 |
| M4-2 | P1-2 + 冷却细则 | 绝对 token 下限预算（research 9,176 / plan 4,005）；ETA 门两处实现；冷却三态落 `provider_health` 表（按 `resolved_model` 聚合）；half-open 在途崩溃 → 重启回 `open` 且 `cooldown_until` 不重置不翻倍；`limits` 挂 `/api/stages` 顶层 | model-inference-engineer | default_provider 指 ollama 时按 32768 拒跑；half-open 在途 `kill -9` 后冷却不翻倍 |
| M4-3 | P1-3 | 废 `MIN_PHASE_CHARS=30`，改章节契约 + 断言表判完成；子阶段失败进状态而非 banner | agent-core-architect + eval-data-engineer | 30 字符产出不再算完成 |
| M4-4 | P1-4 + P1-5 | 契约三层（L1 结构 / L2 断言 / L3 引用，本地正则 0 token）+ 漂移处置表（引用不在事实集合 → 不重试转人工） | eval-data-engineer | 表头列名错、断言无依据、引用编造各造一例，判罚符合处置表 |
| M4-5 | P1-6 | build 补 `required_sections`；快照 `git add -A`→`commit-tree`→独立裸仓；续跑判 `merge-base --is-ancestor`；回滚需二次确认 | tooling-runtime-engineer | 含未跟踪文件的新建能被快照；HEAD 变了仍能判续跑 |
| M4-6 | P1-7 + D2 | intake 澄清轮（≤5 题、带建议值、可跳过、不进状态机） | product-experience-designer | 标题型需求出满 5 题；docx/pdf 建的降到 0–2 题 |

### M5 增强（P2，按埋点数据定参后启动）

| 项 | 来源 | 动作 | 负责 |
|---|---|---|---|
| M5-1 | P2 分段生成 | 大纲 + 断言表 → 按章并行 → 拼装校验（token +30~50%，换截断风险归零、失败只损单章） | agent-core-architect |
| M5-2 | P2 最小 loop | 仅 design/review：R0 检索 → R1 起草 → R2 只喂断言表自查（+5~12%），**停在断言级而非文档级** | agent-core-architect |
| M5-3 | P2 F8 第二步 | 注入块改「事实断言表」+ 确定性投影（依赖 M4-6 先产出路由参数，否则投影是空表） | agent-core-architect + product-experience-designer |
| M5-4 | P2 可复现 | `top_p=0.9` + `seed`；判定型调用 `response_format=json_object`；prefix cache | model-inference-engineer |

---

## 5. 全局验收：怎么算优化成功

| 判据 | 阈值 | 数据来源 |
|---|---|---|
| 失败留痕率 | 100%（含拦截 / 取消 / 预检拒绝） | `stage_runs` |
| 假成功率 | 0 | M1-1 回归用例全绿 |
| partial 保留率 | 100%（注入 ReadTimeout 场景） | M2-2 回归 |
| 无信号静默截断 | 0（四条路径全有信号） | M3-1 回归 |
| 拦截后 30 分钟内同 (requirement, stage) 成功重跑率 | >0（否则说明拦截没给可操作出口） | `stage_runs` 派生，**诊断用、不考核** |

**不进考核的指标**（防止行为跑偏，诊断 P0-4）：拦截率、`failure_rate` 绝对值。拦截率靠把阈值调严就能刷高，而体验上是纯损失——一旦成为优化目标，行为必然跑偏。

---

## 6. 明确不做（诊断 §5）

| 不要做 | 原因 |
|---|---|
| 先做「根因可视化面板」 | `failure_code` 存在前只能显示成功/失败二值，等于把「伪装成功」固化进 UI |
| 快照落地前做「build 失败自动重跑」 | 重复改码，且无归因 |
| 「取消即回滚代码库」 | 用户同期可能自己改过码，静默回滚 = 数据丢失；改「快照 + 清单 + 二次确认」 |
| 靠降温度治截断 | 截断是预算算术（prompt + max_tokens > 窗口），不是采样问题 |
| 用调大 max_tokens 掩盖超窗 | 治得了截断，治不了 14B 能力断崖 |
| 为 research 微调模型 | 训练数据里没有业务信息，只会固化模板腔 |
| 运行期剥离 `⚠️`/`❌` 前缀行 | review 正常结论里满是 `❌ 未通过`，宽匹配等于删结论；改源头治理（告警走 notice） |

---

## 7. 约束与风险

| 约束 | 影响 | 处置 |
|---|---|---|
| 429 频率限制（重置 11-18 19:33 UTC+8） | model-inference-engineer / agent-core-architect / eval-data-engineer 暂无法复核 | 本方案基于三人**已交付**结论汇编，未新增其专业判断；恢复后由对应成员逐项复核签字，不重做 |
| 参数定值缺数据 | 止损阈值、预算比例现在定 = 拍脑袋 | M1 埋点满 3 天再定；现有 `**/*.log` 实测 0 个文件，历史失败现场已永久丢失（诊断附录） |
| 安全评审未做 | `runners_shell.py:841` 把 CLI stderr 原文（≤500 字符）写进可下载正文，可能含内部路径 / 环境变量 | 上线前单独过一遍（诊断 §8），不并入本方案排期 |

---

> 汇编说明（角色边界）：本方案是 Workflow B 的 Phase 4 最终报告——排序、定依赖、定负责人、定验收口径属主理人编排职责；D1–D3 的技术内容、M0–M5 的全部技术参数均来自诊断报告里四位成员的既有产出，主理人未代写任何专业结论。
