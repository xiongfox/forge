"""归并黄金集：应并 / 应拆 / 应 review（解释串是给用户看的，也是下一轮权重的标签）。

判据唯一入口：`merge._find_match`（返回 `(match, ambiguous, meta)`，权重在
`config/contract_rules.yaml:merge`）。样本在 `corpus/merge.json`。
"""

import pytest

from forge.ledger.merge import _find_match, merge_entries

from mutants import load_corpus

CASES = load_corpus("merge")["cases"]


@pytest.mark.parametrize("case", CASES, ids=[f"{i}:{c['name']}" for i, c in enumerate(CASES)])
def test_merge_golden(case):
    match, ambiguous, meta = _find_match(case["incoming"], case["existing"])
    expect = case["expect"]
    got = (match or {}).get("id") if match else None
    assert got == expect["match"], (
        f"{case['name']}：期望命中 {expect['match']}，实际 {got}")
    if expect["match"]:
        assert bool(meta.get("review")) is expect["review"], (
            f"{case['name']}：期望 review={expect['review']}，实际 {meta}")
        # 每条归并必须带解释串：没有解释的归并，用户无法反驳
        assert meta.get("explain"), f"{case['name']}：归并解释为空"


def test_direct_hit_has_deciding_evidence():
    """同键直接命中：解释串里必须有「接口键相同」，且不落 review 档。"""
    case = CASES[0]
    match, _amb, meta = _find_match(case["incoming"], case["existing"])
    assert match and not meta["review"]
    assert any("接口键相同" in e for e in meta["explain"]), meta["explain"]


def test_verb_conflict_never_merges():
    """两侧都写了不同动词 → 候选直接出局（不是「相似度低」而是「不是同一个端点」）。"""
    incoming = {"iface": "POST /pay/pos", "detail": "字段：orderNo",
                "source": "订单系统", "source_id": "codebase:order",
                "caller_id": "codebase:order", "callee_id": "codebase:pay",
                "pair": ["codebase:order", "codebase:pay"]}
    existing = [{"id": "C-1", "iface": "GET /pay/pos", "detail": "字段：orderNo",
                 "source": "支付系统", "source_id": "codebase:pay",
                 "caller_id": "codebase:order", "callee_id": "codebase:pay",
                 "pair": ["codebase:order", "codebase:pay"], "status": "draft", "version": 1}]
    entries, changes, _ = merge_entries(existing, {"C-1": "draft"}, [incoming])
    assert len(entries) == 2 and changes["added"] == ["C-2"], changes


def test_review_band_does_not_auto_confirm():
    """review 档合并但**禁止自动确认**：证据不够硬时把「并了」与「并对了」分开。

    构造方式：接口形态识别不出（键为空，不构成 14 分的决定性证据），只有系统对 / 方向 /
    正文相似 / 维度交集支撑 → 总分落在 8–14 的 review 档。
    """
    incoming = {"iface": "支付结果回调", "detail": "字段：orderNo；时机：同步返回",
                "source": "订单系统", "source_id": "codebase:order",
                "caller_id": "codebase:order", "callee_id": "codebase:pay",
                "pair": ["codebase:order", "codebase:pay"],
                "evidence": ["a.java:1"], "evidence_sides": {"codebase:order": ["a.java"],
                                                             "codebase:pay": ["a.java"]}}
    existing = [{"id": "C-1", "iface": "支付结果回调", "detail": "字段：orderNo；时机：同步返回",
                 "source": "支付系统", "source_id": "codebase:pay",
                 "caller_id": "codebase:order", "callee_id": "codebase:pay",
                 "pair": ["codebase:order", "codebase:pay"], "status": "draft", "version": 1,
                 "evidence_sides": {"codebase:order": ["a.java"], "codebase:pay": ["a.java"]}}]
    _m, _amb, meta = _find_match(incoming, existing)
    assert meta.get("review") is True, meta
    entries, _changes, _ = merge_entries(existing, {"C-1": "draft"}, [incoming])
    row = next(e for e in entries if e["id"] == "C-1")
    assert row.get("merge_review") is True, row.get("merge_review")
    assert row["status"] != "confirmed", row["status"]
