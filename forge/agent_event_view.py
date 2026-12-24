"""执行节点事件 → 浏览器事件流形态的**唯一转换点**。

节点上报的是 `{seq, type, text, data}`（见 `forge_agent/runner.EventBatcher`），
浏览器既有消费端（webui `lib/sse.ts:dispatch`）认的是 `{content}` / `{type:"thought"}`
/ `{done:true}` / `{error}` 这套形态。两套形态不能各写一份适配——否则门禁事件
一多就出现「节点报了、界面没弹」的静默丢失。所有跨通道事件都过这里。

纯函数、无 IO、无业务判定：只做形态翻译，不改事件语义。
"""

from typing import Any, Dict

from .gate_events import GATE_BLOCK_EVENT_TYPES as _GATE_EVENTS
# 门禁类事件闭集的唯一权威定义在 forge/gate_events.py；节点侧、服务端、本转换点
# 全部 import 同一份，不再各写字面量（少一个 = 界面丢一类门禁提示）。


def to_browser_event(ev: Dict[str, Any]) -> Dict[str, Any]:
    """把一条节点事件翻译成浏览器 stream 事件。未知类型降级为状态播报，不吞掉。"""
    etype = str(ev.get("type") or "")
    text = str(ev.get("text") or "")
    data = ev.get("data") or {}

    if etype == "content":
        return {"content": text}
    if etype == "thought":
        return {"type": "thought", "text": text}
    if etype == "done":
        return {"done": True}
    if etype == "error":
        return {"error": text or "执行失败"}
    if etype == "cancelled":
        # 取消不是失败：走状态条 + 终态，别弹红色「运行失败」
        return {"type": "notice", "text": text or "运行已取消"}
    if etype == "blocked":
        # 未进管道 / 阶段不可跑：没有可勾选的待确认项，按错误如实播报
        return {"error": text or "阶段不可运行"}

    if etype in _GATE_EVENTS:
        out: Dict[str, Any] = {"type": etype, "message": text}
        if etype == "blocked_pending":
            out["items"] = data.get("items") or []
        elif etype == "interaction_ledger_blocked":
            out["items"] = data.get("items") or []
            out["pending_systems"] = data.get("pending_systems") or []
        elif etype == "own_pending_blocked":
            out["items"] = data.get("items") or []
            out["stage"] = data.get("stage") or ""
        elif etype == "binding_untrusted":
            out["bindings"] = data.get("bindings") or []
        elif etype == "build_sandbox_pending":
            # 待处理的构建副本（系统名 / 路径 / 脏文件数 / 领先提交数）：前端据此把
            # 提示里的「处理构建副本」按钮与卡片上的副本面板对上
            out["pending"] = data.get("pending") or []
        elif etype == "executor_login_required":
            # 登录引导结构化字段：前端可逐条展示步骤 / 命令；message 已是完整多行引导
            out["executor"] = data.get("executor") or ""
            out["command"] = data.get("command") or ""
            out["hint"] = data.get("hint") or ""
            out["steps"] = data.get("steps") or []
        return out

    if etype in ("banner", "notice"):
        return {"type": "banner", "text": text}
    # 未知类型：保留为播报，绝不静默丢弃（新增事件类型时界面至少能看到）
    return {"type": "notice", "text": text or etype}
