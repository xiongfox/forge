"""确认门驳回闭环的「真实行号定位」环节（2026-12-02）。

用户实测反馈：「重跑后依然没有改正」。根因不是模型不知道该写行号——驳回意见已经
反复要求了；而是它**拿不到行号**：行号只能抄注入的源码片段，而驳回点名的文件常常
没被选进片段，模型只能再省略一次，重跑必然复现同一个拦截。

本组用例锁住修复后的闭环：
1. `locate_ref_lines` 能从驳回意见里抽取引用，并在绑定库定位真实行（接口取方法声明行，
   DTO / 实体取类声明行——两者符号形态不同，混用会让模型写出「行号对、符号对不上」）；
2. `_build_gate_feedback_block` 把定位表注入提示词；
3. 按定位表写出来的证据**能过门禁**（闭环真的闭合，而不是又一轮报错）；
4. 定位不到时宁可不给（给错行号比不给更糟）。
"""

from pathlib import Path

import re

from forge.ledger.evidence import fabricated_code_lines, locate_ref_lines
from forge.ledger.evidence import reset_index_cache
from forge.ledger.research import inspect_research_interaction
from forge.stage_orchestrator import StageOrchestrator

IFACE_REL = "svc/src/main/java/com/x/IOrderRpcService.java"
DTO_REL = "svc/src/main/java/com/x/OrderCallBackDto.java"


def _make_repo(tmp_path: Path) -> Path:
    """造一个最小仓库：接口 10 行（方法在第 6 行）、DTO 类声明在第 4 行。"""
    root = tmp_path / "repo"
    iface = root / IFACE_REL
    iface.parent.mkdir(parents=True, exist_ok=True)
    iface.write_text(
        "package com.x;\n"
        "\n"
        "import com.x.dto.OrderCallBackDto;\n"
        "\n"
        "public interface IOrderRpcService {\n"
        "    ResponseModel taskCallBack(OrderCallBackDto dto);\n"
        "    ResponseModel cancelTask(String id);\n"
        "}\n",
        encoding="utf-8")
    dto = root / DTO_REL
    dto.write_text(
        "package com.x;\n"
        "\n"
        "import java.io.Serializable;\n"
        "public class OrderCallBackDto implements Serializable {\n"
        "    private String orderNo;\n"
        "}\n",
        encoding="utf-8")
    reset_index_cache()
    return root


def _issue() -> str:
    return ("以下交互的代码引用缺行号或行号对不上（须写 `证据：<相对路径>:<行号>`）："
            f"「IOrderRpcService.taskCallBack」→ {IFACE_REL}（缺行号）、{DTO_REL}（缺行号）。")


def test_locates_method_line_and_class_line(tmp_path):
    root = _make_repo(tmp_path)
    got = {i["file"]: i["refs"] for i in locate_ref_lines(_issue(), [{"local_path": str(root)}])}
    assert got[IFACE_REL] == [{"symbol": "taskCallBack", "line": 6, "kind": "method"}]
    # DTO 用类名定位：接口方法名在 DTO 里不存在，写方法名会被门禁判「该行无此符号」
    assert got[DTO_REL] == [{"symbol": "OrderCallBackDto", "line": 4, "kind": "class"}]


def test_located_evidence_passes_the_gate(tmp_path):
    """闭环关键：按定位表写出来的证据必须真的过门禁，否则只是换个姿势再被拦。"""
    root = _make_repo(tmp_path)
    loc = locate_ref_lines(_issue(), [{"local_path": str(root)}])
    ev = []
    for item in loc:
        for r in item["refs"]:
            ev.append(f"{item['file']}:{r['line']}({r['symbol']})")

    assert fabricated_code_lines(ev, [{"local_path": str(root)}],
                                iface="IOrderRpcService.taskCallBack") == []
    # 对照：只写路径（上一轮产出的写法）必然仍被判缺行号
    assert fabricated_code_lines([IFACE_REL], [{"local_path": str(root)}],
                                iface="IOrderRpcService.taskCallBack")


def test_dto_with_method_symbol_still_fails(tmp_path):
    """DTO 行号写成方法名 → 门禁判「该行无此符号」，这正是不区分符号形态的坑。"""
    root = _make_repo(tmp_path)
    bad = fabricated_code_lines([f"{DTO_REL}:4(taskCallBack)"],
                                [{"local_path": str(root)}],
                                iface="IOrderRpcService.taskCallBack")
    assert bad and "无引用符号" in bad[0]


def test_feedback_block_carries_located_lines(tmp_path):
    root = _make_repo(tmp_path)
    fb = {"blocked_by": "research_interaction_format", "issues": [_issue()]}
    block = StageOrchestrator._build_gate_feedback_block(
        None, fb, "上一轮产出", bindings=[{"local_path": str(root)}])
    assert "真实行号定位表" in block
    # 注入的必须是「整行可复制」的证据串：模型零推理替换，不再自己拼路径 / 挪符号
    assert f"证据：{IFACE_REL}:6(taskCallBack)" in block
    assert f"证据：{DTO_REL}:4(OrderCallBackDto)" in block
    # 同时摆出真实源码行：否则模型会因为「片段里没见过」而不敢照抄
    assert "L6:     ResponseModel taskCallBack(OrderCallBackDto dto);" in block
    assert "L4: public class OrderCallBackDto implements Serializable {" in block
    # 必须讲清括号里写什么，否则模型仍可能把方法名配在 DTO 上
    assert "DTO / 实体写类名" in block


def _report(iface: str, evidence: str) -> str:
    return (
        "# 需求调研报告\n\n## 跨代码库数据交互\n\n"
        "跨系统业务流：订单状态回推仓储系统。\n\n"
        "| 接口/事件 | 对端系统 | 契约要点 |\n| --- | --- | --- |\n"
        f"| {iface} | 仓储系统 | 方向：订单系统 → 仓储系统；时机：状态变更；{evidence} |\n"
    )


def test_gate_issue_is_paste_ready_and_closes_the_loop(tmp_path):
    """端到端闭环：门禁报「缺行号」的 issue 里自带完整证据行，原样抄回就能过。

    这锁的是用户第三次反馈的同一现象（重跑仍不改正）：驳回意见只讲道理、不给可抄
    内容时，模型只能再省略一次；现在 issue 里就有最终形态的 `证据：…:行(sym)`。
    """
    root = _make_repo(tmp_path)
    binds = [{"id": "cb_order", "name": "订单系统", "local_path": str(root)},
             {"id": "cb_wms", "name": "仓储系统", "local_path": str(root)}]
    src = {"id": "cb_order", "name": "订单系统"}

    res = inspect_research_interaction(
        _report("IOrderRpcService.taskCallBack",
                f"证据：{IFACE_REL}；证据：{DTO_REL}"),  # 两条都缺行号
        src, binds, require_evidence=True, require_direction=True)
    assert res["ok"] is False
    issue = next(i for i in res["issues"] if "缺行号" in i)
    assert f"证据：{IFACE_REL}:6(taskCallBack)" in issue
    assert f"证据：{DTO_REL}:4(OrderCallBackDto)" in issue

    # 把 issue 里的证据行原样抄进产出 → 同一套门禁必须放行
    paste = re.findall(r"证据：[^\s；;，、]+:\d+\([^)]+\)", issue)
    assert paste, issue
    fixed = _report("IOrderRpcService.taskCallBack",
                    "；".join(paste) + "；方向：订单系统 → 仓储")
    res2 = inspect_research_interaction(
        fixed, src, binds, require_evidence=True, require_direction=True)
    assert res2["ok"] is True, res2["issues"]


def test_no_located_table_when_repo_unavailable(tmp_path):
    """绑定库没 clone / 文件不存在 → 不注入定位表（宁可不给，也不给错行号）。"""
    fb = {"issues": [_issue()]}
    block = StageOrchestrator._build_gate_feedback_block(
        None, fb, "上一轮产出", bindings=[{"local_path": ""}])
    assert "真实行号定位表" not in block
    assert locate_ref_lines(_issue(), [{"local_path": ""}]) == []
    assert locate_ref_lines(_issue(), [{"local_path": str(tmp_path / "nope")}]) == []
