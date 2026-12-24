"""变异测试：15 类已知错误必须被**指定检测器**命中，干净样本必须 0 finding。

这批用例是「检测器本身的回归」——它不证明判得全对，但能证明「判错不会悄悄发生」。
"""

from mutants import MUTANTS, run_all


def test_every_mutant_is_caught_by_its_detector(tmp_path):
    rows = run_all(tmp_path)
    failed = [r for r in rows if not r["ok"]]
    assert not failed, "以下变异体未被指定检测器命中：\n" + "\n".join(
        f"  {r['name']} → {r['error']}" for r in failed)
    assert len(rows) == 15, f"变异体数量应为 15，实际 {len(rows)}"


def test_mutants_cover_the_declared_operators():
    """算子清单与方案表一致（防止后来的人悄悄删掉一条难点算子）。"""
    names = {name for name, _fn in MUTANTS}
    for key in ("换动词", "路径段序", "参数改名", "网关前缀", "topic 分隔符",
                "环境前缀", "方向反转", "系统名互换", "行号", "类名", "编造目录",
                "幂等键", "字段少一个", "时机同步", "需新建"):
        assert any(key in n for n in names), f"缺少算子：{key}"
