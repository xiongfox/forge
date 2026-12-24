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
    # P0：前端据此展示「有未合入改动」与文件数
    assert item["dirty_files"] == 1 and item["unapplied"] is True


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


# ===========================================================================
# P0（2026-12-19）：不得静默丢弃未合入副本 + 状态可见
# ===========================================================================

def test_prepare_refuses_to_discard_unapplied_sandbox(tmp_path):
    """上一轮副本还有未合入改动 → 重跑必须被拦住，改动原样保留（此前被静默 discard）。"""
    repo = _repo(tmp_path)
    meta = build_sandbox.prepare_for_build("requirements:r1", [_cb(repo)])["sandboxes"]["codebase:order"]
    sb = build_sandbox.Path(meta["path"])
    (sb / "feature.txt").write_text("built\n", encoding="utf-8")

    with pytest.raises(build_sandbox.PendingSandboxError) as ei:
        build_sandbox.prepare_for_build("requirements:r1", [_cb(repo)])

    pending = ei.value.pending[0]
    assert pending["codebase_id"] == "codebase:order"
    assert pending["dirty"] is True
    assert pending["path"] == meta["path"]
    # 副本与未合入改动必须原样保留，原工程目录仍不受影响
    assert (sb / "feature.txt").read_text(encoding="utf-8") == "built\n"
    assert not (repo / "feature.txt").exists()
    item = build_sandbox.status("requirements:r1")["sandboxes"][0]
    assert item["unapplied"] is True and item["dirty_files"] == 1


def test_prepare_rebuilds_after_explicit_discard(tmp_path):
    """显式丢弃后即可重建；新副本是干净的，旧改动不残留。"""
    repo = _repo(tmp_path)
    meta = build_sandbox.prepare_for_build("requirements:r1", [_cb(repo)])["sandboxes"]["codebase:order"]
    (build_sandbox.Path(meta["path"]) / "wip.txt").write_text("w\n", encoding="utf-8")

    build_sandbox.discard_all("requirements:r1", "codebase:order")
    res = build_sandbox.prepare_for_build("requirements:r1", [_cb(repo)])
    meta2 = res["sandboxes"]["codebase:order"]
    assert meta2["sandboxed"] is True
    assert (build_sandbox.Path(meta2["path"]) / "app.txt").exists()
    assert not (build_sandbox.Path(meta2["path"]) / "wip.txt").exists()


def test_prepare_recreates_clean_unused_sandbox(tmp_path):
    """没有改动的旧副本（干净且未领先基线）不需要人工干预，直接重建不算丢数据。"""
    repo = _repo(tmp_path)
    build_sandbox.prepare_for_build("requirements:r1", [_cb(repo)])
    res = build_sandbox.prepare_for_build("requirements:r1", [_cb(repo)])
    meta = res["sandboxes"]["codebase:order"]
    assert meta["sandboxed"] is True
    assert (build_sandbox.Path(meta["path"]) / "app.txt").exists()
    item = build_sandbox.status("requirements:r1")["sandboxes"][0]
    assert item["dirty"] is False and item["commits_ahead"] == 0
    assert item["unapplied"] is False


def test_prepare_blocks_commits_ahead_even_if_clean(tmp_path):
    """副本已提交到临时分支（工作区干净但领先基线）同样属于未合入改动，不能静默丢弃。"""
    repo = _repo(tmp_path)
    meta = build_sandbox.prepare_for_build("requirements:r1", [_cb(repo)])["sandboxes"]["codebase:order"]
    sb = build_sandbox.Path(meta["path"])
    (sb / "feature.txt").write_text("built\n", encoding="utf-8")
    _git(sb, "add", ".")
    _git(sb, "-c", "user.email=t@example.com", "-c", "user.name=tester",
         "commit", "-qm", "wip")

    with pytest.raises(build_sandbox.PendingSandboxError) as ei:
        build_sandbox.prepare_for_build("requirements:r1", [_cb(repo)])
    p = ei.value.pending[0]
    assert p["commits_ahead"] == 1 and p["dirty"] is False
    assert (sb / "feature.txt").exists()


def test_prepare_replace_flag_allows_explicit_override(tmp_path):
    """只有调用方显式 replace=True（明确知道要放弃改动）才允许覆盖。"""
    repo = _repo(tmp_path)
    meta = build_sandbox.prepare_for_build("requirements:r1", [_cb(repo)])["sandboxes"]["codebase:order"]
    (build_sandbox.Path(meta["path"]) / "wip.txt").write_text("w\n", encoding="utf-8")

    res = build_sandbox.prepare_for_build("requirements:r1", [_cb(repo)], replace=True)
    meta2 = res["sandboxes"]["codebase:order"]
    assert meta2["sandboxed"] is True
    assert not (build_sandbox.Path(meta2["path"]) / "wip.txt").exists()


def test_orchestrator_pending_sandbox_raises_instead_of_degrade(tmp_path):
    """有未合入副本时必须中止构建，绝不能降级成直接改真实工程目录。"""
    repo = _repo(tmp_path)
    cb = _cb(repo)
    orch = make_orchestrator([cb])
    out, _ = asyncio.run(orch._prepare_build_sandbox(REQ, [cb]))
    sb = build_sandbox.Path(out[0]["local_path"])
    (sb / "wip.txt").write_text("w\n", encoding="utf-8")

    with pytest.raises(build_sandbox.PendingSandboxError):
        asyncio.run(orch._prepare_build_sandbox(REQ, [cb]))
    # 原检出一行不动：既没有被写，也没有被清空
    assert _git(repo, "status", "--porcelain") == ""
    assert not (repo / "wip.txt").exists()
    assert (sb / "wip.txt").exists(), "未合入副本必须保留以便人工合入/丢弃"


# ===========================================================================
# P1（2026-12-19）：副本复用（干净且同基线）+ setup 结果落盘
# ===========================================================================

def _repo_ignoring(tmp_path, name="order"):
    repo = _repo(tmp_path, name=name)
    (repo / ".gitignore").write_text("node_modules/\n", encoding="utf-8")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-qm", "ignore node_modules")
    return repo


def test_prepare_reuses_clean_sandbox_and_keeps_installed_deps(tmp_path):
    """干净且仍基于同一 HEAD 的副本直接复用：副本内装好的依赖（被 gitignore）不丢。"""
    repo = _repo_ignoring(tmp_path)
    meta = build_sandbox.prepare_for_build("requirements:r1", [_cb(repo)])["sandboxes"]["codebase:order"]
    dep = build_sandbox.Path(meta["path"]) / "node_modules" / "pkg" / "index.js"
    dep.parent.mkdir(parents=True)
    dep.write_text("module.exports = 1\n", encoding="utf-8")

    meta2 = build_sandbox.prepare_for_build("requirements:r1", [_cb(repo)])["sandboxes"]["codebase:order"]
    assert meta2.get("reused") is True
    assert meta2["path"] == meta["path"]
    assert dep.exists(), "复用副本必须保留已安装的依赖"
    assert meta2["created_at"] == meta["created_at"], "复用不重置创建时间"
    # 原仓库不受影响
    assert _git(repo, "status", "--porcelain") == ""
    assert not (repo / "node_modules").exists()


def test_prepare_rebuilds_when_base_head_moved(tmp_path):
    """原仓库前进提交后旧副本基线过期：干净副本删了重建（不丢数据），不复用。"""
    repo = _repo_ignoring(tmp_path)
    meta = build_sandbox.prepare_for_build("requirements:r1", [_cb(repo)])["sandboxes"]["codebase:order"]
    dep = build_sandbox.Path(meta["path"]) / "node_modules" / "x.js"
    dep.parent.mkdir(parents=True)
    dep.write_text("x\n", encoding="utf-8")
    (repo / "next.txt").write_text("n\n", encoding="utf-8")
    _git(repo, "add", "next.txt")
    _git(repo, "commit", "-qm", "next")

    meta2 = build_sandbox.prepare_for_build("requirements:r1", [_cb(repo)])["sandboxes"]["codebase:order"]
    assert not meta2.get("reused")
    assert meta2["base_head"] != meta["base_head"]
    assert (build_sandbox.Path(meta2["path"]) / "next.txt").exists(), "重建副本应包含新基线提交"
    assert not dep.exists(), "基线变化后重新准备依赖"


def test_prepare_replace_forces_rebuild_even_if_clean(tmp_path):
    repo = _repo_ignoring(tmp_path)
    meta = build_sandbox.prepare_for_build("requirements:r1", [_cb(repo)])["sandboxes"]["codebase:order"]
    dep = build_sandbox.Path(meta["path"]) / "node_modules" / "x.js"
    dep.parent.mkdir(parents=True)
    dep.write_text("x\n", encoding="utf-8")
    meta2 = build_sandbox.prepare_for_build("requirements:r1", [_cb(repo)], replace=True)["sandboxes"]["codebase:order"]
    assert not meta2.get("reused")
    assert not dep.exists()


def test_record_setup_persists_and_survives_reuse(tmp_path):
    repo = _repo_ignoring(tmp_path)
    build_sandbox.prepare_for_build("requirements:r1", [_cb(repo)])
    build_sandbox.record_setup(
        "requirements:r1", "codebase:order",
        {"command": "npm ci", "ok": True, "exit_code": 0})
    item = build_sandbox.status("requirements:r1")["sandboxes"][0]
    assert item["setup"]["ok"] is True and item["setup"]["command"] == "npm ci"

    meta2 = build_sandbox.prepare_for_build("requirements:r1", [_cb(repo)])["sandboxes"]["codebase:order"]
    assert meta2.get("reused") is True
    assert (meta2.get("setup") or {}).get("command") == "npm ci", "复用条目保留上次 setup 结果"

    build_sandbox.discard_all("requirements:r1", "codebase:order")
    assert build_sandbox.status("requirements:r1")["sandboxes"] == []


# ===========================================================================
# 2026-12-21：构建副本待处理 → 门禁拦截（blocked），不是「运行失败：上游阶段异常」
# ===========================================================================

def _gate_ctx(orch, *, stage_id="build", stage_mode="shell"):
    from forge.stage_gates import GateContext
    return GateContext(
        orc=orch, requirement_id=REQ, stage_id=stage_id,
        stage=orch.get_stage(stage_id), stage_mode=stage_mode,
        shell_cli="codebuddy")


def test_pending_for_build_reports_dirty_sandbox_only(tmp_path):
    repo = _repo(tmp_path)
    cb = _cb(repo)
    build_sandbox.prepare_for_build("requirements:r1", [cb])
    assert build_sandbox.pending_for_build("requirements:r1", [cb]) == []
    meta = build_sandbox.load_manifest("requirements:r1")["sandboxes"]["codebase:order"]
    (build_sandbox.Path(meta["path"]) / "wip.txt").write_text("w\n", encoding="utf-8")

    pending = build_sandbox.pending_for_build("requirements:r1", [cb])
    assert len(pending) == 1
    assert pending[0]["codebase_id"] == "codebase:order"
    assert pending[0]["name"] == "订单系统"
    assert pending[0]["dirty"] is True
    # 指定别的系统不误报；别的需求不串
    assert build_sandbox.pending_for_build("requirements:r1", [cb], "codebase:other") == []
    assert build_sandbox.pending_for_build("requirements:r2", [cb]) == []


def test_gate_blocks_pending_sandbox_as_blocked_event(tmp_path):
    from forge.gate_events import GATE_BLOCK_EVENT_TYPES
    from forge.stage_gates import _build_sandbox_pending

    repo = _repo(tmp_path)
    cb = _cb(repo)
    orch = make_orchestrator([cb])
    out, _ = asyncio.run(orch._prepare_build_sandbox(REQ, [cb]))
    sb = build_sandbox.Path(out[0]["local_path"])
    (sb / "wip.txt").write_text("w\n", encoding="utf-8")

    ev = asyncio.run(_build_sandbox_pending(_gate_ctx(orch)))
    assert ev is not None
    assert ev["type"] == "build_sandbox_pending"
    assert ev["stage"] == "build"
    assert ev["pending"][0]["name"] == "订单系统"
    # 文案必须给出口（合入绑定分支 / 丢弃副本）并说明原目录未动
    assert "合入绑定分支" in ev["message"] and "丢弃副本" in ev["message"]
    # 归入拦截闭集：走 blocked（不进失败率分母），不是 failed
    assert ev["type"] in GATE_BLOCK_EVENT_TYPES
    # 原检出一行不动，未合入副本原样保留
    assert _git(repo, "status", "--porcelain") == ""
    assert (sb / "wip.txt").exists()


def test_gate_skips_clean_self_mode_and_non_code_stage(tmp_path):
    from forge.stage_gates import _build_sandbox_pending

    repo = _repo(tmp_path)
    cb = _cb(repo)
    orch = make_orchestrator([cb])
    # 干净副本（已被复用/无条件丢弃）→ 放行
    out, _ = asyncio.run(orch._prepare_build_sandbox(REQ, [cb]))
    assert asyncio.run(_build_sandbox_pending(_gate_ctx(orch))) is None
    # 写脏后：自研模式不经副本、非写码阶段不建副本 → 都不拦；写码 + shell 才拦
    (build_sandbox.Path(out[0]["local_path"]) / "wip.txt").write_text("w\n", encoding="utf-8")
    assert asyncio.run(_build_sandbox_pending(_gate_ctx(orch, stage_mode="self"))) is None
    assert asyncio.run(_build_sandbox_pending(
        _gate_ctx(orch, stage_id="research"))) is None
    assert asyncio.run(_build_sandbox_pending(_gate_ctx(orch))) is not None


def test_commit_message_uses_requirement_name_and_short_id():
    """commit 标题统一 `forge:<需求名>.<需求id>`，完整 record id / 触发方式进 body。"""
    msg = build_sandbox.commit_message(
        "requirements:40506214", "支付系统后台三方商家参数功能优化",
        trigger="确认构建合入", stage_label="构建", name="t-payment", branch="yas-master-local")
    subject, body = msg.split("\n\n", 1)
    assert subject == "forge:支付系统后台三方商家参数功能优化.40506214"
    assert "requirements:40506214" in body
    assert "Trigger: 确认构建合入" in body
    assert "Stage: 构建" in body
    assert "Codebase: t-payment" in body
    assert "Branch: yas-master-local" in body
    # 需求名里的换行 / 空白不能破坏 git subject
    msg2 = build_sandbox.commit_message("requirements:r1", "第一行\n第二行")
    assert "\n" not in msg2.split("\n\n", 1)[0]

