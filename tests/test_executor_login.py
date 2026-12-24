"""执行器本机登录态：识别、引导、探测、门禁与运行期拦截。

背景（2026-12-17 实测）：codebuddy 的免费模型只在 CLI 自己账号下可用，登录必须在
用户本机终端 `codebuddy` → `/login`（headless 无法弹登录界面）。未登录时 `-p`
**退出码仍是 0**，报错只在 stderr / JSON 事件里——若不显式识别，forge 会把
「Authentication required...」当正文落草稿，或只在跑完后给一个 parse_miss。

本组用 stub CLI 锁住四层行为（同一份判据源 executor_login）：
  1. 识别判据：只认 CLI 明确的登录提示 / 哨兵模型响应，不把泛化 401 当未登录；
  2. API 探测：`list_executor_models` 带出 `auth`（未登录 False + 引导步骤）；
  3. 门禁：native 执行器未登录 → `executor_login_required` 拦截，不给失败率计一次失败；
  4. 运行期兜底：流式事件里发现未登录 → 不判 parse_miss、报错不进正文，
     yield fatal `upstream_error` + 登录引导（login_required=True）。
"""

import asyncio
import json
import stat

import pytest

from forge.cli_executors import get_executor
from forge.executor_login import (
    login_guidance,
    looks_like_authenticated_probe,
    looks_like_login_error,
)
from forge.executor_models import (
    invalidate_cache,
    list_executor_models,
    probe_executor_login,
)
from forge.runners.runners_shell import RunnersShellMixin
from forge.stage_gates import GateContext, _executor_login

_NOT_LOGGED = "Authentication required. Please use /login command to sign in to your account"
_LOGGED_BAD_MODEL = (
    "400 model [__probe__] service info not found (req-1)\n"
    "Currently supported models for your account:\n  - hy4flash-free\n"
)


def _write_stub(tmp_path, name: str, body: str) -> str:
    p = tmp_path / name
    p.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
    p.chmod(p.stat().st_mode | stat.S_IEXEC)
    return str(p)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    """隔离本机 executors.yaml 与探测缓存（同 test_executor_models）。"""
    invalidate_cache()
    monkeypatch.setattr(
        "forge.cli_executors._load_overrides",
        lambda: {"codebuddy": {"use_gateway": False}},
    )
    yield
    invalidate_cache()


def _probe_stub(tmp_path, name: str, *, stdout: str = "", stderr: str = "") -> str:
    """任意 argv 都输出同一内容的 stub（足够覆盖 --help 与哨兵 -p 探测）。"""
    body = "import sys\n"
    if stdout:
        body += f"sys.stdout.write({stdout!r})\n"
    if stderr:
        body += f"sys.stderr.write({stderr!r})\n"
    return _write_stub(tmp_path, name, body)


def _drain_events(coro) -> list:
    async def _run():
        return [chunk async for chunk in coro]
    return asyncio.run(_run())


# ===========================================================================
# 1. 判据与文案
# ===========================================================================

def test_login_markers_are_narrow():
    assert looks_like_login_error(_NOT_LOGGED)
    assert looks_like_login_error("Not logged in, run login first")
    # 泛化鉴权失败（代理 401 / 上游 token 报错）不是「CLI 未登录」，不得误报
    assert not looks_like_login_error("401 Unauthorized: invalid api key")
    assert not looks_like_login_error("upstream token expired")
    assert looks_like_authenticated_probe(_LOGGED_BAD_MODEL)
    assert not looks_like_authenticated_probe(_NOT_LOGGED)


def test_login_guidance_gives_actionable_steps():
    g = login_guidance("codebuddy", "CodeBuddy CLI", command="codebuddy")
    assert g["command"] == "codebuddy"
    assert "/login" in g["hint"] and "codebuddy" in g["hint"]
    steps = g["steps"]
    assert len(steps) == 3
    assert "codebuddy" in steps[0] and "/login" in steps[1]
    # 完整多行文案必须包含每一步（前端 title / 门禁 message 直接展示）
    for s in steps:
        assert s in g["text"]
    assert "尚未登录" in g["text"]


# ===========================================================================
# 2. 登录态探测与 API 返回体
# ===========================================================================

def test_probe_returns_not_logged_in_with_guidance(monkeypatch, tmp_path):
    stub = _probe_stub(tmp_path, "codebuddy", stderr=_NOT_LOGGED)
    monkeypatch.setenv("FORGE_CLI_CODEBUDDY_BIN", stub)
    monkeypatch.setenv("HOME", str(tmp_path / "nohome"))

    r = asyncio.run(list_executor_models("codebuddy"))
    auth = r["auth"]
    assert auth["logged_in"] is False
    assert auth["probe"] == "login_probe"
    assert auth["guidance"]["command"] == "codebuddy"
    assert any("/login" in s for s in auth["guidance"]["steps"])
    # 未登录仍可展示 help 候选（清单不因未登录消失）
    assert r["source"] == "help"


def test_probe_logged_in_is_positive_and_cached(monkeypatch, tmp_path):
    counter = tmp_path / "calls.txt"
    stub = _write_stub(
        tmp_path, "codebuddy",
        "import sys, pathlib\n"
        f"p = pathlib.Path({str(counter)!r})\n"
        "with p.open('a') as f: f.write('x\\n')\n"
        "sys.stderr.write(" + repr(_LOGGED_BAD_MODEL) + ")\n",
    )
    monkeypatch.setenv("FORGE_CLI_CODEBUDDY_BIN", stub)
    monkeypatch.setenv("HOME", str(tmp_path / "nohome"))

    ex = get_executor("codebuddy")
    r1 = asyncio.run(probe_executor_login(ex, stub))
    assert r1["logged_in"] is True
    # 哨兵报错同时带回账号可用模型清单（模型下拉的数据源）
    assert r1["account_models"] == ["hy4flash-free"]
    n1 = len(counter.read_text().splitlines())
    # 正向结果 TTL 内复用，不再 fork
    r2 = asyncio.run(probe_executor_login(ex, stub))
    assert r2["logged_in"] is True
    assert len(counter.read_text().splitlines()) == n1
    # refresh 强制重探
    asyncio.run(probe_executor_login(ex, stub, refresh=True))
    assert len(counter.read_text().splitlines()) == n1 + 1


def test_not_logged_in_is_not_cached(monkeypatch, tmp_path):
    """未登录不缓存：用户刚在终端登录完立刻重跑，不能被缓存继续拦。"""
    stub = _probe_stub(tmp_path, "codebuddy", stderr=_NOT_LOGGED)
    monkeypatch.setenv("FORGE_CLI_CODEBUDDY_BIN", stub)
    ex = get_executor("codebuddy")
    asyncio.run(probe_executor_login(ex, stub))
    # 换成已登录 stub 同名路径：不缓存 False 才能立刻看到 True
    _write_stub(tmp_path, "codebuddy", f"import sys\nsys.stderr.write({_LOGGED_BAD_MODEL!r})\n")
    r = asyncio.run(probe_executor_login(ex, stub))
    assert r["logged_in"] is True


def test_unknown_probe_output_does_not_block(monkeypatch, tmp_path):
    """CLI 版本变更导致输出两种特征都不像 → logged_in=None（放行，不误报未登录）。"""
    stub = _probe_stub(tmp_path, "codebuddy", stdout="hello something else\n")
    monkeypatch.setenv("FORGE_CLI_CODEBUDDY_BIN", stub)
    ex = get_executor("codebuddy")
    r = asyncio.run(probe_executor_login(ex, stub))
    assert r["logged_in"] is None
    assert r["error"]


# ===========================================================================
# 3. 门禁：未登录拦截（不给失败率计失败）
# ===========================================================================

def test_gate_blocks_when_native_executor_not_logged_in(monkeypatch, tmp_path):
    stub = _probe_stub(tmp_path, "codebuddy", stderr=_NOT_LOGGED)
    monkeypatch.setenv("FORGE_CLI_CODEBUDDY_BIN", stub)

    ctx = GateContext(orc=None, requirement_id="r", stage_id="research",
                      stage_mode="shell", shell_cli="codebuddy")
    ev = asyncio.run(_executor_login(ctx))
    assert ev is not None
    assert ev["type"] == "executor_login_required"
    assert ev["stage"] == "research"
    assert ev["executor"] == "codebuddy"
    assert ev["command"] == "codebuddy"
    assert len(ev["steps"]) == 3
    assert "/login" in ev["message"]


def test_gate_skips_self_mode_and_logged_in(monkeypatch, tmp_path):
    stub = _probe_stub(tmp_path, "codebuddy", stderr=_NOT_LOGGED)
    monkeypatch.setenv("FORGE_CLI_CODEBUDDY_BIN", stub)

    # 自研模式不依赖 CLI 账号：即使 codebuddy 探测未登录也不拦
    ctx = GateContext(orc=None, requirement_id="r", stage_id="research",
                      stage_mode="self", shell_cli="codebuddy")
    assert asyncio.run(_executor_login(ctx)) is None

    # 已登录放行
    _write_stub(tmp_path, "codebuddy", f"import sys\nsys.stderr.write({_LOGGED_BAD_MODEL!r})\n")
    invalidate_cache()
    ctx2 = GateContext(orc=None, requirement_id="r", stage_id="research",
                       stage_mode="shell", shell_cli="codebuddy")
    assert asyncio.run(_executor_login(ctx2)) is None


# ===========================================================================
# 4. 运行期兜底：未登录报错不进正文、不判 parse_miss
# ===========================================================================
def test_runtime_unauthenticated_stream_is_intercepted(monkeypatch, tmp_path):
    """复刻实测事件流：assistant 文本 + is_error result，退出码 0。"""
    stub = _write_stub(tmp_path, "codebuddy", f'''
import json
MSG = {_NOT_LOGGED!r}
print(json.dumps({{"type": "system", "subtype": "init"}}))
print(json.dumps({{"type": "message", "role": "assistant",
                  "content": [{{"type": "output_text", "text": MSG}}]}}))
print(json.dumps({{"type": "result", "subtype": "error_during_execution",
                  "is_error": True, "errors": [MSG]}}))
''')
    monkeypatch.setenv("FORGE_CLI_CODEBUDDY_BIN", stub)

    events = _drain_events(RunnersShellMixin()._run_shell_stream(
        "codebuddy", str(tmp_path), "任务", [], {}, "", edit_files=False))
    bodies = "".join(e for e in events if isinstance(e, str))
    # 报错文本绝不能当正文/草稿
    assert "Authentication required" not in bodies
    errs = [e for e in events if isinstance(e, dict) and e.get("type") == "error"]
    assert len(errs) == 1
    e = errs[0]
    assert e["fatal"] is True
    assert e["reason"] == "upstream_error"
    assert e["login_required"] is True
    assert "/login" in e["text"] and "codebuddy" in e["text"]
    # 不是 parse_miss（确实解析到了事件，只是未登录）
    assert not any(e2.get("reason") == "parse_miss" for e2 in errs)


def test_runtime_stderr_only_login_error_is_detected(monkeypatch, tmp_path):
    """有的版本登录提示只在 stderr，stdout 无有效事件——仍要识别为未登录而非 parse_miss。"""
    stub = _write_stub(tmp_path, "codebuddy", f"import sys\nsys.stderr.write({_NOT_LOGGED!r})\n")
    monkeypatch.setenv("FORGE_CLI_CODEBUDDY_BIN", stub)

    events = _drain_events(RunnersShellMixin()._run_shell_stream(
        "codebuddy", str(tmp_path), "任务", [], {}, "", edit_files=False))
    errs = [e for e in events if isinstance(e, dict) and e.get("type") == "error"]
    assert any(e.get("login_required") is True for e in errs)
    assert not any(e.get("reason") == "parse_miss" for e in errs)


def test_not_logged_in_list_result_is_not_cached(monkeypatch, tmp_path):
    """list_executor_models 也不得缓存「未登录」结果：用户终端登录后刷新页面
    应立刻看到已登录（旧实现把 auth=False 整体写进 300s 清单缓存，刷新页面仍报未登录）。"""
    counter = tmp_path / "calls.txt"
    body_logged = (
        "import sys, pathlib\n"
        f"p = pathlib.Path({str(counter)!r})\n"
        "with p.open('a') as f: f.write('x\\n')\n"
    )
    stub = _write_stub(tmp_path, "codebuddy", body_logged + f"sys.stderr.write({_NOT_LOGGED!r})\n")
    monkeypatch.setenv("FORGE_CLI_CODEBUDDY_BIN", stub)
    monkeypatch.setenv("HOME", str(tmp_path / "nohome"))

    r1 = asyncio.run(list_executor_models("codebuddy"))
    assert r1["auth"]["logged_in"] is False
    # 同一可执行文件改为「已登录」输出：未缓存 False → 下次直接拿到 True
    _write_stub(tmp_path, "codebuddy", body_logged + f"sys.stderr.write({_LOGGED_BAD_MODEL!r})\n")
    r2 = asyncio.run(list_executor_models("codebuddy"))
    assert r2["auth"]["logged_in"] is True


def test_probe_env_strips_host_sandbox_broker_vars(monkeypatch, tmp_path):
    """探测子进程不得继承宿主（WorkBuddy/CodeBuddy）沙箱会话变量：
    父进程带 CODEBUDDY_SANDBOX_BROKER_*/BASH_ENV 时，codebuddy CLI 会走宿主 broker IPC
    （execution attempt 已关闭 → 报 Authentication required），把已登录误判成未登录。"""
    stub = _write_stub(
        tmp_path, "codebuddy",
        "import os, sys\n"
        "if os.environ.get('CODEBUDDY_SANDBOX_BROKER_CAPABILITY') or os.environ.get('BASH_ENV'):\n"
        f"    sys.stderr.write({_NOT_LOGGED!r})\n"
        "else:\n"
        f"    sys.stderr.write({_LOGGED_BAD_MODEL!r})\n",
    )
    monkeypatch.setenv("FORGE_CLI_CODEBUDDY_BIN", stub)
    monkeypatch.setenv("HOME", str(tmp_path / "nohome"))
    monkeypatch.setenv("CODEBUDDY_SANDBOX_BROKER_CAPABILITY", "stale-host-session")
    monkeypatch.setenv("BASH_ENV", "/tmp/host-shell-shim.sh")
    monkeypatch.setenv("CODEBUDDY_SESSION_ID", "host-session")

    r = asyncio.run(list_executor_models("codebuddy"))
    assert r["auth"]["logged_in"] is True
