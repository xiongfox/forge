"""
forge · 评审（Review）阶段代码变更采集 · 公共常量与 git 只读基础

收口 code_review 拆包后的共享常量、错误构造、git 只读执行、仓库/分支校验、
分支探测与时间窗归一。其余子模块（keywords / collect / scope / format）均依赖本模块。

评审范围（被评审对象）的确定方式（与用户约定）：
  1. 分支信息来自「需求绑定的代码库」（requirement_codebases 表），不再单独维护评审配置；
  2. 时间范围 = 绑定分支的「最早提交时间」→ 当前时间，即采集整条分支的提交历史；
  3. 提交记录筛选 = 仅纳入 commit message 与「需求名称关键词」匹配的提交
     （中文模糊匹配，可能漏判/误判；匹配过程对评审者透明：展示匹配/排除数量与关键词）。

全部通过 subprocess 调本机 git，只读操作（log / show），不修改仓库、不推远端。
"""

import re
import subprocess
from datetime import date
from pathlib import Path
from typing import Any, Dict, Optional

# 采集体积上限（字符）：总量与单 commit 双上限，超出截断并标注
MAX_TOTAL_DIFF_CHARS = 120_000
MAX_PER_COMMIT_CHARS = 30_000
# commit 数上限（分支过长时防止无限拉取；保留较新的）
MAX_COMMITS = 200
# 文件清单展示上限（注入提示词时）
MAX_FILES_IN_PROMPT = 300
# 需求名称关键词上限（用于 commit message 匹配）
MAX_KEYWORDS = 16

# 分支名允许集：字母 / 数字开头，可含 . _ - /（覆盖 main、release/1.2、feature_x、origin/main 等）
_BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")
# 默认主干候选（用于「分支未显式指定时」探测当前/默认分支）
_TRUNK_CANDIDATES = ("main", "master", "develop", "trunk")


def _fail(code: str, message: str) -> Dict[str, Any]:
    return {"ok": False, "error": code, "message": message}


def _git(local_path: str, *args: str, timeout: int = 120) -> subprocess.CompletedProcess:
    """执行只读 git 命令；参数数组传递，不经 shell。"""
    return subprocess.run(
        ["git", "-C", local_path, *args],
        capture_output=True, text=True, timeout=timeout, errors="replace",
    )


def _validate_repo_branch(local_path: Optional[str], branch: Optional[str]) -> Any:
    """校验路径与分支。返回 repo(绝对路径) 或 _fail(...) 字典。"""
    if not (local_path or "").strip():
        return _fail("missing_config", "缺少本地代码地址（请在「关联代码库」中填写本地路径）")
    if not (branch or "").strip():
        return _fail("missing_config", "缺少代码分支（请在「关联代码库」中填写分支）")
    if not _BRANCH_RE.match(branch.strip()):
        return _fail("invalid_branch", f"分支名不合法：{branch}（仅允许字母 / 数字 / . _ - /，且不能以 - 开头）")
    try:
        repo = str(Path(local_path.strip()).expanduser().resolve())
    except Exception:
        return _fail("path_not_found", f"本地代码地址无法解析：{local_path}")
    if not Path(repo).is_dir():
        return _fail("path_not_found", f"本地代码地址不存在或不是目录：{repo}")
    r = _git(repo, "rev-parse", "--is-inside-work-tree")
    if r.returncode != 0 or r.stdout.strip() != "true":
        return _fail("not_a_git_repo", f"该目录不是 git 仓库（或不在工作区内）：{repo}")
    # 分支 / 引用必须能解析到一个 commit（兼容本地分支、origin/x、tag、SHA）
    r = _git(repo, "rev-parse", "--verify", "--quiet", f"{branch.strip()}^{{commit}}")
    if r.returncode != 0:
        return _fail("branch_not_found", f"分支不存在或无法解析：{branch}（仓库：{repo}）")
    return repo


def _default_branch(repo: str) -> Optional[str]:
    """未显式指定分支时，探测仓库当前分支；否则按主干候选；再否则取第一个本地分支。"""
    r = _git(repo, "symbolic-ref", "--short", "HEAD")
    if r.returncode == 0 and r.stdout.strip():
        return r.stdout.strip()
    for t in _TRUNK_CANDIDATES:
        r = _git(repo, "rev-parse", "--verify", "--quiet", f"{t}^{{commit}}")
        if r.returncode == 0:
            return t
    r = _git(repo, "branch", "--format=%(refname:short)")
    for line in r.stdout.splitlines():
        line = line.strip()
        if line:
            return line
    return None


def _normalize_time(value: Optional[str], is_end: bool) -> Optional[str]:
    """把时间窗端点归一为 git 可正确解析的格式。

    git 的 --since/--until 遇到裸日期（YYYY-MM-DD，无时刻）会一律当作当天
    00:00:00，于是 `--until=2026-10-16` 等价于 `… 00:00:00`，把当天提交全裁掉，
    导致同一天「最早提交日 == 当前日」时时间窗为空、采不到提交。

    这里：裸日期的 since 补 00:00:00、until 补 23:59:59，使两端都「含当天」；
    已带时刻的（如 ISO 8601）原样返回，不二次处理。
    """
    if not value:
        return value
    v = value.strip()
    if re.match(r"^\d{4}-\d{2}-\d{2}$", v):
        return f"{v} 23:59:59" if is_end else f"{v} 00:00:00"
    return v


def _earliest_commit_date(repo: str, branch: str) -> Optional[str]:
    """分支最早提交的日期（YYYY-MM-DD），用于「时间范围起点 = 拉取分支的时间」。"""
    r = _git(repo, "log", branch, "--reverse", "--format=%ad", "--date=short")
    if r.returncode != 0:
        return None
    for line in r.stdout.splitlines():
        line = line.strip()
        if re.match(r"^\d{4}-\d{2}-\d{2}$", line):
            return line
    return None
