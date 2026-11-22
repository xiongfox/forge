"""效果度量的口径守卫。

这些数字会被用来判断「门禁该松还是该紧」，所以口径必须锁死：
  1. 分母为 0 → None，**不是** 0（0 会被读成「实测为零」）；
  2. 一次通过率只认 iteration=0 且当前未标脏的阶段（修复性迭代 = 被打回过）；
  3. 契约核实率的分母只算可核形态，识别不出形态的条目不能算成「没实现」；
  4. 样本 < 5 必须标 low_sample——三条运行的 66% 不是结论。
"""

from forge.effect_metrics import (
    MIN_SAMPLE,
    assemble,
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
