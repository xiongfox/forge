"""执行器子进程防护（阶段 0 · 执行沙箱的第一层）。

阶段 0 的定位：在「CLI 直跑宿主机」这一层，补上**进程级资源限额 + 可选 macOS Seatbelt
沙箱**，封住两个安全底线——

1. 资源失控：一个被 prompt 注入 / 幻觉驱动的执行器，理论上可以 fork 海量子进程、写满
   磁盘、吃光内存。用 `resource.setrlimit` 在子进程 fork 后、exec 前设上限。
2. 越权写文件：执行器只需要写「工作区 / 沙箱副本」目录，不该碰宿主机其它位置。macOS 上
   用 `sandbox-exec`（Seatbelt 策略）把写权限收口到白名单目录。

⚠️ 环境事实（2026-11-21 实测）：Apple 自 macOS 15（Sequoia）起收紧 Seatbelt，`sandbox-exec`
的 `sandbox_apply` 对非系统签名进程返回 `Operation not permitted`（退出码 71），在当前
macOS 27.2.1 上**已彻底不可用**（连最宽松的 `(allow default)` 都被拒）。因此本模块把
Seatbelt 沙箱做成「真实探测 + 降级」——探测失败就静默回退，**资源限额（RLIMIT_*）是当前
macOS 上唯一真实有效的进程级防线**。真正的文件系统/网络隔离需容器运行时（阶段 4）。

设计原则（与项目硬约束一致）：

- **降级不阻断**：沙箱是增强项，任何不可用（非 macOS / sandbox-exec 缺失 / 策略生成失败）
  都回退到「仅资源限额」甚至「无防护」，绝不因为加防护把构建搞挂。
- **灰度开关**：`FORGE_EXEC_GUARD` 控制资源限额，`FORGE_EXEC_SANDBOX` 控制 Seatbelt 沙箱，
  默认关闭，跑真实数据验证后再定默认值。
- **纯函数可单测**：不依赖编排器实例，preexec_fn 与策略生成都是独立可测的。

⚠️ 这不是容器 / VM 级隔离（那是阶段 4 的活，依赖 Docker/containerd 运行时）。本模块是
「单机自用 → 企业级」路径上，当天可落地、且真正封住「CLI 无限权限」这一底线的一层。
"""

from __future__ import annotations

import logging
import os
import platform
import shutil
import stat
from pathlib import Path
from typing import Callable, List, Optional, Tuple

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 开关：环境变量读取（默认关闭，灰度验证后再定默认值）
# ---------------------------------------------------------------------------

def _env_bool(name: str, default: bool = False) -> bool:
    """读取布尔型环境变量；未设置用 default。"""
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def guard_enabled() -> bool:
    """资源限额是否开启（FORGE_EXEC_GUARD）。"""
    return _env_bool("FORGE_EXEC_GUARD", default=False)


def sandbox_enabled() -> bool:
    """Seatbelt 沙箱是否开启（FORGE_EXEC_SANDBOX）。"""
    return _env_bool("FORGE_EXEC_SANDBOX", default=False)


# ---------------------------------------------------------------------------
# 资源限额
# ---------------------------------------------------------------------------

# 默认限额（均可用环境变量覆盖）。单位说明：
#   RLIMIT_CPU      CPU 时间（秒，软上限；超限发 SIGXCPU）
#   RLIMIT_AS       进程虚拟内存（字节；超限 malloc 失败）
#   RLIMIT_FSIZE    单文件最大字节（超限写失败 + SIGXFSZ）
#   RLIMIT_NPROC    本 uid 可创建的进程数（防 fork 炸弹）
# 这些是「宁可打断也不能失控」的保守默认，企业级可按机器规模上调。
DEFAULT_LIMITS = {
    "cpu_seconds": 1800,          # 30 分钟 CPU 时间（墙钟另有 watchdog）
    "mem_bytes": 8 * 1024**3,     # 8 GiB 虚拟内存
    "fsize_bytes": 512 * 1024**2,  # 单文件 512 MiB
    "nproc": 256,                 # 最多 256 个进程
}


def _read_limit(key: str, env_var: str, default: int) -> int:
    raw = os.environ.get(env_var)
    if raw is None or not str(raw).strip():
        return default
    try:
        return int(str(raw).strip())
    except ValueError:
        logger.warning(f"环境变量 {env_var}={raw!r} 非法，回退默认 {default}")
        return default


def build_rlimits() -> dict:
    """构造本轮执行的资源限额 dict（读环境变量，供测试覆盖）。

    返回 {资源名: (soft, hard)}，键名与 resource 模块的 RLIMIT_* 对应；
    调用方用 resource.setrlimit(*pair) 逐个应用。CPU 的 hard 给 soft 的 2 倍
    （留一点缓冲），其余 soft==hard。
    """
    cpu = _read_limit("cpu_seconds", "FORGE_EXEC_RLIMIT_CPU", DEFAULT_LIMITS["cpu_seconds"])
    mem = _read_limit("mem_bytes", "FORGE_EXEC_RLIMIT_AS", DEFAULT_LIMITS["mem_bytes"])
    fsize = _read_limit("fsize_bytes", "FORGE_EXEC_RLIMIT_FSIZE", DEFAULT_LIMITS["fsize_bytes"])
    nproc = _read_limit("nproc", "FORGE_EXEC_RLIMIT_NPROC", DEFAULT_LIMITS["nproc"])
    return {
        "cpu": (cpu, max(cpu * 2, cpu + 1)),
        "as": (mem, mem),
        "fsize": (fsize, fsize),
        "nproc": (nproc, nproc),
    }


def make_preexec_fn() -> Optional[Callable[[], None]]:
    """返回一个在子进程 exec 前应用的 preexec_fn，用于设置资源限额。

    返回 None 表示当前环境不支持（resource 模块不可用 / 非 POSIX），调用方应直接跳过。
    """
    try:
        import resource
    except ImportError:  # 非 POSIX（Windows）
        return None

    limits = build_rlimits()

    def _apply() -> None:
        try:
            # 顺序刻意：先设 NPROC（防 fork 炸弹），再设内存/文件/CPU。
            for name, (soft, hard) in [
                ("nproc", limits["nproc"]),
                ("as", limits["as"]),
                ("fsize", limits["fsize"]),
                ("cpu", limits["cpu"]),
            ]:
                attr = getattr(resource, f"RLIMIT_{name.upper()}")
                resource.setrlimit(attr, (soft, hard))
        except (ValueError, OSError) as e:
            # 设 limit 失败（如 soft>hard 或权限不足）不阻断启动，只记录。
            logger.warning(f"设置子进程资源限额失败（继续无限额运行）: {e}")

    return _apply


# ---------------------------------------------------------------------------
# macOS Seatbelt 沙箱（sandbox-exec）
# ---------------------------------------------------------------------------

SANDBOX_EXEC_PATH = "/usr/bin/sandbox-exec"


def sandbox_exec_available() -> bool:
    """当前环境是否**真的**能用 sandbox-exec。

    注意：Apple 自 macOS 15（Sequoia）起收紧 Seatbelt，`sandbox-exec` 的
    `sandbox_apply` 对非系统签名进程返回 `Operation not permitted`（退出码 71）。
    因此在 macOS 15+ 上，即便二进制存在，策略也 apply 不了——这里做真实探测，
    而非只看「文件存在」，避免「以为沙箱生效了其实没有」（项目硬约束 §7）。

    探测：用最宽松的 `(allow default)` 策略跑一个 `/bin/echo`，成功即认为可用。
    """
    if platform.system() != "Darwin":
        return False
    if not os.path.exists(SANDBOX_EXEC_PATH):
        return False
    try:
        import subprocess
        r = subprocess.run(
            [SANDBOX_EXEC_PATH, "-p", "(version 1)(allow default)", "/bin/echo", "__guard_probe__"],
            capture_output=True, timeout=5,
        )
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def build_seatbelt_profile(write_dirs: List[str], read_dirs: Optional[List[str]] = None,
                           allow_network: bool = True) -> str:
    """生成 Seatbelt 沙箱策略文本（纯字符串，可单测）。

    默认拒绝一切（deny-default），仅放行：
    - 写：write_dirs 白名单（工作区 / 沙箱副本），及其子目录；
    - 读：read_dirs（代码库等）——默认与 write_dirs 并集，通常无需单独传；
    - 网络：allow_network=True 时放行（CLI 需连本地 LiteLLM 代理 127.0.0.1）。

    注意：Seatbelt 策略语言的 file-write* 带 subpath 语义（目录含子目录），
    这正是我们需要的「写权限收口到白名单目录树」。
    """
    read = list(write_dirs) + list(read_dirs or [])
    # 去重保序
    seen = set()
    wdirs = [d for d in write_dirs if not (d in seen or seen.add(d))]
    seen = set()
    rdirs = [d for d in read if not (d in seen or seen.add(d))]

    lines: List[str] = [
        "(version 1)",
        "(deny default)",
    ]
    # 放行网络：CLI 必须连本地 LiteLLM（127.0.0.1:4000）。若要更严可只放行 localhost，
    # 但 Seatbelt 的 network 规则是「允许网络」而非「允许某地址」，粒度受限，故用开关。
    if allow_network:
        lines.append("(allow network*)")
    # 放行读（含写目录：写需要先读）
    for d in rdirs:
        lines.append(f'(allow file-read* (subpath "{d}"))')
    # 放行写白名单
    for d in wdirs:
        lines.append(f'(allow file-write* (subpath "{d}"))')
    # 基础可执行 / 动态库加载：CLI 本身及系统库必须在沙箱内能运行
    lines.append('(allow process-exec (subpath "/usr") (subpath "/bin") (subpath "/opt") '
                 '(subpath "/usr/local") (subpath "/Library"))')
    lines.append('(allow file-read* (subpath "/System") (subpath "/usr") (subpath "/bin") '
                 '(subpath "/opt") (subpath "/usr/local") (subpath "/Library"))')
    return "\n".join(lines) + "\n"


def wrap_sandbox_command(cmd: List[str], profile: str,
                         profile_path: Optional[Path] = None) -> Tuple[List[str], Optional[Path]]:
    """把 CLI 启动命令包装成 sandbox-exec 形式。

    返回 (包装后的 argv, 策略临时文件路径)。策略文件由调用方负责在子进程结束后清理；
    若 profile_path 为 None，则写入一个临时文件并返回其路径。

    sandbox-exec 用法：`sandbox-exec -f <profile> -- <cmd...>`。
    """
    import tempfile

    tmp: Optional[Path] = None
    if profile_path is None:
        fd, p = tempfile.mkstemp(prefix="forge_seatbelt_", suffix=".sb")
        os.close(fd)
        tmp = Path(p)
        profile_path = tmp
    profile_path.write_text(profile, encoding="utf-8")
    return [SANDBOX_EXEC_PATH, "-f", str(profile_path), "--", *cmd], tmp


def resolve_executable(exe: str) -> Optional[str]:
    """解析 CLI 可执行文件路径（用于 Seatbelt 放行 process-exec）。

    返回绝对路径或 None（找不到）。sandbox-exec 需放行 CLI 二进制的 exec 权限，
    故需其真实路径。
    """
    return shutil.which(exe)


def is_writable_sandbox_dir(path: str) -> bool:
    """校验写入白名单目录存在且可写（否则 Seatbelt 会把 CLI 卡死在启动阶段）。

    目录不存在 / 不可写 → False，调用方应据此降级（不启用 Seatbelt）。
    """
    p = Path(path)
    if not p.exists() or not p.is_dir():
        return False
    return os.access(p, os.W_OK)


def build_guard_kwargs(cmd: List[str], cwd: str) -> dict:
    """构造传给 create_subprocess_exec 的防护参数。

    这是对外的单一入口：调用方在起子进程时把返回值解包进 create_subprocess_exec。

    返回 dict：
      - `preexec_fn`：资源限额函数（guard_enabled() 时），否则 None
      - `_guard_profile_path`：Seatbelt 策略临时文件路径（sandbox_enabled() 且可用时），
        调用方在子进程结束后清理；未启用时为 None
      - `argv`：最终命令行（sandbox 启用时为 sandbox-exec 包装后的）

    降级语义：任何一步不可用都静默回退，绝不 raise（沙箱是增强项）。
    """
    argv = list(cmd)
    preexec_fn = make_preexec_fn() if guard_enabled() else None

    profile_path: Optional[Path] = None
    if sandbox_enabled() and sandbox_exec_available():
        # 写白名单：工作区 cwd + 临时目录（CLI 自己的 scratch / 技能注入目录可能落在 TMP）
        write_dirs = []
        if cwd and is_writable_sandbox_dir(cwd):
            write_dirs.append(cwd)
        tmp = os.environ.get("TMPDIR") or "/tmp"
        write_dirs.append(tmp)
        try:
            profile = build_seatbelt_profile(write_dirs)
            argv, profile_path = wrap_sandbox_command(argv, profile)
        except OSError as e:
            logger.warning(f"生成 Seatbelt 沙箱策略失败（回退无沙箱运行）: {e}")
            argv = list(cmd)
            profile_path = None

    return {
        "argv": argv,
        "preexec_fn": preexec_fn,
        "_guard_profile_path": profile_path,
    }
