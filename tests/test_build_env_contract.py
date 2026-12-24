"""构建环境约定（P1）：setup / verify / needs + 副本复用 + 三态预检。

三态口径：通过 / 未通过 / 无法验证（inconclusive）。缺工具链、依赖准备（setup）失败
都归「验不了」并写清缺什么，不能跑成「编译未通过」（红线 6：验不了不是未通过）。
"""

import asyncio
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from forge import build_sandbox
from forge.runners.runners_verify import _command_tools, _missing_tools
from conftest import REQ, make_orchestrator


def _git(repo, *args):
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


def _repo(tmp_path, name="order", ignore=("deps/", "node_modules/")):
    root = tmp_path / name
    root.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "tester")
    (root / "app.txt").write_text("v1\n", encoding="utf-8")
    if ignore:
        (root / ".gitignore").write_text("\n".join(ignore) + "\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "init")
    return root


def _cb(root, cid="codebase:order", **extra):
    return {"id": cid, "name": "订单系统", "branch": "main", "local_path": str(root), **extra}


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    monkeypatch.setattr(build_sandbox, "MANIFEST_DIR", tmp_path / "_manifest")
    monkeypatch.setattr(build_sandbox, "SANDBOX_ROOT", tmp_path / "_sandboxes")
    monkeypatch.delenv("FORGE_BUILD_SANDBOX", raising=False)


# ===========================================================================
# 1. 命令工具链解析与预检
# ===========================================================================

def test_command_tools_extracts_executables_and_skips_builtins():
    cmd = "cd web && npm ci --prefer-offline && npm run build && rm -rf dist"
    assert _command_tools(cmd) == ["npm"]
    # env 包装 / 变量赋值前缀 / 含 shell 展开的 token 不参与静态预检
    assert _command_tools("FOO=1 env BAR=2 ./mvnw -q compile") == ["./mvnw"]
    assert _command_tools("echo $(date)") == []


def test_missing_tools_reports_absent_commands_and_needs(tmp_path):
    missing = _missing_tools(
        "definitely_missing_build_tool_zzz compile",
        str(tmp_path), needs="another_missing_tool_zzz, sh")
    assert any("definitely_missing_build_tool_zzz" in m for m in missing)
    assert any("another_missing_tool_zzz" in m for m in missing)
    assert not any(m == "sh" for m in missing), "存在的工具不应报缺"
    assert _missing_tools("sh -c true", str(tmp_path)) == []


def test_missing_tools_checks_relative_wrapper_executable(tmp_path):
    assert _missing_tools("./mvnw -q -DskipTests compile", str(tmp_path)) == [
        "./mvnw（不存在或不可执行）"]
    wrapper = tmp_path / "mvnw"
    wrapper.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    wrapper.chmod(0o644)
    assert _missing_tools("./mvnw compile", str(tmp_path)), "存在但不可执行仍算缺失"
    wrapper.chmod(0o755)
    assert _missing_tools("./mvnw compile", str(tmp_path)) == []


def test_missing_tools_accepts_python3_fallback_when_python_absent(monkeypatch):
    real_which = shutil.which
    monkeypatch.setattr(shutil, "which",
                        lambda name: None if name == "python" else ("/bin/python3" if name == "python3" else real_which(name)))
    assert _missing_tools("python -m py_compile a.py", ".") == []
    monkeypatch.setattr(shutil, "which", lambda name: None)
    assert _missing_tools("python -m py_compile a.py", ".") == ["python"]


# ===========================================================================
# 2. 三态预检：缺工具 / setup 失败 → 验不了（不是未通过）
# ===========================================================================

def test_missing_tool_returns_inconclusive_without_running(tmp_path):
    orch = make_orchestrator()
    repo = tmp_path / "repo"
    repo.mkdir()
    cb = {"name": "订单系统", "local_path": str(repo),
          "verify": "touch should_not_run.txt && definitely_missing_build_tool_zzz build"}
    res = orch._run_build_verification_sync([cb], {"per_repo": []})
    row = res["per_repo"][0]
    assert res["checked"] is True
    assert row["passed"] is None and row["inconclusive"] is True
    assert any("definitely_missing_build_tool_zzz" in m for m in row["missing_tools"])
    assert "环境预检未通过" in row["error"] and "不代表未通过" in row["error"]
    assert "exit_code" not in row, "预检未通过时根本不该执行命令"
    assert not (repo / "should_not_run.txt").exists()


def test_needs_missing_marks_inconclusive(tmp_path):
    orch = make_orchestrator()
    repo = tmp_path / "repo"
    repo.mkdir()
    cb = {"name": "订单系统", "local_path": str(repo),
          "verify": "sh -c true", "needs": "missing_toolchain_zzz"}
    row = orch._run_build_verification_sync([cb], {"per_repo": []})["per_repo"][0]
    assert row["passed"] is None and row["inconclusive"] is True
    assert any("missing_toolchain_zzz" in m for m in row["missing_tools"])


def test_setup_failure_marks_verify_inconclusive(tmp_path):
    orch = make_orchestrator()
    repo = tmp_path / "repo"
    repo.mkdir()
    cb = {"name": "订单系统", "local_path": str(repo),
          "verify": "touch should_not_run.txt && echo ok",
          "setup_result": {"command": "npm ci", "ok": False, "exit_code": 1,
                           "error": "依赖准备命令失败（退出码 1）：npm ERR!"}}
    row = orch._run_build_verification_sync([cb], {"per_repo": []})["per_repo"][0]
    assert row["passed"] is None and row["inconclusive"] is True
    assert "setup" in row["error"] and "npm ERR!" in row["error"]
    assert not (repo / "should_not_run.txt").exists()


def test_configured_verify_overrides_autodetect_and_passes(tmp_path):
    """绑定上配置的 verify 命令优先于零配置探测（目录里没有任何可识别工程文件）。"""
    orch = make_orchestrator()
    repo = tmp_path / "repo"
    repo.mkdir()
    cb = {"name": "订单系统", "local_path": str(repo), "verify": "echo compiled-ok"}
    res = orch._run_build_verification_sync([cb], {"per_repo": []})
    row = res["per_repo"][0]
    assert res["checked"] is True
    assert row["command"] == "echo compiled-ok"
    assert row["passed"] is True and row.get("exit_code") == 0
    assert not row.get("inconclusive")


def test_test_verify_precheck_missing_tool_is_inconclusive(tmp_path):
    orch = make_orchestrator()
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    # `python` 在 env 里存在时不会缺；显式 needs 指定不存在的工具来触发预检
    cb = {"name": "订单系统", "local_path": str(repo), "needs": "missing_test_tool_zzz"}
    row = orch._run_test_verification_sync([cb])["per_repo"][0]
    assert row["passed"] is None and row["inconclusive"] is True
    assert any("missing_test_tool_zzz" in m for m in row["missing_tools"])


# ===========================================================================
# 3. 副本内 setup：执行、失败不阻断、复用跳过重跑
# ===========================================================================

def test_prepare_runs_setup_inside_replica_only(tmp_path):
    repo = _repo(tmp_path)
    cb = _cb(repo, setup="mkdir -p deps && echo ok > deps/ready.txt")
    orch = make_orchestrator([cb])
    out, _ = asyncio.run(orch._prepare_build_sandbox(REQ, [cb]))
    item = out[0]
    assert item["sandboxed"] is True
    assert item["setup_result"]["ok"] is True
    replica = Path(item["local_path"])
    assert replica != repo
    assert (replica / "deps" / "ready.txt").read_text(encoding="utf-8").strip() == "ok"
    assert not (repo / "deps").exists(), "setup 只在副本里执行，原仓库不受影响"
    # 被 .gitignore 排除的依赖目录不污染工作区（副本仍算干净 → 可复用）
    assert _git(replica, "status", "--porcelain") == ""
    recorded = build_sandbox.load_manifest(REQ)["sandboxes"][cb["id"]]["setup"]
    assert recorded["ok"] is True and recorded["command"] == cb["setup"]


def test_setup_failure_does_not_block_build(tmp_path):
    repo = _repo(tmp_path)
    cb = _cb(repo, setup="echo boom >&2 && exit 7")
    orch = make_orchestrator([cb])
    out, _ = asyncio.run(orch._prepare_build_sandbox(REQ, [cb]))
    item = out[0]
    assert item["sandboxed"] is True, "setup 失败不阻断构建"
    sr = item["setup_result"]
    assert sr["ok"] is False and sr.get("exit_code") == 7
    assert "退出码 7" in sr["error"] and "boom" in (sr.get("stderr_tail") or "")
    assert build_sandbox.status(REQ)["sandboxes"][0]["setup"]["ok"] is False


def test_setup_missing_command_reports_127(tmp_path):
    repo = _repo(tmp_path)
    cb = _cb(repo, setup="definitely_missing_setup_tool_zzz install")
    orch = make_orchestrator([cb])
    out, _ = asyncio.run(orch._prepare_build_sandbox(REQ, [cb]))
    sr = out[0]["setup_result"]
    assert sr["ok"] is False and sr.get("exit_code") == 127
    assert "找不到可执行程序" in sr["error"]


def test_reused_sandbox_skips_identical_setup_rerun(tmp_path):
    repo = _repo(tmp_path)
    # 计数文件写在副本内被 .gitignore 排除的 deps/ 下（副本仍算干净 → 可复用）
    cmd = "mkdir -p deps && printf x >> deps/runs.txt"
    cb = _cb(repo, setup=cmd)
    orch = make_orchestrator([cb])

    out1, _ = asyncio.run(orch._prepare_build_sandbox(REQ, [cb]))
    assert out1[0]["setup_result"]["ok"] is True and not out1[0]["setup_result"].get("reused")
    replica = Path(out1[0]["local_path"])
    assert (replica / "deps" / "runs.txt").read_text(encoding="utf-8") == "x"

    out2, _ = asyncio.run(orch._prepare_build_sandbox(REQ, [cb]))
    assert out2[0]["local_path"] == out1[0]["local_path"], "干净且同基线的副本应复用"
    assert out2[0]["setup_result"].get("reused") is True
    assert (replica / "deps" / "runs.txt").read_text(encoding="utf-8") == "x", "同一 setup 命令不重复执行"


def test_setup_reruns_when_command_changed(tmp_path):
    repo = _repo(tmp_path)
    cb1 = _cb(repo, setup="mkdir -p deps && touch deps/a.txt")
    orch = make_orchestrator([cb1])
    out1, _ = asyncio.run(orch._prepare_build_sandbox(REQ, [cb1]))
    replica = Path(out1[0]["local_path"])
    assert (replica / "deps" / "a.txt").exists() and not (replica / "deps" / "b.txt").exists()

    cb2 = _cb(repo, setup="mkdir -p deps && touch deps/b.txt")
    out2, _ = asyncio.run(orch._prepare_build_sandbox(REQ, [cb2]))
    assert out2[0]["setup_result"]["ok"] is True
    assert not out2[0]["setup_result"].get("reused")
    assert (replica / "deps" / "b.txt").exists(), "命令变了必须重新执行"


def test_setup_reruns_after_failure_on_reused_sandbox(tmp_path):
    repo = _repo(tmp_path)
    cb = _cb(repo, setup="test -f deps/allow.txt")
    orch = make_orchestrator([cb])

    out1, _ = asyncio.run(orch._prepare_build_sandbox(REQ, [cb]))
    assert out1[0]["setup_result"]["ok"] is False
    replica = Path(out1[0]["local_path"])
    (replica / "deps").mkdir(parents=True, exist_ok=True)
    (replica / "deps" / "allow.txt").write_text("yes\n", encoding="utf-8")  # 被 ignore，副本仍干净
    out2, _ = asyncio.run(orch._prepare_build_sandbox(REQ, [cb]))
    assert out2[0]["local_path"] == out1[0]["local_path"], "副本仍可复用"
    assert out2[0]["setup_result"]["ok"] is True, "上次 setup 失败时复用副本也必须重跑"
    assert not out2[0]["setup_result"].get("reused")


# ===========================================================================
# 4. 绑定字段归一化（API 层）
# ===========================================================================

def test_env_contract_normalizes_and_limits_fields():
    from fastapi import HTTPException
    from forge.api.requirements import CodebaseBindingReq, _env_contract

    req = CodebaseBindingReq(git_url="git@x:y.git", setup=" npm ci ",
                             verify="npm run build", needs=["node", "npm"])
    assert _env_contract(req) == {
        "setup": "npm ci", "verify": "npm run build", "needs": "node, npm"}
    assert _env_contract(CodebaseBindingReq(git_url="git@x:y.git")) == {
        "setup": "", "verify": "", "needs": ""}
    with pytest.raises(HTTPException) as ei:
        _env_contract(CodebaseBindingReq(git_url="g", setup="x" * 1200))
    assert ei.value.status_code == 400


# ===========================================================================
# 5. 环境预览（表单即时提示）& 只改环境约定不标 stale
# ===========================================================================

def test_preview_detects_project_and_custom_override(tmp_path, monkeypatch):
    from forge.runners import runners_verify as rv
    (tmp_path / "pom.xml").write_text("<project/>", encoding="utf-8")
    # 工具存在性打桩，避免依赖测试机装没装 mvn
    monkeypatch.setattr(
        rv.shutil, "which",
        lambda name: f"/usr/bin/{name}" if name in {"mvn", "java"} else None)

    auto = rv.preview_build_environment(str(tmp_path))
    assert auto["path_exists"] is True
    assert auto["project"] == "Maven"
    assert auto["auto_verify"] == "mvn -q -DskipTests compile"
    assert auto["auto_needs"] == "mvn"
    assert auto["auto_missing_tools"] == []
    assert auto["source"] == "auto"
    assert auto["effective_verify"] == "mvn -q -DskipTests compile"
    assert auto["missing_tools"] == []

    custom = rv.preview_build_environment(
        str(tmp_path), verify="JAVA_HOME=/jdk8 mvn -q compile", needs="mvn, node")
    assert custom["source"] == "custom"
    assert custom["effective_verify"] == "JAVA_HOME=/jdk8 mvn -q compile"
    assert custom["missing_tools"] == ["node"]
    assert custom["auto_verify"] == "mvn -q -DskipTests compile"


def test_preview_reports_missing_tool_and_unknown_path(tmp_path, monkeypatch):
    from forge.runners import runners_verify as rv
    monkeypatch.setattr(rv.shutil, "which", lambda name: None)
    (tmp_path / "pom.xml").write_text("<project/>", encoding="utf-8")

    out = rv.preview_build_environment(str(tmp_path))
    assert out["auto_missing_tools"] == ["mvn"]
    assert out["missing_tools"] == ["mvn"]

    gone = rv.preview_build_environment(str(tmp_path / "nope"))
    assert gone["path_exists"] is False
    assert gone["project"] == ""
    assert gone["auto_verify"] is None
    assert gone["source"] == "none"


async def test_update_codebase_env_only_does_not_mark_stale(monkeypatch):
    from types import SimpleNamespace
    import forge.api.requirements as req_mod

    async def _allow(*a, **k):
        return None

    monkeypatch.setattr(req_mod, "_require_requirement_access", _allow)
    dropped = []
    monkeypatch.setattr(req_mod, "_drop_evidence_index", lambda: dropped.append(1))

    class FakeDB:
        def __init__(self):
            self.records = {
                "requirement_codebases:cb1": {
                    "id": "requirement_codebases:cb1",
                    "requirement_id": "requirements:r1",
                    "name": "支付系统",
                    "git_url": "http://git/pay.git",
                    "branch": "main",
                    "local_path": "/repo/pay",
                    "owner": "",
                    "setup": "",
                    "verify": "",
                    "needs": "",
                },
            }

        @staticmethod
        def _norm_mid(rid):
            return rid

        async def list_codebase_bindings(self, rid):
            return [dict(v) for v in self.records.values()]

        async def update_codebase_binding(self, cb_id, data):
            self.records[cb_id].update(data)

    marked = []

    class FakeOrch:
        async def mark_all_stages_stale(self, rid, source, cb_id=None):
            marked.append((rid, source, cb_id))
            return 2

    db = FakeDB()
    monkeypatch.setattr(req_mod, "state", SimpleNamespace(forge_db=db))
    monkeypatch.setattr(req_mod, "orchestrator", FakeOrch())

    base = dict(name="支付系统", git_url="http://git/pay.git", branch="main",
                local_path="/repo/pay", owner="")
    # 只改构建环境约定：不标 stale、不清证据索引（已生成产出不作废）
    r = await req_mod.update_codebase(
        "requirements:r1", "requirement_codebases:cb1",
        req_mod.CodebaseBindingReq(**base, verify="mvn -q compile", needs="mvn"))
    assert r["success"] is True
    assert db.records["requirement_codebases:cb1"]["verify"] == "mvn -q compile"
    assert marked == []
    assert dropped == []

    # 绑定内容变化（分支）：仍按旧行为标 stale
    await req_mod.update_codebase(
        "requirements:r1", "requirement_codebases:cb1",
        req_mod.CodebaseBindingReq(**{**base, "branch": "release"},
                                   verify="mvn -q compile", needs="mvn"))
    assert marked == [("requirements:r1", "codebase", "requirement_codebases:cb1")]
    assert dropped == [1]
