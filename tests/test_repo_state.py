"""绑定代码库的本地实况：路径 / git 仓 / 检出分支是否等于绑定分支。

为什么值得一整个测试文件（2026-11-17 真实故障）：编辑需求面板对两个库都显示绿色
「本地就绪」，但订单系统实际停在 `yas-master_jpy`、绑定写的是 `yas-master_yeshang`
（两分支互差 10 / 29 个提交），支付系统停在 `yas-dev`。台账的接口核验读的是工作区文件，
于是「这个接口在不在」全是拿另一条分支的代码判出来的——结论对错全靠运气，界面上零痕迹。
"""

import subprocess

from forge.repo_state import LOCAL_STATES, cached_local_state, local_state, unreliable_bindings


def _git(path, *args):
    subprocess.run(["git", "-C", str(path), *args], check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _repo(tmp_path, branch="feat-x"):
    """建一个真仓库并切到指定分支（光看文件结构判断不了「检出的是哪条」）。"""
    repo = tmp_path / "svc"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    (repo / "a.txt").write_text("x", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "init")
    if branch != "main":
        _git(repo, "checkout", "-q", "-b", branch)
    return repo


def test_no_path_and_missing_and_not_git(tmp_path):
    assert local_state("", "main")["state"] == "no_path"
    assert local_state(str(tmp_path / "nope"), "main")["state"] == "missing"
    plain = tmp_path / "plain"
    plain.mkdir()
    assert local_state(str(plain), "main")["state"] == "not_git"


def test_branch_mismatch_is_flagged_with_both_branches(tmp_path):
    """绑定 `main`，工作区停在 `feat-x` → 必须报 branch_mismatch，并带出两条分支名。

    这是本轮的核心：这类失真不报错、不抛异常，只会在结论里静静写错。
    """
    repo = _repo(tmp_path, "feat-x")
    st = local_state(str(repo), "main")
    assert st["state"] == "branch_mismatch"
    assert st["local_branch"] == "feat-x"
    assert st["bound_branch"] == "main"
    assert "不是这份代码" in st["note"]


def test_ready_when_branch_matches(tmp_path):
    repo = _repo(tmp_path, "feat-x")
    assert local_state(str(repo), "feat-x")["state"] == "ready"
    # 未指定分支时按当前检出读，属正常用法，不能报不一致
    assert local_state(str(repo), "")["state"] == "ready"


def test_bound_branch_that_does_not_exist_anywhere(tmp_path):
    repo = _repo(tmp_path, "feat-x")
    st = local_state(str(repo), "no-such-branch")
    assert st["state"] == "branch_missing"
    assert "可能写错" in st["note"]


def test_remote_only_branch_is_not_reported_as_typo(tmp_path):
    """绑定分支只存在于 origin 时，是「没切过来」而不是「名字写错」——两者修法不同。"""
    repo = _repo(tmp_path, "main")
    ref = repo / ".git" / "refs" / "remotes" / "origin"
    ref.mkdir(parents=True)
    head = (repo / ".git" / "refs" / "heads" / "main").read_text(encoding="utf-8").strip()
    (ref / "release").write_text(head + "\n", encoding="utf-8")
    assert local_state(str(repo), "release")["state"] == "branch_mismatch"


def test_detached_head_is_not_called_ready(tmp_path):
    """游离 HEAD 上「读的是哪条分支」无从确认，不能报 ready。"""
    repo = _repo(tmp_path, "main")
    _git(repo, "checkout", "-q", "--detach")
    st = local_state(str(repo), "main")
    assert st["state"] == "detached"
    assert "游离" in st["note"]


def test_cache_follows_branch_switch(tmp_path):
    """切分支后必须立刻改口：缓存键带 HEAD 的 mtime，不能把旧实况一直端出去。"""
    repo = _repo(tmp_path, "feat-x")
    assert cached_local_state(str(repo), "main")["state"] == "branch_mismatch"
    _git(repo, "checkout", "-q", "main")
    assert cached_local_state(str(repo), "main")["state"] == "ready"


def test_unreliable_bindings_only_lists_branch_problems(tmp_path):
    """只有「读得到但不是该读的那份」才算不可靠；路径没配 / 路径不存在不算。

    后两种情况下 `endpoints._scan` 本来就把库标成「不可查」，结论落 None，
    不会误判「接口不存在」——把它们也算进不可靠，会让每条契约都凭空多一句免责声明。
    """
    repo = _repo(tmp_path, "feat-x")
    bindings = [
        {"id": "cb:1", "name": "订单系统", "local_path": str(repo), "branch": "main"},
        {"id": "cb:2", "name": "支付系统", "local_path": "", "branch": "main"},
        {"id": "cb:3", "name": "渠道", "local_path": str(tmp_path / "gone"), "branch": "main"},
        {"id": "cb:4", "name": "已对齐", "local_path": str(repo), "branch": "feat-x"},
    ]
    out = unreliable_bindings(bindings)
    assert [b["id"] for b in out] == ["cb:1"]
    assert out[0]["state"] == "branch_mismatch"
    assert set(LOCAL_STATES) >= {"ready", "branch_mismatch", "branch_missing", "missing", "not_git"}


# ---------------------------------------------------------------------------
# local_dir：绑定 local_path → 可用目录（2026-11-18）
# ---------------------------------------------------------------------------
#
# 缺陷形态（两处消费方各写一遍就没人发现）：`Path(x or "")` 在 x 为空时得到 `.`，
# `is_dir()` 恒为 True，于是「未填本地路径」被当成「代码就在进程工作目录」。

def test_local_dir_none_for_blank():
    from forge.repo_state import local_dir

    assert local_dir("") is None
    assert local_dir(None) is None
    assert local_dir("   ") is None


def test_local_dir_none_for_missing_path(tmp_path):
    from forge.repo_state import local_dir

    assert local_dir(str(tmp_path / "nope")) is None
    # 传文件而不是目录，同样不是「可扫的代码库」
    f = tmp_path / "a.txt"
    f.write_text("x", encoding="utf-8")
    assert local_dir(str(f)) is None


def test_local_dir_returns_existing_dir(tmp_path):
    from forge.repo_state import local_dir

    assert local_dir(str(tmp_path)) == tmp_path


# ---------------------------------------------------------------------------
# is_git_root：仓库「根」与「位于仓库内」必须区分
#
# 为什么单独守（2026-12-01 实测）：`git rev-parse --git-dir` 在仓库任意子目录里都成功，
# 于是一个普通空目录只要放在仓库下面，就被当成独立仓库——构建变更清点出父仓库 702 个
# 文件，`git worktree add` 复制的也是父仓库整棵树。判据必须「目录内直接有 .git」。
# ---------------------------------------------------------------------------

def test_is_git_root_true_for_repo(tmp_path):
    from forge.repo_state import is_git_root

    assert is_git_root(str(_repo(tmp_path))) is True


def test_is_git_root_false_for_plain_dir(tmp_path):
    from forge.repo_state import is_git_root

    plain = tmp_path / "plain"
    plain.mkdir()
    assert is_git_root(str(plain)) is False


def test_is_git_root_false_for_subdir_of_repo(tmp_path):
    """仓库内的子目录不是「仓库根」：否则 git 会把父仓库的改动算到它头上。"""
    from forge.repo_state import is_git_root

    repo = _repo(tmp_path)
    sub = repo / "src"
    sub.mkdir()
    assert is_git_root(str(sub)) is False


def test_is_git_root_handles_worktree_git_file(tmp_path):
    """worktree / submodule 的 `.git` 是文件（`gitdir: ...`），仍应判为仓库根。"""
    from forge.repo_state import is_git_root

    repo = _repo(tmp_path)
    wt = tmp_path / "wt"
    _git(repo, "worktree", "add", "-q", str(wt), "-b", "wt-branch")
    assert (wt / ".git").is_file()
    assert is_git_root(str(wt)) is True
