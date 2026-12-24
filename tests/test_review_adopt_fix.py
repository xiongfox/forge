"""
A2 回归门禁：采纳修复链路（StageReviewMixin.run_finding_fix + review.py 的 SSE 包装）。

锁定两类历史缺陷不得回归：
1. run_finding_fix 不得再引用从未定义的 `_run_claude_code_stream`
   （原 bug：调用即抛 AttributeError，被 except 吞成失败，且 SSE 无条件补 done）。
2. 流经 run_finding_fix 的错误事件必须同时带 `error` 与 `text`；
   成功路径必须产出 `type=done` 且不得出现 `type=error`，且必须真正调用 `_run_shell_stream`。

因 StageReviewMixin.__init__ 由主类注入 self.state / self.llm，此处用 __new__ 绕过，
注入内存桩（与 conftest 的编排器桩同思路）。
"""

import asyncio
import time
import types
from pathlib import Path

import pytest

from forge.stage_review import StageReviewMixin

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "forge" / "stage_review.py"


def _make_mixin(*, bindings, provider, overrides=None):
    m = StageReviewMixin.__new__(StageReviewMixin)

    class FakeDB:
        def __init__(self, binds):
            self._binds = binds

        async def list_codebase_bindings(self, requirement_id):
            return list(self._binds)

        async def patch_review_finding(self, *a, **k):
            return None

    class FakeLLM:
        def __init__(self, prov):
            self._prov = prov

        def get_provider(self, name):
            return self._prov

    m.state = types.SimpleNamespace(forge_db=FakeDB(bindings))
    m.llm = FakeLLM(provider)
    for k, v in (overrides or {}).items():
        setattr(m, k, v)
    return m


def _existing_dir():
    # 任一真实存在的目录，作为可用的本地代码库路径
    return str(Path("/tmp").expanduser())


# ---------- 1. 静态守卫：不得再出现未定义方法引用 ----------

def test_no_undefined_run_claude_code_stream_reference():
    text = SRC.read_text(encoding="utf-8")
    assert "_run_claude_code_stream" not in text, (
        "run_finding_fix 不得再引用未定义的 _run_claude_code_stream，"
        "必须改用既有 _run_shell_stream"
    )


# ---------- 2. 错误路径：未绑定代码库 / 无 claude_cli 供应商 ----------

async def test_no_codebase_yields_shaped_error_event():
    m = _make_mixin(bindings=[], provider={"type": "claude_cli", "default_model": "x"})
    events = [e async for e in m.run_finding_fix("r1", {"id": "f1", "file": ""})]
    assert len(events) == 1, f"无代码库应只产出一个错误事件，实际：{events}"
    ev = events[0]
    assert ev.get("type") == "error"
    assert ev.get("error"), "错误事件必须带 error 字段（前端主判定用）"
    assert ev.get("text"), "错误事件必须带 text 字段（日志展示用）"


async def test_no_claude_cli_yields_shaped_error_event():
    m = _make_mixin(
        bindings=[{"local_path": _existing_dir()}],
        provider=None,  # 未配置 claude_cli 供应商
    )
    events = [e async for e in m.run_finding_fix("r1", {"id": "f1", "file": ""})]
    assert events[0].get("type") == "error"
    assert events[0].get("error")
    assert events[0].get("text")


# ---------- 3. 成功路径：产出 done 且不得出现 error（含 _run_shell_stream 真实调用） ----------

async def test_success_path_emits_done_and_no_error():
    shell_calls = []

    async def fake_shell_stream(*args, **kwargs):
        shell_calls.append((args, kwargs))
        yield "progress line"

    overrides = {
        "_build_unified_workspace": lambda *a, **k: (_existing_dir(), {}),
        "_inject_build_skills": lambda *a, **k: None,
        "_finding_fix_prompt": lambda *a, **k: "fix prompt",
        "_run_shell_stream": fake_shell_stream,
        "_capture_scope_diff": lambda *a, **k: {
            "diff": "", "changed_files": [], "extra_files": [], "scope_ok": True,
        },
        # 夹具用假路径 /tmp/x.py，隔离事实校验（校验本身见下方专测）
        "_verify_finding_ref": lambda *a, **k: (True, ""),
        "_cleanup_workspace": lambda *a, **k: None,
    }
    m = _make_mixin(
        bindings=[{"local_path": _existing_dir()}],
        provider={"type": "claude_cli", "default_model": "x"},
        overrides=overrides,
    )
    events = [e async for e in m.run_finding_fix("r1", {"id": "f1", "file": "/tmp/x.py"})]
    types = [e.get("type") for e in events]
    assert "done" in types, f"成功路径应产出 done 事件，实际：{types}"
    assert "error" not in types, f"成功路径不得出现 error 事件，实际：{events}"
    assert shell_calls, "成功路径必须真正调用 _run_shell_stream 执行修复"


# ---------- 4. 回归：diff 捕获不得阻塞事件循环（硬约束：异步禁直调同步子进程） ----------

async def test_capture_runs_in_thread_not_event_loop():
    """capture_scope_diff 内部串行跑多条 git 子进程（单条 timeout 可达 120s）。

    历史缺陷（2026-12-05 审查）：run_finding_fix 直调同步 capture，事件循环被
    阻塞期间同进程所有 SSE 流 / HTTP 请求停摆。本测试用「并发看门狗」锁行为：
    capture 模拟阻塞 0.3s，看门狗 0.05s 后必须能被事件循环调度——若 capture
    被直调阻塞了循环，watchdog_ticked 会排在 capture_done 之后（回归即失败）。
    """
    order: list = []

    def slow_capture(*a, **k):
        time.sleep(0.3)
        order.append("capture_done")
        return {"diff": "", "changed_files": [], "extra_files": [], "scope_ok": True}

    async def fake_shell_stream(*args, **kwargs):
        yield "progress"

    async def watchdog():
        await asyncio.sleep(0.05)
        order.append("watchdog_ticked")

    overrides = {
        "_build_unified_workspace": lambda *a, **k: (_existing_dir(), {}),
        "_inject_build_skills": lambda *a, **k: None,
        "_finding_fix_prompt": lambda *a, **k: "fix prompt",
        "_run_shell_stream": fake_shell_stream,
        "_capture_scope_diff": slow_capture,
        "_verify_finding_ref": lambda *a, **k: (True, ""),
        "_cleanup_workspace": lambda *a, **k: None,
    }
    m = _make_mixin(
        bindings=[{"local_path": _existing_dir()}],
        provider={"type": "claude_cli", "default_model": "x"},
        overrides=overrides,
    )

    async def run_fix():
        async for _ev in m.run_finding_fix("r1", {"id": "f1", "file": "/tmp/x.py"}):
            pass

    await asyncio.gather(run_fix(), watchdog())
    assert "watchdog_ticked" in order and "capture_done" in order, order
    assert order.index("watchdog_ticked") < order.index("capture_done"), (
        f"capture 阻塞了事件循环（实际顺序：{order}）——"
        "run_finding_fix 必须用 asyncio.to_thread 调 capture"
    )


# ---------- 5. 回归：修复前基线差集 + 中文路径（P1-1） ----------

def test_capture_scope_diff_excludes_preexisting_changes_and_handles_cjk(tmp_path):
    """Build 遗留的未提交改动不算修复越界，中文路径不得被 git 转义。"""
    import subprocess
    from forge.review_service import ReviewService

    repo = tmp_path / "订单系统"
    repo.mkdir()

    def git(*args):
        subprocess.run(["git", "-C", str(repo), "-c", "core.quotepath=false", *args],
                       check=True, capture_output=True)

    git("init", "-q")
    git("config", "user.email", "t@example.com")
    git("config", "user.name", "T")
    (repo / "基线改动.py").write_text("old baseline\n", encoding="utf-8")
    (repo / "目标.py").write_text("old target\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-qm", "init")

    # Build 阶段遗留的未提交改动（修复前就存在）
    (repo / "基线改动.py").write_text("pre-existing change\n", encoding="utf-8")
    mapping = {"repo": str(repo)}
    baseline = ReviewService.snapshot_scope_baseline(mapping)
    assert any("基线改动.py" in n for n in baseline[str(repo)])

    # 仅修改发现涉及的目标文件
    (repo / "目标.py").write_text("fixed target\n", encoding="utf-8")
    scope = ReviewService.capture_scope_diff(
        mapping, str(repo / "目标.py"), baseline)
    assert scope["scope_ok"] is True, scope
    assert scope["extra_files"] == []
    assert len(scope["changed_files"]) == 1 and "目标.py" in scope["changed_files"][0]
    assert "fixed target" in scope["diff"]

    # 若再越界改了别的文件，必须检出
    (repo / "越界.py").write_text("oops\n", encoding="utf-8")
    scope2 = ReviewService.capture_scope_diff(
        mapping, str(repo / "目标.py"), baseline)
    assert scope2["scope_ok"] is False
    assert any("越界.py" in f for f in scope2["extra_files"])


# ---------- 6. 回归：评审发现 file/line 事实校验与拒绝自动修复（P1-2） ----------

def test_verify_finding_ref_and_refuse_fix(tmp_path):
    """编造路径 / 越界行号被标 unverified，且 run_finding_fix 拒绝启动修复。"""
    import asyncio
    from forge.review_service import ReviewService

    repo = tmp_path / "svc"
    repo.mkdir()
    target = repo / "app.py"
    target.write_text("a = 1\nb = 2\n", encoding="utf-8")
    binds = [{"local_path": str(repo)}]

    ok, reason = ReviewService.verify_finding_ref(
        {"file": str(target), "line": "2"}, binds)
    assert ok is True and reason == ""
    # 仓库外的绝对路径（真实存在）也必须拒绝：否则「只改这一个文件」的范围约束
    # 会变成对任意系统文件的精确修复入口（核检修正 2026-12-23）
    outside = tmp_path / "outside.py"
    outside.write_text("x = 1\n", encoding="utf-8")
    ok, reason = ReviewService.verify_finding_ref(
        {"file": str(outside), "line": "1"}, binds)
    assert ok is False and "不存在" in reason
    ok, reason = ReviewService.verify_finding_ref(
        {"file": "src/not_exist.py", "line": "999"}, binds)
    assert ok is False and "不存在" in reason
    ok, reason = ReviewService.verify_finding_ref(
        {"file": "app.py", "line": "999"}, binds)
    assert ok is False and "行号" in reason
    ok, reason = ReviewService.verify_finding_ref({"file": "", "line": ""}, binds)
    assert ok is False and "未指明" in reason

    verified = ReviewService.verify_findings([
        {"id": "1", "file": "app.py", "line": "1"},
        {"id": "2", "file": "src/ghost.py", "line": "999"},
    ], binds)
    assert verified[0]["unverified"] is False
    assert verified[1]["unverified"] is True and verified[1]["unverified_reason"]

    class _DB:
        async def list_codebase_bindings(self, requirement_id):
            return binds

    svc = ReviewService(db=_DB())

    async def _run():
        return [e async for e in svc.run_finding_fix(
            "r1", {"id": "2", "file": "src/ghost.py", "line": "999"})]

    events = asyncio.run(_run())
    assert any(e.get("type") == "error" and "未通过代码事实校验" in e.get("error", "")
               for e in events), events
    assert not any(e.get("type") in ("diff", "done") for e in events)


# ---------- 7. 回归：缓存命中的历史发现也要补做事实校验（核检修正 2026-12-23） ----------

def test_findings_endpoint_backfills_unverified_on_cache_hit(tmp_path, monkeypatch):
    """content_hash 命中缓存、但发现是「事实校验上线前 / 执行节点回写」的未标注版本时，
    GET findings 必须读侧补判一次并回写，否则假路径发现的前端按钮仍可点击。"""
    import hashlib
    from forge.api import review as review_mod

    rid = "requirements:t-backfill"
    repo = tmp_path / "svc"
    repo.mkdir()
    (repo / "app.py").write_text("a = 1\nb = 2\n", encoding="utf-8")
    content = "# 评审报告\n\n## 静态审查\n问题：app.py:999 越界\n"
    h = hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]

    saved = {}

    class _DB:
        async def get_review_findings(self, req_id):
            # 缓存命中：同 hash，但发现没有 unverified 字段（历史 / 节点回写）
            return {"content_hash": h,
                    "findings": [{"id": "1", "file": "app.py", "line": "1"},
                                 {"id": "2", "file": "ghost.py", "line": "9"}]}

        async def list_codebase_bindings(self, req_id):
            return [{"local_path": str(repo)}]

        async def save_review_findings(self, req_id, ch, findings):
            saved["findings"] = findings
            saved["content_hash"] = ch
            return {"content_hash": ch, "findings": findings}

    class _State:
        forge_db = _DB()

        async def get_state(self, req_id, sid, cb=None):
            return {"draft_content": content}

    class _Orc:
        async def extract_static_findings(self, c):  # 缓存命中路径不该重抽取
            raise AssertionError("缓存命中路径不该重抽取")

    monkeypatch.setattr(review_mod, "state", _State())
    monkeypatch.setattr(review_mod, "orchestrator", _Orc())

    out = asyncio.run(review_mod.review_findings(rid))
    assert out["ok"] is True
    by_id = {f["id"]: f for f in out["findings"]}
    assert by_id["1"]["unverified"] is False      # 真实文件 + 行号合法
    assert by_id["2"]["unverified"] is True        # 仓库里没有 ghost.py
    assert by_id["2"]["unverified_reason"]
    # 回写发生（否则下次进来还是没标记），且回写的 hash 与原缓存一致
    assert saved.get("content_hash") == h
    assert any(f.get("unverified") for f in saved.get("findings", []))
