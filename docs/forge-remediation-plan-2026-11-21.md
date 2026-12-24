# forge 改造方案：从「确定性护栏补丁」转向「执行模型升级」

> 依据：`critical-architecture-review-2026-11-21.md`（三条根因 + 三个待决策）
> 日期：2026-11-21 · 范围：`forge/` 后端 + `config/` + 最小 `webui/`
> 原则：**不新增第八个状态、不新增一套判据、不推翻既有分层**。每一项改造都收口到既有唯一来源，验收以「补丁是否减少」为第一判据。

---

## 0. 改造总览

| # | 改造项 | 治哪条根因 | 性质 | 改动面 | 风险 | 建议优先级 |
|---|---|---|---|---|---|---|
| M1 | research 最小 loop（试点） | 根因 A（单轮补全） | 执行模型升级 | 后端 + config | 中 | **P0，先做** |
| M2 | intake 澄清轮 | 根因 B（信息赤字） | 产品流程补全 | 后端 + webui | 低 | P0 |
| M3 | build 形态门禁 + 变更一致性 | 根因 C（build 门禁） | 补齐已有护栏 | 后端 + config | 低 | **P0，最便宜** |

三者的先后关系：**M3 独立、当天可完；M2 独立、半天可完；M1 是核心、按「先 research 单阶段试点」推进。** M1 依赖 M2 的事实输入（澄清轮产出的事实，是 loop 里「读事实」那一轮能读到什么的上限），但 M1 的第一轮（读代码库事实）不依赖 M2，可并行启动。

---

## M1 · research 最小 loop（治根因 A，核心）

### 1.1 目标与边界

**目标**：让 research 从「一次开环推理 + 事后正则改写结论」变成「读事实 → 起草 → 只喂断言表自查」的**有限 loop**，从而删掉 `research_service.py` 里的两处补丁：
- `realized_implementation()` 的「🔒 系统强制结论」注入（第 209-219 行）；
- `prepend_verdict_banner()` 的正则改写结论行（第 257-285 行）。

**边界（明确不做）**：不引入 tools / function-calling / 通用 Agent 框架；loop 停在**断言级**（不是文档级），增量控制在 5~12% token；**只改 research 一个阶段**，plan/design 等验证收益后再跟进。

### 1.2 现状执行链（已核对）

```
run_stage (stage_orchestrator.py:268)
  └─ kind=="doc" → _run_doc (runners_doc.py:31)
       ├─ 组装 prompt：模板 + 需求 + 代码库 + 已实现注入(realized) + 验收标准 + 技能 + 已确认 + 输出规范
       └─ llm.run_agent_stream(agent_type, prompt)   ← 单轮，messages=[system,user] (llm_client.py:696-699)
```

事后补丁（在产出落库前后）：
- `realized_implementation()` 把「🔒 系统强制结论」写进 prompt（`research_service.py:209-219`）；
- 模型若偏离，`prepend_verdict_banner()` 用正则改写正文（`research_service.py:257-285`）。

### 1.3 改造方案：三轮结构（读 → 起草 → 自查）

```
R0  读事实（确定性，0 token 调用）
    用 ResearchService.realized_detection() 已有的 (lines, all_roles, any_hit)
    生成「事实断言表」（纯数据，不含任何「你必须判定为 X」的指令）

R1  起草（1 次 LLM 调用，复用现有 prompt 组装）
    把 R0 的事实断言表以「事实」身份注入（替代现在的「强制结论」注入）
    → 产出草稿正文

R2  自查（1 次小调用，只喂断言表 + 草稿的结论段）
    让模型逐条核对：「结论 X 是否有 R0 事实支持 / 还是推断 / 还是无依据」
    → 产出断言核对表（每条：支持 / 推断 / 无依据）
    把核对结果追加到草稿（或标为待人工复核），不作为「系统改写」
```

**关键设计决策**：R0 的事实注入**从「命令」降级为「事实」**。现在的 `realized_implementation` 写的是「🔒 你必须锁定档位为已实现」，改成「以下是代码库中真实存在的类与角色（事实清单）」。模型的自由度回来了，但有了事实依据，不再需要事后正则纠偏。

### 1.4 具体落点

| 步骤 | 文件 | 改动 | 说明 |
|---|---|---|---|
| 1 | `forge/research_service.py` | 删除 `realized_implementation()` 的「🔒 系统强制结论」注入块（209-219 行）；`realized_detection()` 输出改为「事实断言表」格式（类名 + 角色 + 路径，纯事实） | 核心：把「命令」变「事实」 |
| 2 | `forge/research_service.py` | 删除 `prepend_verdict_banner()` 及调用点；`verdict_realized()` 保留但改为「只计数、不改写」 | 停掉确定性错误掩盖随机性错误 |
| 3 | `forge/runners/runners_doc.py` | `_run_doc` 里，research 阶段走新方法 `_run_doc_with_assertion_loop`；其它 doc 阶段仍走原 `_run_doc` | loop 只试点 research |
| 4 | `forge/runners/`（新）或 `runners_doc.py` 内 | 新增 R2 自查调用：把 R1 草稿的「可行性结论」段 + R0 事实断言表，用一次小 `run_agent_stream` 让模型逐条核对 | R2 的 prompt 单独、简短 |
| 5 | `config/sdlc.yaml` | research 阶段加 `assertion_loop: true` 开关（默认关闭，可灰度量） | 灰度开关，避免一刀切 |
| 6 | `forge/stage_reflection.py`（不动） | — | 反思门禁保持独立，不与 loop 的 R2 自查合并 |

### 1.5 验收标准

1. **补丁减少**：`grep "🔒 系统强制结论\|prepend_verdict_banner\|强制覆盖\|正则改写"` 在 research 路径命中数下降（这是第一判据）。
2. **事实注入仍是事实**：构造「模型判缺口、但代码已实现」用例，正文**不再被正则改写**，且草稿中必须出现 R2 的断言核对表（逐条标注「支持/推断/无依据」）。
3. **档位不失控**：构造「代码确实覆盖主体链路」用例，research 结论仍应判定为「已实现」——即删掉强制注入后，靠 R0 事实 + R2 自查仍能判对（证明 loop 能替代补丁）。
4. **成本可控**：单次 research 的 LLM 调用数 = 2（R1 起草 + R2 自查），token 增量 ≤ 15%（实测，不是拍脑袋）。
5. **回归**：`tests/test_research_service.py` 全绿；`pytest -q` 不新增失败。

### 1.6 风险与回退

- **风险**：删掉强制注入后，弱模型（14B）可能连「有事实依据都判不对」。**回退**：`assertion_loop: false` 即可退回现状（强制注入仍删除，但 R2 自查仍跑，作为纯校验而非改写）。**灰度**：先在 72B / 大上下文模型上开 `assertion_loop: true`。
- **风险**：R2 自查若零判定（`checked=0`），需复用 `reflection_has_judgment()` 的判据（`checked > 0`），零判定不写库、不误标「已自查」。这是 11-21 现场刚踩过的坑，直接复用现成判据。

---

## M2 · intake 澄清轮（治根因 B，信息赤字）

### 2.1 目标

需求正文 < 200 字符的「标题型」需求，在进入 research 前，用 ≤5 题补齐事实（验收点 / 边界 / 数据来源 / 上下游系统 / 关键约束），每题带建议值，跳过项标 `assumption` 并在结论区显式列出。

### 2.2 落点

| 步骤 | 文件 | 改动 |
|---|---|---|
| 1 | `forge/api/requirements.py` | `create_requirement`（727 行）与 `create_requirement_from_doc`（735 行）之后，正文 < 200 字符时返回 `needs_clarification: true` + 生成 ≤5 题的问卷（由一次轻量 LLM 调用生成，或先用规则模板兜底） |
| 2 | `forge/store/db_requirements.py` | 需求表加 `clarification` 字段（存题目 + 回答 + assumption 标记）；`content` 保持原始，澄清结果**不进 content**（避免污染内容哈希） |
| 3 | `webui/src/` | 新建 `ClarificationDialog`（或复用既有弹窗骨架），在需求创建后弹出；跳过项标 `assumption` |
| 4 | `forge/stage_content.py` | `_requirement_content()` 拼提示词时，追加「已澄清事实 + 未澄清的 assumption 清单」 |

### 2.3 三条硬约束（沿用 11-17 报告 §4.1 P1-7）

1. **不强制**：跳过键与主键同级，跳过即标 `assumption`，不阻断。
2. **docx/pdf 建的需预填**：从文档抽取后题目降到 0~2 题。
3. **不进状态机**：澄清不参与门禁、不产生待确认项。

### 2.4 验收

- 创建一个 80 字符需求 → 前端弹出 ≤5 题问卷，跳过即标 assumption；
- 从 docx 建的需求 → 题目 ≤2 或不出题；
- 澄清结果进入 research 提示词（`_requirement_content`），且不污染 `content` 字段、不影响内容哈希。

---

## M3 · build 形态门禁 + 变更一致性（治根因 C，最便宜）

### 3.1 现状澄清（比批判结论更精确）

build 阶段**不是完全零门禁**——它已经有：
- `writes_code: true` → 触发契约回归核验（`gate_service.py:405,515`）；
- `_detect_build_changes()`（`runners_verify.py:25`）用 `git status --porcelain -uall` 检测真实变更，作为「产出仅列变更文件」的权威源，结果持久化为 `state["changed_files"]`。

**真正缺的是**：「变更数 = 0 但正文声称『已完成』」这个信号**只展示、不拦截**——即 `_detect_build_changes` 的结果没有接到确认门。

> **实施时修正了一个方案设计判断**：原方案给 build 加 `required_sections` 形态门禁是**语义错配**。
> `required_sections` 校验的是 `draft_content`（Markdown 章节标题），而 build 的产出本质是
> **代码变更**（`changed_files`）+ CLI 叙述文本，不保证有「章节标题」。真正匹配 build 语义、
> 且缺失的门禁，是「变更一致性」——git 工作区零变更即拦截。故 M3 只做变更一致性，不做 required_sections。

### 3.2 落点（已实施）

| 步骤 | 文件 | 改动 |
|---|---|---|
| 1 | `forge/stage_config.py` | 新增 `BUILD_CHANGE_KEY = "build_change"` 常量（含语义注释，与 contract_regression 区分） |
| 2 | `forge/gate_service.py` | `confirm_stage` 里，state 读取后、sandbox 合入前，对 `writes_code` 阶段检查 `changed_files`：`checked=true` 且 added/modified/deleted 全空 → 抛 `UpstreamPendingError`（`build_change` key，**不可豁免**）；`SELF_GATE_KEYS` 加 `BUILD_CHANGE_KEY` |
| 3 | `forge/api/confirm.py` | `_BLOCKED_BY_PRIORITY` 加 `(BUILD_CHANGE_KEY, "build_change")`（排在 contract_regression 后）；409 转发加 `build_change` 分支（`blocked_by`/`items`/`reason`） |
| 4 | `webui/src/hooks/useStageActions.ts` | `SELF_GATE_KEYS` 加 `"build_change"`；确认 409 加 `build_change` 分支（提示「重跑构建」） |
| 5 | `tests/test_build_change_gate.py` | 新增 5 条测试（零变更拦截 / 有变更放行 / 未检测放行 / unchecked 放行 / 非 writes_code 阶段永不拦） |

### 3.3 验收（已通过）

- build 完成后 git 零变更 → 确认门拦截（`build_change`，不可豁免）；
- build 完成后有变更 → 不因变更一致性被拦；
- `changed_files` 缺失（confirm_without_run 外部完成）/ `checked=false`（git 检测失败）→ 不拦；
- 非 writes_code 阶段（如 research）永不拦；
- 契约回归核验行为不变。

**验证结果**：新增 5 测试全绿；相关回归 54 passed；全量后端 1452 passed / 1 skipped / 2 failed（2 个为 `config/providers.yaml:134` 明文 api_key 的既有失败，与本改动无关）；前端 tsc 通过 + gate 测试 5 passed。

---

## 4. 实施顺序与里程碑

```
M3（当天，~2 文件）
  build 补 required_sections + 变更一致性拦截
  验收：git 无变更但声称完成 → 被拦

M2（半天，后端 + 前端）
  澄清轮挂 create_requirement / from_doc
  验收：标题型需求弹问卷，结果进 research 提示词

M1（2~3 天，核心，分两步）
  第一步：R0 事实断言表 + 删「强制结论」注入 + 删 prepend_verdict_banner（先删补丁）
  第二步：R2 断言级自查 loop（灰度量，assertion_loop 开关）
  验收：补丁数下降 + 档位仍判对 + 成本 ≤15%
```

---

## 5. 需要拍板的决策点

1. **M1 的 R2 自查用什么模型**：建议复用 research 同档模型（不额外引入更贵的模型）；是否允许「自查用更弱/更便宜模型」？（我的建议：同档，先保证判对，再谈省钱。）
2. **M2 澄清题目的生成方式**：先用**规则模板**（无 LLM 调用，零成本、可预测）还是**轻量 LLM**（更灵活但多一次调用）？（我的建议：规则模板先上，问题类型固定为「验收点/边界/数据来源/上下游/约束」五类，LLM 生成留作二期。）
3. **M1 灰度范围**：`assertion_loop: true` 默认开还是默认关？（我的建议：默认关，先在 research + 大模型上手动开，跑 3 天真实数据后再决定默认值。）

---

## 6. 明确不做的事（避免重蹈「补丁越加越多」）

| 不做 | 原因 |
|---|---|
| 给 research 上通用 Agent 框架 / tools / function-calling | loop 停在断言级已够，框架是另一个复杂度源 |
| 把 M1 的 loop 一次性推广到 plan/design | 先验证 research 收益，再决定是否跟进 |
| 新增第八个状态或新判据 | 复用既有 7 态 + `reflection_has_judgment` 判据 |
| 澄清结果写回 `content` 字段 | 会污染内容哈希、版本链、diff |
| 让 R2 自查「改写」草稿结论 | 只核对、只标注，不改写——否则又回到「确定性掩盖随机性」的老路 |

---

## 7. 一句话总结

这次改造的目标不是「再加一道门禁」，而是**把已经想清楚、却被排到 P2 的三件事（最小 loop / 澄清轮 / build 门禁）提到 P0**，并且每件事都收口到既有唯一来源、以「补丁数量下降」为第一判据。做完后，research 路径的「🔒 强制结论 + 正则改写」这两个补丁应该消失，被「事实断言表 + 断言级自查」替代——这是从「确定性护栏补丁」转向「执行模型升级」的第一步，也是唯一能让 147 处补丁开始下降的动作。
