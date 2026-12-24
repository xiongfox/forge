"""Build 隔离：git worktree 副本 + 快照，失败可丢弃（轻量执行器接口）。

为什么要它
----------
Build 是唯一**直接改磁盘**的阶段：执行器 CLI 在真实代码库上跑，改错了没有回退手段——
`git checkout .` 只能救回已跟踪文件，新增文件、未提交的半成品、跑歪的脚本全留在工作区。
完整沙箱（容器 / 镜像 / 资源限额）成本太高，而 80% 的风险其实只来自一件事：
**构建过程直接写用户的工作区**。所以这里只做最薄的一层：

  构建前 → `git worktree add` 一个独立副本（新分支 `forge/<需求>-<系统>`，从当前 HEAD 起）；
  构建中 → 执行器只改副本，原检出一行不动；
  确认后 → `commit` + 原分支 `merge --ff-only`（快进，不改历史）；
  丢弃时 → 删副本与临时分支，原检出**本来就没被动过**，无需回滚。

明确不做：容器隔离、资源限额、网络隔离、多机调度。非 git 目录 / 游离 HEAD 时自动降级为
「直接改真实目录」并如实记原因——降级要可见，不能假装隔离了。

状态落盘：`data/build_sandboxes/<需求>.json`（`data/` 已在 .gitignore 之外，不入库），
记录每个系统的副本路径 / 临时分支 / 基线 commit，确认与丢弃都以这份快照为准。
"""

import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from .repo_state import is_git_root, local_dir
from .store.common import norm_mid, strip_mid

logger = logging.getLogger(__name__)

ROOT = Path(__file__).parent.parent
MANIFEST_DIR = ROOT / "data" / "build_sandboxes"
SANDBOX_ROOT = Path(tempfile.gettempdir()) / "forge_sandbox"

# 关闭开关：FORGE_BUILD_SANDBOX=0/off 时退回「直接改真实目录」（老行为，便于排障）
def sandbox_enabled() -> bool:
    import os
    return (os.environ.get("FORGE_BUILD_SANDBOX", "1") or "1").strip().lower() not in (
        "0", "off", "false", "no")


def _slug(text: str) -> str:
    """转成可用作目录名 / 分支名的片段（git 分支名不允许空格与部分符号）。"""
    s = re.sub(r"[^a-zA-Z0-9._-]", "-", (text or "").split(":")[-1] or "x")
    s = re.sub(r"-+", "-", s).strip("-.")
    return (s or "x")[:40]


def _git(repo: str, *args: str, check: bool = False) -> subprocess.CompletedProcess:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if check and proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} 失败: {proc.stderr.strip()[:300]}")
    return proc


def _out(repo: str, *args: str) -> str:
    p = _git(repo, *args)
    return (p.stdout or "").strip() if p.returncode == 0 else ""


def is_git_repo(path: str) -> bool:
    """目录**本身**是不是 git 仓库的根（不是「位于某个仓库之内」）。

    判据与 `repo_state.local_state` 的 `not_git` 共用一份（`is_git_root`）。此前用的是
    `git rev-parse --git-dir`，它在仓库任意子目录里都能成功，于是「绑定了一个子目录」
    会被当成独立仓库：`git worktree add` 复制父仓库整棵树、`git status` 报父仓库的改动。
    """
    return is_git_root(path)


def _manifest_path(requirement_id: str) -> Path:
    return MANIFEST_DIR / f"{_slug(requirement_id)}.json"


def load_manifest(requirement_id: str) -> Dict[str, Any]:
    p = _manifest_path(requirement_id)
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception as e:
        logger.warning(f"读取构建沙箱清单失败（按无沙箱处理）: {e}")
        return {}


# manifest 是「每需求一个文件」的 read-modify-write（prepare_for_build / apply /
# discard_all），而多系统 build 允许并行：api 层锁 key 是 `stage|codebase_id`，
# 不同 codebase 各拿各的锁，两个系统的 prepare/apply 可同时落到这里——此前对
# 同一 JSON 无锁读改写，实测两个线程并发会把先写的一方整条覆盖掉（该系统的
# 副本记录静默消失 → 确认时 apply 报 no_sandbox，改动永不合入）。
# 进程内用这把锁串行化全部读改写；跨进程（远端执行节点）各自持有本机 data/，
# 不共享文件，不存在竞争。写盘走「临时文件 + os.replace」原子替换：中断只会
# 留下旧版或新版，不会留下半截 JSON 让 load_manifest 静默降级成空清单。
_MANIFEST_LOCK = threading.Lock()


def _save_manifest(requirement_id: str, data: Dict[str, Any]) -> None:
    MANIFEST_DIR.mkdir(parents=True, exist_ok=True)
    p = _manifest_path(requirement_id)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)


def _update_manifest(requirement_id: str, mutate) -> Dict[str, Any]:
    """进程内串行化「读清单 → mutate → 原子写回」。

    `mutate(manifest)` 收到当前清单，返回新清单。git 副本操作**不要**放进 mutate
    （锁内只做内存与文件操作，避免长持锁阻塞其它需求的并发写回）。
    """
    with _MANIFEST_LOCK:
        manifest = load_manifest(requirement_id)
        new = mutate(manifest)
        _save_manifest(requirement_id, new)
        return new


def discard(repo: str, sandbox: Dict[str, Any]) -> Dict[str, Any]:
    """删掉副本与临时分支（幂等）。原检出不受影响——这正是隔离的意义。"""
    path = sandbox.get("path") or ""
    branch = sandbox.get("branch") or ""
    removed = False
    result: Dict[str, Any] = {"discarded": True, "path": path, "branch": branch,
                              "removed": removed}
    if path and Path(path).exists():
        # manifest 是外部可读写的 JSON，path 字段损坏 / 被篡改时绝不能拿它当删除
        # 依据——删除前必须校验归属：只允许删本系统创建的 SANDBOX_ROOT 下的目录。
        try:
            in_root = Path(path).resolve().is_relative_to(SANDBOX_ROOT.resolve())
        except (OSError, ValueError):
            in_root = False
        if not in_root:
            result["discarded"] = False
            result["refused"] = (f"路径不在沙箱根 {SANDBOX_ROOT} 下，拒绝删除"
                                 "（manifest 的 path 字段可能已损坏）")
            return result
        removed = _git(repo, "worktree", "remove", "--force", path).returncode == 0
        if not removed:
            try:
                shutil.rmtree(path)
            except OSError as e:
                result["error"] = f"副本目录删除失败：{e}"
            _git(repo, "worktree", "prune")
        # 以磁盘真实状态为准，不谎报：worktree remove / rmtree 失败时 removed 必须为 False
        removed = not Path(path).exists()
        result["removed"] = removed
    if branch:
        _git(repo, "branch", "-D", branch)  # 不存在时返回非 0，属正常
    return result


class PendingSandboxError(RuntimeError):
    """隔离副本里还有未合入的改动，拒绝静默丢弃（P0，2026-12-19）。

    此前 `prepare()` 每次构建都先 `discard()` 旧副本再重建：上一轮未确认（或失败遗留）的
    改动会被无声抹掉，用户只看到「这次是空的」。去掉静默丢弃后，调用方必须先显式
    `apply`/`discard_all`，或确知该副本无未合入改动，才能重建。
    """

    def __init__(self, pending: List[Dict[str, Any]]):
        self.pending = list(pending or [])
        names = "、".join(
            str(p.get("name") or p.get("codebase_id") or "未命名系统") for p in self.pending
        ) or "未知系统"
        super().__init__(
            f"上次构建的隔离副本中还有未合入的改动（{names}），已阻止本次重跑以免丢失。"
            "请先在构建阶段的「构建副本」区域点击「合入绑定分支」或「丢弃副本」，再重新运行。"
        )


def _sandbox_pending(repo: str, meta: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """判断一个已存在的副本是否有未合入改动（工作区脏 / 领先基线提交）。

    判据偏保守：status 或 rev-list 读不到时按「有未合入改动」处理，绝不当作干净副本
    直接删掉（宁可让用户手动丢弃，也不静默丢数据）。干净且未领先基线返回 None。
    """
    path = (meta or {}).get("path") or ""
    if not path or not Path(path).is_dir():
        return None
    st = _git(path, "status", "--porcelain", "-uall")
    dirty = True
    if st.returncode == 0:
        dirty = bool((st.stdout or "").strip())
    ahead = 0
    ahead_ok = False
    base = (meta or {}).get("base_head") or ""
    if base:
        rv = _git(path, "rev-list", "--count", f"{base}..HEAD")
        if rv.returncode == 0:
            try:
                ahead = int((rv.stdout or "0").strip() or 0)
                ahead_ok = True
            except ValueError:
                ahead_ok = False
    if not dirty and ahead_ok and ahead == 0:
        return None
    return {
        "codebase_id": (meta or {}).get("codebase_id") or "",
        "name": (meta or {}).get("name") or "",
        "path": path,
        "branch": (meta or {}).get("branch") or "",
        "base_branch": (meta or {}).get("base_branch") or "",
        "dirty": dirty,
        "commits_ahead": ahead,
        "unknown": bool(not ahead_ok or st.returncode != 0),
    }


def _reusable_sandbox(repo: str, prev: Dict[str, Any], path: Path, branch: str,
                      base_head: str) -> Optional[Dict[str, Any]]:
    """判断上一轮副本能否原样复用（P1：减少重复建副本、保留副本内已装好的依赖）。

    复用条件（全部满足才复用，偏保守）：
      - 清单里有同一代码库的旧条目且绑定仓库未变；
      - 副本目录仍在、是有效 worktree，检出在临时分支且提交 == 当前基线；
      - 工作区干净且未领先基线（`_sandbox_pending` 返回 None）。

    干净但基线已前进（原仓库有新提交）的旧副本不复用——直接删掉重建不丢数据。
    """
    if not prev or prev.get("repo") != repo:
        return None
    p = Path(prev.get("path") or "")
    if not p.is_dir() or p.resolve() != path.resolve():
        return None
    if (prev.get("branch") or "") != branch:
        return None
    if (prev.get("base_head") or "") != base_head:
        return None
    if _out(str(p), "rev-parse", "--abbrev-ref", "HEAD") != branch:
        return None
    if _out(str(p), "rev-parse", "HEAD") != base_head:
        return None
    if _sandbox_pending(repo, {**prev, "path": str(p), "branch": branch}):
        return None
    return prev


def prepare(repo: str, requirement_id: str, codebase_id: str = "",
            codebase_name: str = "", replace: bool = False) -> Dict[str, Any]:
    """为一个仓库准备隔离副本。返回沙箱元数据；不可隔离时返回 `{"sandboxed": False, "reason": ...}`。

    降级条件（都不阻断构建，只是不隔离）：非 git 仓库 / 游离 HEAD / 目录不存在 / git 不可用。
    已有副本仍带未合入改动（脏或领先基线）时抛 `PendingSandboxError`，不静默丢弃；
    只有显式 `replace=True`（调用方明确知道要放弃）才覆盖。
    已有副本干净且仍基于当前 HEAD 时直接复用（`reused: True`，保留副本内的依赖安装结果）。
    """
    if not sandbox_enabled():
        return {"sandboxed": False, "reason": "disabled", "repo": repo}
    if not repo or not Path(repo).is_dir():
        return {"sandboxed": False, "reason": "missing_path", "repo": repo}
    if not is_git_repo(repo):
        return {"sandboxed": False, "reason": "not_git", "repo": repo}
    base_branch = _out(repo, "rev-parse", "--abbrev-ref", "HEAD")
    if not base_branch or base_branch == "HEAD":
        return {"sandboxed": False, "reason": "detached_head", "repo": repo}
    base_head = _out(repo, "rev-parse", "HEAD")
    if not base_head:
        return {"sandboxed": False, "reason": "no_commit", "repo": repo}

    req = _slug(requirement_id)
    cb = _slug(codebase_id or codebase_name or Path(repo).name)
    path = SANDBOX_ROOT / req / cb
    branch = f"forge/{req}-{cb}"

    prev = ((load_manifest(requirement_id).get("sandboxes") or {}).get(codebase_id or "") or {})
    if not replace:
        reusable = _reusable_sandbox(repo, prev, path, branch, base_head)
        if reusable:
            return {
                **reusable,
                "sandboxed": True,
                "repo": repo,
                "path": str(path),
                "branch": branch,
                "base_head": base_head,
                "base_branch": base_branch,
                "codebase_id": codebase_id or "",
                "name": codebase_name or prev.get("name") or "",
                "reused": True,
            }
    prior = {"path": prev.get("path") or str(path), "branch": prev.get("branch") or branch}
    probe = {**prev, "path": prior["path"], "branch": prior["branch"],
             "codebase_id": codebase_id or "", "name": codebase_name or prev.get("name") or ""}
    pending = None if replace else _sandbox_pending(repo, probe)
    if pending:
        raise PendingSandboxError([pending])

    # 只有确认没有未合入改动（或调用方显式 replace）才清掉上一轮副本与分支
    discard(repo, prior)

    path.parent.mkdir(parents=True, exist_ok=True)
    proc = _git(repo, "worktree", "add", "-b", branch, str(path), base_head)
    if proc.returncode != 0:
        logger.warning(f"创建构建副本失败，降级为直接改真实目录: {proc.stderr.strip()[:200]}")
        return {"sandboxed": False, "reason": "worktree_failed", "repo": repo,
                "detail": proc.stderr.strip()[:300]}

    return {
        "sandboxed": True,
        "repo": repo,
        "path": str(path),
        "branch": branch,
        "base_head": base_head,
        "base_branch": base_branch,
        "codebase_id": codebase_id or "",
        "created_at": datetime.now().isoformat(),
        # 起始快照：供事后核对「这次构建基于哪一版代码」
        "dirty_at_start": bool(_out(repo, "status", "--porcelain", "-uall")),
    }


def _pending_among(requirement_id: str, targets: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """targets（已按 codebase_id 过滤）里仍带未合入改动的副本清单（空 = 无阻塞）。"""
    boxes = load_manifest(requirement_id).get("sandboxes") or {}
    blocked = []
    for cb in targets:
        cid = cb.get("id") or ""
        meta = boxes.get(cid)
        if not meta:
            continue
        p = _sandbox_pending(meta.get("repo") or cb.get("local_path") or "",
                             {**meta, "codebase_id": cid,
                              "name": cb.get("name") or meta.get("name") or ""})
        if p:
            blocked.append(p)
    return blocked


def pending_for_build(requirement_id: str, codebases: List[Dict[str, Any]],
                      codebase_id: str = None) -> List[Dict[str, Any]]:
    """预检：本次构建会被哪些未合入副本拦住（空 = 放行）。

    与 `prepare_for_build` 共用 `_pending_among` 这同一份判据：前置门禁先拦一次
    （走「被拦截」而不是运行失败），`prepare_for_build` 在执行器拉起前再查一次兜底。
    """
    targets = []
    for cb in codebases or []:
        cid = (cb.get("id") or "")
        # 指定系统时只检查该系统（多系统各自独立构建）
        if codebase_id and cid != codebase_id:
            continue
        targets.append(cb)
    return _pending_among(requirement_id, targets)


def prepare_for_build(requirement_id: str, codebases: List[Dict[str, Any]],
                      codebase_id: str = None, replace: bool = False) -> Dict[str, Any]:
    """为一次构建准备副本，并落盘清单。返回 `{cb_id: sandbox}`（只含已隔离的），
    以及 `skipped: [{cb_id, reason}]`，让调用方能如实告诉用户哪些库没隔离。

    已有副本带未合入改动且没有 `replace=True` 时抛 `PendingSandboxError`：先整体预检
    再动手，避免多系统里「前一个刚建好、后一个被拦」留下没有 manifest 记录的孤儿副本。
    """
    targets = []
    for cb in codebases or []:
        cid = (cb.get("id") or "")
        # 指定系统时只隔离该系统（多系统各自独立构建）
        if codebase_id and cid != codebase_id:
            continue
        targets.append(cb)

    if not replace:
        blocked = _pending_among(requirement_id, targets)
        if blocked:
            raise PendingSandboxError(blocked)

    # git worktree 操作放锁外（慢），只有 manifest 读改写进锁（见 _MANIFEST_LOCK）。
    prepared: List[tuple] = []
    dropped: List[str] = []
    skipped: List[Dict[str, str]] = []
    for cb in targets:
        cid = (cb.get("id") or "")
        local = cb.get("local_path") or ""
        meta = prepare(local, requirement_id, cid, cb.get("name") or "", replace=replace)
        if meta.get("sandboxed"):
            prepared.append((cid, {**meta, "name": cb.get("name") or ""}))
        else:
            skipped.append({"codebase_id": cid, "name": cb.get("name") or "",
                            "reason": meta.get("reason") or "unknown"})
            dropped.append(cid)

    def _merge(manifest: Dict[str, Any]) -> Dict[str, Any]:
        # 在最新清单上合并本次结果：并发 prepare 同一需求的其它系统时，各自的
        # entries 都能落到盘上，不会互相覆盖（P1 修复的核心）。
        entries = dict(manifest.get("sandboxes") or {})
        for cid, meta in prepared:
            entries[cid] = meta
        for cid in dropped:
            entries.pop(cid, None)
        return {"requirement_id": requirement_id, "sandboxes": entries,
                "updated_at": datetime.now().isoformat()}

    final = _update_manifest(requirement_id, _merge)
    return {"sandboxes": final.get("sandboxes") or {}, "skipped": skipped}


def record_setup(requirement_id: str, codebase_id: str, result: Dict[str, Any]) -> None:
    """把依赖准备（setup）结果写入清单对应副本条目（P1）。

    落盘意义：① 状态可见（`status()` 带 setup）；② 复用副本时判断「同命令且已成功 →
    不必重跑」；③ 编译验证据此把「依赖没装好」标成「验不了」而不是「未通过」。
    """
    def _merge(manifest: Dict[str, Any]) -> Dict[str, Any]:
        boxes = dict(manifest.get("sandboxes") or {})
        meta = boxes.get(codebase_id or "")
        if isinstance(meta, dict):
            boxes[codebase_id] = {**meta, "setup": result}
        return {"requirement_id": requirement_id, "sandboxes": boxes,
                "updated_at": datetime.now().isoformat()}

    _update_manifest(requirement_id, _merge)


def sandbox_path(requirement_id: str, codebase_id: str) -> Optional[str]:
    """某系统当前生效的副本路径（没有则 None）。

    用 `local_dir` 判存在而不是 `Path(meta.get("path") or "").is_dir()`：后者在 path
    字段缺失时会把当前目录当成副本目录（`Path("") == Path(".")`），返回一个假路径。
    """
    meta = (load_manifest(requirement_id).get("sandboxes") or {}).get(codebase_id or "")
    if meta and local_dir(meta.get("path")):
        return meta["path"]
    return None


def commit_message(requirement_id: str, requirement_name: str = None,
                   trigger: str = "", stage_label: str = "",
                   name: str = "", branch: str = "") -> str:
    """构建副本 commit 信息**唯一生成入口**。

    标题固定 `forge:<需求名>.<需求id>`（2026-12-22 用户指定）：短 ID 便于 `git log --oneline`
    一眼读懂，不再出现 `requirements:40506214` 这类冗长 record id，也不会有
    「构建 构建产物」这类重复字样。完整 record id / 触发方式 / 阶段 / 代码库 / 分支
    放 commit body，需要溯源时 `git show` 即可看到。

    需求名可能含换行 / 控制字符 / 超长文本，统一压成单行并截断，保证 git subject 合法。
    """
    mid = strip_mid(requirement_id) or "unknown"
    req_name = re.sub(r"\s+", " ", str(requirement_name or "")).strip()
    if not req_name:
        req_name = "未命名需求"
    if len(req_name) > 60:
        req_name = req_name[:60].rstrip() + "…"
    subject = f"forge:{req_name}.{mid}"
    body = [f"Requirement: {norm_mid(requirement_id)}"]
    if trigger:
        body.append(f"Trigger: {trigger}")
    if stage_label:
        body.append(f"Stage: {stage_label}")
    if name:
        body.append(f"Codebase: {name}")
    if branch:
        body.append(f"Branch: {branch}")
    return subject + "\n\n" + "\n".join(body)


def _commit_all(sandbox: Dict[str, Any], message: str) -> Optional[str]:
    """把副本里的改动提交到临时分支（未变更返回 None）。"""
    path = sandbox.get("path") or ""
    if not path or not Path(path).is_dir():
        return None
    st = _git(path, "status", "--porcelain", "-uall")
    if st.returncode != 0:
        # status 失败 ≠ 工作区干净：此处若静默返回，下游会判 no_changes 并销毁副本
        # （不可逆丢数据）。宁可报错保留副本让人处理。
        raise RuntimeError(f"读取副本工作区状态失败: {st.stderr.strip()[:300]}")
    if st.stdout.strip():
        _git(path, "add", "-A")
        proc = _git(path, "commit", "-m", message)
        if proc.returncode != 0:
            raise RuntimeError(f"提交构建副本失败: {proc.stderr.strip()[:300]}")
    sha = _out(path, "rev-parse", "HEAD")
    return sha or None


def apply(requirement_id: str, codebase_id: str = None,
          message: str = None) -> Dict[str, Any]:
    """确认构建：把副本改动提交并快进合入原分支，然后清掉副本。

    返回 `{applied, reason, details}`：
      - `applied=False, reason="no_sandbox"`：本次构建没有隔离（降级），无需动作；
      - `applied=False, reason="no_changes"`：副本里没有改动；
      - `applied=False, reason="ff_failed"`：原分支已前进 / 有本地改动，**不强行合并**，
        保留副本供人工处理（`details` 给出路径与分支）；
      - `applied=True`：已合入，`details` 含 commit 与受影响仓库。
    """
    # apply 是确认链路上的低频人工操作，整体持 _MANIFEST_LOCK：合入期间的 git 操作
    # 稍慢无妨，正确性优先（与 prepare_for_build 的并发写回互斥，避免「apply 判完
    # no_changes、prepare 刚好写回新条目」这类交错）。
    with _MANIFEST_LOCK:
        manifest = load_manifest(requirement_id)
        sandboxes = dict(manifest.get("sandboxes") or {})
        targets = {codebase_id: sandboxes[codebase_id]} if codebase_id and codebase_id in sandboxes \
            else ({} if codebase_id else sandboxes)
        if not targets:
            return {"applied": False, "reason": "no_sandbox", "details": []}

        applied, details = [], []
        default_msg = commit_message(requirement_id, trigger="构建确认")
        for cid, meta in targets.items():
            repo = meta.get("repo") or ""
            name = meta.get("name") or cid
            base_branch = meta.get("base_branch") or ""
            branch = meta.get("branch") or ""
            if not Path(meta.get("path") or "").is_dir():
                details.append({"codebase_id": cid, "name": name, "status": "skip",
                                "reason": "副本已不存在（可能已被清理）"})
                continue
            msg = message or default_msg
            sha = _commit_all(meta, msg)
            rev = _git(meta["path"], "rev-list", "--count", f"{meta.get('base_head')}..HEAD")
            if rev.returncode != 0:
                # rev-list 失败 ≠ 无改动：基线失效 / 副本损坏时宁可报错保留副本，
                # 绝不能把「读不到状态」当「没有改动」走 no_changes 的销毁分支。
                details.append({"codebase_id": cid, "name": name, "status": "error",
                                "reason": f"无法统计副本领先提交数：{rev.stderr.strip()[:200]}"
                                          f"（副本保留在 {meta.get('path')}，未销毁）",
                                "path": meta.get("path"), "branch": branch})
                continue
            ahead = rev.stdout.strip()
            if ahead == "0":
                details.append({"codebase_id": cid, "name": name, "status": "no_changes"})
                discard(repo, meta)
                sandboxes.pop(cid, None)
                continue

            current = _out(repo, "rev-parse", "--abbrev-ref", "HEAD")
            if current != base_branch:
                details.append({"codebase_id": cid, "name": name, "status": "ff_failed",
                                "reason": f"原仓库当前检出于 {current or '游离 HEAD'}，不是构建时的 "
                                          f"{base_branch}：未合入（副本保留在 {meta.get('path')}）",
                                "path": meta.get("path"), "branch": branch})
                continue
            proc = _git(repo, "merge", "--ff-only", branch)
            if proc.returncode != 0:
                details.append({"codebase_id": cid, "name": name, "status": "ff_failed",
                                "reason": f"{base_branch} 已前进或有本地改动，无法快进合并："
                                          f"{proc.stderr.strip()[:200]}（副本保留在 {meta.get('path')}）",
                                "path": meta.get("path"), "branch": branch})
                continue

            applied.append({"codebase_id": cid, "name": name, "commit": sha,
                            "commits": int(ahead or 0), "branch": base_branch, "message": msg})
            details.append({"codebase_id": cid, "name": name, "status": "applied", "commit": sha,
                            "branch": base_branch, "message": msg})
            discard(repo, meta)
            sandboxes.pop(cid, None)

        _save_manifest(requirement_id, {**manifest, "sandboxes": sandboxes,
                                        "updated_at": datetime.now().isoformat()})
    failed = [d for d in details if d.get("status") in ("ff_failed", "error")]
    if failed:
        return {"applied": False, "reason": failed[0].get("status"), "details": details,
                "message": "；".join(d.get("reason") or "" for d in failed)}
    if not applied:
        return {"applied": False, "reason": "no_changes", "details": details}
    return {"applied": True, "reason": "", "details": details}


def discard_all(requirement_id: str, codebase_id: str = None) -> Dict[str, Any]:
    """丢弃构建副本（构建被驳回 / 用户主动放弃时调用）。原检出从头到尾没被改过。"""
    with _MANIFEST_LOCK:
        manifest = load_manifest(requirement_id)
        sandboxes = dict(manifest.get("sandboxes") or {})
        targets = {codebase_id: sandboxes[codebase_id]} if codebase_id and codebase_id in sandboxes \
            else ({} if codebase_id else sandboxes)
        out = []
        for cid, meta in list(targets.items()):
            out.append({"codebase_id": cid, **discard(meta.get("repo") or "", meta)})
            sandboxes.pop(cid, None)
        _save_manifest(requirement_id, {**manifest, "sandboxes": sandboxes,
                                        "updated_at": datetime.now().isoformat()})
    return {"discarded": out}


def status(requirement_id: str) -> Dict[str, Any]:
    """当前隔离状态（前端 / 排障用）：每个副本的路径、分支、未提交改动、领先基线几个提交。"""
    sandboxes = load_manifest(requirement_id).get("sandboxes") or {}
    items = []
    for cid, meta in sandboxes.items():
        path = meta.get("path") or ""
        alive = bool(path) and Path(path).is_dir()
        porcelain = _out(path, "status", "--porcelain", "-uall") if alive else ""
        dirty_files = len([ln for ln in porcelain.splitlines() if ln.strip()])
        dirty = bool(alive and dirty_files)
        ahead = (int(_out(path, "rev-list", "--count",
                          f"{meta.get('base_head')}..HEAD") or 0)
                 if alive else 0)
        items.append({
            "codebase_id": cid,
            "name": meta.get("name") or "",
            "path": path,
            "branch": meta.get("branch") or "",
            "base_branch": meta.get("base_branch") or "",
            "alive": alive,
            "dirty": dirty,
            "dirty_files": dirty_files,
            "commits_ahead": ahead,
            # 未合入 = 工作区脏或领先基线；前端据此提示「副本里还有改动没处理」
            "unapplied": bool(alive and (dirty or ahead > 0)),
            "created_at": meta.get("created_at") or "",
            # 依赖准备（setup）结果：{command, ok, error?, exit_code?, ran_at?}；未配置为 None
            "setup": meta.get("setup"),
        })
    return {"sandboxes": items, "count": len(items), "enabled": sandbox_enabled()}
