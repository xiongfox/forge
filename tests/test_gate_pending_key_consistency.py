"""门禁 pending 键集一致性（双轨反馈不丢的机械保证）。

三处键集各自演化就会互相断开，且断开是**静默**的：

- `SELF_GATE_KEYS`（gate_service）：门禁 pending 的本阶段伪阶段 key 判据源；
- `_BLOCKED_BY_PRIORITY`（api/confirm.py）：409 detail.blocked_by 的优先级表——
  某个门禁键不在这里，双轨消费节点结论时 `blocked_by` 落到 "unknown"，
  前端弹不出对应的处理对话框（拦截→建议→重跑闭环断在最后一跳）；
- `_GATE_PENDING_PASSTHROUGH`（api/confirm.py）与 `_GATE_BLOCKER_PASSTHROUGH`
  （forge_agent/runner.py）：节点→服务端的字段透传清单，两边不一致 = 
  「门禁判出来的那条理由」在单侧凭空消失；
- 前端 `GATE_ACTION_HINTS`（StageCard.tsx）：按 blocked_by 决定提示与路由——
  后端新增 blocked_by 而前端不认识，用户只能看到一句裸报错。

反思门（reflection_stale / reflection_unmet）是**动态键**（gate_service 直接在
结论里写 blocked_by，不进 SELF_GATE_KEYS），按例外白名单处理。
"""

import ast
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

# 反思门的动态 blocked_by：语义是「人决策 / 自动重判」，不进 SELF_GATE_KEYS。
# REFLECTION_GATE_KEY（伪阶段 reflection）的 blocked_by 来自反思子检查自身的
# 结论（reflection_stale / reflection_unmet），优先级表无法静态枚举——按例外处理。
REFLECTION_DYNAMIC_KEYS = {"reflection_stale", "reflection_unmet", "reflection_gate"}


def _module_constants(path: Path):
    """取模块级「全大写名 → ast 节点」里元组常量的字面字符串集合。"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    out = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        for t in node.targets:
            if isinstance(t, ast.Name) and t.id.isupper():
                if isinstance(node.value, ast.Tuple):
                    vals = set()
                    for el in node.value.elts:
                        if isinstance(el, ast.Constant) and isinstance(el.value, str):
                            vals.add(el.value)
                        elif isinstance(el, ast.Tuple):
                            # (KEY, "wire_name") 二元组：取首尾两个字符串
                            strs = [e.value for e in el.elts
                                    if isinstance(e, ast.Constant) and isinstance(e.value, str)]
                            vals.update(strs)
                    out[t.id] = vals
    return out


def _self_gate_keys():
    from forge.gate_service import SELF_GATE_KEYS
    return set(SELF_GATE_KEYS)


def test_blocked_by_priority_covers_self_gate_keys():
    """SELF_GATE_KEYS 里每个门禁键都必须出现在 409 优先级表（键名或 wire 名任一）。"""
    confirm = _module_constants(ROOT / "forge" / "api" / "confirm.py")
    priority = confirm.get("_BLOCKED_BY_PRIORITY", set())
    missing = _self_gate_keys() - priority - REFLECTION_DYNAMIC_KEYS
    assert not missing, (
        f"SELF_GATE_KEYS 里这些门禁键没有登记 409 优先级表：{sorted(missing)}；"
        "请在 forge/api/confirm.py::_BLOCKED_BY_PRIORITY 补条目，否则双轨消费时 blocked_by 丢失。"
    )


def test_passthrough_lists_are_identical_between_confirm_and_runner():
    """服务端还原清单与节点透传清单必须同源（都 import 自 gate_events 权威表）。

    早期两处各写字面量、靠本测试维持同步；现在单一源在 forge/gate_events.py，
    这里直接断言两侧的变量就是同一个权威对象——从结构上杜绝漂移，而非事后比对集合。
    """
    from forge.gate_events import GATE_PENDING_PASSTHROUGH
    from forge.api.confirm import _GATE_PENDING_PASSTHROUGH
    from forge_agent.runner import _GATE_BLOCKER_PASSTHROUGH

    assert _GATE_PENDING_PASSTHROUGH is GATE_PENDING_PASSTHROUGH
    assert _GATE_BLOCKER_PASSTHROUGH is GATE_PENDING_PASSTHROUGH


def test_gate_block_event_types_is_single_source():
    """门禁拦截事件闭集：所有消费方都必须 import 同一个权威对象。

    这五处曾各写字面量（agent_event_view / api/agent / forge_agent.runner /
    stage_run_manager 两处），漏一处 = 节点报了门禁界面没弹，或被拦下的运行被误计入
    失败率。现在收敛到 gate_events，逐处断言引用同一对象。
    """
    from forge.gate_events import GATE_BLOCK_EVENT_TYPES
    from forge.agent_event_view import _GATE_EVENTS
    from forge.api.agent import GATE_BLOCK_EVENT_TYPES as api_gate_events
    from forge.stage_run_manager import _TERMINAL_EVENT_TYPES, GATE_BLOCK_EVENT_TYPES as rm_gate_events
    from forge_agent.runner import BLOCK_EVENT_TYPES

    for name, obj in (
        ("agent_event_view._GATE_EVENTS", _GATE_EVENTS),
        ("api/agent.GATE_BLOCK_EVENT_TYPES", api_gate_events),
        ("stage_run_manager._TERMINAL_EVENT_TYPES", _TERMINAL_EVENT_TYPES),
        ("stage_run_manager.GATE_BLOCK_EVENT_TYPES", rm_gate_events),
        ("forge_agent.runner.BLOCK_EVENT_TYPES", BLOCK_EVENT_TYPES),
    ):
        assert obj is GATE_BLOCK_EVENT_TYPES, (
            f"{name} 没有引用 forge/gate_events.py 的权威闭集；"
            "请改为 import，禁止再写字面量（多份集合必然漂移）。"
        )
    # 闭集内容本身也要锁住：这正是「拦截不算失败」的判据，少一个就失真。
    assert GATE_BLOCK_EVENT_TYPES == frozenset({
        "blocked_pending", "interaction_ledger_blocked", "own_pending_blocked",
        "review_config_required", "review_collect_failed",
        "review_scope_unconfirmed", "binding_untrusted",
        "executor_login_required", "build_sandbox_pending",
    })


def test_frontend_gate_action_hints_cover_all_wire_names():
    """前端 GATE_ACTION_HINTS 必须认识服务端可能下发的每一个 blocked_by。

    后端新增门禁键而前端不认识 → 用户看到裸报错，拿不到「下一步」。
    """
    confirm = _module_constants(ROOT / "forge" / "api" / "confirm.py")
    priority = confirm.get("_BLOCKED_BY_PRIORITY", set())
    wire_names = {w for w in priority if re.match(r"^[a-z][a-z_]+$", w)}
    frontend = (ROOT / "webui" / "src" / "components" / "StageCard.tsx").read_text(
        encoding="utf-8")
    hints = set(re.findall(r"^\s{2}([a-z_]+):\s*\"", frontend, re.M))
    assert hints, "未在前端识别到 GATE_ACTION_HINTS，StageCard 结构变了？"
    missing = wire_names - hints - REFLECTION_DYNAMIC_KEYS
    assert not missing, (
        f"前端 GATE_ACTION_HINTS 缺少这些 blocked_by：{sorted(missing)}；"
        "请补文案（下一步做什么），否则该门禁被拦时用户没有可操作指引。"
    )


def test_browser_event_passthrough_for_build_sandbox_pending():
    """节点 → 浏览器事件转换必须透传 pending：丢了它，提示条就只剩一句文案，
    无法与卡片上的构建副本面板对应（前端按 pending 高亮 / 定位）。"""
    from forge.agent_event_view import to_browser_event

    pending = [{"codebase_id": "requirement_codebases:x", "name": "支付系统",
                "path": "/tmp/sb", "dirty": True, "commits_ahead": 0}]
    out = to_browser_event({
        "type": "build_sandbox_pending",
        "text": "⛔ 构建副本待处理",
        "data": {"type": "build_sandbox_pending", "message": "⛔ 构建副本待处理",
                 "pending": pending},
    })
    assert out["type"] == "build_sandbox_pending"
    assert out["message"] == "⛔ 构建副本待处理"
    assert out["pending"] == pending


def test_browser_event_passthrough_for_build_sandbox_pending():
    """节点 → 浏览器事件转换必须透传 pending：丢了它，提示条就只剩一句文案，
    无法与卡片上的构建副本面板对应（前端按 pending 高亮 / 定位）。"""
    from forge.agent_event_view import to_browser_event

    pending = [{"codebase_id": "requirement_codebases:x", "name": "支付系统",
                "path": "/tmp/sb", "dirty": True, "commits_ahead": 0}]
    out = to_browser_event({
        "type": "build_sandbox_pending",
        "text": "⛔ 构建副本待处理",
        "data": {"type": "build_sandbox_pending", "message": "⛔ 构建副本待处理",
                 "pending": pending},
    })
    assert out["type"] == "build_sandbox_pending"
    assert out["message"] == "⛔ 构建副本待处理"
    assert out["pending"] == pending
