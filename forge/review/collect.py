"""
forge · 评审采集 · git 提交与 diff 采集

负责「从本地仓库采集被评审对象」：commit 列表 + 变更 diff + 文件级统计。
全部通过 subprocess 调本机 git，只读操作（log / show），不修改仓库、不推远端。

设计约束：
- 体积有界：diff 总量 / 单 commit 双上限，超限按「保留较新提交」截断并显式标注，
  避免撑爆 LLM 上下文；
- 输入先校验后执行：路径 / 分支各自给出可操作的错误
  （路径不存在 / 非 git 仓库 / 分支不存在）；
- 防选项注入：分支名走严格允许集校验（杜绝 "-" 开头），路径 resolve 为绝对路径，
  git 参数一律数组传递不经 shell。
"""

from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional

from .common import (
    MAX_TOTAL_DIFF_CHARS,
    MAX_PER_COMMIT_CHARS,
    MAX_COMMITS,
    _BRANCH_RE,
    _default_branch,
    _earliest_commit_date,
    _fail,
    _git,
    _normalize_time,
    _validate_repo_branch,
)
from .keywords import commit_matches, extract_requirement_keywords

# git log/show 的 commit 分隔标记（patch hunk 头也是 @@，用独特前缀避免歧义）
_COMMIT_MARK = "__FORGE_COMMIT__"


def _parse_commits(stdout: str) -> List[Dict[str, str]]:
    """从带 _COMMIT_MARK 的 git log 输出解析提交列表（保持旧→新顺序）。"""
    commits: List[Dict[str, str]] = []
    for line in stdout.splitlines():
        if not line.startswith(_COMMIT_MARK):
            continue
        parts = line[len(_COMMIT_MARK):].split("\t", 3)
        if len(parts) == 4:
            commits.append({"hash": parts[0], "author": parts[1],
                            "date": parts[2], "subject": parts[3]})
    commits.reverse()
    return commits


def _build_stat_and_diff(repo: str, revs: List[str], truncate_commits: bool) -> Dict[str, Any]:
    """对给定提交（revs，旧→新）统计文件变更并拼装 diff，均带体积上限。

    revs 通过 `git log --no-walk` 精确锁定这些提交（不含其祖先），用于「关键词匹配后」
    只保留相关提交的变更。返回 {files, file_count, insertions, deletions, stat, diff, truncated}。
    """
    files: Dict[str, Dict[str, int]] = {}
    insertions = deletions = 0
    stat_lines: List[str] = []
    diff_parts: List[str] = []
    total_chars = 0
    truncated = False

    if revs:
        r = _git(repo, "log", "--no-walk", "--numstat",
                 f"--pretty=format:{_COMMIT_MARK}%H%x09%an%x09%ad%x09%s", *revs)
        if r.returncode == 0:
            for line in r.stdout.splitlines():
                if line.startswith(_COMMIT_MARK) or not line.strip():
                    continue
                parts = line.split("\t")
                if len(parts) != 3:
                    continue
                add_s, del_s, path = parts
                add = int(add_s) if add_s.isdigit() else 0
                dele = int(del_s) if del_s.isdigit() else 0
                if " => " in path:
                    path = path.split(" => ", 1)[1].strip("{}")
                agg = files.setdefault(path, {"insertions": 0, "deletions": 0})
                agg["insertions"] += add
                agg["deletions"] += dele
        insertions = sum(v["insertions"] for v in files.values())
        deletions = sum(v["deletions"] for v in files.values())
        stat_lines = [f"- {p}（+{v['insertions']} / -{v['deletions']}）"
                      for p, v in sorted(files.items(), key=lambda kv: -kv[1]["insertions"])]

        r = _git(repo, "log", "--no-walk", "-p", "--no-ext-diff", "--no-color",
                 f"--pretty=format:{_COMMIT_MARK}%H%x09%an%x09%ad%x09%s", *revs)
        per_commit: Dict[str, str] = {}
        if r.returncode == 0:
            cur_hash, buf = None, []
            for line in r.stdout.split("\n"):
                if line.startswith(_COMMIT_MARK):
                    if cur_hash:
                        per_commit[cur_hash] = "\n".join(buf).strip("\n")
                    cur_hash = line[len(_COMMIT_MARK):].split("\t", 1)[0][:40] or None
                    buf = [line[len(_COMMIT_MARK):]]
                elif cur_hash:
                    buf.append(line)
            if cur_hash:
                per_commit[cur_hash] = "\n".join(buf).strip("\n")

        for c in reversed(revs):   # 新 → 旧：超限时丢掉更旧的 commit
            patch = per_commit.get(c)
            if not patch:
                continue
            header = f"commit {c[:8]}\n"
            if len(patch) > MAX_PER_COMMIT_CHARS:
                patch = patch[:MAX_PER_COMMIT_CHARS] + "\n…（该 commit 的 diff 过长，已截断）"
                truncated = True
            if total_chars + len(patch) > MAX_TOTAL_DIFF_CHARS:
                truncated = True
                break
            diff_parts.append(header + patch)
            total_chars += len(patch)

    return {
        "files": sorted(files.keys()),
        "file_count": len(files),
        "insertions": insertions,
        "deletions": deletions,
        "stat": "\n".join(stat_lines),
        "diff": "\n\n".join(diff_parts),
        "truncated": truncated,
    }


def collect_code_changes(local_path: str, branch: str, since: Optional[str] = None,
                         until: Optional[str] = None, rev_range: Optional[str] = None,
                         build_diff: bool = True) -> Dict[str, Any]:
    """采集分支上的代码变更（通用：支持时间窗 / 整条分支 / 指定 rev_range）。

    返回：{ok, repo, branch, since, until, commit_count, commits(旧→新),
          files, file_count, insertions, deletions, stat, diff, truncated}
          / {ok:False, error, message}
    """
    repo = _validate_repo_branch(local_path, branch)
    if isinstance(repo, dict):
        return repo
    branch = branch.strip()

    # 裸日期归一：since 补 00:00:00、until 补 23:59:59，保证两端都含当天
    git_since = _normalize_time(since, is_end=False)
    git_until = _normalize_time(until, is_end=True)
    base_args = [rev_range or branch, "--no-merges", "--date=short",
                 f"--pretty=format:{_COMMIT_MARK}%H%x09%an%x09%ad%x09%s"]
    if git_since:
        base_args += [f"--since={git_since}"]
    if git_until:
        base_args += [f"--until={git_until}"]

    r = _git(repo, "log", *base_args)
    if r.returncode != 0:
        return _fail("git_error", f"git log 失败：{(r.stderr or r.stdout).strip()[:300]}")
    commits = _parse_commits(r.stdout)
    if not commits:
        return _fail("no_commits",
                     f"分支 {branch} 在 {since or '全部'} ~ {until or '当前'} 没有提交（已忽略合并提交）。")
    truncated_commits = False
    if len(commits) > MAX_COMMITS:
        commits = commits[-MAX_COMMITS:]
        truncated_commits = True

    if not build_diff:
        return {
            "ok": True, "repo": repo, "branch": branch, "since": since, "until": until,
            "commit_count": len(commits), "commits": commits, "truncated": truncated_commits,
        }

    agg = _build_stat_and_diff(repo, [c["hash"] for c in commits], truncated_commits)
    return {
        "ok": True, "repo": repo, "branch": branch, "since": since, "until": until,
        "commit_count": len(commits), "commits": commits,
        "files": agg["files"], "file_count": agg["file_count"],
        "insertions": agg["insertions"], "deletions": agg["deletions"],
        "stat": agg["stat"], "diff": agg["diff"],
        "truncated": agg["truncated"] or truncated_commits,
    }


def collect_review_changes(local_path: str, branch: Optional[str],
                           requirement_name: Optional[str] = None,
                           with_diff: bool = True,
                           keywords_override: Optional[List[str]] = None,
                           since_override: Optional[str] = None,
                           until_override: Optional[str] = None,
                           allow_empty: bool = False) -> Dict[str, Any]:
    """按「整条分支 + 需求名称关键词」采集评审范围（review 阶段入口）。

    时间范围 = 分支最早提交时间 → 当前（采集整条分支）；
    提交记录 = commit message 命中需求名称关键词的才纳入（中文模糊匹配）。

    返回：在 collect_code_changes 基础上扩展
      scope_mode='name_keyword', requirement_name, keywords,
      total_commits(时间窗内全部), matched_commits, excluded_commits。

    keywords_override / since_override / until_override：仅在「评审范围确认」阶段
    用户填入了自定义值（提交记录匹配关键字 / 代码时间范围）时传入，覆盖按需求名称
    自动解析的建议值，确保实际评审使用的是用户确认事项中的值，而非自动建议值。

    allow_empty：用户显式指定了时间窗 / 关键字时置 True。此时「窗内 0 提交」或
    「0 条匹配」是合法的空范围，如实返回 matched_commits=0，而不是判采集失败——
    否则上层会静默回退自动范围，让用户自定义的范围完全不生效（2026-12-22 实测）。
    """
    # 校验路径（分支留空时稍后探测默认分支）
    if not (local_path or "").strip():
        return _fail("missing_config", "缺少本地代码地址（请在「关联代码库」中填写本地路径）")
    try:
        repo = str(Path(local_path.strip()).expanduser().resolve())
    except Exception:
        return _fail("path_not_found", f"本地代码地址无法解析：{local_path}")
    if not Path(repo).is_dir():
        return _fail("path_not_found", f"本地代码地址不存在或不是目录：{repo}")
    r = _git(repo, "rev-parse", "--is-inside-work-tree")
    if r.returncode != 0 or r.stdout.strip() != "true":
        return _fail("not_a_git_repo", f"该目录不是 git 仓库（或不在工作区内）：{repo}")

    if not (branch or "").strip():
        branch = _default_branch(repo) or ""
    if not (branch or "").strip():
        return _fail("missing_config", "缺少代码分支（请在「关联代码库」中填写分支）")
    if not _BRANCH_RE.match(branch.strip()):
        return _fail("invalid_branch",
                     f"分支名不合法：{branch}（仅允许字母 / 数字 / . _ - /，且不能以 - 开头）")
    r = _git(repo, "rev-parse", "--verify", "--quiet", f"{branch.strip()}^{{commit}}")
    if r.returncode != 0:
        return _fail("branch_not_found", f"分支不存在或无法解析：{branch}（仓库：{repo}）")
    branch = branch.strip()

    # 时间范围：分支最早提交 → 当前；若用户确认时自定义了时间窗则覆盖
    since = _earliest_commit_date(repo, branch) or None
    until = date.today().strftime("%Y-%m-%d")
    if not since:
        # 拿不到最早提交日期（极少）：退化为纯整条分支（不传 since/until）
        since = None
    if since_override:
        since = since_override
    if until_override:
        until = until_override

    # 先列出时间窗内全部提交（不构建 diff，省一次大 diff 拼接）
    base = collect_code_changes(local_path, branch, since=since, until=until, build_diff=False)
    if not base.get("ok"):
        if allow_empty and base.get("error") == "no_commits":
            all_commits = []       # 用户自定义窗内确无提交：合法空范围
        else:
            return base
    else:
        all_commits = base["commits"]

    # 关键词：默认按需求名称自动抽取；若用户在确认时填了自定义关键字则覆盖。
    # keywords_override 为 [] 表示「不按关键字过滤、纳入全部提交」（与无关键字同义）。
    if keywords_override is not None:
        keywords = list(keywords_override)
    else:
        keywords = extract_requirement_keywords(requirement_name) if requirement_name else []
    if keywords:
        matched = [c for c in all_commits if commit_matches(c["subject"], keywords)]
    else:
        matched = all_commits
    excluded = len(all_commits) - len(matched)

    if not matched and not allow_empty:
        return _fail(
            "no_related_commits",
            f"分支 {branch} 在 {since or '最早提交'} ~ {until} 共有 {len(all_commits)} 个提交，"
            f"但无一条 commit message 与需求名称「{requirement_name}」匹配"
            f"（关键词：{', '.join(keywords) or '无'}）。"
            "请检查需求名称或该分支是否确为本需求的改动分支。",
        )

    agg = _build_stat_and_diff(repo, [c["hash"] for c in matched], False)
    # with_diff=False（预览评审范围）时不需要 diff 文本，清空以减小体积，但保留文件统计。
    if not with_diff:
        agg["diff"] = ""
        agg["truncated"] = False

    return {
        "ok": True,
        "repo": repo,
        "branch": branch,
        "since": since,
        "until": until,
        "scope_mode": "name_keyword",
        "requirement_name": requirement_name,
        "keywords": keywords,
        "total_commits": len(all_commits),
        "matched_commits": len(matched),
        "excluded_commits": excluded,
        "commit_count": len(matched),
        "commits": matched,
        "files": agg["files"], "file_count": agg["file_count"],
        "insertions": agg["insertions"], "deletions": agg["deletions"],
        "stat": agg["stat"], "diff": agg["diff"],
        "truncated": agg["truncated"],
    }
