# LoopForge 机制借鉴与落地记录（2026-11-28）

> 目的：从 `workspace_fox/LoopForge`（腾讯开源的 Go 软件交付平台）中找出「已被验证有效、且与 forge 特色不冲突」的工程机制，落地到 forge 草稿。
> 原则：**只搬机制，不搬产品形态**。forge 的判据体系（台账 / 门禁 / 反思 / 双平面）是它自己的骨架，借鉴项必须嵌进这套骨架，而不是另起一套。

---

## 一、结论先行

LoopForge 真正值得借鉴的不是它的 SOP 画布，而是它在**多实例 + 崩溃 + 长跑**三个恶劣条件下把状态收敛住的那些小机制。forge 已经自建了大部分等价物（需求锁、门禁指纹、版本链、双平面隔离），缺的主要是**执行器层的失效感知**和**后果可见性**。

本轮落地 3 项（均为纯后端，不改既有语义）：

| # | 机制 | 来源 | 解决的问题 | 入口 |
| --- | --- | --- | --- | --- |
| 1 | 执行器静默看门狗 | `internal/procwatch/procwatch.go` 的 `Stall` 判据 | 子进程「卡住但没死」要空等满 1800s 总超时 | `forge/runners/watchdog.py` |
| 2 | SSE 保活 + 抗缓冲 | `internal/httpapi/stream.go` 的 15s ping + `X-Accel-Buffering` | 长静默被代理按 read timeout 掐断 | `forge/sse.py` |
| 3 | 重跑影响预览（只读） | `internal/engine/run_ops.go` 的 `retryContext` 下游闭包 | 点重跑会静默作废下游，事后才发现 | `GET .../stages/{id}/rerun-impact` |

---

## 二、机制对照矩阵

读过的 LoopForge 源码范围：`internal/engine`（~70 文件）、`internal/repo`、`internal/runtime`、`internal/runner`、`internal/runeval`、`internal/gatemcp`、`internal/schedule`、`internal/cronexpr`、`internal/procwatch`、`internal/observability`、`internal/knowledge`、`internal/httpapi`、`migrations/`。

| LoopForge 机制 | 关键实现 | forge 现状 | 结论 |
| --- | --- | --- | --- |
| Run 租约 + 代际（`LeaseUntil` / `ExecutionGeneration`） | `repo/runs.go:1101-1166`，续租与写入都带 generation CAS | 需求锁 `requirement_locks` 已做互斥，但**不做续跑**：进程退出即 `interrupted` | **不采用**。forge 明确「不许假装能恢复」（草稿硬约束 8），续跑与诚实性冲突；锁层面的 CAS 已由 `acquire_requirement_lock` 覆盖 |
| 写栅栏 `shouldCommitNodeOutcome`（旧结果不覆盖新状态） | `engine/node_outcome.go:37-48` | 已有同构物：提交冲突标 `conflict`、指针不移动（`stage_doc_revisions`）；执行面结果上报幂等 + `ResultConflict` | **已有** |
| 人工决策绑定 attempt（防过期点击） | `engine/bot_control.go:10-25` 的 `NodeExpectation` 三元组 | 门禁结论已做**输入指纹**校验（`gate_input_fingerprint` + `gate_result_fresh`），失配即视为过期现算 | **已有（更严）**。forge 校验的是「结论对应的输入」，比「节点 attempt」更贴近本质 |
| 结构化 gate（枚举终态 + 只提交一次） | `gatemcp/server.go:37-58`，`O_EXCL` 占位 | 已有 `gate_results` 上报 + 双轨消费（`api/confirm.py:_validated_gate_pending`） | **已有** |
| 下游闭包重跑 + 取消兄弟复活 | `engine/run_ops.go:543-601` | 有 `downstream_ids` + `mark_downstream_stale`（只标脏，不重置） | **语义不同，部分采用**：forge 是「人确认制」，不自动重跑下游；本轮只把「会标脏哪些」做成可见 |
| 失败重试上限 + 不重试清单 | `engine/node_outcome.go:50-130`（4 类错误不重试） | 有分类失败的 10 值闭集；重试由人工触发（改进重跑 / 修复性重跑） | **已有（策略不同）** |
| 静默看门狗（stall） | `procwatch/procwatch.go:81-131`：`Stall` 与总超时分离、`killGroup` 杀进程组 | **只有 wall-clock**（`FORGE_EXECUTOR_TIMEOUT` 1800s）；`docs/agent-reliability-review-2026-11-17.md` 的 P1-1 明确标注 idle 层「现状完全缺失」 | **本轮落地** |
| SSE 增量流 + 心跳 + 抗缓冲 | `httpapi/stream.go:40`（15s ping、`X-Accel-Buffering: no`、`after` 游标） | 两条流都有 seq 游标；`agent` 流有抗缓冲头，`stage` 流没有；两条流都无心跳 | **本轮落地** |
| 观测批量摄入 + 合并 + 上限 | `engine/run_events.go:21-127`（50ms/32 条批量、8000 条上限、progress 合并） | 执行面已按批上报、事件落 `run_events`；无上限与合并 | **待定**（单机量级未到痛点，先记录） |
| token/成本差分记账 | `engine/observability.go:31-58`：session 累计值减 cursor | 已有 `_acc_usage` 累加与 `run-metrics`；未做差分化 | **待定**（当前上游给的是单次用量，无重复计数风险） |
| 准入排队（按桶限流 + 锁顺序） | `repo/run_admission.go:25-46` | 只有需求级互斥，无全局并发上限 | **不做**（单机自部署，加闸门需配套排队 UI，收益不明） |
| 工作区 checkpoint（CAS + 退避 + DB 时钟） | `repo/workspace_checkpoints.go:115-241` | 有 `build_sandbox` 沙箱，无周期性快照 | **不做**（单机磁盘即工作区，无远端恢复语义） |
| 定时任务 + misfire 丢弃 | `schedule/service.go:216-227`：运行期错过的 cron 直接丢弃 | 无调度器（需求驱动） | **不做**（产品形态不同） |
| runeval 白名单补丁（AI 只能改 4 个字段） | `runeval/apply.go:10-104` | 有 `effect_metrics`（机制效果度量），无「AI 改配置」 | **候选**（若将来做自优化，照抄白名单思路） |
| 知识审核队列（pending→published） | `knowledge/service.go:393-465` | 有 `stage_references`，无写回审核 | **候选** |
| 产物按内容寻址去重 | `preview_blobs` 主键 = sha256 | `stage_doc_revisions` 用 `content_hash` 判重（同内容不新增版本） | **已有** |
| 凭据白名单注入 + 独立 HOME | `runtime/command_binding.go:32-156` | 有 `executor_guard.py`（RLIMIT + Seatbelt），env 注入按执行器描述符 | **已有（部分）**：未做「默认清空全部凭据」的负向白名单，属后续加固项 |

---

## 三、落地详情

### 3.1 执行器静默看门狗

**问题**：执行器（claude / codebuddy / codex…）是子进程直读 stdout，此前只有 1800s 总超时。子进程「等 stdin / 等网络 / 工具调用无返回」时不会退出，也不产出任何字节——用户看到的是「一直在跑」，实际在烧 token。这与自研路径不对称：自研走 httpx，`read_timeout` 天然是「两次读到数据的最长间隔」，静默即超时。

**判据**（两条独立，不可合并）：

| 判据 | 语义 | 环境变量 | 默认 | 排查方向 |
| --- | --- | --- | --- | --- |
| wall-clock | 任务太大 / 失控循环 | `FORGE_EXECUTOR_TIMEOUT` | 1800s | 调大上限或拆分阶段 |
| idle | 卡住但没死 | `FORGE_EXECUTOR_IDLE_TIMEOUT` | 600s | 查交互式提示 / 网络 / 工具返回 |

600s 而非自研的 180s：执行器内部还会串工具调用与长思考，阈值过紧会误杀正常长尾。

**实现**：`forge/runners/watchdog.py:ExecWatchdog`（可注入时钟 / 阈值 / 终止回调，因此可单测），`runners_shell.py` 两处读循环调用 `touch()` 刷新活性，收尾段按 `reason` 生成诊断。

**归因**：两类都归入闭集成员 `timeout`（**不新增** `failure_reason` 取值），静默/总时长的差异写进 `reason_detail`；并补发 `{"type":"error","fatal":True,"reason":"timeout"}`——原来只 yield 一段文案，正文非空时会被上层当成功保存，重演「假成功」。

**附带修正**：`_EXEC_CANCEL` 判定加 `not wd.reason`，否则看门狗杀的进程会被记成「用户主动取消」，污染取消率统计。

### 3.2 SSE 保活

**问题**：两条事件流（阶段运行 / 执行节点任务）都有 seq 游标，但静默期不写任何字节。阶段跑起来后可能几分钟没有新事件（读文件 / 思考 / 跑工具），前面挂 nginx / ingress 时按 60s read timeout 断开。前端表现为「莫名断流」，而后台任务仍在跑（与连接解耦），用户以为挂了去点重跑，叠出第二条执行。

**做法**：`forge/sse.py` 统一 `sse_headers()`（`X-Accel-Buffering: no` + `Cache-Control: no-store`）、`frame()`、`with_heartbeat()`、`should_ping()`。

**关键实现细节**：不能用 `asyncio.wait_for(agen.__anext__(), timeout)` —— 超时会取消底层 `__anext__`，把 `CancelledError` 抛进源生成器，源就此死掉（「第一次静默之后整条流再没有事件」）。必须「预取一个未完成的 task，超时只发 ping、不取消它，下轮继续 await 同一个 task」。这条有专门回归测试 `test_with_heartbeat_emits_ping_without_killing_source`。

心跳用 SSE 注释行 `: ping`（不触发 `onmessage`），前端解析器 `webui/src/lib/sse.ts:187` 只认 `data:` 行，天然忽略。

### 3.3 重跑影响预览

**问题**：stale 传导是自动且静默的。用户点「重新运行」后，下游已确认的几条产出被标脏，界面上只多一个徽章；等下游变黄时用户才回头找原因，而这时已经又跑完一轮。

**做法**：`GET /api/requirements/{id}/stages/{stage}/rerun-impact?codebase_id=` 返回下游清单与「会不会新增 stale」。

**逐字对齐的三条判据**（与 `gate_service.mark_downstream_stale` 同源，不另立口径）：
1. 下游集合来自 `orchestrator.downstream_ids(stages, order, stage_id)`（依赖图闭包，不是 order 索引切片）；
2. 只看 `draft_content or confirmed_content`（草稿也算产出）；
3. 已 stale 的不计入 `will_mark_stale`（重复点重跑不该让影响面变大）。

**严格只读**：不写 stale、不动状态、不触发门禁。唯一写入口仍是 `mark_downstream_stale`。

---

## 四、验证

| 项 | 方式 | 结果 |
| --- | --- | --- |
| 看门狗判据 | `tests/test_executor_watchdog_sse.py`（13 例：idle/wall/touch/进程已退出/回调一次） | pass |
| 心跳不杀源 | 同上，`test_with_heartbeat_*`（含 early-exit 清理） | pass |
| 真实子进程 | `sleep 30` + idle=0.5s，0.55s 内 SIGTERM（返回码 -15） | pass |
| 重跑影响 | `tests/test_rerun_impact_api.py`（6 例：依赖图同源 / 只算未 stale / 草稿算产出 / 只读 / 404 / 末端阶段） | pass |
| 全量回归 | `pytest -q` | 1775 passed, 1 skipped |

---

## 五、后续候选（按值得做的顺序）

1. **执行器凭据负向白名单**：现在按执行器描述符注入，未做到「默认清空所有已知凭据再显式注入」。多执行器并存时存在串号风险。
2. **观测摄入上限与合并**：`run_events` 无条数上限，跑飞的 agent 可能把表写爆；同节点同 category 的 progress 需要合并，否则并行分支刷爆前端。
3. **重跑影响的前端接入**：后端端点已就绪，接入点应在 `webui/src/components/StageCard.tsx` 的「重新运行」触发处（hover 懒加载 + 缓存，不改变点击语义）。
4. **runeval 式白名单补丁**：若将来做「AI 建议改配置」，只允许改 `maxAttempts` / 重试策略这类有限字段，不允许整份重写提示词。
