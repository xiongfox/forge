"""执行器优化第三批（A2 / B2 / C3）单测锁。

A2 · prompt cache 命中率：result 事件抽取 cache token → _acc_usage 累加 → 落库派生 cache_hit_rate。
B2 · kill 升级 + env 白名单：子进程环境白名单（不泄漏父环境）；取消/超时先 SIGTERM 再升级 SIGKILL。
C3 · CLI multi_doc per-phase 隔离：每个子阶段独立 scratch 目录（带 stage/role/codebase 维度）。
"""

import os
import asyncio
import tempfile
from pathlib import Path

import pytest

from forge import stage_runners as sr
from forge.runners import common as runners_common
from forge.stage_constants import _acc_usage


# ----------------------------- A2 -----------------------------

def _result_event(usage, cost_usd=None):
    p = {"type": "result", "result": "hello", "usage": usage}
    if cost_usd is not None:
        p["total_cost_usd"] = cost_usd
    return p


def test_parse_claude_result_extracts_cache_tokens():
    usage = {
        "input_tokens": 100,
        "output_tokens": 20,
        "cache_read_input_tokens": 60,
        "cache_creation_input_tokens": 30,
    }
    events = sr._parse_claude_result(_result_event(usage), doc_mode=True)
    usage_ev = [e for e in events if isinstance(e, dict) and e.get("type") == "usage"][0]
    assert usage_ev["prompt_tokens"] == 100
    assert usage_ev["completion_tokens"] == 20
    assert usage_ev["cache_read_tokens"] == 60
    assert usage_ev["cache_creation_tokens"] == 30


def test_parse_claude_result_no_cache_when_absent():
    events = sr._parse_claude_result(_result_event({"input_tokens": 10, "output_tokens": 5}), doc_mode=True)
    usage_ev = [e for e in events if isinstance(e, dict) and e.get("type") == "usage"][0]
    assert "cache_read_tokens" not in usage_ev
    assert "cache_creation_tokens" not in usage_ev


def test_acc_usage_accumulates_cache_tokens():
    acc = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
           "cost_usd": 0.0, "cache_read_tokens": 0, "cache_creation_tokens": 0}
    ev1 = {"type": "usage", "prompt_tokens": 100, "completion_tokens": 20,
           "cache_read_tokens": 60, "cache_creation_tokens": 30}
    ev2 = {"type": "usage", "prompt_tokens": 50, "completion_tokens": 10,
           "cache_read_tokens": 40, "cache_creation_tokens": 0}
    _acc_usage(acc, ev1)
    _acc_usage(acc, ev2)
    assert acc["prompt_tokens"] == 150
    assert acc["cache_read_tokens"] == 100
    assert acc["cache_creation_tokens"] == 30


# ----------------------------- B2 -----------------------------

def test_build_cli_env_uses_whitelist(monkeypatch):
    # 父环境里塞一个「密钥」与一个外部代理，验证子进程环境不继承它们。
    monkeypatch.setenv("FORGE_SECRET_LEAK_TEST", "should-not-leak")
    monkeypatch.setenv("HTTP_PROXY", "http://evil.proxy:8080")
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("HOME", "/home/tester")

    env = sr._build_cli_env("claude", "http://127.0.0.1:4000", "chat",
                            "chat", "local-key")

    assert "FORGE_SECRET_LEAK_TEST" not in env
    assert "HTTP_PROXY" not in env
    # 白名单基础变量应继承
    assert env["PATH"] == "/usr/bin:/bin"
    assert env["HOME"] == "/home/tester"
    # 显式注入的代理变量必须存在
    assert env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:4000"
    assert env["ANTHROPIC_API_KEY"] == "local-key"
    assert env["ANTHROPIC_MODEL"] == "chat"
    assert env["DISABLE_TELEMETRY"] == "1"


def test_build_cli_env_excludes_proxy_even_if_present(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://corp:3128")
    env = sr._build_cli_env("claude", "http://127.0.0.1:4000", "chat", "chat", "k")
    assert "HTTPS_PROXY" not in env


def test_exec_proxy_explicit_url(monkeypatch):
    """FORGE_EXEC_PROXY=<url>：六种形态全注入，且 no_proxy 必须覆盖本地主机。"""
    monkeypatch.delenv("FORGE_EXEC_PROXY", raising=False)
    monkeypatch.setenv("FORGE_EXEC_PROXY", "http://corp-gw:3128")
    env = sr._build_cli_env("claude", "http://127.0.0.1:4000", "chat", "chat", "k")
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
              "http_proxy", "https_proxy", "all_proxy"):
        assert env[k] == "http://corp-gw:3128"
    for k in ("NO_PROXY", "no_proxy"):
        assert "127.0.0.1" in env[k] and "localhost" in env[k]


def test_exec_proxy_inherit_keeps_local_direct(monkeypatch):
    """FORGE_EXEC_PROXY=inherit：透传父进程代理，但父进程的 no_proxy 例外要保留，
    且本地主机名单（LiteLLM 直连）必须补齐。"""
    monkeypatch.setenv("FORGE_EXEC_PROXY", "inherit")
    monkeypatch.setenv("HTTP_PROXY", "http://corp-gw:3128")
    monkeypatch.setenv("HTTPS_PROXY", "http://corp-gw:3128")
    monkeypatch.setenv("no_proxy", "internal.corp,10.0.0.0/8")
    env = sr._build_cli_env("claude", "http://127.0.0.1:4000", "chat", "chat", "k")
    assert env["HTTPS_PROXY"] == "http://corp-gw:3128"
    assert "internal.corp" in env["no_proxy"] and "10.0.0.0/8" in env["no_proxy"]
    assert "127.0.0.1" in env["NO_PROXY"]


def test_exec_proxy_inherit_without_parent_proxy_falls_back_direct(monkeypatch):
    """父进程没有任何代理变量时 inherit 不注入假代理，保持直连。"""
    monkeypatch.setenv("FORGE_EXEC_PROXY", "inherit")
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
              "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(k, raising=False)
    env = sr._build_cli_env("claude", "http://127.0.0.1:4000", "chat", "chat", "k")
    assert "HTTPS_PROXY" not in env and "HTTP_PROXY" not in env


def test_escalate_kill_force_kills_ignored_sigterm():
    class FakeProc:
        def __init__(self):
            self.returncode = None
            self.killed = False
        def kill(self):
            self.killed = True

    proc = FakeProc()
    sr._escalate_kill(proc)
    assert proc.killed is True
    assert proc.returncode is None


def test_escalate_kill_noop_when_exited():
    class FakeProc:
        def __init__(self):
            self.returncode = 0
            self.killed = False
        def kill(self):
            self.killed = True
    proc = FakeProc()
    sr._escalate_kill(proc)
    assert proc.killed is False


def test_request_executor_cancel_escalates_to_sigkill():
    """取消接口应先 SIGTERM，并在宽限后升级为 SIGKILL（B2 kill 升级）。"""
    saved = runners_common.KILL_GRACE_SECONDS
    # 拆分后常量的唯一持有者是 `forge.runners.common`（兼容层 `stage_runners` 只是快照导出：
    # `from .runners import *` 对不可变标量是值拷贝，改副本不会影响消费方）。
    # 故必须在持有者上 patch，才能影响 request_executor_cancel 的宽限计时。
    runners_common.KILL_GRACE_SECONDS = 0.01  # 缩短宽限，避免测试耗时
    try:
        class FakeProc:
            def __init__(self):
                self.returncode = None
                self.terminated = False
                self.killed = False
            def terminate(self):
                self.terminated = True
            def kill(self):
                self.killed = True

        proc = FakeProc()
        key = ("req_x", "build", "cb1")
        sr._EXEC_PROCS[key] = proc
        ok = sr.request_executor_cancel("req_x", "build", "cb1")
        assert ok is True
        assert proc.terminated is True  # 立即 SIGTERM
        # 宽限后 Timer 触发升级 SIGKILL
        import time
        time.sleep(0.2)
        assert proc.killed is True
    finally:
        runners_common.KILL_GRACE_SECONDS = saved
        sr._EXEC_PROCS.pop(key, None)
        sr._EXEC_CANCEL.pop(key, None)


# ----------------------------- C3 -----------------------------

def test_phase_scratch_dir_isolation_and_naming():
    d1 = sr._phase_scratch_dir("design", "static_review", "cb_a")
    d2 = sr._phase_scratch_dir("design", "logic_review", "cb_a")
    d3 = sr._phase_scratch_dir("design", "static_review", "cb_b")
    # 不同子阶段 / 不同代码库 → 独立目录（per-phase 隔离）
    assert d1 != d2
    assert d1 != d3
    assert d2 != d3
    # 命名带可追溯维度
    assert "design" in d1 and "static_review" in d1 and "cb_a" in d1
    assert "logic_review" in d2
    assert "cb_b" in d3
    # 确实是真实创建的临时目录
    assert Path(d1).is_dir()
    assert Path(d2).is_dir()
    assert Path(d3).is_dir()
    # 清理
    for d in (d1, d2, d3):
        import shutil
        shutil.rmtree(d, ignore_errors=True)


def test_phase_scratch_dir_safe_for_special_chars():
    # codebase_id 含路径分隔符等非法字符时仍安全（被正则替换为下划线）
    d = sr._phase_scratch_dir("stage/x", "role:y", "cb/../z")
    assert "/" not in os.path.basename(d)
    import shutil
    shutil.rmtree(d, ignore_errors=True)
