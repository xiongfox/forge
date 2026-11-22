"""R2 断言级自查评测集的 ground truth 守卫测试。

锁定评测集本身不漂移：
1. ground truth 由 research_service 纯函数推导（不手写标签，判据单一来源）；
2. 关键样本的期望档位正确（含人工标注的「同名异业务」覆盖）；
3. 「无命中」样本必须 any_hit=False（自查返回空的边界）。
"""
from tests.research_assertion_benchmark import (
    load_samples,
    build_ground_truth,
    V_IMPLEMENTED,
    V_FEASIBLE,
    V_INFEASIBLE,
    V_NO_HIT,
)


def test_all_samples_have_expected_label():
    samples = load_samples()
    assert len(samples) == 8
    for s in samples:
        assert s["expected"] in (V_IMPLEMENTED, V_FEASIBLE, V_INFEASIBLE, V_NO_HIT), \
            f"{s['id']} 的 expected 非法: {s['expected']}"


def test_ground_truth_distribution_covers_all_buckets():
    samples = load_samples()
    labels = {s["expected"] for s in samples}
    # 四类档位都要覆盖到，否则评测集有盲区
    assert {V_IMPLEMENTED, V_FEASIBLE, V_INFEASIBLE, V_NO_HIT} <= labels


def test_direction_conflict_samples_expected_infeasible():
    """方向冲突（历史事故）样本必须判「不可实现」，这是删 verdict 的核心验证点。"""
    samples = load_samples()
    conflict = [s for s in samples if s["id"] in ("S3", "S6")]
    assert len(conflict) == 2
    for s in conflict:
        assert s["expected"] == V_INFEASIBLE, f"{s['id']} 应判不可实现"


def test_same_name_diff_business_overrides_core_roles():
    """S7 同名异业务：_core_roles_present 会误判「已实现」，须人工 override 为「可实现」。

    这锁住一个关键认知：角色字符串纯函数（曾用于系统预判 realized_verdict）只看角色、
    不看业务对象，是结构性盲区；评测集的 ground truth 必须用 override 修正，
    不能照搬纯函数结果。
    """
    samples = load_samples()
    s7 = next(s for s in samples if s["id"] == "S7")
    assert s7["expected_override"] == V_FEASIBLE
    assert s7["expected"] == V_FEASIBLE
    # 反证：若不用 override，纯函数会把 S7 误判成「已实现」
    wrong = build_ground_truth(s7["requirement_text"], s7["roles"], True)
    assert wrong == V_IMPLEMENTED, "纯函数盲区的存在本身就是要锁的事实"


def test_no_hit_sample_has_no_facts():
    samples = load_samples()
    s8 = next(s for s in samples if s["id"] == "S8")
    assert s8["expected"] == V_NO_HIT
    assert s8["any_hit"] is False
    assert s8["facts"] == []
