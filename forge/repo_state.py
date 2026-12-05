"""绑定代码库的**本地实况**：路径在不在、是不是 git 仓、检出分支是不是绑定的那一条。

为什么要做（2026-11-17，真实需求 f50f55f4）：编辑需求面板对两个库都显示绿色「本地就绪」，
但实际检出的分支是

    订单系统 jy-base-oms  → yas-master_jpy   （绑定写的是 yas-master_yeshang，两分支互差 10 / 29 个提交）
    支付系统 t-payment    → yas-dev          （绑定写的同样是 yas-master_yeshang）

台账的接口核验 / 证据路径核验读的都是**工作区文件**，于是「这个接口在不在」全是拿另一条分支
的代码判出来的。判对判错全凭运气，而界面上没有任何痕迹——因为「本地就绪」当时只是
`local_path 不是空字符串` 的同义词。系统的判断力问题，又一次被记在契约头上。

本模块只报告事实，不做任何 git 写操作（不 checkout、不 stash）：

    no_path          未配置本地路径（绑定只有 git 地址，Plan 只能凭文档）
    missing          路径不存在 / 不是目录
    not_git          目录在，但不是 git 仓库（无法判断分支）
    branch_missing   绑定分支在本地和 origin 都找不到（大概率写错了分支名）
    branch_mismatch  检出分支 ≠ 绑定分支（**核验读的不是这份代码**）
    detached         HEAD 游离（不在任何分支上，无法说「就是这一条」）
    ready            检出分支与绑定一致

`state` 只用来**提示**，绝不改绑定的值：自动切分支会动用户的仓库，代价远高于收益。
"""

import logging
import os

from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


def local_dir(local_path: Any) -> Optional[Path]:
    """绑定的 `local_path` → 可用的目录 Path；未配置或不存在时返回 None。

    **必须显式判空**：`Path("")` 等于当前目录，`Path("").is_dir()` 恒为 True。
    直接写 `Path(cb.get("local_path") or "")` 的后果是——未填本地路径的绑定被当成
    「代码就在进程工作目录」，于是把 forge 自己的源码扫进需求上下文，还可能让
    「已实现」判定凭空命中（2026-11-18 排查出两处：`content_service.codebase_str`、
    `research_service.realized_detection`）。

    与 `local_state` 的 `no_path` 口径同源（同样先 strip 再判空），三个消费方共用一份。
    """
    raw = str(local_path or "").strip()
    if not raw:
        return None
    p = Path(raw).expanduser()
    return p if p.is_dir() else None


def _git_dir(local_path: str) -> Optional[str]:
    """仓库的 git 目录（兼容 worktree / submodule 的 `.git` 文件写法）。"""
    dot = os.path.join(local_path, ".git")
    if os.path.isdir(dot):
        return dot
    if os.path.isfile(dot):
        try:
            with open(dot, "r", encoding="utf-8", errors="ignore") as fh:
                line = fh.readline().strip()
        except Exception:
            return None
        if line.lower().startswith("gitdir:"):
            target = line.split(":", 1)[1].strip()
            return target if os.path.isabs(target) else os.path.normpath(os.path.join(local_path, target))
    return None


def is_git_root(local_path: Any) -> bool:
    """目录**本身**是不是某个 git 仓库的根（不是「位于仓库之内」）。

    口径与 `local_state` 的 `not_git` 完全一致：只看目录内是否**直接**有 `.git`
    （目录，或 worktree / submodule 的 `.git` 文件），绝不向上查找。

    为什么不能用 `git rev-parse --git-dir`：它在仓库的任意子目录里都会成功。于是一个
    「不是仓库、只是恰好放在某个仓库下面」的绑定目录会被当成独立仓库——`git status`
    报出的是**父仓库的全部改动**（2026-12-01 实测：普通空目录绑进来，构建变更清点出
    父仓库 702 个文件），`git worktree add` 复制的也是父仓库整棵树。变更归属与隔离
    边界同时错位，界面上却仍显示「本地就绪」。

    `build_sandbox` 与 `runners_verify` 都走这一条判据，避免同一事实出现两种结论。
    """
    d = local_dir(local_path)
    return bool(d) and _git_dir(str(d)) is not None


def _common_dir(git_dir: str) -> str:
    """worktree 的 HEAD 与 refs 分居两处：commondir 指向真正存放 refs 的主仓。"""
    marker = os.path.join(git_dir, "commondir")
    if os.path.isfile(marker):
        try:
            with open(marker, "r", encoding="utf-8", errors="ignore") as fh:
                rel = fh.readline().strip()
            if rel:
                return rel if os.path.isabs(rel) else os.path.normpath(os.path.join(git_dir, rel))
        except Exception:
            pass
    return git_dir


def _head_branch(git_dir: str) -> str:
    """HEAD 指向的分支名；游离 HEAD 返回 `""`（不能说它「就是那条分支」）。"""
    try:
        with open(os.path.join(git_dir, "HEAD"), "r", encoding="utf-8", errors="ignore") as fh:
            head = fh.readline().strip()
    except Exception:
        return ""
    if head.startswith("ref:"):
        ref = head.split(":", 1)[1].strip()
        return ref[len("refs/heads/"):] if ref.startswith("refs/heads/") else ref
    return ""


def _ref_exists(common_dir: str, ref: str) -> bool:
    """本地分支 / origin 分支是否存在（loose ref 与 packed-refs 两条都看）。"""
    for cand in (ref, f"refs/remotes/origin/{ref}"):
        if os.path.isfile(os.path.join(common_dir, "refs", "heads", cand)):
            return True
        if os.path.isfile(os.path.join(common_dir, cand)):
            return True
    packed = os.path.join(common_dir, "packed-refs")
    if os.path.isfile(packed):
        try:
            with open(packed, "r", encoding="utf-8", errors="ignore") as fh:
                for line in fh:
                    line = line.strip()
                    if not line or line.startswith("#") or line.startswith("^"):
                        continue
                    parts = line.split(" ", 1)
                    if len(parts) == 2 and parts[1].strip() in (
                        f"refs/heads/{ref}", f"refs/remotes/origin/{ref}"):
                        return True
        except Exception:
            return True   # 读不了 packed-refs 时宁可说「存在」，避免误报分支名写错
    return False


def local_state(local_path: str, branch: str = "") -> Dict[str, Any]:
    """算一个绑定的本地实况（纯读文件，不起子进程，可高频调用）。"""
    path = (local_path or "").strip()
    bound = (branch or "").strip()
    out: Dict[str, Any] = {
        "state": "no_path", "local_branch": "", "bound_branch": bound,
        "path": path, "note": "",
    }
    if not path:
        out["note"] = "未配置本地路径：Plan 只能凭文档做现状分析，台账无法用代码核验接口"
        return out
    if not os.path.isdir(path):
        out.update(state="missing", note=f"本地路径不存在：{path}（换机器 / 挪过目录 / 还没 clone）")
        return out
    git_dir = _git_dir(path)
    if not git_dir:
        out.update(state="not_git", note="目录在，但不是 git 仓库：无法判断检出的是哪条分支")
        return out
    head = _head_branch(git_dir)
    out["local_branch"] = head
    if not bound:
        out.update(state="ready", note=f"未指定分支，按当前检出 {head or '游离 HEAD'} 读代码")
        return out
    if not head:
        out.update(state="detached", note="HEAD 游离（不在任何分支上）：无法确认读的是绑定分支")
        return out
    if head == bound:
        out.update(state="ready", note="")
        return out
    if not _ref_exists(_common_dir(git_dir), bound):
        out.update(state="branch_missing",
                   note=f"绑定分支 {bound} 在本地与 origin 都不存在（当前检出 {head}）：分支名可能写错")
        return out
    out.update(state="branch_mismatch",
               note=f"本地检出 {head}，绑定的是 {bound}：核验读的不是这份代码，结论不可信")
    return out


# 会不会让「代码核验」结论失真的状态。`missing` / `not_git` 不在此列——
# 那两种情况下 `_scan` 本来就把库标成「不可查」，结论落 None，不会误判「不存在」。
UNRELIABLE_STATES = frozenset({"branch_mismatch", "branch_missing", "detached"})

# 全部实况取值（测试与前端类型共用一份口径）
LOCAL_STATES = frozenset({
    "no_path", "missing", "not_git", "branch_missing", "branch_mismatch", "detached", "ready",
})

# 缓存：键里带 HEAD 的 mtime，切分支 / 提交后自动失效（不需要 TTL，也不会给出过时结论）
_CACHE: Dict[tuple, Dict[str, Any]] = {}


def cached_local_state(local_path: str, branch: str = "") -> Dict[str, Any]:
    path = (local_path or "").strip()
    key = (path, (branch or "").strip(), 0)
    git_dir = _git_dir(path) if path and os.path.isdir(path) else None
    if git_dir:
        try:
            key = (path, (branch or "").strip(), os.stat(os.path.join(git_dir, "HEAD")).st_mtime_ns)
        except Exception:
            pass
    hit = _CACHE.get(key)
    if hit is not None:
        return hit
    val = local_state(path, branch)
    if len(_CACHE) > 256:
        _CACHE.clear()
    _CACHE[key] = val
    return val


def unreliable_bindings(bindings: Optional[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """绑定里那些**会让代码核验失真**的库（分支不一致 / 分支不存在 / 游离 HEAD）。

    只挑这几种：它们共同的特征是「代码读得到、但读的不是该读的那份」——最危险的一类，
    因为没有报错、没有痕迹，结论看起来跟真的一样。
    """
    out: List[Dict[str, Any]] = []
    for b in bindings or []:
        st = cached_local_state(b.get("local_path") or "", b.get("branch") or "")
        if st.get("state") in UNRELIABLE_STATES:
            out.append({
                "id": b.get("id") or "",
                "name": b.get("name") or b.get("git_url") or "",
                **{k: st.get(k) for k in ("state", "local_branch", "bound_branch", "note")},
            })
    return out
