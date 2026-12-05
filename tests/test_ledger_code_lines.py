"""代码引用「必须带行号 + 精确核验」回归锁（2026-11-23 用户拍板）。

背景：只核路径 / 类名存在性挡不住「真类 + 假方法」——模型在真实文件
`IAfterSaleRpcService.java` 里编出 `lackCommit` / `commitAfterSale`。行号把引用钉到
文件的具体一行：编一个行号极易被「越界 / 该行无此符号」当场戳穿。

锁三件事：
1. 注入侧给源码片段带真实行号（L<n>:），模型才有行号可抄；
2. 判据 `evidence.verify_code_lines` 三态与三分流：缺行号 / 越界 / 该行无符号 → bad，
   真方法所在行 → 通过；
3. 门禁 `inspect_research_interaction` 把 bad 转成 issue，混合真假也拦截（旧前置关卡
   静默剔除假行，导致混合报告蒙混过关——正是「重启后没改善」的根因）。
"""

from pathlib import Path

import pytest

from forge.ledger.evidence import (
    fabricated_code_lines, reset_index_cache, verify_code_lines,
)
from forge.ledger.research import inspect_research_interaction
from forge.stage_repo import StageRepoMixin as M

SRC = {"id": "cb_pay", "name": "支付系统"}
PEER = {"id": "cb_order", "name": "订单系统"}

SERVICE_REL = "jy-ass-client/src/main/java/com/jy/ass/client/aftersale/service/IAfterSaleRpcService.java"
# 真实接口：方法在第 4 行；第 1 行是 package 声明
SERVICE_SRC = (
    "package com.jy.ass.client.aftersale.service;\n"      # L1
    "\n"                                                   # L2
    "public interface IAfterSaleRpcService {\n"            # L3
    "    void notifyAfterSaleCallback(AfterSaleNotifyRpcDto dto);\n"  # L4
    "}\n"                                                  # L5
)


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "jy-after-sale"
    p = root / SERVICE_REL
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(SERVICE_SRC, encoding="utf-8")
    return root


def _bindings(tmp_path: Path):
    root = _repo(tmp_path)
    return [dict(SRC, local_path=str(root)), dict(PEER, local_path=str(root))]


# ----------------------- 注入侧：源码片段带真实行号 -----------------------

def test_keyword_excerpt_emits_real_line_numbers(tmp_path):
    p = _repo(tmp_path) / SERVICE_REL
    excerpt = M._keyword_excerpt(p, ["notify"], max_chars=2000)
    assert "L4:" in excerpt and "notifyAfterSaleCallback" in excerpt
    assert "L1:" in excerpt                      # 真实行号，不是从 1 重排的序号


def test_repo_summary_numbers_head_snippet(tmp_path):
    d = tmp_path / "repo"
    d.mkdir()
    (d / "Foo.java").write_text("class Foo {\n  void bar() {}\n}\n", encoding="utf-8")
    out = M._repo_summary(d, tokens=["bar"], budget_chars=6000)
    assert "L1:" in out and "L2:" in out


# ----------------------- 判据：三分流 -----------------------

def test_real_method_line_passes(tmp_path):
    reset_index_cache()
    bad = verify_code_lines([f"{SERVICE_REL}:4"],
                            _bindings(tmp_path),
                            iface="IAfterSaleRpcService.notifyAfterSaleCallback")
    assert bad["checked"] is True and bad["bad"] == []


def test_missing_line_number_is_bad(tmp_path):
    reset_index_cache()
    bad = verify_code_lines([SERVICE_REL], _bindings(tmp_path),
                            iface="IAfterSaleRpcService.notifyAfterSaleCallback")
    assert any("缺行号" in x["reason"] for x in bad["bad"])


def test_out_of_range_line_is_bad(tmp_path):
    reset_index_cache()
    bad = verify_code_lines([f"{SERVICE_REL}:999"],
                            _bindings(tmp_path),
                            iface="IAfterSaleRpcService.notifyAfterSaleCallback")
    assert any("越界" in x["reason"] for x in bad["bad"])


def test_fake_method_at_real_line_is_bad(tmp_path):
    """截图事故：真文件 + 真行号，但方法名是编的 lackCommit。"""
    reset_index_cache()
    bad = verify_code_lines([f"{SERVICE_REL}:4"], _bindings(tmp_path),
                            iface="IAfterSaleRpcService.lackCommit")
    assert any("无引用符号" in x["reason"] for x in bad["bad"])


def test_no_bindings_unverifiable_is_not_bad(tmp_path):
    """宁可不判不可误杀：库未 clone（无 local_path）时不判臆造。"""
    reset_index_cache()
    bad = verify_code_lines([SERVICE_REL], [dict(SRC)], iface="IAfterSaleRpcService.lackCommit")
    assert bad["checked"] is False and bad["bad"] == []


def test_fabricated_code_lines_renders_reason(tmp_path):
    reset_index_cache()
    out = fabricated_code_lines([f"{SERVICE_REL}:4"], _bindings(tmp_path),
                                iface="IAfterSaleRpcService.lackCommit")
    assert out and "无引用符号" in out[0] and "lackCommit" in out[0]


# ----------------------- 门禁：混合真假也必须拦截 -----------------------

def _report(iface: str, evidence: str) -> str:
    return (
        "# 需求调研报告\n\n## 跨代码库数据交互\n\n"
        "跨系统业务流：售后审批后推送缺发退款单到订单系统。\n\n"
        "| 接口/事件 | 对端系统 | 契约要点 |\n| --- | --- | --- |\n"
        f"| {iface} | 订单系统 | 方向：售后服务 → 订单系统；时机：审批通过；{evidence} |\n"
    )


def test_gate_blocks_fake_method_even_with_real_line(tmp_path):
    """真 + 假混合报告必须被打回：假方法（lackCommit）被前置关卡剔除后，剔除计数
    要上浮为「疑似杜撰」告警，不能因存活条目（notifyAfterSaleCallback 真实）放行。
    这是截图事故「重启后重跑没有任何改善」的回归用例。"""
    reset_index_cache()
    text = (_report("IAfterSaleRpcService.lackCommit", f"证据：{SERVICE_REL}:4")
            + "\n" + _report("IAfterSaleRpcService.notifyAfterSaleCallback",
                             f"证据：{SERVICE_REL}:4"))
    res = inspect_research_interaction(
        text, dict(SRC, id="cb_order", name="售后服务"), _bindings(tmp_path),
        require_evidence=True, require_direction=True)
    assert res["ok"] is False
    assert any("lackCommit" in i and "疑似杜撰" in i for i in res["issues"]), res["issues"]


def test_gate_passes_all_real_lines(tmp_path):
    reset_index_cache()
    text = _report("IAfterSaleRpcService.notifyAfterSaleCallback", f"证据：{SERVICE_REL}:4")
    res = inspect_research_interaction(
        text, dict(SRC, id="cb_order", name="售后服务"), _bindings(tmp_path),
        require_evidence=True, require_direction=True)
    assert res["ok"] is True, res["issues"]


def test_gate_can_disable_line_requirement(tmp_path):
    """配置开关：关闭行号校验时回到旧行为（存量 / 渐进迁移）。"""
    reset_index_cache()
    text = _report("IAfterSaleRpcService.notifyAfterSaleCallback", f"证据：{SERVICE_REL}")
    res = inspect_research_interaction(
        text, dict(SRC, id="cb_order", name="售后服务"), _bindings(tmp_path),
        require_evidence=True, require_direction=True, require_code_lines=False)
    assert not any("行号" in i for i in res["issues"]), res["issues"]
