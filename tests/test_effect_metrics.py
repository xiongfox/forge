"""效果度量的口径守卫。

这些数字会被用来判断「门禁该松还是该紧」，所以口径必须锁死：
  1. 分母为 0 → None，**不是** 0（0 会被读成「实测为零」）；
  2. 一次通过率只认 iteration=0 且当前未标脏的阶段（修复性迭代 = 被打回过）；
  3. 契约核实率的分母只算可核形态，识别不出形态的条目不能算成「没实现」；
  4. 样本 < 5 必须标 low_sample——三条运行的 66% 不是结论。
"""

from datetime import datetime, timedelta

from forge.effect_metrics import (
    MIN_SAMPLE,
    assemble,
    baseline_comparison,
    contract_metrics,
    run_metrics,
    stage_metrics,
)


def _state(status="confirmed", iteration=0, stale=False, content="产出", **kw):
    s = {
        "status": status,
        "confirmed_content": content if status == "confirmed" else "",
        "iteration": iteration,
        "stale": stale,
    }
    s.update(kw)
    return s


def test_zero_denominator_is_none_not_zero():
    m = stage_metrics([])["stage_first_pass"]
    assert m["value"] is None
    assert m["denominator"] == 0
    assert m["low_sample"] is True


def test_first_pass_excludes_iteration_and_stale():
    states = [
        _state(),                              # 一次通过
        _state(iteration=2),                   # 修复性迭代过
        _state(stale=True),                    # 被上游变更标脏
        _state(status="draft", content=""),    # 未确认，不进分母
    ]
    m = stage_metrics(states)["stage_first_pass"]
    assert m["numerator"] == 1
    assert m["denominator"] == 3
    assert m["value"] == round(1 / 3, 4)


def test_stale_backlog_counts_confirmed_only():
    states = [_state(stale=True, stale_from="design"), _state(), _state(status="draft", content="")]
    m = stage_metrics(states)["stale_rework"]
    assert m["numerator"] == 1 and m["denominator"] == 2
    assert m["stale_from"] == {"design": 1}


def test_intercept_and_hit_reuse_runs_store_stats():
    stats = {"intercepted": 4, "executed": 6, "rerun_after_intercept_rate": 0.5}
    m = run_metrics(stats)
    assert m["gate_intercept"]["value"] == round(4 / 10, 4)
    assert m["gate_intercept"]["numerator"] == 4
    # 拦截命中数由 rate × 拦截数还原：4 * 0.5 = 2
    assert m["gate_hit"]["numerator"] == 2
    assert m["gate_hit"]["denominator"] == 4


def test_contract_metrics_excludes_unverifiable_from_denominator():
    reports = [
        {"checked": 5, "counts": {"intact": 3, "regressed": 1, "unverifiable": 1,
                                  "implemented": 2}},
    ]
    m = contract_metrics(reports)
    # 分母 = checked(5)；核到 = intact + regressed = 4
    assert m["contract_verify"]["numerator"] == 4
    assert m["contract_verify"]["denominator"] == 5
    assert m["contract_regression"]["numerator"] == 1
    assert m["contract_regression"]["value"] == round(1 / 5, 4)
    assert m["contract_regression"]["implemented"] == 2


def test_low_sample_flag_threshold():
    # 4 条 < 5：标 low_sample；5 条不标
    low = stage_metrics([_state()] * (MIN_SAMPLE - 1))["stage_first_pass"]
    enough = stage_metrics([_state()] * MIN_SAMPLE)["stage_first_pass"]
    assert low["low_sample"] is True
    assert enough["low_sample"] is False
    assert enough["value"] == 1.0


def test_assemble_lists_low_sample_metrics_in_notes():
    report = assemble(states=[_state()], run_stats={}, regression_reports=[])
    assert set(report["metrics"]) >= {
        "stage_first_pass", "stale_rework", "gate_intercept", "gate_hit",
        "contract_verify", "contract_regression",
    }
    assert any("样本不足" in n for n in report["notes"])
    assert report["scope"] == {}


# ---- 基线对比：只能拿同批运行算增量，不能拿两个累计快照相减 ----------------

def _stats(intercepted, executed, ok, rate=None):
    return {
        "intercepted": intercepted, "executed": executed,
        "rerun_after_intercept_ok": ok,
        "rerun_after_intercept_rate": rate if rate is not None else (
            round(ok / intercepted, 4) if intercepted else None),
    }


def test_run_metrics_prefers_raw_hit_count_over_rounded_rate():
    # 累计值被 round 后无法精确相减；原始计数在场时以它为准
    m = run_metrics(_stats(3, 7, 1, rate=0.6667))["gate_hit"]
    assert m["numerator"] == 1 and m["denominator"] == 3
    assert m["value"] == round(1 / 3, 4)


def test_no_baseline_says_cannot_prove_effect():
    c = baseline_comparison(None, _stats(4, 100, 1), {})
    assert c["available"] is False
    assert "基线" in c["reason"]


def test_baseline_comparison_uses_since_stats_not_cumulative_difference():
    old_at = (datetime.now() - timedelta(hours=2)).isoformat()
    baseline = {"captured_at": old_at, "stats": _stats(4, 100, 1),
                "scope": {"requirement_id": None}}
    current = _stats(6, 110, 1)      # 累计：拦截 6，命中 1
    since = _stats(2, 10, 1)         # 基线以来：拦 2，命中 1（跨基线重跑不会被算成孤儿分子）
    c = baseline_comparison(baseline, current, since)
    assert c["available"] is True and c["baseline_at"] == old_at
    assert c["cumulative_at_baseline"]["gate_hit"]["numerator"] == 1
    assert c["cumulative_now"]["gate_hit"]["denominator"] == 6
    assert c["since_baseline"]["gate_hit"]["numerator"] == 1
    assert c["since_baseline"]["gate_hit"]["denominator"] == 2
    assert c["since_baseline"]["gate_intercept"]["value"] == round(2 / 12, 4)
    assert c["window_immature"] is False


def test_since_with_no_new_intercept_is_none_not_zero():
    baseline = {"captured_at": "2026-01-01T00:00:00", "stats": _stats(4, 100, 1)}
    c = baseline_comparison(baseline, _stats(4, 100, 1), _stats(0, 2, 0))
    assert c["since_baseline"]["gate_hit"]["value"] is None
    assert c["since_baseline"]["gate_hit"]["denominator"] == 0
    assert c["since_baseline"]["gate_hit"]["low_sample"] is True


def test_recent_baseline_flags_immature_window():
    baseline = {"captured_at": datetime.now().isoformat(), "stats": _stats(4, 100, 1)}
    c = baseline_comparison(baseline, _stats(4, 100, 1), _stats(1, 0, 0))
    assert c["window_immature"] is True
    assert any("30 分钟" in n for n in c["notes"])
