"""executor_guard 模块单测：资源限额 + Seatbelt 沙箱 + 降级路径。

这些测试守护阶段 0 的两个安全底线：
1. 资源限额（RLIMIT_*）正确构造并在子进程生效；
2. Seatbelt 沙箱策略生成正确、包装命令正确、降级不阻断。
"""

from __future__ import annotations

import os
import platform

import pytest

from forge import executor_guard as eg


# ---------------------------------------------------------------------------
# 开关
# ---------------------------------------------------------------------------

def test_guard_default_off(monkeypatch):
    monkeypatch.delenv("FORGE_EXEC_GUARD", raising=False)
    monkeypatch.delenv("FORGE_EXEC_SANDBOX", raising=False)
    assert eg.guard_enabled() is False
    assert eg.sandbox_enabled() is False


def test_guard_env_on(monkeypatch):
    monkeypatch.setenv("FORGE_EXEC_GUARD", "1")
    monkeypatch.setenv("FORGE_EXEC_SANDBOX", "true")
    assert eg.guard_enabled() is True
    assert eg.sandbox_enabled() is True


# ---------------------------------------------------------------------------
# 资源限额
# ---------------------------------------------------------------------------

def test_build_rlimits_defaults():
    rl = eg.build_rlimits()
    assert rl["cpu"][0] == 1800
    assert rl["cpu"][1] >= rl["cpu"][0]
    assert rl["as"][0] == rl["as"][1] == 8 * 1024**3
    assert rl["fsize"][0] == rl["fsize"][1] == 512 * 1024**2
    assert rl["nproc"][0] == rl["nproc"][1] == 256


def test_build_rlimits_env_override(monkeypatch):
    monkeypatch.setenv("FORGE_EXEC_RLIMIT_CPU", "60")
    monkeypatch.setenv("FORGE_EXEC_RLIMIT_NPROC", "64")
    rl = eg.build_rlimits()
    assert rl["cpu"][0] == 60
    assert rl["nproc"][0] == 64


def test_build_rlimits_bad_env_falls_back(monkeypatch):
    monkeypatch.setenv("FORGE_EXEC_RLIMIT_CPU", "not-a-number")
    rl = eg.build_rlimits()
    assert rl["cpu"][0] == 1800  # 回退默认


def test_make_preexec_fn_applies_limits():
    """preexec_fn 在子进程内设置 rlimit，必须在子进程里验证（否则污染测试进程的 rlimit）。"""
    if platform.system() == "Windows":
        pytest.skip("resource 模块仅 POSIX")
    import resource
    import subprocess
    import sys

    # 在独立子进程里调用 preexec_fn 并读回 rlimit，避免污染 pytest 进程本身的限额
    code = (
        "import resource, sys\n"
        "sys.path.insert(0, {root!r})\n"
        "from forge import executor_guard as eg\n"
        "fn = eg.make_preexec_fn()\n"
        "fn()\n"
        "soft, _ = resource.getrlimit(resource.RLIMIT_NPROC)\n"
        "print('NPROC_SOFT=' + str(soft))\n"
    ).format(root=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert "NPROC_SOFT=256" in r.stdout


# ---------------------------------------------------------------------------
# Seatbelt 沙箱
# ---------------------------------------------------------------------------

def test_sandbox_exec_available_darwin_probe_ok(monkeypatch):
    """macOS 上探测成功（subprocess 返回 0）→ 可用。"""
    monkeypatch.setattr(platform, "system", lambda: "Darwin")
    monkeypatch.setattr(eg.os.path, "exists", lambda p: True)
    import subprocess as _sp
    monkeypatch.setattr(_sp, "run", lambda *a, **k: type("R", (), {"returncode": 0})())
    assert eg.sandbox_exec_available() is True


def test_sandbox_exec_available_darwin_probe_fails(monkeypatch):
    """macOS 15+ 上探测失败（sandbox_apply 被拒，rc=71）→ 不可用（关键环境事实）。"""
    monkeypatch.setattr(platform, "system", lambda: "Darwin")
    monkeypatch.setattr(eg.os.path, "exists", lambda p: True)
    import subprocess as _sp
    monkeypatch.setattr(_sp, "run", lambda *a, **k: type("R", (), {"returncode": 71})())
    assert eg.sandbox_exec_available() is False


def test_sandbox_exec_unavailable_non_darwin(monkeypatch):
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    assert eg.sandbox_exec_available() is False


def test_build_seatbelt_profile_contains_deny_and_allow():
    profile = eg.build_seatbelt_profile(["/tmp/ws"], allow_network=True)
    assert "(version 1)" in profile
    assert "(deny default)" in profile
    assert "(allow network*)" in profile
    assert '(allow file-write* (subpath "/tmp/ws"))' in profile


def test_build_seatbelt_profile_no_network_when_disabled():
    profile = eg.build_seatbelt_profile(["/tmp/ws"], allow_network=False)
    assert "(allow network*)" not in profile


def test_build_seatbelt_profile_dedup_write_dirs():
    profile = eg.build_seatbelt_profile(["/tmp/ws", "/tmp/ws", "/tmp/other"])
    # 去重后 /tmp/ws 作为 write 白名单恰好出现一次（read 里会再出现一次，那是「写需先读」的正确行为）
    assert profile.count('(allow file-write* (subpath "/tmp/ws"))') == 1
    assert profile.count('(allow file-write* (subpath "/tmp/other"))') == 1


def test_wrap_sandbox_command(tmp_path):
    profile_path = tmp_path / "p.sb"
    argv, tmp = eg.wrap_sandbox_command(["claude", "-p", "hi"], "(version 1)",
                                        profile_path=profile_path)
    assert argv[0] == eg.SANDBOX_EXEC_PATH
    assert argv[1] == "-f"
    assert argv[2] == str(profile_path)
    assert argv[3] == "--"
    assert argv[4:] == ["claude", "-p", "hi"]
    assert tmp is None  # 显式传了 profile_path 时不创建临时文件
    assert profile_path.exists()


def test_wrap_sandbox_command_creates_temp(tmp_path, monkeypatch):
    import tempfile as _tf
    monkeypatch.setattr(_tf, "mkstemp", lambda prefix, suffix: (3, str(tmp_path / "auto.sb")))
    argv, tmp = eg.wrap_sandbox_command(["claude"], "(version 1)")
    assert argv[0] == eg.SANDBOX_EXEC_PATH
    assert tmp is not None and str(tmp).endswith("auto.sb")


def test_is_writable_sandbox_dir(tmp_path):
    assert eg.is_writable_sandbox_dir(str(tmp_path)) is True
    assert eg.is_writable_sandbox_dir(str(tmp_path / "nope")) is False


# ---------------------------------------------------------------------------
# build_guard_kwargs 单一入口：降级不阻断
# ---------------------------------------------------------------------------

def test_build_guard_kwargs_default_off(monkeypatch):
    monkeypatch.delenv("FORGE_EXEC_GUARD", raising=False)
    monkeypatch.delenv("FORGE_EXEC_SANDBOX", raising=False)
    kw = eg.build_guard_kwargs(["claude", "-p", "hi"], "/tmp/ws")
    assert kw["argv"] == ["claude", "-p", "hi"]
    assert kw["preexec_fn"] is None
    assert kw["_guard_profile_path"] is None


def test_build_guard_kwargs_guard_only(monkeypatch):
    monkeypatch.setenv("FORGE_EXEC_GUARD", "1")
    monkeypatch.delenv("FORGE_EXEC_SANDBOX", raising=False)
    kw = eg.build_guard_kwargs(["claude"], "/tmp/ws")
    assert kw["argv"] == ["claude"]
    assert kw["preexec_fn"] is not None
    assert kw["_guard_profile_path"] is None


def test_build_guard_kwargs_sandbox_unavailable_degrades(monkeypatch):
    """非 macOS 或 sandbox-exec 缺失时，即便开了开关也降级为仅限额/无沙箱，不 raise。"""
    monkeypatch.setenv("FORGE_EXEC_SANDBOX", "1")
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    kw = eg.build_guard_kwargs(["claude"], "/tmp/ws")
    assert kw["argv"] == ["claude"]  # 未包装 sandbox-exec
    assert kw["_guard_profile_path"] is None


def test_build_guard_kwargs_sandbox_probe_fails_degrades(monkeypatch):
    """macOS 15+ 上 sandbox-exec 探测失败（sandbox_apply 被拒）时也降级，不 raise。

    这是真实环境（macOS 27）会发生的关键路径：开关开了，但 Seatbelt 不可用，
    必须静默回退到「仅资源限额」，不能把构建搞挂。
    """
    monkeypatch.setenv("FORGE_EXEC_SANDBOX", "1")
    monkeypatch.setattr(platform, "system", lambda: "Darwin")
    monkeypatch.setattr(eg.os.path, "exists", lambda p: True)
    import subprocess as _sp
    monkeypatch.setattr(_sp, "run", lambda *a, **k: type("R", (), {"returncode": 71})())
    kw = eg.build_guard_kwargs(["claude"], "/tmp/ws")
    assert kw["argv"] == ["claude"]  # 未包装 sandbox-exec，直跑
    assert kw["_guard_profile_path"] is None
