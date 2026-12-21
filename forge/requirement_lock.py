"""forge · 需求级执行锁的唯一文案与异常类型。

为什么单独成模块：旧的本地执行通道（`stage_run_manager`）已下线、仅留作历史单测工具，
而锁冲突文案与 `RequirementLocked` 仍是生产链路（`api/agent.py` 建任务 409、扇出 /
并行组 locked 明细）共用的契约。放在这里让生产代码不再依赖已下线的运行会话模块。

同一条事实（谁在何时何机占着需求）有 4 处出口，各写一份文案必然漂移：
历史上单机通道说「当前在 本机」、Agent 通道说「尚未被节点认领」，同锁不同话。
这里保留唯一实现，调用方只引用、不拼装。
"""

from typing import Dict, Any


def lock_message(holder: Dict[str, Any]) -> str:
    """「谁在什么时候、在哪台机器上占着这个需求」的唯一文案实现。"""
    h = holder or {}
    who = h.get("holder_user") or "其他成员"
    node = h.get("holder_node") or "尚未被节点认领"
    stage = h.get("holder_stage") or "任务"
    since = str(h.get("acquired_at") or "").replace("T", " ")[:19]
    when = f" 于 {since}" if since else ""
    return (f"该需求正在执行：{who}{when} 发起「{stage}」，当前在 {node}。"
            f"同一需求同一时刻只允许一次执行——请等待其结束，"
            f"或由管理员强制释放占用。")


class RequirementLocked(RuntimeError):
    """需求已被另一次执行占用（跨节点 / 跨通道互斥）。

    为什么不用「返回 (None, existing)」表示：那个返回值表示「本进程里同一阶段已在跑，
    去订阅它就行」；而锁冲突表示「**别人的**执行占着这个需求，本机无从订阅」——
    两者的前端处置完全不同（续看 vs 等/强制释放），不能混成同一种结果。
    """

    def __init__(self, holder: Dict[str, Any] = None):
        self.holder = holder or {}
        super().__init__(self.message())

    def message(self) -> str:
        return lock_message(self.holder)
