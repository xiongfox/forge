"""门禁拦截事件类型与 pending 透传字段的**唯一权威定义**。

历史上这两组常量被复制到多个文件、靠注释和一致性测试维持同步：

- 门禁拦截事件闭集曾在 5 处各写一份（`agent_event_view` / `api/agent` /
  `forge_agent.runner` / `stage_run_manager` 两处）；漏一处 = 节点报了门禁、界面没弹，
  或被拦下的运行被误计入失败率分母。
- pending 字段透传清单曾在 2 处各写一份（`api/confirm` / `forge_agent.runner`）；
  漏一个字段 = 「门禁判出来的那条理由」在双轨路径上凭空消失。

现在所有消费方一律 import 这里的常量，禁止再各自写集合字面量。新增门禁事件或透传
字段只改这一处。历史变量名以 alias 保留在原模块（`_GATE_EVENTS` /
`BLOCK_EVENT_TYPES` / `_TERMINAL_EVENT_TYPES` / `_GATE_PENDING_PASSTHROUGH` /
`_GATE_BLOCKER_PASSTHROUGH`），避免破坏已有的 import 与调用点。

注意：`store/runs_store.PENDING_BLOCKED_TYPES` 是**不同语义**（效果度量里「确认门类
拦截」的归类，只含两个 blocked 类型），不在此收敛范围内，保持独立。
"""

# 门禁拦截类事件闭集：收到即「未真正执行」，不当失败处理、不进失败率分母。
# 顺序无意义，用 frozenset。新增门禁事件只需在这里加一处。
GATE_BLOCK_EVENT_TYPES = frozenset({
    "blocked_pending", "interaction_ledger_blocked", "own_pending_blocked",
    "review_config_required", "review_collect_failed",
    "review_scope_unconfirmed", "binding_untrusted",
    # 执行器本机未登录（native CLI 依赖终端 /login）：未执行即拦截，
    # 给登录步骤而不是记成一次运行失败（执行器房间的「失败」不是用户该改的配置）。
    "executor_login_required",
    # 构建副本里还有未合入改动（上次构建的 worktree）：重跑会覆盖丢失，未执行即拦。
    # 用户该做的是去构建卡片「合入绑定分支 / 丢弃副本」，不是把它当运行失败去查上游。
    "build_sandbox_pending",
})

# 门禁 pending 里除 items/entries 之外、服务端还原时要一并带回来的字段。
# 漏一个字段就等于「门禁判出来的那条理由」在双轨路径上凭空消失：
# - issues：research 交互格式的逐条意见
# - sections：章节契约结构化条目
# - codes/conclusion/pass_rate：结论值门的判定值与阈值
# - refs/cites/…：引用完整性门禁的结构化明细（哪条引用是编的、可改清单）
GATE_PENDING_PASSTHROUGH = (
    "issues", "sections", "codes", "conclusion", "pass_rate", "min_pass_rate",
    "systems", "cleared",
    "refs", "cites", "cite_counts", "cite_truncated", "counts", "coverage", "truncated",
)
