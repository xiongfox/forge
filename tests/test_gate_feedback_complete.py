"""确认门驳回闭环：**所有**反馈都要带到重跑，不能只剩一条（2026-12-02）。

用户实测：「带反馈重跑需要带上所有的反馈，现在看起来每次反馈重跑只带上了第一条」。
排查出三处会**静默丢意见**的断点，本组用例逐条锁住：

1. 执行节点上报门禁结论时只带了 items/entries，`issues`（research 交互格式的逐条意见）
   在这一跳被丢弃 → 服务端还原的 pending 里 fmt 门禁没有 `issues`；
2. `_self_gate_feedback` 只读 `issues` 字段，双轨路径下整类意见凭空消失，
   落库的反馈只剩章节 / 结论那一两块；
3. 单条 issue 内部常并列多处问题（`「A」→ x；「B」→ y`），注入时被当成「1.」一个条目，
   模型顺手只改第一处 —— 每轮重跑都只修一条，门禁每轮报同一类问题。

修复后必须满足：三类意见都在、每条意见里的每一处问题都被拆成可勾选的一行、
门禁文案不再用模糊的「等」静默截断。
"""

from pathlib import Path

from forge.ledger.evidence import reset_index_cache
from forge.ledger.research import inspect_research_interaction
from forge.stage_orchestrator import StageOrchestrator, _feedback_checklist
from forge_agent.runner import _GATE_BLOCKER_PASSTHROUGH
from forge.api.confirm import _GATE_PENDING_PASSTHROUGH, _self_gate_feedback

IFACE_REL = "svc/src/main/java/com/x/IOrderRpcService.java"


def _make_repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    iface = root / IFACE_REL
    iface.parent.mkdir(parents=True, exist_ok=True)
    iface.write_text(
        "package com.x;\n"
        "\n"
        "public interface IOrderRpcService {\n"
        "    ResponseModel m1(String a);\n"
        "    ResponseModel m2(String a);\n"
        "    ResponseModel m3(String a);\n"
        "    ResponseModel m4(String a);\n"
        "}\n",
        encoding="utf-8")
    reset_index_cache()
    return root


def _report(rows):
    body = "".join(
        f"| IOrderRpcService.{m} | 仓储系统 | 方向：订单系统 → 仓储系统；"
        f"时机：状态变更；证据：{IFACE_REL}:1 |\n" for m in rows)
    return ("# 需求调研报告\n\n## 跨代码库数据交互\n\n"
            "跨系统业务流：订单状态回推仓储系统。\n\n"
            "| 接口/事件 | 对端系统 | 契约要点 |\n| --- | --- | --- |\n" + body)


# ---------- ① 门禁文案必须列全，不许用「等」静默截断 ----------

def test_gate_lists_every_broken_reference(tmp_path):
    root = _make_repo(tmp_path)
    binds = [{"id": "cb_order", "name": "订单系统", "local_path": str(root)},
             {"id": "cb_wms", "name": "仓储系统", "local_path": str(root)}]
    src = {"id": "cb_order", "name": "订单系统"}
    rows = ["m1", "m2", "m3", "m4"]

    res = inspect_research_interaction(
        _report(rows), src, binds, require_evidence=True, require_direction=True)
    issue = next(i for i in res["issues"] if "缺行号" in i)
    # 4 条全都在（旧实现只列前 3 条 + 一个「等」字，第 4 条永远改不到）
    for m in rows:
        assert f"IOrderRpcService.{m}" in issue, issue
    # 也不再出现「前 3 条 + 模糊收尾」那种写法
    assert "「IOrderRpcService.m4」" in issue
    # 被点名几条就给几条可照抄的证据
    assert issue.count("证据：") >= 4


# ---------- ② 服务端还原：节点上报的字段一个都不能丢 ----------

def test_passthrough_lists_are_in_sync():
    """节点上行 / 服务端还原两份字段清单必须同源，否则又会「这一跳丢一个字段」。"""
    assert set(_GATE_BLOCKER_PASSTHROUGH) == set(_GATE_PENDING_PASSTHROUGH)


def test_self_gate_feedback_keeps_all_three_categories():
    """双轨路径（节点上报还原）里，fmt 意见没有 issues 字段也要按 items 还原。"""
    pending = {
        "research_interaction_format": {
            "name": "研究产出的跨代码库交互清单",
            "items": [{"text": "「A」→ a/X.java:1；「B」→ b/Y.java:1"}],
            "entries": [],
        },
        "research_sections": {
            "name": "章节契约",
            "items": [{"text": "须给「需新建」对照表"}],
            "entries": [{"section_id": "capability_gap",
                         "guidance": "须给「需新建」对照表", "kind": "malformed"}],
        },
        "stage_verdict": {
            "name": "结论值门禁",
            "items": [{"text": "可行性结论缺四选一判定词"}],
            "entries": [],
        },
    }
    fb = _self_gate_feedback(pending)
    assert fb["issues"], "交互格式的逐条意见不能在还原路径上丢掉"
    assert fb["sections"][0]["section_id"] == "capability_gap"
    assert fb["items"] == ["可行性结论缺四选一判定词"]


def test_self_gate_feedback_sections_fall_back_to_items():
    """章节契约只带 items 时也要还原成「章节条目」，否则注入只剩一句裸文案。"""
    fb = _self_gate_feedback({
        "research_sections": {"name": "章节契约",
                              "items": [{"text": "缺「业务影响范围」"}], "entries": []},
    })
    assert fb["sections"] == [{"section_id": None, "guidance": "缺「业务影响范围」",
                               "kind": None}]


# ---------- ③ 注入块：每条意见里的每一处问题都要拆成独立一行 ----------

def _issue_multi() -> str:
    return ("以下交互的代码引用缺行号或行号对不上（须写 `证据：<相对路径>:<行号>`）："
            "「A 交互」→ a/X.java:1；「B 交互」→ b/Y.java:1；「C 交互」→ c/Z.java:1。")


def test_checklist_splits_one_issue_into_every_item():
    items = _feedback_checklist([_issue_multi()])
    assert [i["iface"] for i in items] == ["A 交互", "B 交互", "C 交互"]
    # 行号注记不该留在路径里（它要和定位表里的相对路径对上）
    assert [i["path"] for i in items] == ["a/X.java", "b/Y.java", "c/Z.java"]


def test_feedback_block_enumerates_all_items(tmp_path):
    root = _make_repo(tmp_path)
    fb = {"blocked_by": "research_interaction_format",
          "issues": [f"以下交互的代码引用缺行号：「m1」→ {IFACE_REL}:1；"
                     f"「m2」→ {IFACE_REL}:1；「m3」→ {IFACE_REL}:1"],
          "sections": [{"section_id": "capability_gap",
                        "guidance": "须给对照表", "kind": "malformed"}],
          "items": ["可行性结论缺四选一判定词"]}
    block = StageOrchestrator._build_gate_feedback_block(
        None, fb, "上一轮产出", bindings=[{"local_path": str(root)}])

    assert "逐项待修清单" in block
    # 三处引用都成为独立可勾选行，而不是埋在「1.」那一大段里
    for m in ("m1", "m2", "m3"):
        assert f"「{m}」" in block
    assert block.count("- [ ] ") == 3
    # 总计项数说清（3 处引用 + 1 章节 + 1 结论项）
    assert "共 5 项待修" in block
    # 明确禁止「只改第一项」——这正是用户观察到的失败模式
    assert "不要只改第一项" in block


def test_feedback_block_single_item_has_no_checklist(tmp_path):
    """只有一处问题时不必额外加清单，避免把注入撑长。"""
    fb = {"issues": ["以下交互的代码引用缺行号：「唯一交互」→ a/X.java:1。"]}
    block = StageOrchestrator._build_gate_feedback_block(
        None, fb, "", bindings=[{"local_path": str(tmp_path / "none")}])
    assert "逐项待修清单" not in block
    assert "共 1 项待修" in block
