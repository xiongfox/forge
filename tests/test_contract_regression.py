"""Build 后契约回归核验：确认过的承诺，构建之后还在不在代码里。

这条机制要锁住三件事：
  1. 「确认时核到、构建后核不到」必须判 `regressed`（承诺失效），不能因为台账 status 还是
     confirmed 就当没事——下游会照一个已经不存在的端点施工；
  2. 分支不一致 / 库不可查时**不许**判回归（`verified=None` 是「无从核实」，不是「不存在」），
     否则就是拿另一条分支的代码给契约定罪；
  3. 「新增（待实现）」的契约在构建后核到了，是正向信号 `implemented`，不该混进告警。
"""

import subprocess

from forge.ledger.regression import (
    RESULT_IMPLEMENTED,
    RESULT_INTACT,
    RESULT_REGRESSED,
    RESULT_UNVERIFIABLE,
    compare,
)

CONTROLLER = """package com.jy.payment.api;

@RestController
@RequestMapping("/pos")
public class PosPayController {

    @RequestMapping(value = "/pay")
    public TPosPaymentResponse singlePay(@RequestBody PosPayBizContent body) {
        return posTradeService.posPay(changeAndValidate(body));
    }
}
"""

IFACE = "POST /pos/pay (PosPayController.singlePay)"


def _repo(tmp_path, name="pay", content=CONTROLLER, git=False, branch="main"):
    root = tmp_path / name
    rel = root / "pay-api/src/main/java/com/jy/payment/api/PosPayController.java"
    rel.parent.mkdir(parents=True, exist_ok=True)
    if content is not None:
        rel.write_text(content, encoding="utf-8")
    else:
        # 「接口被删掉」的真实形态：仓库还在、其它源码还在，只是那个映射没了。
        # 不能写成空仓库——空仓库索引不可用，核验会落「无从核实」而不是「不存在」。
        (rel.parent / "OtherController.java").write_text(
            "package com.jy.payment.api;\n\n@RestController\npublic class OtherController {\n"
            '    @RequestMapping("/health")\n    public String health() { return "ok"; }\n}\n',
            encoding="utf-8")
    if git:
        subprocess.run(["git", "init", "-q", "-b", branch, str(root)], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for k, v in (("user.email", "t@example.com"), ("user.name", "tester")):
            subprocess.run(["git", "-C", str(root), "config", k, v], check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run(["git", "-C", str(root), "add", "."], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run(["git", "-C", str(root), "commit", "-qm", "init"], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return {"id": f"codebase:{name}", "name": name, "branch": branch, "local_path": str(root)}


def _entry(binding, baseline=True, status="confirmed", detail="", iface=IFACE, eid="C-1"):
    return {
        "id": eid,
        "iface": iface,
        "detail": detail or "字段：orderNo；方向：订单系统 → 支付系统；证据：pay-api/PosPayController.java",
        "status": status,
        "iface_verified": baseline,
        "systems": [binding["id"]],
        "caller_id": binding["id"],
        "callee_id": binding["id"],
    }


def test_interface_removed_after_build_is_regression(tmp_path):
    pay = _repo(tmp_path, content=None)  # 构建后：控制器文件没了
    report = compare([_entry(pay)], [pay])
    assert report["ok"] is False
    assert report["counts"][RESULT_REGRESSED] == 1
    item = report["blocking"][0]
    assert item["id"] == "C-1" and item["baseline_verified"] is True
    assert item["current_verified"] is False
    assert "C-1" in report["reason"]


def test_interface_still_present_is_intact(tmp_path):
    pay = _repo(tmp_path)
    report = compare([_entry(pay)], [pay])
    assert report["ok"] is True
    assert report["counts"][RESULT_INTACT] == 1
    assert report["checked"] == 1


def test_branch_mismatch_never_convicts_contract(tmp_path):
    """检出的是另一条分支 → 只能报「无从核实」，不能判承诺失效（拿错代码定罪）。"""
    pay = _repo(tmp_path, git=True, branch="main")
    subprocess.run(["git", "-C", pay["local_path"], "checkout", "-qb", "feature-x"], check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    report = compare([_entry(pay)], [pay])
    assert report["ok"] is True, "分支不可信时不得判回归"
    assert report["counts"][RESULT_UNVERIFIABLE] == 1
    assert report["bindings_unreliable"], "必须把不可信的绑定原样报出来"


def test_new_iface_implemented_counts_as_positive(tmp_path):
    """契约写的是「新增（待实现）」，构建后核到了 → implemented，不是问题。"""
    pay = _repo(tmp_path)
    entry = _entry(pay, baseline=False,
                   detail="新增（代码中尚无，待实现）；证据：pay-api/PosPayController.java")
    report = compare([entry], [pay])
    assert report["ok"] is True
    assert report["counts"][RESULT_IMPLEMENTED] == 1
    assert report["implemented"][0]["iface"] == IFACE


def test_draft_and_out_of_scope_entries_are_skipped(tmp_path):
    pay = _repo(tmp_path, content=None)
    draft = _entry(pay, status="draft", eid="C-2")
    ignored = {**_entry(pay, eid="C-3"), "scope": "out"}
    report = compare([draft, ignored], [pay])
    assert report["ok"] is True
    assert report["checked"] == 0
    assert report["counts"]["skipped"] == 2


def test_no_baseline_never_reports_regression(tmp_path):
    """早期条目没有「确认时快照」：只能报这次核到 / 没核到，不能倒推成回归。"""
    pay = _repo(tmp_path, content=None)
    entry = {**_entry(pay), "iface_verified": None}
    report = compare([entry], [pay])
    assert report["ok"] is True
    assert report["counts"][RESULT_REGRESSED] == 0


# ---------------------------------------------------------------------------
# 编排器接线：读的是台账条目（含确认时快照），并按系统过滤
# ---------------------------------------------------------------------------
import asyncio

from conftest import REQ, make_orchestrator
from forge.stage_config import LEDGER_STAGE_ID


def _ledger_orch(binding, entries):
    orch = make_orchestrator([binding])
    orch.state.put(LEDGER_STAGE_ID, "", "# 跨系统交互契约\n", status="confirmed",
                   entries=entries)
    return orch


def test_orchestrator_reports_regression_from_ledger_snapshot(tmp_path):
    pay = _repo(tmp_path, content=None)  # 接口已从代码里消失
    entry = _entry(pay)
    entry["systems"] = [pay["id"]]
    orch = _ledger_orch(pay, [entry])

    report = asyncio.run(orch.check_contract_regression(REQ))
    assert report["ok"] is False
    assert report["counts"][RESULT_REGRESSED] == 1
    assert report["requirement_id"] == REQ


def test_orchestrator_filters_by_system(tmp_path):
    """A 系统构建不该被 B 系统的契约状态拦住。"""
    pay = _repo(tmp_path, name="pay", content=None)      # 承诺失效
    order = _repo(tmp_path, name="order")                # 无关系统
    pay_entry = _entry(pay, eid="C-1")
    order_entry = _entry(order, eid="C-2", iface="POST /pos/pay (PosPayController.singlePay)")
    orch = _ledger_orch(pay, [pay_entry, order_entry])
    orch.forge_db.bindings = [pay, order]

    report = asyncio.run(orch.check_contract_regression(REQ, codebase_id=order["id"]))
    assert report["ok"] is True, "只核 B 系统时不应看到 A 系统的失效条目"
    assert report["checked"] == 1
