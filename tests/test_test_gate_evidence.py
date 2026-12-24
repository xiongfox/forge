"""建议 2 / 3 / 5：门禁读客观证据、探测假失败修复、通过率只从结论章节读。

对应审查结论：
- P0-2 门禁只读叙述不读证据 → `evaluate_verdict(..., test_check=...)` 做两条证据校正；
- P1-4 探测假失败 → 无 test 脚本不回落 `npm test`、Missing script/no test specified/
  超时归「验不了」、Python 命令首词用 `python3`、支持绑定 `test_command` 覆盖；
- P2 通过率被计划示例污染 → `extract_pass_rates` 只从结论章节块读；
- 5 小修：`test_architect` 人格去掉 10 条用例硬上限，改按 P0/P1 分级。
"""

import re
from pathlib import Path

import pytest

from forge.stage_verdict import evaluate_verdict
from forge.stage_config import resolve_sdlc_config
from forge.runners.runners_verify import (
    _is_missing_test_script, _is_real_test_script,
)
from forge.runners import StageRunnersMixin

ROOT = Path(__file__).resolve().parent.parent

TEST_POLICY = {"section": "执行结果|执行概览",
               "min_pass_rate": 90, "rate_absent_fail_text": "未执行"}


def _stage(policy=None):
    return {"id": "x", "label": "x", "verdict_policy": policy or TEST_POLICY}


def _tc(rows, checked=True):
    return {"checked": checked, "per_repo": rows}


PASS_ROW = {"repo": "订单系统", "command": "pytest -q", "passed": True, "exit_code": 0}
FAIL_ROW = {"repo": "订单系统", "command": "pytest -q", "passed": False, "exit_code": 1}


# ---------------------------------------------------------------- 建议 2：证据校正

def test_evidence_pass_excuses_missing_rate():
    """报告写了「未执行」但系统有真实通过记录（无失败仓库）→ 不因 not_executed 拦。"""
    content = "## 执行结果\n\n未执行：报告未写通过率。\n"
    out = evaluate_verdict(_stage(), content, test_check=_tc([PASS_ROW]))
    assert out["blocking"] is False, out
    assert "not_executed" not in out["codes"]
    assert out["evidence"]["passed"][0]["repo"] == "订单系统"


def test_evidence_unmet_rate_still_blocks_when_rate_present():
    """有证据不等于免检：报告自己写了低于阈值的通过率照样拦。"""
    content = "## 执行结果\n\n通过率 60%。\n"
    out = evaluate_verdict(_stage(), content, test_check=_tc([PASS_ROW]))
    assert out["blocking"] is True
    assert "pass_rate_low" in out["codes"]


def test_evidence_failed_but_report_claims_pass_is_conflict():
    """系统实跑失败、报告给出达标通过率 → 证据冲突，直接拦。"""
    content = "## 执行结果\n\n执行用例 12，通过 12，通过率 100%。\n"
    out = evaluate_verdict(_stage(), content, test_check=_tc([FAIL_ROW]))
    assert out["blocking"] is True
    assert "evidence_conflict" in out["codes"]
    assert any("订单系统" in it and "pytest -q" in it for it in out["items"])


def test_evidence_failed_and_report_says_not_executed_not_conflict():
    """记录失败但报告如实写「未执行」：走 not_executed 拦，不叠加 evidence_conflict。"""
    content = "## 执行结果\n\n未执行：本次无通过率。\n"
    out = evaluate_verdict(_stage(), content, test_check=_tc([FAIL_ROW]))
    assert out["blocking"] is True
    assert "not_executed" in out["codes"]
    assert "evidence_conflict" not in out["codes"]


def test_evidence_inconclusive_or_skipped_is_not_evidence():
    """验不了 / 跳过不算通过也不算失败：既不豁免 not_executed，也不触发 evidence_conflict。"""
    rows = [
        {"repo": "订单系统", "command": "mvn test", "passed": None,
         "inconclusive": True, "error": "缺工具"},
        {"repo": "支付系统", "command": None, "skipped": "未识别到测试命令"},
    ]
    # 写未执行：不豁免（没有真实通过记录）→ 仍拦 not_executed
    out1 = evaluate_verdict(_stage(), "## 执行结果\n\n未执行。\n",
                            test_check=_tc(rows))
    assert out1["blocking"] is True and "not_executed" in out1["codes"]
    assert out1["evidence"] is None, "没有任何真实执行记录时 evidence 应为 None"
    # 写通过率 100%：不算冲突（验不了不是失败）→ 放行
    out2 = evaluate_verdict(_stage(), "## 执行结果\n\n通过率 100%。\n",
                            test_check=_tc(rows))
    assert out2["blocking"] is False
    assert "evidence_conflict" not in out2["codes"]


def test_unverified_claim_warns_by_default():
    """无客观记录却自述达标通过率：默认仅告警（不阻塞），但留 unverified_claim 码。"""
    content = "## 执行结果\n\n执行用例 20，通过 20，通过率 100%。\n"
    out = evaluate_verdict(_stage(), content, test_check=_tc(
        [{"repo": "订单系统", "command": None, "skipped": "未识别到测试命令"}]))
    assert out["blocking"] is False
    assert "unverified_claim" in out["codes"]
    assert out["warnings"] and "自述通过率" in out["warnings"][0]


def test_unverified_claim_blocks_when_objective_evidence_required():
    """阶段声明 require_objective_evidence 时，自述达标通过率不得过门禁。"""
    pol = dict(TEST_POLICY, require_objective_evidence=True)
    out = evaluate_verdict(_stage(pol),
                           "## 执行结果\n\n通过率 100%。\n",
                           test_check=_tc([]))
    assert out["blocking"] is True
    assert "unverified_claim" in out["codes"]
    assert any("真实执行记录" in it for it in out["items"])


def test_real_evidence_clears_unverified_claim():
    """有真实通过记录时，达标通过率不再被标成 unverified_claim。"""
    pol = dict(TEST_POLICY, require_objective_evidence=True)
    out = evaluate_verdict(_stage(pol), "## 执行结果\n\n通过率 100%。\n",
                           test_check=_tc([PASS_ROW]))
    assert out["blocking"] is False
    assert "unverified_claim" not in out["codes"]


def test_without_test_check_behaviour_is_legacy(monkeypatch):
    """不传 test_check 时与历史完全一致。"""
    out = evaluate_verdict(_stage(), "## 执行结果\n\n未执行。\n")
    assert out["blocking"] is True and "not_executed" in out["codes"]
    assert out["evidence"] is None


def test_verdict_gate_passes_warnings_through():
    """阻塞条目必须带上新增的 warnings（核检修正 2026-12-23）：
    pass_rate_low 阻塞 + unverified_claim 告警并存时，409 与放行弹窗都要看得见后者。"""
    from forge.gate_service import GateService
    pol = dict(TEST_POLICY, require_objective_evidence=True)
    content = "## 执行结果\n\n通过率 95%，另附目标通过率 100%（计划值）。\n"
    # 95 >= 90 且无真实记录 → unverified_claim 阻塞；同时构造 min 拉低：
    # 报告里出现多个通过率时取最低，让 pass_rate_low 与 warnings 同时命中需要
    # 默认档（非阻塞）的 unverified_claim 与阻塞并存 → 用不带 require 的策略验证透传。
    block, info = GateService._verdict_gate(_stage(pol), content, test_check=_tc(
        [{"repo": "订单系统", "command": None, "skipped": "未识别到测试命令"}]))
    assert block is not None  # require_objective_evidence → 阻塞
    # 该场景 unverified_claim 的文案同时进 items 与 warnings，二者都不能丢
    assert block["warnings"] and "自述通过率" in block["warnings"][0]
    assert block["codes"] == ["unverified_claim"]


# ---------------------------------------------------------------- 建议 5：通过率直读结论章节

def test_pass_rate_only_read_from_conclusion_section():
    """计划示例里的「通过率 100%」示例不得污染执行结果章节的通过率判定。"""
    content = (
        "# 自动化测试计划\n\n"
        "## 执行方式与自动化步骤\n\n"
        "示例：若全部通过，报告应写「通过率 100%」。\n\n"
        "# 测试执行报告\n\n"
        "## 执行结果\n\n执行用例 12，通过 8，失败 4，通过率 66.7%。\n"
    )
    out = evaluate_verdict(_stage(), content)
    assert out["blocking"] is True
    assert "pass_rate_low" in out["codes"]


def test_pass_rate_in_conclusion_section_only_not_counted_elsewhere():
    """结论章节写达标 95%，另处（执行方式小节）有 66% 示例：只认结论章节 → 放行。"""
    content = (
        "# 自动化测试计划\n\n"
        "## 执行方式与自动化步骤\n\n样例：通过率 66%。\n\n"
        "## 执行结果\n\n执行用例 20，通过 19，失败 1，通过率 95%。\n"
    )
    out = evaluate_verdict(_stage(), content)
    assert out["blocking"] is False, out


# ---------------------------------------------------------------- 建议 3：探测与假失败

def test_missing_test_script_patterns_are_inconclusive():
    assert _is_missing_test_script(1, "", "npm ERR! Missing script: \"test\"")
    assert _is_missing_test_script(1, "", "Error: no test specified")
    assert _is_missing_test_script(1, "", "No tests found")
    assert not _is_missing_test_script(0, "Missing script: test", ""), "退出码 0 不算缺失"
    assert not _is_missing_test_script(1, "", "1 failed, 2 passed"), "真实测试失败不误判"


def test_real_test_script_filter():
    assert _is_real_test_script("vitest run")
    assert _is_real_test_script("jest --ci")
    assert not _is_real_test_script('echo "Error: no test specified" && exit 1')
    assert not _is_real_test_script("exit 1")
    assert not _is_real_test_script("")
    assert not _is_real_test_script(None)


def test_npm_without_test_script_returns_none_not_npm_test(tmp_path):
    d = tmp_path / "repo_npm_init"
    d.mkdir()
    (d / "package.json").write_text(
        '{"scripts": {"test": "echo \\"Error: no test specified\\" && exit 1"}}',
        encoding="utf-8")
    assert StageRunnersMixin._detect_test_command(str(d)) is None


def test_python_command_uses_python3(tmp_path):
    d = tmp_path / "repo_py3"
    d.mkdir()
    (d / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    assert StageRunnersMixin._detect_test_command(str(d)).startswith("python3 ")


def test_plan_commands_take_priority_over_probe(tmp_path):
    """有 test_command 覆盖时用它（计划命令 / 绑定覆盖优先于自动探测）。"""
    from conftest import make_orchestrator
    orch = make_orchestrator()
    d = tmp_path / "repo_custom"
    d.mkdir()
    (d / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    calls = []

    def _fake(cmd, cwd, timeout):
        calls.append(cmd)
        return 0, "ok", "", None

    orch._run_verify_cmd_sync = _fake
    res = orch._run_test_verification_sync([{
        "name": "repo_custom", "local_path": str(d),
        "test_command": "python3 -m pytest -q tests/test_a.py",
    }])
    assert res["checked"] is True
    assert res["per_repo"][0]["command"] == "python3 -m pytest -q tests/test_a.py"
    assert calls == ["python3 -m pytest -q tests/test_a.py"]


def test_missing_script_exit_is_inconclusive_not_failed(tmp_path):
    from conftest import make_orchestrator
    orch = make_orchestrator()
    d = tmp_path / "repo_miss"
    d.mkdir()
    (d / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")

    def _fake(cmd, cwd, timeout):
        return 1, "", "npm ERR! Missing script: \"test\"", None

    orch._run_verify_cmd_sync = _fake
    res = orch._run_test_verification_sync([{"name": "repo_miss", "local_path": str(d)}])
    row = res["per_repo"][0]
    assert row.get("inconclusive") is True
    assert row.get("passed") is None
    assert "验不了" in row.get("error", "")


def test_timeout_is_inconclusive_not_failed(tmp_path):
    from conftest import make_orchestrator
    orch = make_orchestrator()
    d = tmp_path / "repo_to"
    d.mkdir()
    (d / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")

    def _fake(cmd, cwd, timeout):
        return -9, "", "", "timeout"

    orch._run_verify_cmd_sync = _fake
    res = orch._run_test_verification_sync([{"name": "repo_to", "local_path": str(d)}])
    row = res["per_repo"][0]
    assert row.get("inconclusive") is True and row.get("passed") is None
    assert "超时" in row.get("error", "")
    assert "验不了" in row.get("error", "")


# ---------------------------------------------------------------- 建议 4：计划命令解析

def test_parse_plan_test_commands_from_fence_and_list():
    from forge.runners.runners_verify import parse_plan_test_commands
    plan = (
        "# 自动化测试计划\n\n"
        "## 自动化执行命令\n\n"
        "```\n"
        "cd /tmp/order && python3 -m pytest -q  # 预期退出码 0\n"
        "cd /tmp/order && npm run test:e2e     # 预期退出码 0\n"
        "```\n"
        "- `cd /tmp/pay && mvn -q test`（预期退出码 0）\n"
    )
    cmds = parse_plan_test_commands(plan)
    assert [c["command"] for c in cmds] == [
        "python3 -m pytest -q",
        "npm run test:e2e",
        "mvn -q test",
    ]
    assert all(c["expected_exit"] == 0 for c in cmds)
    assert cmds[0]["cwd"] == "/tmp/order"
    assert cmds[1]["cwd"] == "/tmp/order"
    assert cmds[2]["cwd"] == "/tmp/pay"


def test_parse_plan_commands_ignores_backticks_outside_section():
    from forge.runners.runners_verify import parse_plan_test_commands
    plan = (
        "# 自动化测试计划\n\n"
        "## 测试范围与环境\n\n"
        "（正文说明里到处有 `npm test`、`src/a.ts` 这类反引号片段）\n\n"
        "## 用例清单\n\n"
        "| 用例ID | 场景 |\n|---|---|\n| TC-1 | `pytest` 说明 |\n"
    )
    assert parse_plan_test_commands(plan) == []


def test_parse_plan_commands_respects_expected_exit_code():
    from forge.runners.runners_verify import parse_plan_test_commands
    plan = "## 自动化执行命令\n\n```\npytest tests/test_x.py  # 预期退出码 5\n```\n"
    cmds = parse_plan_test_commands(plan)
    assert cmds[0]["expected_exit"] == 5
    assert "# 预期退出码" not in cmds[0]["command"]


def test_plan_commands_executed_by_runner_with_cwd_matching(tmp_path):
    """计划给了命令 → 只按计划命令跑（不再叠加自动探测），cwd 命中仓库时就在仓库根执行。"""
    from conftest import make_orchestrator
    orch = make_orchestrator()
    order = tmp_path / "order-api"
    order.mkdir()
    pay = tmp_path / "pay-api"
    pay.mkdir()
    (order / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (pay / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    ran = []

    def _fake(cmd, cwd, timeout):
        ran.append((cmd, cwd))
        return 0, "ok", "", None

    orch._run_verify_cmd_sync = _fake
    res = orch._run_test_verification_sync(
        [{"name": "order-api", "local_path": str(order)},
         {"name": "pay-api", "local_path": str(pay)}],
        plan_commands=[{"command": "python3 -m pytest -q tests/test_order.py",
                        "expected_exit": 0, "cwd": str(order)}],
    )
    assert res["source"] == "plan"
    assert ran == [("python3 -m pytest -q tests/test_order.py", str(order))], (
        "cd 指向 order-api 的命令不应在 pay-api 重放")
    assert any(r.get("skipped") for r in res["per_repo"]), "未命中的仓库须显式说明跳过"


def test_parse_plan_commands_marks_dangerous_commands():
    """模型文本里的破坏性命令被标 blocked_reason，不静默进入执行。"""
    from forge.runners.runners_verify import parse_plan_test_commands
    plan = (
        "## 自动化执行命令\n\n"
        "```\n"
        "cd /tmp/order && rm -rf ./dist\n"
        "cd /tmp/pay && sudo pytest -q\n"
        "cd /tmp/order && git reset --hard HEAD\n"
        "cd /tmp/order && python3 -m pytest -q\n"
        "```\n"
    )
    cmds = parse_plan_test_commands(plan)
    assert len(cmds) == 4
    assert [c.get("blocked_reason") for c in cmds[:3]] == [
        "递归删除（rm -r）", "提权执行", "破坏性 git 写操作"]
    assert "blocked_reason" not in cmds[3]


def test_dangerous_command_is_blocked_before_execution(tmp_path):
    """被拦命令判「验不了」，绝不调用 shell 执行。"""
    from conftest import make_orchestrator
    orch = make_orchestrator()
    calls = []

    def _fake(cmd, cwd, timeout):
        calls.append(cmd)
        return 0, "ok", "", None

    orch._run_verify_cmd_sync = _fake
    res = orch._run_test_verification_sync(
        [{"name": "svc", "local_path": str(tmp_path)}],
        plan_commands=[{"command": "cd .. && rm -rf /tmp/x",
                        "expected_exit": 0, "cwd": None}],
    )
    assert calls == [], "危险命令不得进入 shell"
    row = res["per_repo"][0]
    assert row.get("blocked") is True and row.get("passed") is None
    assert row.get("inconclusive") is True
    assert "命令不在允许范围" in row.get("error", "")


# ---------------------------------------------------------------- P2：结构化用例计数

def test_parse_test_counts_from_pytest_summary():
    from forge.runners.runners_verify import parse_test_counts
    out = "......                                    [100%]\n= 12 passed, 2 skipped, 1 failed in 0.8s =\n"
    c = parse_test_counts(out)
    assert c == {"passed": 12, "failed": 1, "skipped": 2, "total": 15,
                 "source": "summary"}


def test_parse_test_counts_from_surefire_and_junit(tmp_path):
    from forge.runners.runners_verify import parse_test_counts
    c = parse_test_counts("Tests run: 20, Failures: 2, Errors: 1, Skipped: 1\n")
    assert c == {"passed": 16, "failed": 3, "skipped": 1, "total": 20,
                 "source": "surefire"}
    xml = tmp_path / "TEST-Order.xml"
    xml.write_text('<testsuite tests="10" failures="1" errors="0" skipped="2"/>',
                   encoding="utf-8")
    c2 = parse_test_counts("no summary here", "", str(tmp_path))
    assert c2 == {"passed": 7, "failed": 1, "skipped": 2, "total": 10,
                  "source": "junit_xml"}
    empty = tmp_path / "empty_repo"
    empty.mkdir()
    assert parse_test_counts("done", "", str(empty)) is None


def test_parse_test_counts_prunes_dependency_dirs(tmp_path):
    """JUnit XML 扫描必须剪掉 node_modules 等依赖目录（核检修正 2026-12-23）：
    依赖包里常带 TEST-*.xml 夹具，全量 rglob 既慢又会采到污染计数；
    surefire 报告在 target/ 下，不能被剪。"""
    from forge.runners.runners_verify import parse_test_counts
    dep = tmp_path / "node_modules" / "pkg"
    dep.mkdir(parents=True)
    (dep / "TEST-fake.xml").write_text(
        '<testsuite tests="99" failures="99" errors="0" skipped="0"/>', encoding="utf-8")
    real = tmp_path / "target" / "surefire-reports"
    real.mkdir(parents=True)
    (real / "TEST-Order.xml").write_text(
        '<testsuite tests="5" failures="1" errors="0" skipped="1"/>', encoding="utf-8")
    c = parse_test_counts("no summary", "", str(tmp_path))
    assert c == {"passed": 3, "failed": 1, "skipped": 1, "total": 5,
                 "source": "junit_xml"}, "只许采到 target 下的真实报告，99 条假夹具必须剪掉"


def test_objective_summary_includes_case_counts():
    rows = [dict(PASS_ROW, counts={"passed": 12, "failed": 0, "skipped": 2,
                                   "total": 14, "source": "summary"})]
    out = evaluate_verdict(_stage(), "## 执行结果\n\n通过率 100%。\n", test_check=_tc(rows))
    assert out["evidence"]["case_counts"] == {
        "passed": 12, "failed": 0, "skipped": 2, "total": 14,
        "sources": ["summary"],
    }


def test_defer_objective_verify_detects_plan_first_stage():
    """形态判据：首个引用 {test_evidence} 的子阶段非首个 → 推迟预跑。"""
    from forge.runners.runners_verify import defer_objective_verify_to_phase
    st_plan_first = {
        "objective_verify": True,
        "phases": [
            {"role": "a", "prompt": "写计划"},
            {"role": "b", "prompt": "报告 {test_evidence}"},
        ],
    }
    assert defer_objective_verify_to_phase(st_plan_first) is True

    st_evidence_first = {
        "objective_verify": True,
        "phases": [
            {"role": "a", "prompt": "报告 {test_evidence}"},
            {"role": "b", "prompt": "其它"},
        ],
    }
    assert defer_objective_verify_to_phase(st_evidence_first) is False

    assert defer_objective_verify_to_phase(
        {"objective_verify": False, "phases": [{"role": "a", "prompt": ""}]}) is False


# ---------------------------------------------------------------- 建议 5：人格无 10 条上限

def test_test_architect_persona_has_no_hard_case_cap():
    """人格不再写死「用例总数不超过 10 个」，改按 P0/P1 分级取舍。"""
    from forge.role_service import load_roles
    sp = load_roles(ROOT / "config" / "agents.yaml")["test_architect"]["system_prompt"]
    assert not re.search(r"不超过\s*10\s*个", sp), "仍残留 10 条用例硬上限"
    assert "P0" in sp and "P1" in sp, "应改为按 P0/P1 分级取舍"
    assert "不设固定用例条数上限" in sp


def test_test_architect_prompt_requires_automation_commands_section():
    """章节契约 automation_commands 的备选词必须出现在提示词里（成节要求）。"""
    # 提示词在 config/stage_content 下单独读（resolve_sdlc_config 只读 sdlc.yaml）
    prompt = (ROOT / "config" / "stage_content" / "test.test_architect.prompt.md").read_text(
        encoding="utf-8")
    assert "## 自动化执行命令" in prompt
    assert "预期退出码" in prompt
    stage = resolve_sdlc_config(ROOT / "config" / "sdlc.yaml")["stages"]["test"]
    secs = {s["id"]: s for s in stage["required_sections"]}
    assert "automation_commands" in secs
    assert "自动化执行命令" in secs["automation_commands"]["match"]
