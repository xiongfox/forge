# forge「已有等价物」差距复核（2026-11-28）

> 前一份 `loopforge-mechanism-adoption-2026-11-28.md` 里，有 8 项结论写的是「**已有**」。
> 但「名字对上了」不等于「实现等价」——那份矩阵是按机制名对齐的，没有逐行比实现。
> 本轮把 8 项全部拆开重核，逐个找落差，结果：**3 项 forge 更强、2 项真缺口（已修）、
> 2 项设计取舍、1 项部分等价**。

---

## 一、为什么不能按机制名判等

三个真实反例，都出在「同名不同义」上：

| 名字 | LoopForge 的实现语义 | forge 的实现语义 | 差异性质 |
| --- | --- | --- | --- |
| 「写栅栏」 | `generation` 代际 + `status ∈ {running, pending_input}` + **成功不校验 attempt、失败校验** | `base_revision` 是否被推进 + `execution_id` 幂等 | 两者都在防覆盖，但**判定轴不同**：前者防「旧实例」，后者防「旧基准」 |
| 「决策绑定」 | `NodeExpectation{NodeID, Status, Attempt, ReworkCount}` 四元组 | `gate_input_fingerprint`（产出 + 反思 + 配置版本） | forge 绑的是**输入**，不是次数——更贴近本质，但**覆盖不到「同输入不同次执行」** |
| 「去重」 | `preview_blobs` 主键 = sha256（全局内容寻址） | `content_hash` 只跟**上一条**比 | 前者是 blob 存储层，后者是版本链——A→B→A 在 forge 会存三条，这是**链的需要**，不是缺陷 |

---

## 二、逐项复核

### 2.1 写栅栏（LoopForge `engine/node_outcome.go:37-48`）

```go
func shouldCommitNodeOutcome(r domain.Run, nr *domain.NodeRun, generation, attempt int, success bool) bool {
	if r.Generation != generation || nr == nil { return false }
	if nr.Status != "running" && nr.Status != "pending_input" { return false }
	if success { return true }            // 成功不校验 attempt：晚到的成功仍要落
	return nr.Attempt == attempt          // 失败必须精确匹配：过期失败不得覆盖新一轮
}
```

注释写得很清楚：并行分支下 rework/retry 会把 running 的兄弟重置成 pending，它的迟到结果既不能覆盖重置，也不能被重复调度；但**通过了门禁的成功结果即使 attempt 已变也要接受**。

**forge 对应**：`agent_result.py:77 _is_conflict` —— 同一 `execution_id` 永不冲突（重传幂等）；有 `base_revision` 就比版本号；老任务无基准则用 `created_at` 兜底。

**差距判定：forge 更保守，但缺配套可见性。**

forge 把「基准被推进后的成功结果」写成 `status='conflict'` 且**不移动指针**，等人决定。这比 LoopForge 的「直接接受」更安全（不会覆盖别人的产出），代价是：

> 用户跑了 40 分钟，界面显示「运行成功」，产出却躺在 `conflict` 版本里没生效。
> 而 `result_conflicts` 这个字段**前端从来没读过**（`grep -rn result_conflicts webui/src` 零命中），
> 唯一入口是主动点开「产出历史」看到标着「待决」的那一行。

这不是数据正确性问题（数据是对的），是**静默失败**——正好踩 forge 自己的硬约束 4「只读诊断不改语义，但要让静默问题变可见」。

### 2.2 决策绑定（`engine/bot_control.go:10-25`）

LoopForge 绑 `(NodeID, Status, Attempt, ReworkCount)`，防的是「通知卡片上的按钮对应的是上一次执行」。forge 用 `gate_input_fingerprint`（`gate_service.py`），绑的是产出/反思/配置版本。

**差距判定：forge 语义更强，但有一个盲区。**

指纹相同 ≠ 同一次执行。两次执行输入完全一致时（同输入重跑），第 1 次的迟到结论与第 2 次的结论指纹相同，`gate_result_fresh` 会把它判为 `fresh`。此时结论本身不算错（同输入同判据），所以**不构成放行风险**，只是 UI 会短暂显示错误状态。见 2.3。

### 2.3 结构化 gate「只提交一次」（`gatemcp/server.go:129,227`）

```go
if _, err := os.Stat(resultPath); err == nil {
    return writeResponse(encoder, req.ID, nil, "gate result already submitted")
}
file, err := os.OpenFile(path, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0o600)   // O_EXCL = 原子占位
```

一个节点一次执行只能写一份 gate 结论，第二次直接拒。**forge 是 UPSERT 按 `(需求, 阶段, 系统)` 覆盖**（`store/db_agent.py:348`），表里永远只有一个 slot，**没有 `execution_id` 列**。

后果：第 2 次执行的结论（`passed=true`）先落，第 1 次执行的迟到包（`passed=false`）后到 → **覆盖成 false**。confirm 时指纹失配会回落服务端现算，所以**不会错放行**；但 `list_gate_results` 喂给 UI 的就是那条旧结论，界面上会平白出现一排红色阻塞。

**判定：真缺口（中危，未修）。** 改法见 §五-1。

### 2.4 阻塞项规模与 schema（`gatemcp/server.go:37-58`）

LoopForge 的 inputSchema 是封闭的：`additionalProperties: false`、`decision` 枚举四值、`findings` **maxItems 50**、各文本字段 maxLength 4000。

forge 侧（`agent_result.py` 原 `list(gate.get("blockers") or [])`）**无条数上限、无字段校验**，执行面拼多少存多少。一次跑飞的 agent 能把上千条阻塞项写进库，再原样灌进前端列表。

**判定：真缺口（中危，已修）。** 见 §三-2。

### 2.5 进程回收（`procwatch/group_unix.go:13-19`）

```go
cmd.SysProcAttr.Setpgid = true
cmd.Cancel = func() error { return syscall.Kill(-cmd.Process.Pid, syscall.SIGKILL) }
```

forge 原来只有 `proc.kill()`（`runners/common.py:76`），**只作用于直接子进程**。而 CLI 执行器不是叶子：claude / codebuddy 会 fork 出 bash、git、node 去干活。SIGKILL 不向子进程传播。

实测（`os.fork` 两层，杀中间层）：

```
父=64882 子=64883 孙=64884
孙进程存活=True（成为孤儿，继续跑）
```

**危害**：停止/超时后，工具子进程继续写同一个工作区、继续烧 token；下一次重跑会和它抢同一份文件，产出出现「我刚写的被改回去了」这种无法复现的脏数据。

**判定：真缺口（高危，已修）。** 见 §三-1。

### 2.6 下游闭包重跑（`engine/run_ops.go:543-601`）

LoopForge 的重跑做了四件 forge 没有的事：

| LoopForge 做的事 | forge 对应 | 是否需要 |
| --- | --- | --- |
| `descendants()` 收集全图后代并重置 | `downstream_ids` 依赖图闭包，**只标脏不重置** | 语义不同：forge 是人工确认制，不自动重跑下游 |
| 复活被一起取消的并行兄弟 | forge 无并行执行（串行 order + 需求级一把锁） | 不适用 |
| 整图重跑时丢弃上次的容器 | forge 每次用 `build_sandbox` 新建 | 不适用 |
| `MaxAttempts <= attempt` 时自动提到 `attempt+1` | forge 无 attempt 上限 | 不适用 |
| `overlayLatestNodeBindings` 用最新绑定覆盖快照 | `build_snapshot` 每次派发现读模板（`agent_snapshot.py:134`） | **forge 天然满足**，甚至更彻底 |

**判定：设计取舍，不是缺陷。** 唯一值得留意的是 `MaxAttempts` 那条揭示的坑：**如果没有 attempt 上限，就没有这个坑**——forge 的模型里不存在「重跑次数用尽」这种状态。

### 2.7 产物内容寻址去重（`preview_blobs` 主键 = sha256）

forge 的 `append_stage_revision`（`store/db_revisions.py:141`）只跟**上一条**比：`last.content_hash == digest` 才跳过。A→B→A 会存三条同内容版本。

**判定：部分等价，且 forge 的做法更合适。** 版本链的价值在于「历史可回放」，全局去重会把中间态抹掉。LoopForge 的 sha256 主键是 blob 存储（预览二进制），不是版本链，两者不可直接类比。

### 2.8 凭据注入（`runtime/command_binding.go:32-160`）

forge 已有 `_build_cli_env` + `CLI_ALLOWED_ENV` 白名单（`runners/common.py:61`），只放行 PATH/HOME/LANG/代理例外这一小撮。

**唯一差距**：LoopForge 是「默认清空全部已知凭据，再显式注入需要的」，forge 是「按白名单构造」。前者是**负向**（不明说的一律不给），后者是**正向**（不在名单的一律不给）——在「新增了一个环境变量、忘了加进白名单」这个场景下，正向白名单更安全；但在「某个已知凭据名字巧合在白名单里」这种场景下，负向更安全。

**判定：基本等价，负向白名单列为加固项**（多执行器并存时的串号风险）。

---

## 三、本轮落地（2 项，纯后端）

### 3.1 执行器进程组回收

| 改动 | 位置 |
| --- | --- |
| 执行器自成会话首进程 | `runners/runners_shell.py:869` `start_new_session=True`（pgid == pid） |
| 整组信号唯一实现 | `runners/common.py:82 _signal_exec_group()` |
| 优雅终止改走整组 | `runners/common.py:108 _terminate_exec()` |
| 升级强杀改走整组 | `runners/common.py:122 _escalate_kill()` |

两个刻意的取舍：

1. **只在父进程存活时发组信号**。`proc.pid` 同时是 pgid，父进程一退出这个号就可能被内核复用给别人的进程组，那时 `killpg` 会误杀无关进程。宁可留孤儿，不制造误杀——所以循环里的 `if proc.returncode is None` 判断**不能删**。
2. **顺序是先组后单进程**。反过来的话，父进程一死就再也找不到组，孙进程彻底跑掉。

非 POSIX（`os.killpg` 不存在）自动降级为单进程信号，不会抛 `AttributeError`。

### 3.2 门禁阻塞项上限

`agent_result.py:59 MAX_GATE_BLOCKERS = 50` + `cap_blockers()`。超限时保留前 50 条，**再追加一条说明项**：

```
另有 12 条阻塞项未列出（单阶段上限 50 条），完整内容见执行日志。
```

为什么不静默截断：界面会显示「共 50 个问题」，而实际 62 个——用户改完 50 个以为干净了。**少报等于编数**，这与 forge「不编数」的硬约束直接冲突。非 dict 元素（历史数据里有纯字符串 blocker）原样保留，改类型会让老记录渲染崩。

### 验证

| 项 | 方式 | 结果 |
| --- | --- | --- |
| 组信号判据 | `tests/test_exec_group_kill.py`：整组 / 父已退出跳过 / 组为空回退 / 无非 POSIX 降级 | 10 passed |
| 真实孙进程 | `sh -c '... & sleep 60'` + `_escalate_kill` → 孙进程随组消失 | pass |
| 阻塞项上限 | 不超限原样 / 超限保留前 50 + 如实报数 / 非 dict 保留 | pass |
| 全量回归 | `pytest -q` | **1785 passed, 1 skipped** |

---

## 四、结论

「已有等价物」里有 **2 个是真缺口**（进程回收、阻塞项上限），已修；**1 个是真缺口但未修**（gate 结论无 execution_id）；**3 个是 forge 更强**（写栅栏不覆盖指针、输入指纹绑定、每次派发现读配置）；**3 个是产品模型差异**（并行兄弟复活、attempt 上限、内容寻址去重）。

最需要记住的一条：**forge 在写栅栏上选择了更安全的一侧（不覆盖别人的产出），代价是必须把「你的结果没生效」说清楚。这个配套没做，安全性就变成了静默失败。** 见 §五-2。

---

## 五、后续候选（按价值/成本排序）

> 1 / 2 / 3 已于同日第二轮落地，见 §六。

1. ~~**gate 结论加 `execution_id` + 条件写入**~~（**已完成**，见 §六-2）
   写入条件改为「新 `evaluated_at` 不早于旧值，或 `execution_id` 相同」；不满足则丢弃并返回 `stale_write=true`。这样迟到包不会覆盖新结论，UI 不会平白变红。改动局限在一张表 + 一个端点，风险低。

2. ~~**冲突结果的主动可见**~~（**已完成**，见 §六-1）
   `agent_result.py` 已经在任务上写了 `result_conflicts` 计数，但 `webui/src` 零消费。最小改法：阶段卡片在 `result_conflicts > 0` 时显示「本次产出未生效（与 r{N} 冲突）」，点击直接打开 `RevisionPanel` 并过滤到 `status=conflict` 的行。**不改「重新运行」的点击语义**，只增加一条提示。

3. ~~**凭据负向白名单**~~（**已完成**，见 §六-3）
   先按「已知凭据名」清空（`*_API_KEY` / `*_TOKEN` / `*_SECRET` / `AWS_*` / `ANTHROPIC_*` / `OPENAI_*`），再按白名单显式注入。防多执行器并存时串号。

4. **`run_events` 摄入上限与 progress 合并**（`store/runs_store.py`）
   LoopForge 是 50ms / 32 条批量 + 8000 条上限 + 同节点同 category 的 progress 合并。forge 目前按批上报但无上限、无合并，跑飞的 agent 能把表写爆、并行分支能把前端刷爆。单机量级未到痛点，先记录。


---

## 六、第二轮落地（§五 的 1 / 2 / 3）

### 6.1 冲突结果的主动可见

后端 `agent_result.py` 本来就把 `result_conflicts` 写上了任务，但**前端零消费**。本轮把它接到运行维度：

| 环节 | 改动 |
| --- | --- |
| 运行记录补字段 | `store/runs_store.py:patch_run()`（`UPDATE ... MERGE`，只改指定字段；记录不存在就返回 False，不虚构） |
| 落库时回填 | `agent_result.py` ② 段：`if conflicts: patch_run(attempt_no, {"result_conflicts": n})` |
| 归一化透出 | `summarize_run()` 增加 `result_conflicts`（缺字段给 0，不给 None——前端判 `> 0` 更直接） |
| 前端类型 | `RunSummary.result_conflicts` |
| 文案 | `runStatus.ts:conflictNotice()`：tone=warn、label「产出待决」、`kind="conflict"` |
| 入口 | `StageCard.tsx` 详情条右侧「查看待决版本」→ `setRevisionOpen(true)` |

两个刻意的设计点：

1. **冲突判据先于 `notice` 判据**。`success` 原本不提示（合理：成功不该打扰），但「成功却没生效」必须提示——否则这条路径只能靠用户主动点开「历史版本」碰运气。所以在 `if (!meta.notice) return null` **之前**插一层。
2. **提示必须自带出口**。只写一句「产出未生效」而不给点开的地方，等于把问题留在原地。所以 `RunNotice` 带 `kind`，卡片据此渲染按钮（`Button` 组件，不动「重新运行」语义）。

失败/拦截同时存在冲突时，`detail` 里追加「另有 N 条产出未生效」——两条事实都不吞。

### 6.2 gate 结论拒绝迟到覆盖

`store/db_agent.py`：

- `save_gate_result(..., execution_id=)` 写入执行标识；
- 新增纯函数 `_gate_write_allowed(prev, evaluated_at, execution_id)`，放行条件任一：同 `execution_id`（重传幂等）／旧记录无 `evaluated_at`（升级前数据，不能永久锁死）／新的不早于旧的；
- 被拒时返回 `{**prev, "discarded": True}`，`apply_result` 记 `applied["gate"]=0` + `gate_discarded=1`，**不报错**（执行体本身没错，只是它算的那份输入不是最新的）。

为什么不做成 SQL 条件更新：SurrealQL 里 `WHERE evaluated_at <= $ts` 遇到旧记录 `evaluated_at = NONE` 时比较为假，会让这类记录**永远写不进去**（界面永远「环境未验证」）。改成「读后比、再写」，并把判据做成纯函数——这条一旦方向写反，症状是全局性的，必须能单测。

### 6.3 执行器凭据负向白名单

`runners/common.py`：`looks_like_credential()` + `_inherited_env()`，`_build_cli_env` 第一行改用它。

- 正向白名单（`CLI_ALLOWED_ENV`）挡的是「没列出来的」；负向名单挡的是「**被列进来的**」——失效模式是「有人为排查临时加了一个 `*_API_KEY`，加完忘了删」。
- **顺序不可反**：过滤只作用于「继承」，必须在 `ANTHROPIC_*` / `codebuddy` 等显式注入**之前**。反了的话 `ANTHROPIC_API_KEY` 会被自己删掉，claude 直接起不来。有专门测试锁这条（`test_explicit_injection_survives_negative_list`）。
- `CLAUDE_CODE_MAX_OUTPUT_TOKENS` 不被误判（正则要求 `TOKEN` 前后是下划线边界）。

**明确不做**：LoopForge 的「每 Agent 独立 HOME」（`PrivateHomeName`）不搬。它自己把 CLI 配置渲染进私有 HOME；forge 的产品假设是**复用用户已登录的 CLI**（`~/.claude/credentials.json`、`~/.codebuddy/models.json`），换私有 HOME 会让 CLI 直接未登录。这是产品模型差异，不是实现差距。

### 验证

| 项 | 结果 |
| --- | --- |
| 后端 `pytest -q` | **1815 passed / 1 skipped**（+30） |
| 前端 `vitest run` | **528 passed / 73 files**（+16） |
| 新增测试 | `test_gate_result_ordering.py`(10) · `test_exec_env_credentials.py`(20) · `runStatus.test.ts`(+3) |
