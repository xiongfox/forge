"""台账准确性度量与自检：重复率 / 判否误杀 / 漏写采纳 / lint 五类。

这些指标是「方案落地后能不能证明变准」的唯一出口——没有分母的指标一律返回 null，
宁可说「无法计算」，也不用 0 冒充「实测为零」。
"""

from pathlib import Path

from forge import effect_metrics
from forge.ledger import discover
from forge.ledger.endpoints import clear_iface_cache, verify_iface
from forge.ledger.lint import duplicate_rate, lint


def _entry(eid: str, iface: str = "POST /pay/pos", **over):
    row = {
        "id": eid, "iface": iface, "status": "draft",
        "caller_id": "codebase:order", "callee_id": "codebase:pay",
        "pair": ["codebase:order", "codebase:pay"],
        "systems": ["codebase:order", "codebase:pay"],
        "detail": "字段：orderNo",
    }
    row.update(over)
    return row


# ---------------------------------------------------------------------------
# 重复率：同一 canonical key + 同向系统对才算重复
# ---------------------------------------------------------------------------

def test_duplicate_rate_counts_redundant_copies():
    rows = [_entry("C-1"), _entry("C-2"), _entry("C-3")]
    dr = duplicate_rate(rows)
    assert dr["groups"] == 1
    assert dr["numerator"] == 2          # 三条重复 → 两条是多余副本
    assert dr["denominator"] == 3
    assert dr["value"] == round(2 / 3, 4)


def test_verb_diff_is_not_a_duplicate():
    """`GET/POST /pay/pos` 是两条不同契约：拿它去重会把真契约删掉。"""
    rows = [_entry("C-1", "POST /pay/pos"), _entry("C-2", "GET /pay/pos")]
    assert duplicate_rate(rows)["groups"] == 0


def test_topic_separator_diff_is_not_a_duplicate():
    rows = [_entry("C-1", "topic: order.paid"), _entry("C-2", "topic: order_paid")]
    assert duplicate_rate(rows)["groups"] == 0


def test_duplicate_rate_without_entries_is_null_not_zero():
    dr = duplicate_rate([])
    assert dr["value"] is None and dr["denominator"] == 0


# ---------------------------------------------------------------------------
# lint：五类事实都要能列出来
# ---------------------------------------------------------------------------

def test_lint_lists_orphan_direction_and_no_evidence():
    rows = [
        # C-1 必须换一个端点：同端点同向的两条按 `duplicate_key` 就是「记重」，
        # 拿它当纯孤儿样本会把两条规则的事实糊在一起。
        _entry("C-1", iface="POST /third/notify",
               systems=["codebase:order", "ext:third"]),                 # 悬空
        _entry("C-2"), _entry("C-3", caller_id="codebase:pay",
                              callee_id="codebase:order"),                # 方向相反
        _entry("C-4", iface="POST /trade/sync"),                          # 无证据
    ]
    res = lint(rows, bound_ids={"codebase:order", "codebase:pay"})
    assert "C-1" in res["findings"]["orphan"]
    assert any(set(x["ids"]) == {"C-2", "C-3"}
               for x in res["findings"]["direction_conflict"]), res["findings"]
    assert "C-4" in res["findings"]["no_evidence"]
    assert res["counts"]["duplicate_key"] == 0


def test_lint_external_peer_without_evidence_is_not_noise():
    """外部对端永远没有代码可核：不能因此挂「无证据」（否则每条三方契约都在报警）。"""
    rows = [_entry("C-1", caller_id="codebase:order", callee_id="ext:jpy",
                   systems=["codebase:order", "ext:jpy"])]
    res = lint(rows, bound_ids={"codebase:order"})
    assert res["findings"]["no_evidence"] == []


# ---------------------------------------------------------------------------
# 效果度量：空分母返回 null，样本 <5 标 low_sample
# ---------------------------------------------------------------------------

def test_ledger_metrics_present_and_honest_about_empty_denominators():
    report = effect_metrics.assemble(
        states=[], run_stats={}, regression_reports=[],
        ledger={"entries": [], "decisions": {}})
    m = report["metrics"]
    for name in ("ledger_duplicate_rate", "iface_deny_false_rate",
                 "discover_adopt_rate", "finding_unclassified_rate"):
        assert name in m, f"缺少指标 {name}"
        assert m[name]["value"] is None, f"{name} 分母为 0 时必须返回 null"
        assert m[name]["denominator"] == 0
        assert m[name]["low_sample"] is True


def test_deny_false_rate_uses_verdict_history():
    rows = [_entry("C-1", verdict_history=[
        {"from": "false", "to": "true", "at": "2026-12-06T10:00:00"},
    ]), _entry("C-2")]
    m = effect_metrics.contract_metrics([], ledger={"entries": rows, "decisions": {}})
    assert m["iface_deny_false_rate"]["numerator"] == 1
    assert m["iface_deny_false_rate"]["denominator"] == 1
    assert m["iface_deny_false_rate"]["value"] == 1.0


def test_discover_adopt_rate_counts_decisions():
    decisions = {"k1": {"decision": "adopted"}, "k2": {"decision": "ignored"},
                 "k3": {"decision": "ignored"}}
    m = effect_metrics.contract_metrics([], ledger={"entries": [], "decisions": decisions})
    assert m["discover_adopt_rate"]["numerator"] == 1
    assert m["discover_adopt_rate"]["denominator"] == 3


def test_unclassified_rate_exposed_not_hidden():
    """两侧措辞差异（同义表未覆盖）必须落 unclassified 并进入分母——这是诚实的盲区刻度。"""
    rows = [{"id": "C-1", "iface": "POST /pay/pos", "details": {
        "订单系统": "字段：orderNo；时机：下单后同步返回",
        "支付系统": "字段：orderNo；时机：同步返回",
    }}]
    m = effect_metrics.contract_metrics([], ledger={"entries": rows, "decisions": {}})
    mk = m["finding_unclassified_rate"]
    assert mk["denominator"] >= 1
    assert mk["value"] is not None
    assert mk["by_severity"]["unclassified"] >= 1


# ---------------------------------------------------------------------------
# 漏写清单：人工决定要能过滤「忽略」，且明细不再只有一个整数
# ---------------------------------------------------------------------------

def test_unregistered_respects_decisions(monkeypatch):
    bindings = [
        {"id": "codebase:order", "name": "订单系统", "local_path": "/tmp/x"},
        {"id": "codebase:pay", "name": "支付系统", "local_path": "/tmp/y"},
    ]
    facts = {
        "/tmp/x": [{"kind": "rest", "role": "client", "iface": "POST /pay/pos",
                    "peer_hint": "pay-service", "file": "A.java:10"}],
        "/tmp/y": [],
    }
    monkeypatch.setattr(discover, "_facts_of",
                        lambda b, force=False: facts.get((b or {}).get("local_path")))
    monkeypatch.setattr(discover, "_resolve_bound_system",
                        lambda hint, bs, self_id: next(
                            (b for b in bs if b["id"] != self_id), None))
    key = discover.item_key("rest", "codebase:order", "codebase:pay", "POST /pay/pos")
    res = discover.unregistered_interactions(
        bindings, [], decisions={key: {"decision": "ignored", "at": "2026-12-06"}})
    assert res["items"] == [] and res["ignored"] == 1
    res2 = discover.unregistered_interactions(bindings, [])
    assert res2["items"] and res2["items"][0]["key"] == key


def test_unregistered_reports_unresolved_detail(monkeypatch):
    bindings = [
        {"id": "codebase:order", "name": "订单系统", "local_path": "/tmp/x"},
        {"id": "codebase:pay", "name": "支付系统", "local_path": "/tmp/y"},
    ]
    facts = {
        "/tmp/x": [{"kind": "rest", "role": "client", "iface": "POST /pay/pos",
                    "peer_hint": "unknown-svc", "file": "A.java:10"}],
        "/tmp/y": [],
    }
    monkeypatch.setattr(discover, "_facts_of",
                        lambda b, force=False: facts.get((b or {}).get("local_path")))
    res = discover.unregistered_interactions(bindings, [])
    assert res["unresolved_peer"] == 1
    assert res["unresolved_detail"][0]["peer_hint"] == "unknown-svc"


# ---------------------------------------------------------------------------
# 判否能力矩阵：结论必须能回答「哪几个库可判」
# ---------------------------------------------------------------------------

def test_verify_iface_exposes_capability(tmp_path: Path):
    pay = tmp_path / "pay"
    f = pay / "A.java"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text('@RestController\nclass A {\n  @PostMapping("/pay/pos")\n  void q() {}\n}\n',
                 encoding="utf-8")
    lib = tmp_path / "lib"
    lib.mkdir()
    (lib / "B.java").write_text("package x;\nclass B { }\n", encoding="utf-8")
    clear_iface_cache()
    v = verify_iface("POST /pay/pos", [
        {"id": "codebase:pay", "name": "支付系统", "local_path": str(pay)},
        {"id": "codebase:lib", "name": "纯库仓", "local_path": str(lib)},
    ])
    cap = {c["name"]: c for c in v["capability"]}
    assert cap["支付系统"]["can_judge"] is True
    assert cap["纯库仓"]["can_judge"] is False
    assert "不可判" in v.get("reason", "") or v["verdict"] is True
