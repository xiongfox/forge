# boot_id 方案：多控制面共享 DB 时的启动收敛

> 状态：**已实施**（2026-12-15）。前置实现：`ForgeDB.converge_stale_node_work()`（2026-12-14）。
> 心跳/租约参数按方案落地：20s / 120s；管理端 UI 仍列二期。

## 1. 问题定义

当前启动收敛里，控制面本地锁用一条猜测口径：

```python
holder_task.startswith("local_")  # 启动瞬间本进程 sessions 为空 → 必属死进程
```

单控制面时成立。**多控制面共享同一 DB 时不成立**：控制面 A 重启，会把仍活着的 B 持有的 `local_` 锁一并 `expired`，B 的运行失去互斥保护，A/B 可能并发写同一需求（版本冲突、产出互相覆盖）。节点侧任务/锁按 `agent_nodes.last_seen` 判定，不受影响——问题的边界只在**控制面本地锁的归属识别**。

## 2. 目标与非目标

| | 内容 |
|---|---|
| 目标 | ① 精确识别「持锁控制面已死」，不误清活进程锁；② 重启后秒级收敛，不退化回 30 分钟租约；③ 兼容存量无 boot_id 的锁；④ 不改变现有 CAS 抢锁语义 |
| 非目标 | 不改 agent 任务/节点锁口径；不加管理 UI（可二期）；不解决控制面之间的业务层并发写冲突（那是 CAS + 版本链的既有职责） |

## 3. 方案选型

| 方案 | 做法 | 结论 |
|---|---|---|
| **A. boot_id + 控制面注册表** | 新表 `control_planes` 记录进程启动/心跳/退出；锁写 `holder_boot_id`；启动只清「注册表里已死 boot_id」的锁 | ✅ 采用：精确、可观测、抗误杀 |
| B. 锁只写 boot_id，启动时清「非自己」的锁 | 无需新表 | ❌ 反向错误：会清掉所有别的**活**进程的锁 |
| C. 控制面伪装成 `agent_nodes` | 复用心跳表 | ❌ 语义混淆；节点令牌、任务续租、认领循环全被污染 |

## 4. 详细设计

### 4.1 boot_id 生命周期

- **生成**：`server.py` lifespan 启动时 `boot_id = uuid.uuid4().hex`（32 位），进程级唯一。
- **注入**：显式注入到 `db.control_boot_id` 与 `run_manager.control_boot_id`（**不**用模块级全局让 store 反向 import 业务层；store 只接收参数）。`stage_run_manager._acquire_lock()` 把它传给 `db.acquire_requirement_lock(..., holder_boot_id=self.control_boot_id)`。
- **退出**：lifespan `yield` 之后调用 `db.mark_control_plane_stopped(boot_id)` → `status=stopped, stopped_at=now`。优雅退出后下次启动可直接识别，无需等心跳超时。
- **崩溃**：SIGKILL 来不及标记 → 靠心跳租约过期兜底（下面 4.2）。

### 4.2 新表 `control_planes`

```
DEFINE TABLE IF NOT EXISTS control_planes SCHEMALESS;
DEFINE INDEX IF NOT EXISTS idx_cp_lease ON control_planes FIELDS status, lease_expires_at;
```

| 字段 | 含义 |
|---|---|
| `boot_id` | 进程代标识（record id = `control_planes:<boot_id>`） |
| `label` | 展示用 `host:pid`（仅诊断，**不参与归属判定**） |
| `started_at` / `last_seen` | 启动时间 / 最近心跳时间（仅展示，不用于判定） |
| `lease_expires_at` | 心跳推入的倒计时租约，**唯一存活判据** |
| `status` | `active` / `stopped` |

- **心跳**：后台任务每 **20s** 推 `lease_expires_at = now + 120s`。
- **为什么用倒计时而非 last_seen**：多机时钟漂移下，「对方写的绝对时间 vs 本机 now」可能差出几分钟；倒计时语义下只有漂移量 > 120s 才误判，配合 NTP 足够稳。且这与现有 `expire_agent_tasks` 的口径一致，不引入第二套时间语义。

### 4.3 锁记录扩展

`acquire_requirement_lock(..., holder_boot_id: str = None)`：holder 与 patch 增加 `holder_boot_id` 字段。

| 调用方 | 传参 | 归属口径 |
|---|---|---|
| 控制面（`stage_run_manager._acquire_lock`） | `holder_boot_id=当前进程 boot_id` | 注册表存活判定 |
| 执行节点（`api/agent.py`） | 不传，仍写 `holder_node` | 沿用 `agent_nodes.last_seen` 判定 |

**存量兼容**：老锁没有 `holder_boot_id` → 回退现有 `local_` 前缀口径。多控制面 + 老锁属于升级过渡窗口，文档注明其残留风险；新锁一律带 boot_id。

### 4.4 `converge_stale_node_work()` 改造

新增步骤 0，其余口径不变：

```
stale_boot_ids = {
    cp.boot_id for cp in control_planes
    if cp.status == "stopped" or cp.lease_expires_at <= now
}

锁 → expired 当且仅当：
    (a) holder_boot_id in stale_boot_ids          # 新口径：死控制面
 or (b) holder_boot_id 缺失 and holder_task_id 以 local_ 开头  # 老数据回退
 or (c) holder_node in stale_nodes                # 节点口径，不变

任务 → interrupted：仍只按 agent_nodes.last_seen / status / 记录缺失判定，不动。
```

关键点：活进程的 boot_id 不在 `stale_boot_ids` 中 → 它的锁**必然不动**。这是相对现口径的本质修正。

### 4.5 并发正确性（boot_id 不改变抢锁语义）

- 抢锁仍是 `CREATE` 原子抢占 + `CAS UPDATE`，boot_id 只用于**收敛归属判定**。
- 进程心跳 ≠ 锁心跳：`renew_requirement_lock` 仍按 `holder_task_id` 由持锁者本人续；boot_id 租约只回答「这个进程还活着吗」。
- 极端误判（进程假死 > 120s）时：对方抢到锁后，原持有者的 `_renew_lock` 会因 CAS 不匹配而失败并留 warning；最终一致性仍由版本链冲突与 `late_upload` 兜底——与现有机制的风险等级相同，没有新增失效模式。

### 4.6 可观测

- 启动日志：`启动收敛：控制面 stale boot_ids=[...]，expired 锁 x 条`
- 心跳失败：warning（不中断进程）
- `control_planes` 表本身即审计证据（谁、何时启动/停止）；UI 展示列二期。

## 5. 测试矩阵

| 用例 | 断言 |
|---|---|
| A/B 两控制面，A 心跳过期 | 只清 A 的锁，B 的锁保持 active |
| A 优雅退出（status=stopped） | A 的锁立即被清，不等租约 |
| 老锁无 `holder_boot_id` | 回退 `local_` 口径，行为与今天一致 |
| 节点锁（holder_node，无 boot_id） | 走节点口径，不误清 |
| 重复收敛 | 幂等（第二次 0 条） |
| 时钟漂移模拟（对方时钟快 60s） | 不误判（倒计时语义） |
| 心跳过期瞬间并发抢锁 | CAS 只有一个赢家 |

## 6. 改动清单

| 文件 | 改动 |
|---|---|
| `forge/store/db_core.py` | `ensure_schema` 加 `control_planes` 表 + 索引 |
| `forge/store/db_agent.py` | 新增 `register/touch/mark_stopped/list_control_planes`；`acquire_requirement_lock` 加 `holder_boot_id`；`converge_stale_node_work` 加步骤 0 |
| `forge/stage_run_manager.py` | `control_boot_id` 注入点 + `_acquire_lock` 传参（无新分支判断，保持薄转发） |
| `forge/server.py` | 生成 boot_id → 注入 → 注册 → 心跳任务 → 退出标记 → 收敛调用 |
| `tests/test_agent_restart_convergence.py` | 扩展上述矩阵 |

## 7. 实施顺序与回滚

1. **加表 + 注册/心跳**：不改变任何收敛口径，纯增量，可独立验证。
2. **锁双写**：新锁带 `holder_boot_id`，老口径继续保留 → 线上过渡期两种锁并存。
3. **切换收敛口径**：启用步骤 0 + 新判据，跑完整测试矩阵。

回滚：关闭步骤 3 的 boot_id 分支即回到今天的 `local_` 口径（表与字段留着无害）。

## 8. 待拍板

- 心跳 20s / 租约 120s 是否满足期望（更短 = 更快收敛，更长 = 更抗抖动）。
- 多控制面是否已在近期计划内？若确定永远单机，可只保留本方案不实施。
- `control_planes` 是否需要管理端 UI（建议二期）。
