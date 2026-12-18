"""构建隔离（git worktree 副本）的行为守卫。

这条机制的承诺只有一句：**执行器改的是副本，原检出一行不动**。所以每个用例都围绕
「原检出是否被污染」来断言——而不是只测「副本建出来了」。

覆盖：
  1. 副本建在原仓库之外、原分支不动；
  2. 确认（apply）→ 快进合入原分支，副本清理；
  3. 丢弃（discard）→ 原件不变、副本消失；
  4. 非 git 目录 / 关闭开关 → 明确降级，不假装隔离；
  5. 原分支已前进 → 拒绝强合（ff_failed），副本保留可人工处理。
"""

import subprocess

import pytest

from forge import build_sandbox


def _git(repo, *args):
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


def _repo(tmp_path, name="order", branch="main"):
    root = tmp_path / name
    root.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", branch, str(root)], check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "tester")
    (root / "app.txt").write_text("v1\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "init")
    return root


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    """清单与副本都落到 tmp：不污染仓库 data/，也不落到全局 /tmp。"""
    monkeypatch.setattr(build_sandbox, "MANIFEST_DIR", tmp_path / "_manifest")
    monkeypatch.setattr(build_sandbox, "SANDBOX_ROOT", tmp_path / "_sandboxes")
    monkeypatch.delenv("FORGE_BUILD_SANDBOX", raising=False)


def _cb(root, cid="codebase:order"):
    return {"id": cid, "name": "订单系统", "branch": "main", "local_path": str(root)}


def test_prepare_creates_copy_without_touching_original(tmp_path):
    repo = _repo(tmp_path)
    res = build_sandbox.prepare_for_build("requirements:r1", [_cb(repo)])
    meta = res["sandboxes"]["codebase:order"]

    assert meta["sandboxed"] is True
    assert meta["base_branch"] == "main"
    # 副本在仓库之外（否则会被 git status 当成未跟踪目录，也会被代码扫描命中）
    assert str(tmp_path / "order") not in meta["path"]
    assert (build_sandbox.Path(meta["path"]) / "app.txt").exists()
    # 原检出：分支未变、无任何改动
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD") == "main"
    assert _git(repo, "status", "--porcelain") == ""


def test_apply_merges_back_and_cleans_up(tmp_path):
    repo = _repo(tmp_path)
    meta = build_sandbox.prepare_for_build("requirements:r1", [_cb(repo)])["sandboxes"]["codebase:order"]
    # 模拟执行器在副本里改码
    (build_sandbox.Path(meta["path"]) / "feature.txt").write_text("built\n", encoding="utf-8")

    res = build_sandbox.apply("requirements:r1", "codebase:order")
    assert res["applied"] is True
    # 原分支拿到了改动（快进合并，原文件还在）
    assert (repo / "feature.txt").read_text(encoding="utf-8") == "built\n"
    assert (repo / "app.txt").read_text(encoding="utf-8") == "v1\n"
    # 副本与临时分支清理干净
    assert not build_sandbox.Path(meta["path"]).exists()
    assert meta["branch"] not in _git(repo, "branch", "--list")


def test_discard_leaves_original_untouched(tmp_path):
    repo = _repo(tmp_path)
    meta = build_sandbox.prepare_for_build("requirements:r1", [_cb(repo)])["sandboxes"]["codebase:order"]
    (build_sandbox.Path(meta["path"]) / "bad.txt").write_text("oops\n", encoding="utf-8")

    build_sandbox.discard_all("requirements:r1", "codebase:order")
    assert not (repo / "bad.txt").exists(), "丢弃后原检出不得留下构建产物"
    assert not build_sandbox.Path(meta["path"]).exists()
    assert build_sandbox.status("requirements:r1")["count"] == 0


def test_non_git_dir_degrades_with_reason(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    res = build_sandbox.prepare_for_build("requirements:r1", [_cb(plain)])
    assert res["sandboxes"] == {}
    assert res["skipped"][0]["reason"] == "not_git"


def test_switch_off_returns_no_sandbox(tmp_path, monkeypatch):
    monkeypatch.setenv("FORGE_BUILD_SANDBOX", "0")
    repo = _repo(tmp_path)
    assert build_sandbox.sandbox_enabled() is False
    res = build_sandbox.prepare_for_build("requirements:r1", [_cb(repo)])
    assert res["sandboxes"] == {}


def test_diverged_branch_refuses_fast_forward(tmp_path):
    repo = _repo(tmp_path)
    meta = build_sandbox.prepare_for_build("requirements:r1", [_cb(repo)])["sandboxes"]["codebase:order"]
    (build_sandbox.Path(meta["path"]) / "built.txt").write_text("b\n", encoding="utf-8")

    # 原分支在构建期间前进了（另一个改动先落地）
    (repo / "other.txt").write_text("o\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "concurrent change")

    res = build_sandbox.apply("requirements:r1", "codebase:order")
    assert res["applied"] is False
    assert res["reason"] == "ff_failed"
    # 不强合：原分支保持自己的提交，副本仍在
    assert not (repo / "built.txt").exists()
    assert build_sandbox.Path(meta["path"]).exists()
    # apply 会先把副本改动提交到临时分支再尝试快进：合不进去时改动仍是**已提交**状态，
    # 人工可以直接 cherry-pick / 开 PR，不会因为「没提交」而丢在易失的工作区里。
    item = build_sandbox.status("requirements:r1")["sandboxes"][0]
    assert item["commits_ahead"] == 1 and item["dirty"] is False


def test_status_reports_pending_changes(tmp_path):
    repo = _repo(tmp_path)
    meta = build_sandbox.prepare_for_build("requirements:r1", [_cb(repo)])["sandboxes"]["codebase:order"]
    (build_sandbox.Path(meta["path"]) / "wip.txt").write_text("w\n", encoding="utf-8")

    st = build_sandbox.status("requirements:r1")
    item = st["sandboxes"][0]
    assert item["alive"] is True and item["dirty"] is True
    assert item["base_branch"] == "main" and item["commits_ahead"] == 0


# ---------------------------------------------------------------------------
# 编排器接线
# ---------------------------------------------------------------------------
import asyncio

from conftest import REQ, make_orchestrator


def test_orchestrator_maps_local_path_to_sandbox(tmp_path):
    repo = _repo(tmp_path)
    cb = _cb(repo)
    orch = make_orchestrator([cb])

    out, skipped = asyncio.run(orch._prepare_build_sandbox(REQ, [cb]))
    assert skipped == []
    assert out[0]["sandboxed"] is True
    assert out[0]["real_local_path"] == str(repo)
    assert out[0]["local_path"] != str(repo), "工作区必须指向副本，而不是原检出"
    assert build_sandbox.Path(out[0]["local_path"]).is_dir()


def test_orchestrator_reports_degraded_reason(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    cb = _cb(plain)
    orch = make_orchestrator([cb])

    out, skipped = asyncio.run(orch._prepare_build_sandbox(REQ, [cb]))
    assert out[0]["sandboxed"] is False
    assert out[0]["local_path"] == str(plain), "降级时仍指向真实目录（老行为）"
    assert skipped[0]["reason"] == "not_git", "降级原因要能展示给用户，不能静默"


def test_stage_writes_code_follows_declaration():
    """只认阶段声明（writes_code / kind），不认阶段 id——自定义构建阶段同样生效。"""
    orch = make_orchestrator()
    assert orch.stage_writes_code(orch.get_stage("build")) is True
    assert orch.stage_writes_code(orch.get_stage("research")) is False
    assert orch.stage_writes_code({"writes_code": True, "kind": "multi_doc"}) is True
    assert orch.stage_writes_code({"kind": "claude_code"}) is True
    assert orch.stage_writes_code({}) is False


# ===========================================================================
# 13. 并发与降级安全（2026-12-13 审查复盘修复：P1-1 / P2-B / P3-H）
# ===========================================================================

def test_concurrent_prepare_keeps_all_systems(tmp_path):
    """多系统并行构建（api 层锁 key=`stage|codebase_id`，各系统各拿各的锁）：
    两个线程同时 prepare 同一需求的不同系统，manifest 必须两条都在。

    此前对同一 JSON 无锁读改写，实测后写方整条覆盖先写方——被覆盖系统的副本记录
    静默消失，确认时 `apply` 报 no_sandbox，改动永不合入原分支。
    """
    import threading
    repos = {cid: _repo(tmp_path, name=cid) for cid in ("sysA", "sysB")}
    barrier = threading.Barrier(2)

    def worker(cid):
        barrier.wait()
        build_sandbox.prepare_for_build("requirements:r1", [_cb(repos[cid], cid)])

    ts = [threading.Thread(target=worker, args=(cid,)) for cid in repos]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    entries = build_sandbox.load_manifest("requirements:r1")["sandboxes"]
    assert set(entries) == {"sysA", "sysB"}


def test_discard_refuses_path_outside_sandbox_root(tmp_path):
    """manifest 是外部可读写的 JSON：path 字段损坏 / 被篡改时绝不能拿它当删除依据。"""
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "keep.txt").write_text("x", encoding="utf-8")
    res = build_sandbox.discard(str(tmp_path), {"path": str(victim), "branch": ""})
    assert res["refused"], "沙箱根之外的路径必须拒绝删除"
    assert victim.exists(), "拒绝删除时目标目录必须原样保留"


def test_apply_rev_list_failure_preserves_sandbox(tmp_path):
    """rev-list 失败（基线失效 / 副本损坏）≠ 无改动：必须报 error 并保留副本。

    此前 `_out` 失败返回空串与「成功且为 0」不可区分，会被判 no_changes 走销毁
    分支（worktree remove --force + branch -D），已提交的构建改动一并丢失。
    """
    repo = _repo(tmp_path)
    build_sandbox.prepare_for_build("requirements:r1", [_cb(repo)])
    meta = build_sandbox.load_manifest("requirements:r1")["sandboxes"]["codebase:order"]
    (build_sandbox.Path(meta["path"]) / "feature.txt").write_text("built\n", encoding="utf-8")
    # 篡改基线 commit，让 rev-list 因 unknown revision 失败
    manifest = build_sandbox.load_manifest("requirements:r1")
    manifest["sandboxes"]["codebase:order"]["base_head"] = "deadbeef" * 5
    build_sandbox._save_manifest("requirements:r1", manifest)

    res = build_sandbox.apply("requirements:r1", "codebase:order")
    assert res["reason"] == "error"
    detail = res["details"][0]
    assert detail["status"] == "error" and "未销毁" in (detail["reason"] or "")
    assert build_sandbox.Path(meta["path"]).exists(), "副本必须保留"
    assert meta["branch"] in _git(repo, "branch", "--list"), "临时分支必须保留"
