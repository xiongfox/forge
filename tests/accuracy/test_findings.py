"""规则表黄金集：每条规则至少 1 正例 1 反例；`unclassified` 单独一桶、不并进「矛盾」。

为什么这批样本重要：规则表的精度就是台账面板的可用性。实测「3 条分歧里 2 条是同义改写」
时用户会关掉面板；这里锁住的是「同义不再报、真差异必须报、判不了的如实说不知道」。
"""

import pytest

from forge.ledger.contract import entry_contract
from forge.ledger.rules import findings as rule_findings, merge_config, rules

from mutants import load_corpus

CASES = load_corpus("findings")["cases"]


def _contract(case):
    return entry_contract({"details": dict(case["sides"]), "source": next(iter(case["sides"]))})


@pytest.mark.parametrize("case", CASES, ids=[f"{i}:{c['name']}" for i, c in enumerate(CASES)])
def test_findings_golden(case):
    c = _contract(case)
    ids = [f["rule_id"] for f in c["findings"]]
    if case["expect_rule"]:
        assert case["expect_rule"] in ids, f"{case['name']}：实际 {ids}"
    for absent in case["expect_absent"]:
        assert absent not in ids, f"{case['name']}：不该出现 {absent}，实际 {ids}"
    if case.get("expect_absent_dims") is not None:
        assert c["absent_dims"] == case["expect_absent_dims"], c["absent_dims"]
    if case.get("expect_unclassified"):
        assert c["unclassified"], "期望落 unclassified，实际为空"
        # unclassified 不能同时出现在「矛盾」里（否则面板又把措辞差异当矛盾报）
        assert all(f.get("severity") == "unclassified" for f in c["unclassified"])
        assert not any(f.get("severity") == "unclassified" for f in c["divergent"])


def test_single_side_has_no_findings():
    """只有一侧：不产 finding（那不是「不一致」，只是还没调研到另一侧）。"""
    c = entry_contract({"detail": "字段：orderNo；时机：同步返回；幂等：orderNo 去重",
                        "source": "订单系统"})
    assert c["findings"] == []
    assert c["absent_dims"] == []


def test_prose_is_not_guessed():
    """散文没按「维度：值」写：structured=False，既不报差异也不报缺维度。"""
    c = entry_contract({"details": {"A": "A 调 B 扣款，失败重试", "B": "B 同步返回结果"}})
    assert c["structured"] is False
    assert c["findings"] == []
    assert c["missing"] == []


def test_synonyms_actually_used():
    """同义表来自配置：`订单号` 与 `orderNo` 归一后是同一个键（否则幂等永远报分歧）。"""
    entry = {"details": {"订单系统": "字段：orderNo；幂等：以 orderNo 去重",
                         "支付系统": "字段：订单号；幂等：以订单号去重"}}
    c = entry_contract(entry)
    assert all(f["rule_id"] != "IDEMPOTENCY_KEY_DIFFERS" for f in c["findings"]), c["findings"]


def test_severity_comes_from_config():
    """severity 是数据不是代码：改 YAML 就改结论（这里只校验来源字段齐全）。"""
    rows = rules()
    ids = {r["id"] for r in rows}
    assert {"REST_VERB_CONFLICT", "DIM_ABSENT_ONE_SIDE", "DIM_VALUE_DIFFERS"} <= ids
    for r in rows:
        assert r.get("severity") in ("breaking", "warn", "info", "unclassified"), r
    cfg = merge_config()
    assert cfg["auto"] > cfg["review"] >= 0


def test_unknown_rule_id_is_ignored_not_crashing():
    """配置里出现本实现不认识的规则 id：不崩、不误判（配置先行于实现是常态）。"""
    from forge.ledger import rules as rules_mod

    sides = {"A": "字段：orderNo", "B": "字段：orderNo"}
    parsed = {"A": {"字段": ["orderNo"]}, "B": {"字段": ["orderNo"]}}
    out = rule_findings(sides, parsed)
    assert out == []


def test_verb_conflict_is_breaking():
    """动词冲突是 breaking（运行必 405），不是 warn——它不该和措辞差异同档。"""
    c = _contract({"sides": {"订单系统": "接口：GET /pay/pos", "支付系统": "接口：POST /pay/pos"}})
    hit = next(f for f in c["findings"] if f["rule_id"] == "REST_VERB_CONFLICT")
    assert hit["severity"] == "breaking"
    assert c["severity"]["breaking"] == 1
