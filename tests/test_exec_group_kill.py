"""执行器进程组回收 + 门禁阻塞项上限。

对应两个「已自建但不等价」的落差（见 docs/equivalent-gap-review-2026-11-28.md）：

1. **只杀直接子进程**：CLI 执行器会 fork 出 bash / git / node 干活，SIGKILL 不传播，
   孙进程被 init 收养继续写工作区、继续烧 token。LoopForge 用
   `SysProcAttr.Setpgid + Kill(-pid)`（`internal/procwatch/group_unix.go:13`）解决。
2. **阻塞项无上限**：执行面自由拼装 blockers，跑飞一次能写上千条（LoopForge
   gatemcp 的 findings `maxItems: 50`）。
"""

import asyncio
import os
import signal
import sys

import pytest

from forge.agent_result import MAX_GATE_BLOCKERS, cap_blockers
from forge.runners import _escalate_kill, _terminate_exec
from forge.runners import common as runner_common


class FakeProc:
    """最小 Process 替身：只保留信号路径需要的 returncode / pid。"""

    def __init__(self, pid=4321, returncode=None):
        self.pid = pid
        self.returncode = returncode
        self.terminated = False
        self.killed = False

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True


@pytest.fixture
def group_calls(monkeypatch):
    """记录 killpg 调用，不真的发信号。"""
    calls = []

    def fake_killpg(pgid, sig):
        calls.append((pgid, sig))

    monkeypatch.setattr(runner_common.os, "killpg", fake_killpg, raising=False)
    monkeypatch.setattr(runner_common, "EXEC_SESSION_ISOLATED", True, raising=False)
    return calls


# ---------------------------------------------------------------------------
# 进程组
# ---------------------------------------------------------------------------

def test_escalate_kill_hits_whole_group(group_calls):
    """父进程还活着 → 整组 SIGKILL，而不是只杀它一个。"""
    proc = FakeProc(pid=999)
    _escalate_kill(proc)
    assert group_calls == [(999, signal.SIGKILL)]
    assert proc.killed is False, "组信号成功时不该再走单进程 kill"


def test_escalate_kill_skips_group_when_parent_exited(group_calls):
    """父进程已退出 → 不按组发信号。

    `proc.pid` 同时是 pgid，父进程退出后这个号可能已被内核复用给别的进程组，
    此时 killpg 会误杀无关进程。宁可留孤儿也不制造误杀。
    """
    proc = FakeProc(pid=999, returncode=-9)
    _escalate_kill(proc)
    assert group_calls == []
    assert proc.killed is False


def test_escalate_kill_falls_back_to_single_process(group_calls, monkeypatch):
    """组已空（ProcessLookupError）→ 回退单进程 kill，别把收尾卡死。"""
    def gone(pgid, sig):
        raise ProcessLookupError

    monkeypatch.setattr(runner_common.os, "killpg", gone, raising=False)
    proc = FakeProc(pid=999)
    _escalate_kill(proc)
    assert proc.killed is True


def test_terminate_exec_signals_group(group_calls):
    proc = FakeProc(pid=777)
    _terminate_exec(proc)
    assert group_calls == [(777, signal.SIGTERM)]
    assert proc.terminated is False


def test_no_killpg_platform_degrades(monkeypatch):
    """非 POSIX（无 os.killpg）→ 一律回退单进程，不能抛 AttributeError。"""
    monkeypatch.setattr(runner_common, "EXEC_SESSION_ISOLATED", False, raising=False)
    proc = FakeProc(pid=555)
    _terminate_exec(proc)
    _escalate_kill(proc)
    assert proc.terminated is True
    assert proc.killed is True


@pytest.mark.skipif(not hasattr(os, "killpg"), reason="需要 POSIX 进程组")
def test_grandchild_dies_with_group():
    """真实子进程验证：整组终止时孙进程一并消失（单进程 kill 时它活着）。

    孙进程 pid 走 **stdout 管道**回传，不落临时文件。原因：本机沙箱拦子进程写文件
    （`sitecustomize` 的 open 钩子），标记文件永远建不出来，测试会以一个看起来像产品
    缺陷的 `FileNotFoundError` 失败，把「环境不允许」误报成「进程组回收坏了」。
    管道没有这个问题，也省掉一次磁盘往返与轮询等待。
    """

    async def scenario() -> bool:
        proc = await asyncio.create_subprocess_exec(
            "/bin/sh", "-c", "sh -c 'echo $$; sleep 60' & sleep 60",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            start_new_session=True)
        try:
            line = await asyncio.wait_for(proc.stdout.readline(), timeout=5)
        except asyncio.TimeoutError:
            _escalate_kill(proc)
            await proc.wait()
            pytest.fail("孙进程未回传 pid：要么没起来，要么 stdout 被吞")
        gpid = int((line or b"").decode().strip() or 0)
        assert gpid > 0, f"孙进程 pid 解析失败：{line!r}"
        # 走生产路径（不是直接 killpg），否则测的只是 OS 语义
        _escalate_kill(proc)
        await proc.wait()
        for _ in range(100):
            try:
                os.kill(gpid, 0)
            except ProcessLookupError:
                return True
            await asyncio.sleep(0.02)
        try:
            os.kill(gpid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        return False

    assert asyncio.run(scenario()) is True, "孙进程未随进程组一起终止"


# ---------------------------------------------------------------------------
# 阻塞项上限
# ---------------------------------------------------------------------------

def test_blockers_under_limit_untouched():
    rows = [{"text": f"问题 {i}"} for i in range(3)]
    assert cap_blockers(rows) == rows


def test_blockers_over_limit_keeps_tail_note():
    rows = [{"text": f"问题 {i}"} for i in range(MAX_GATE_BLOCKERS + 12)]
    out = cap_blockers(rows)
    assert len(out) == MAX_GATE_BLOCKERS + 1
    assert out[:MAX_GATE_BLOCKERS] == rows[:MAX_GATE_BLOCKERS]
    tail = out[-1]
    assert tail["truncated"] is True
    # 数字必须如实：少报等于编数
    assert "12" in tail["text"]


def test_blockers_keeps_non_dict_items():
    rows = ["纯字符串阻塞项"] + [{"text": "x"} for _ in range(MAX_GATE_BLOCKERS)]
    out = cap_blockers(rows)
    assert out[0] == "纯字符串阻塞项"
    assert out[-1]["truncated"] is True


def test_blockers_empty_is_empty_list():
    assert cap_blockers(None) == []
