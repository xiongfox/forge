"""构建 / 测试命令的零配置探测与客观验证实跑。"""

import asyncio
import json
import logging
import os
import re
import shlex
import shutil
import signal
import subprocess
import xml.etree.ElementTree as ET

from pathlib import Path
from typing import (
    Dict,
    Any,
    List,
    Optional,
)

from ..repo_state import is_git_root
from . import common

logger = logging.getLogger(__name__)

# 执行器产生的未跟踪产物（构建输出 / 缓存 / 系统文件）不算「新增代码」——它们会
# 污染变更清单与代码事实清单，让契约回归 / 引用校验核到一堆非源码路径。目录级
# 按路径段匹配（build/ 这类名字只有作为目录出现才算产物，`build_plan.md` 不受影响）。
_ARTIFACT_DIR_RE = re.compile(
    r"(?:^|/)(?:node_modules|__pycache__|\.venv|venv|\.tox|\.mypy_cache|\.ruff_cache|"
    r"\.pytest_cache|dist|build|out|target|\.next|\.nuxt|\.turbo|\.cache|coverage|"
    r"vendor|\.gradle|\.idea|\.vscode)(?:/|$)")
_ARTIFACT_FILE_RE = re.compile(r"(?:^|/)(?:\.DS_Store|Thumbs\.db|(?:[^/]+\.(?:py[co]|log)))$")

# /bin/sh 找不到命令时的标准报错（POSIX 规定退出码 127）：`mvn: command not found`。
# 2026-12-18 实测：本机没装 mvn 时 mvn -q -DskipTests compile 被当成「构建未通过」写进
# 反思，把「环境缺工具验不了」误判成「代码编译失败」（红线 6：验不了不是未通过）。
_CMD_NOT_FOUND_RE = re.compile(r"(?:command not found|: not found\b)", re.IGNORECASE)


def _is_artifact(path: str) -> bool:
    return bool(_ARTIFACT_DIR_RE.match(path) or _ARTIFACT_FILE_RE.match(path))


def _cmd_unavailable(code: Optional[int], stderr: str) -> bool:
    """执行结果是否只是「本机找不到该命令」（而非命令真的跑过并失败）。"""
    return code == 127 and bool(_CMD_NOT_FOUND_RE.search(stderr or ""))


# npm 无 test 脚本 / 占位脚本 / jest 未配置：命令没跑到任何测试就退出，属于「验不了」。
# 三种真实形态（均实测过）：
#   - `Missing script: "test"`（npm 7+，退出码 1）
#   - `Error: no test specified`（npm init 默认占位脚本 `exit 1`，退出码 1）
#   - `No tests found` / `jest: not found`（jest 没配好或未安装）
_TEST_SCRIPT_MISSING_RE = re.compile(
    r"(?:Missing script:\s*\"?test\"?|no test specified|No tests found|"
    r"jest(?:\.js)?:\s*(?:not found|command not found)|Cannot find module ['\"]jest['\"])",
    re.IGNORECASE)


def _is_missing_test_script(code: Optional[int], stdout: str, stderr: str) -> bool:
    """命令是否因「没有测试脚本 / 未配置测试运行器」而退出（不是测试真的失败）。"""
    if code == 0:
        return False
    return bool(_TEST_SCRIPT_MISSING_RE.search((stdout or "") + "\n" + (stderr or "")))


def _is_real_test_script(script) -> bool:
    """package.json 的 test 脚本是否可能真的跑测试（排除「占位脚本」）。

    `npm init` 默认写 `"test": "echo \\"Error: no test specified\\" && exit 1"`——
    有这个脚本但必然 exit 1。跑它 = 把「项目没写测试」判成「测试未通过」，所以
    只认去掉占位串后仍有实际命令的脚本。
    """
    if not isinstance(script, str):
        return False
    s = script.strip()
    if not s:
        return False
    low = s.lower()
    if "no test specified" in low:
        return False
    if re.fullmatch(r"(?:exit\s+[1-9]\d*|true)", low):
        return False
    return True


# ---- P1 环境预检（三态：通过 / 未通过 / 无法验证）------------------------------------
# 三态判据：配置/探测出的命令先做工具链预检（needs + 命令首词），缺工具 → 直接
# 「验不了（inconclusive）」并说清缺什么，不把环境问题跑成「编译未通过」（红线 6）。

# shell 内建 / 轻量控制词：不是外部可执行程序，不参与预检。
_SHELL_BUILTINS = {
    "cd", "export", "set", "unset", "source", ".", "true", "false", ":", "echo", "printf",
    "mkdir", "rmdir", "rm", "cp", "mv", "ln", "touch", "cat", "test", "[", "if", "then",
    "else", "fi", "for", "while", "until", "case", "esac", "eval", "exec", "exit", "read",
}
_WRAPPER_WORDS = {"env", "time", "command", "nohup"}
_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
# 含 shell 展开/通配的 token 无法静态判定，预检时跳过（宁可漏检也不误报缺工具）。
_SHELLY_CHARS = set("$`(){}*?~<>!\"'")


def _command_tools(cmd: str) -> List[str]:
    """从 shell 命令串中提取需要预检的外部可执行程序（按 && || ; | 分段取首词）。

    跳过变量赋值前缀、shell 内建、`env/time/...` 包装词与含 shell 展开的 token。
    `cmd` 允许 `cd x && npm ci && npm run build` 这类链式写法。
    """
    tools: List[str] = []
    for seg in re.split(r"&&|\|\||;|\|", cmd or ""):
        try:
            toks = shlex.split(seg, posix=True)
        except ValueError:
            toks = seg.split()
        i = 0
        while i < len(toks) and _ASSIGN_RE.match(toks[i]):
            i += 1
        while i < len(toks) and toks[i] in _WRAPPER_WORDS:
            i += 1
            while i < len(toks) and _ASSIGN_RE.match(toks[i]):
                i += 1
        if i >= len(toks):
            continue
        head = toks[i]
        if head in _SHELL_BUILTINS or any(ch in _SHELLY_CHARS for ch in head):
            continue
        if head not in tools:
            tools.append(head)
    return tools


def _missing_tools(cmd: str, cwd: str, needs: str = "") -> List[str]:
    """执行前预检：显式 `needs` 与命令里引用的可执行程序是否就位（空 = 可运行）。

    - `needs`（逗号/空白分隔）：逐项 `shutil.which`；
    - 命令首词：路径型（`./mvnw` / 绝对路径）判「文件存在且可执行」；短名判 PATH
      （`python` 允许 `python3` 兜底——macOS 常见只有 python3）。
    """
    missing: List[str] = []
    seen = set()
    for tool in re.split(r"[,\s]+", (needs or "").strip()):
        tool = tool.strip()
        if not tool or tool in seen:
            continue
        seen.add(tool)
        if not shutil.which(tool):
            missing.append(tool)
    root = Path(cwd or ".")
    for head in _command_tools(cmd):
        if head in seen:
            continue
        seen.add(head)
        if "/" in head:
            p = Path(head) if os.path.isabs(head) else (root / head)
            if not (p.is_file() and os.access(p, os.X_OK)):
                missing.append(f"{head}（不存在或不可执行）")
        elif not shutil.which(head):
            if head == "python" and shutil.which("python3"):
                continue
            missing.append(head)
    return missing


# ---- 环境约定预览（代码库绑定表单用：让「留空会发生什么」可见）--------------------
# 只读探测，不执行命令；判据与 runner 实际验证同口径（自动识别命令 / 工具预检）。

_PROJECT_MARKERS = (
    (("pom.xml",), "Maven"),
    (("build.gradle", "build.gradle.kts"), "Gradle"),
    (("package.json", "tsconfig.json"), "Node"),
    (("go.mod",), "Go"),
    (("Cargo.toml",), "Rust"),
    (("pyproject.toml", "setup.py", "requirements.txt", "pytest.ini"), "Python"),
    (("Makefile",), "Makefile"),
)


def _auto_build_command(root: Path, names: set) -> Optional[str]:
    """按仓库标记自动探测构建/编译验证命令（与 `_detect_build_command` 同口径，
    但不依赖本次变更文件——Python 的 py_compile 需要变更清单，表单阶段无法预知）。"""
    if "tsconfig.json" in names:
        return "npx tsc --noEmit"
    if "package.json" in names:
        return "npm run build"
    if "go.mod" in names:
        return "go build ./..."
    if "Cargo.toml" in names:
        return "cargo build"
    if "pom.xml" in names:
        return ("./mvnw -q -DskipTests compile"
                if (root / "mvnw").exists() else "mvn -q -DskipTests compile")
    if "build.gradle" in names or "build.gradle.kts" in names:
        return ("./gradlew build -x test" if (root / "gradlew").exists()
                else "gradle build -x test")
    if "Makefile" in names:
        return "make"
    return None


def preview_build_environment(local_path: str = "", verify: str = "", needs: str = "") -> Dict[str, Any]:
    """预检代码库的构建环境：工程类型 / 自动验证命令 / 生效命令 / 缺失工具。

    供绑定编辑表单即时展示（只读、不执行命令）——用户不必猜「留空会怎样」：
    能直接看到留空时将执行的自动命令，以及自定义命令在本机是否缺工具。
    缺工具时仍按三态约定标「验不了」，而不是判未通过。
    """
    path = (local_path or "").strip()
    root = Path(path) if path else None
    exists = bool(root and root.is_dir())
    names: set = set()
    if exists:
        try:
            names = {p.name for p in root.iterdir()}
        except OSError:
            exists = False
    project = ""
    if exists:
        for markers, label in _PROJECT_MARKERS:
            if any(m in names for m in markers):
                project = label
                break
    auto_verify = _auto_build_command(root, names) if exists else None
    auto_tools = [t for t in _command_tools(auto_verify or "") if "/" not in t]
    auto_missing = _missing_tools(auto_verify or "", path or ".", "") if auto_verify else []
    custom = (verify or "").strip()
    effective = custom or auto_verify or ""
    source = "custom" if custom else ("auto" if auto_verify else "none")
    missing = (_missing_tools(effective, path or ".", needs or "")
               if (effective or (needs or "").strip()) else [])
    return {
        "path": path,
        "path_exists": exists,
        "project": project,
        "auto_verify": auto_verify,
        "auto_needs": ", ".join(auto_tools),
        "auto_missing_tools": auto_missing,
        "effective_verify": effective,
        "source": source,
        "missing_tools": missing,
    }


# ---- 测试计划里的「自动化执行命令」---------------------------------------------
# 建议 4（计划 / 执行对齐）：测试计划里的 `## 自动化执行命令` 节是「本需求该怎么跑测试」
# 的唯一声明。客观验证优先执行它声明的命令（可带「预期退出码」），而不是只靠按仓库标记
# 盲探测——UI 自动化（agent-browser / drive-screen）与项目自带脚本只有这样才跑得起来。
#
# 写法约定（提示词要求、解析器容错）：
#   ```
#   cd /path/to/repo && npx playwright test     # 预期退出码 0
#   ```
#   - 命令可写在代码块里，或列表项 / 表格行里（带反引号）；
#   - 「预期退出码 N」写在命令同行注释或紧随其后的说明里，缺省 0；
#   - 命令路径中的 `cd <dir>` 用于定位仓库（相对仓库根时以仓库根为基准执行）。
_PLAN_CMD_SECTION_RE = re.compile(
    r"自动化执行命令|自动化测试命令|执行命令清单|测试执行命令", re.IGNORECASE)
_EXPECT_CODE_RE = re.compile(r"预期退出码\s*[:：]?\s*(\d+)")
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")


def parse_plan_test_commands(plan_text: str) -> List[Dict[str, Any]]:
    """从《自动化测试计划》的「自动化执行命令」章节抽取命令清单。

    返回 `[{"command": str, "expected_exit": int, "cwd": Optional[str]}]`；无该章节 /
    解析不出命令时返回 []（调用方回落自动探测——计划没声明不等于不能跑）。

    只认**该章节块内**的内容：计划正文里到处都有反引号（路径、接口名、SQL 片段），
    全文扫会把说明文字当命令执行。块内也只取「看起来像命令」的串（首个 token 可执行、
    不是纯路径 / 纯中文说明）。
    """
    from ..stage_sections import extract_section_block
    block = extract_section_block(plan_text or "", _PLAN_CMD_SECTION_RE.pattern)
    if not block:
        return []
    out: List[Dict[str, Any]] = []
    seen = set()

    def _add(raw: str, expected: Optional[int] = None):
        cmd = (raw or "").strip()
        # 剥掉行首 $ / > 提示符；去掉同行注释（预期退出码说明不参与执行）
        cmd = re.sub(r"^[$>]\s*", "", cmd).strip()
        m_exp = _EXPECT_CODE_RE.search(cmd)
        if m_exp:
            if expected is None:
                expected = int(m_exp.group(1))
            cmd = _EXPECT_CODE_RE.sub("", cmd).strip()
        cmd = re.sub(r"\s*(?:#|//)\s*$", "", cmd).strip()
        if not cmd or cmd in seen or len(cmd) > 500:
            return
        if not _looks_like_command(cmd):
            return
        seen.add(cmd)
        blocked_reason = command_risk(cmd)
        cwd = None
        m_cd = re.match(r"^cd\s+([^\s;&|]+)\s*(?:&&|;)\s*(.+)$", cmd)
        if m_cd:
            cwd, cmd = m_cd.group(1).strip("\"'"), m_cd.group(2).strip()
        item = {"command": cmd, "expected_exit": int(expected or 0), "cwd": cwd}
        if blocked_reason:
            item["blocked_reason"] = blocked_reason
        out.append(item)

    # 1) 代码块内的每一行（最常见、也最不易与说明文字混淆）
    in_fence = False
    fence_buf: List[str] = []
    for ln in block.splitlines():
        if re.match(r"^\s*```", ln):
            if in_fence:
                for b in fence_buf:
                    _add(b)
                fence_buf = []
            in_fence = not in_fence
            continue
        if in_fence:
            fence_buf.append(ln)
            continue
        # 2) 列表项 / 表格行里的反引号命令
        if re.search(r"^\s*(?:[-*]\s|\d+[.)、]\s|\|)", ln):
            m_row = _EXPECT_CODE_RE.search(ln)
            row_exp = int(m_row.group(1)) if m_row else None
            for code in _INLINE_CODE_RE.findall(ln):
                _add(code, row_exp)
    if in_fence:  # 未闭合的代码块：尽力而为
        for b in fence_buf:
            _add(b)
    return out


def _looks_like_command(cmd: str) -> bool:
    """启发式：是不是一条可执行命令（排除纯路径 / 纯中文说明 / 表格分隔行）。"""
    s = (cmd or "").strip()
    if not s or s.startswith(("|", "<", "{", "[")):
        return False
    if re.fullmatch(r"[-|:\s]+", s):
        return False
    # 纯中文 / 纯说明文字
    if not re.match(r"^[A-Za-z0-9_./~$`\"'\-]", s):
        return False
    head = re.split(r"\s+", s, 1)[0]
    if head in ("cd",):
        return len(s.split()) > 1
    if "/" in head and "." in head and not head.startswith(("./", "/", "../")):
        return False  # 形如 src/a.ts 的纯文件路径，不是命令
    return True


# 计划命令来自模型文本（非仓库配置文件），执行前必须过静态风险黑名单。
# 命中只拦不执行，判「验不了」而非「未通过」——没跑不是测试失败（红线 6）。
_DANGEROUS_CMD_PATTERNS = [
    (re.compile(r"\brm\s+-[a-zA-Z]*[rR]", re.I), "递归删除（rm -r）"),
    (re.compile(r"\b(?:sudo|doas)\b", re.I), "提权执行"),
    (re.compile(r"\bgit\s+(?:push|reset\s+--hard|clean\s+-[a-zA-Z]*[fFdDxX]|"
                r"checkout\s+--|rebase)\b", re.I), "破坏性 git 写操作"),
    (re.compile(r"\b(?:chmod\s+777|chown\s)\b", re.I), "权限 / 属主变更"),
    (re.compile(r"(?:curl|wget)\b[^\n|]*\|\s*(?:ba)?sh\b", re.I), "下载并直接执行脚本"),
    (re.compile(r"\b(?:mkfs|dd\s+if=|shutdown|reboot|killall)\b", re.I), "系统级危险命令"),
    (re.compile(r"cd\s+\.\.(?:/|\s|$)"), "跳出当前目录"),
    (re.compile(r">>?\s*(?:/(?:etc|usr|bin|var|root)|~|\.\./)"), "向仓库外重定向写入"),
]


def command_risk(cmd: str) -> Optional[str]:
    """返回命令命中的风险标签，安全则 None。"""
    s = (cmd or "").strip()
    if not s:
        return None
    for pat, label in _DANGEROUS_CMD_PATTERNS:
        if pat.search(s):
            return label
    return None


def defer_objective_verify_to_phase(stage: Optional[Dict[str, Any]]) -> bool:
    """客观验证是否应推迟到「消费证据的子阶段」再执行（计划命令只能由计划产出后得知）。

    典型形态：test 阶段两子阶段——`test_architect` 写《自动化测试计划》（含
    「自动化执行命令」），`test_executor_webview` 写《测试执行报告》（提示词引用
    `{test_evidence}`）。计划没产出前无法知道该跑什么命令，在 run_stage 预跑一次
    探测命令只是白跑（随后还要按计划命令重跑一遍，两遍结果可能互相矛盾）。

    判据（纯形态，不按阶段 id 硬编码）：阶段声明了 `objective_verify`，有 phases，
    且**首个**引用 `{test_evidence}` 的子阶段不是第一个子阶段 → 推迟到该子阶段执行。
    """
    if not isinstance(stage, dict) or stage.get("objective_verify") is not True:
        return False
    phases = stage.get("phases") or []
    if not phases:
        return False
    idxs = [i for i, ph in enumerate(phases)
            if isinstance(ph, dict) and "{test_evidence}" in (ph.get("prompt") or "")]
    if not idxs:
        return False
    return idxs[0] > 0


def _resolve_plan_cwd(cwd: Optional[str], repo_path: str) -> Optional[str]:
    """把计划命令的 cwd 解析成实际执行目录（必须落在该仓库内，防越权）。

    - 绝对路径且是 repo_path 前缀（仓库内子目录）→ 原样使用；
    - 相对路径 → 拼到 repo_path 下（仓库内子目录）；
    - 绝对路径指向别的目录（越权 / 不是本仓库）→ None（回落仓库根。
      这种命令本就不该在本仓库执行，`_plan_commands_for_repo` 已按前缀过滤）。
    """
    if not cwd:
        return None
    rp = (repo_path or "").rstrip("/")
    c = cwd.rstrip("/")
    if c == rp:
        return None
    if c.startswith(rp + "/"):
        return c
    if not c.startswith("/"):
        cand = (Path(rp) / c).resolve()
        try:
            cand.relative_to(Path(rp).resolve())
        except Exception:
            return None
        return str(cand)
    return None


def _plan_commands_for_repo(plan_cmds: List[Dict[str, Any]], repo: str,
                            repo_path: str) -> List[Dict[str, Any]]:
    """从计划命令里挑出属于本仓库的命令（`cwd` 归组）。

    分组规则：
      - 不带 `cwd` 的命令 → 属于**每个**可用绑定仓库（每个仓库各跑一次：结果要回答
        「本次需求能否发布」，不是「哪个仓库碰巧有 test 脚本」）；
      - 带 `cwd` 的命令 → 只在 cwd 指向的仓库执行：cwd 是 repo_path 的前缀（含仓库根 /
        仓库内子目录）、或 cwd 写的是仓库名 / 仓库目录名（如 `cd order-api && npm test`）。
        其余仓库不跑该命令（多仓库项目里只针对一个仓库的测试命令不该在别的仓库重放）。
    单仓库项目写 `cd /abs/repo && npm test` 只跑一次；多仓库写 `cd order-api && pytest`
    只命中 order-api。
    """
    out: List[Dict[str, Any]] = []
    rp = (repo_path or "").rstrip("/")
    base = Path(rp).name if rp else ""
    for pc in plan_cmds or []:
        cwd = (pc.get("cwd") or "").strip()
        if not cwd:
            out.append(dict(pc))
            continue
        c = cwd.rstrip("/")
        hit = False
        if rp and (c == rp or c.startswith(rp + "/")):
            hit = True
        elif cwd in (repo, base):
            hit = True
        else:
            # `cd 子目录`（相对仓库根）也归本仓库：执行前由 _resolve_plan_cwd 拼绝对路径
            cand = (Path(rp) / cwd) if rp and not cwd.startswith("/") else None
            if cand and cand.is_dir():
                hit = True
        if hit:
            out.append(dict(pc))
    return out


class RunnersVerifyMixin:
    """构建 / 测试命令的零配置探测与客观验证实跑。"""

    async def _detect_build_changes(self, codebases: List[dict]) -> Dict[str, Any]:
        """构建阶段（执行器直接改码）结束后，逐个绑定的 git 仓库用 `git status --porcelain
        -uall` 检测工作区相对 HEAD 的变更，分类为 新增 / 修改 / 删除。

        作为「构建产出仅列变更文件」的权威来源：git 反映磁盘真实状态，不依赖 CLI 事件格式
        （claude 通用）。多代码库时文件名加 `<repo名>/` 前缀以区分；单代码库则直接用
        仓库内相对路径。非 git 仓库 / git 不可用时该仓库跳过（前端回落为展示构建文档）。
        返回结构额外带 `per_repo`（每个仓库的仓库内相对路径变更），供后续的「本地构建/编译验证」
        定位 Python 待编译文件等场景复用。
        """
        added: List[str] = []
        modified: List[str] = []
        deleted: List[str] = []
        per_repo: List[Dict[str, Any]] = []
        multi = len(codebases or []) > 1
        for cb in codebases or []:
            local = cb.get("local_path")
            if not local or not Path(local).exists():
                continue
            if not is_git_root(local):
                # 不是仓库根（含「位于某个仓库内的子目录」）：`git status` 会向上找到父
                # 仓库、把父仓库的全部改动算成本次构建产出（实测一个空目录清点出 702 个
                # 文件）。宁可跳过，让前端回落到展示构建文档，也不报错的改动归属。
                continue
            name = cb.get("name") or Path(local).name
            try:
                # -z：NUL 分隔 + 原始字节路径。文本格式对非 ASCII / 含空格路径会加
                # 引号并用八进制转义（core.quotepath 默认开），`line[3:]` 直接切出
                # `"src/\347\224\250..."` 乱码——变更清单、事实清单、py_compile 全跟着错。
                # -z 下 rename/copy 的旧路径是独立的 NUL 段，新路径就在第一个 token 里。
                proc = await asyncio.create_subprocess_exec(
                    "git", "-C", local, "-c", "core.quotepath=false",
                    "status", "--porcelain", "-uall", "-z",
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                out, _ = await proc.communicate()
            except (FileNotFoundError, OSError):
                # 未安装 git 或仓库异常：跳过该仓库（不视为变更）
                continue
            if proc.returncode != 0:
                continue
            tokens = out.decode("utf-8", errors="replace").split("\0")
            ra, rm, rd = [], [], []
            i = 0
            while i < len(tokens):
                tok = tokens[i]
                i += 1
                if not tok or len(tok) < 4:
                    continue
                code, path = tok[:2], tok[3:]
                if code[0] in ("R", "C") and i < len(tokens):
                    i += 1  # 跳过 rename/copy 的旧路径段；path 已是新路径
                if _is_artifact(path):
                    continue
                entry = f"{name}/{path}" if multi else path
                if "?" in code or "A" in code:
                    added.append(entry); ra.append(path)
                elif "D" in code:
                    deleted.append(entry); rd.append(path)
                else:
                    # M（修改）/ R（重命名）/ C（拷贝）/ T（类型变更）/ U（未合并）等
                    modified.append(entry); rm.append(path)
            per_repo.append({"repo": name, "added": ra, "modified": rm, "deleted": rd})
        # 去重并保持顺序稳定（同一文件可能同时出现在多行，如 staged+unstaged 修改）
        def dedupe(xs):
            seen, out = set(), []
            for x in xs:
                if x not in seen:
                    seen.add(x)
                    out.append(x)
            return out
        return {
            # 「已检查」= 至少有一个仓库真的被 git 检查过（per_repo 非空）。此前取
            # bool(codebases)：所有绑定都因非 git / 路径不存在被跳过时也报 checked=True
            # 且三项全空 → 零变更门禁把「没验过」当「验过且无变更」拦死确认，重跑
            # 无效形成死锁。checked 的语义必须绑定「实际检查了几个仓库」。
            "checked": bool(per_repo),
            "added": dedupe(added),
            "modified": dedupe(modified),
            "deleted": dedupe(deleted),
            "per_repo": per_repo,
        }

    @staticmethod
    def _detect_build_command(repo_path: str, repo_changed: Dict[str, List[str]]) -> Optional[str]:
        """按仓库标记自动探测「本地构建/编译」命令（零配置）。

        尽量选编译类检查、避免无谓触发重型依赖安装：
          - TypeScript（有 tsconfig.json）→ `npx tsc --noEmit`
          - Node（仅 package.json）→ `npm run build`
          - Python（有变更 .py 且仓库像 Python 项目）→ `python -m py_compile <变更文件>`
          - Go（go.mod）→ `go build ./...`
          - Rust（Cargo.toml）→ `cargo build`
          - Java/Maven（pom.xml）→ `mvn -q -DskipTests compile`
          - Java/Gradle（build.gradle*）→ `gradle build -x test`（有 gradlew 优先）
          - Makefile → `make`
        识别不到返回 None（前端跳过，不报错）。`repo_changed` 为 `_detect_build_changes`
        的 per_repo 项，用于定位 Python 待编译文件（仅编译本次变更文件，最轻量）。
        """
        root = Path(repo_path)
        if not root.is_dir():
            return None
        try:
            names = {p.name for p in root.iterdir()}
        except OSError:
            return None
        changed = (repo_changed.get("added", []) or []) + (repo_changed.get("modified", []) or [])
        py_changed = [f for f in changed if f.endswith(".py")]
        # Python：有 .py 变更就编译本次变更文件（py_compile 单文件编译，无需项目级依赖）。
        # 此前还要求仓库「像 Python 项目」（顶层标记文件 / 顶层 .py）——.py 全在 src/ 等
        # 子目录、顶层无标记的项目会被漏判，验证静默跳过且不自知。变更文件本身就是
        # 足够的信号，标记探测只作顺序上的兜底，不再是前置条件。
        if py_changed:
            quoted = " ".join(shlex.quote(f) for f in py_changed)
            return f"python -m py_compile {quoted}"
        if "tsconfig.json" in names:
            return "npx tsc --noEmit"
        if "package.json" in names:
            return "npm run build"
        if "go.mod" in names:
            return "go build ./..."
        if "Cargo.toml" in names:
            return "cargo build"
        if "pom.xml" in names:
            return ("./mvnw -q -DskipTests compile"
                    if (root / "mvnw").exists() else "mvn -q -DskipTests compile")
        if "build.gradle" in names or "build.gradle.kts" in names:
            return ("./gradlew build -x test" if (root / "gradlew").exists() else "gradle build -x test")
        if "Makefile" in names:
            return "make"
        return None

    @staticmethod
    def _missing_node_deps(repo_path: str, cmd: str) -> Optional[str]:
        """命令失败时判断是否「缺本地依赖」所致（Node 生态最常见）。

        仅识别 Node 类命令（tsc / npm / jest）：隔离副本从 HEAD 检出，node_modules
        被 .gitignore 排除必然缺失。其它生态（mvn / gradle / cargo 会自动拉依赖、
        go 无第三方目录依赖）不在此列，失败就是失败，不猜测。
        """
        if not re.search(r"\b(?:npx tsc|npm (?:run build|test)|npx jest)\b", cmd):
            return None
        root = Path(repo_path)
        if (root / "package.json").exists() and not (root / "node_modules").is_dir():
            return "node_modules"
        return None

    @staticmethod
    def _run_verify_cmd_sync(cmd: str, cwd: str, timeout: int):
        """shell 执行构建/测试验证命令，返回 (returncode, stdout, stderr, error)。

        信任边界（有意声明）：cmd 是从绑定代码库自身文件（package.json scripts /
        Makefile / pom.xml 等）探测出的命令，执行它 = **信任该代码库**——与 Build
        阶段允许执行器在该仓库改码同一信任级别，不适用 executor 沙箱。
        `shell=True` 是有意的：命令含 `&&`、变量展开等 shell 语法。

        超时必须杀**整个进程组**：`subprocess.run` 超时只杀直接子进程，npm / make /
        gradle 派生的孙进程会继续挂死占住 worker 线程（与执行器看门狗同一教训：
        `start_new_session=True` + killpg）。
        """
        proc = subprocess.Popen(
            cmd, shell=True, cwd=cwd,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, start_new_session=True)
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
            return proc.returncode, stdout or "", stderr or "", None
        except subprocess.TimeoutExpired:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                proc.kill()  # 兜底：至少杀直接子进程
            try:
                stdout, stderr = proc.communicate(timeout=5)
            except Exception:  # noqa: BLE001
                stdout, stderr = "", ""
            return proc.returncode, stdout or "", stderr or "", "timeout"
        except Exception:  # noqa: BLE001
            try:
                proc.kill()
            except OSError:
                pass
            raise

    def _run_build_verification_sync(self, valid: List[dict], build_changes: Dict[str, Any]) -> Dict[str, Any]:
        """在绑定代码库真实目录执行探测到的构建命令，采集客观「本地构建/编译是否通过」。

        返回 {checked, per_repo:[{repo, command?, passed?, exit_code?, stdout_tail?,
        stderr_tail?, output_tail?, error?, skipped?}]}。任何异常都在内部降级为 skipped/error，
        绝不外抛（非致命）：构建验证只是给「验收反思」提供客观证据，不影响阶段运行与产出保存。
        """
        per_repo: List[Dict[str, Any]] = []
        checked = False
        per_repo_map = {pr.get("repo"): pr for pr in (build_changes or {}).get("per_repo", [])}
        for cb in valid:
            repo = cb.get("name") or Path(cb["local_path"]).name
            repo_path = cb["local_path"]
            # 绑定上显式配置的 verify（编译/构建验证命令）优先于零配置探测
            override = (cb.get("verify") or "").strip() if isinstance(cb, dict) else ""
            cmd = override or self._detect_build_command(repo_path, per_repo_map.get(repo, {}) or {})
            if not cmd:
                per_repo.append({
                    "repo": repo, "command": None,
                    "skipped": "未识别到可自动探测的构建/编译命令（package.json / tsconfig.json / go.mod / "
                               "Cargo.toml / pom.xml / build.gradle* / Makefile / Python 源文件），"
                               "也可在代码库绑定中配置 verify 命令",
                })
                continue
            checked = True
            # 三态预检：依赖准备（setup）未成功 或 缺工具链 → 直接「验不了」，不跑成「未通过」
            setup_res = cb.get("setup_result") if isinstance(cb, dict) else None
            if isinstance(setup_res, dict) and setup_res.get("ok") is False:
                per_repo.append({
                    "repo": repo, "command": cmd, "passed": None, "inconclusive": True,
                    "error": "依赖准备命令（setup）未成功：" + (setup_res.get("error") or "未知原因")
                             + "。本次未执行编译/构建验证（「验不了」，不代表未通过）；"
                               "修复 setup 后重跑即可验证。",
                })
                continue
            missing = _missing_tools(cmd, repo_path,
                                     (cb.get("needs") or "") if isinstance(cb, dict) else "")
            if missing:
                per_repo.append({
                    "repo": repo, "command": cmd, "passed": None, "inconclusive": True,
                    "missing_tools": missing,
                    "error": "环境预检未通过：本机缺少 " + "、".join(missing)
                             + "，命令未执行（「验不了」，不代表未通过）。请安装对应工具，"
                               "或在代码库绑定中配置 needs（所需工具）/ verify（验证命令）/ "
                               "setup（依赖准备）后重跑。",
                })
                continue
            try:
                code, stdout, stderr, err = self._run_verify_cmd_sync(
                    cmd, repo_path, common.BUILD_VERIFY_TIMEOUT)
                if err == "timeout":
                    per_repo.append({
                        "repo": repo, "command": cmd, "passed": False,
                        "error": f"执行超时（>{common.BUILD_VERIFY_TIMEOUT}s）——可能是首次拉取依赖或工程过大；"
                                 f"可在代码库不依赖重型安装的前提下改用更轻量的编译检查命令，或调大 "
                                 f"FORGE_BUILD_VERIFY_TIMEOUT。",
                    })
                    continue
                out = stdout + ("\n" + stderr if stderr else "")
                if code != 0 and _cmd_unavailable(code, stderr):
                    # 环境缺构建/测试工具（如本机未装 maven）：命令根本没跑起来，属于
                    # 「验不了」，不是「未通过」——报未通过会把环境问题算到产出头上（红线 6）。
                    per_repo.append({
                        "repo": repo, "command": cmd,
                        "passed": None, "inconclusive": True,
                        "stdout_tail": stdout[-1200:],
                        "stderr_tail": stderr[-1200:],
                        "error": f"本机环境中找不到命令 `{cmd}`（退出码 127）——"
                                 "缺构建/测试工具导致命令无法执行，本次为「验不了」，不代表未通过。"
                                 "安装对应工具（或仓库内提供 mvnw / gradlew 包装器）后重跑即可验证。",
                    })
                    continue
                if code != 0:
                    missing = self._missing_node_deps(repo_path, cmd)
                    if missing:
                        # 红线 6（不编数）：隔离副本是 HEAD 干净检出，.gitignore 排除的
                        # node_modules 不在副本里，命令注定跑不起来。这是「验不了」，
                        # 不是「未通过」——报成未通过会误导反思与人工判断。
                        per_repo.append({
                            "repo": repo, "command": cmd,
                            "passed": None, "inconclusive": True,
                            "stdout_tail": stdout[-1200:],
                            "stderr_tail": stderr[-1200:],
                            "error": "隔离副本为 HEAD 干净检出，缺少 node_modules/"
                                     ".gitignore 排除的本地依赖，命令在此环境无法运行"
                                     "——本次结果为「验不了」，不代表未通过。"
                                     "可让执行器在副本内安装依赖后重跑，或临时关闭隔离"
                                     "（FORGE_BUILD_SANDBOX=0）在真实目录验证。",
                        })
                        continue
                per_repo.append({
                    "repo": repo, "command": cmd, "exit_code": code,
                    "passed": code == 0,
                    "stdout_tail": stdout[-1200:],
                    "stderr_tail": stderr[-1200:],
                    "output_tail": out[-2000:],
                })
            except Exception as e:  # noqa: BLE001
                per_repo.append({
                    "repo": repo, "command": cmd, "passed": False,
                    "error": f"执行异常：{e}",
                })
        return {"checked": checked, "per_repo": per_repo}

    async def _list_valid_codebases(self, requirement_id: str,
                                    codebase_id: str = None) -> List[dict]:
        """取需求绑定的、带可用本地路径的代码库（valid），供构建/测试客观验证复用。

        构建验证在 _run_shell_stage 内联计算；测试验证在 run_stage 统一触发，
        两者通过本方法拿到同一口径的「真实可用代码库」列表（无绑定 / 本地路径
        不存在时返回空列表，调用方据此跳过客观验证）。

        codebase_id：选中单一「系统」时传入，仅返回该代码库（控制构建/测试验证范围）。
        """
        try:
            binds = await self.state.forge_db.list_codebase_bindings(requirement_id)
        except Exception:
            return []
        if codebase_id:
            binds = [b for b in (binds or []) if b.get("id") == codebase_id]
        return [cb for cb in (binds or [])
                if cb.get("local_path") and Path(cb["local_path"]).exists()]

    @staticmethod
    def _detect_test_command(repo_path: str) -> Optional[str]:
        """按仓库标记自动探测「自动化测试」命令（零配置）。

        尽量选仓库现成的测试入口、避免无谓触发重型依赖安装：
          - Python：pytest 配置（pytest.ini / pyproject.toml 含 [tool.pytest] / setup.cfg 含
            [pytest] / tox.ini 含 [pytest]）或存在 `tests/` 目录 / `test_*.py` / `*_test.py`
            → `python3 -m pytest -q`（无 pytest 时回落 `python3 -m unittest discover`）；
          - Go（go.mod）→ `go test ./...`
          - Rust（Cargo.toml）→ `cargo test`
          - Node（package.json 含非空 test 脚本）→ `npm test`；否则 jest 配置 → `npx jest`；
            都没有 → **不回落 `npm test`**（`npm init` 默认 test 脚本就是 `exit 1`，必然
            假失败），返回 None 交调用方按「未识别到测试命令」跳过；
          - Java/Maven（pom.xml）→ `mvn -q test`
          - Java/Gradle（build.gradle*）→ `gradle test`（有 gradlew 优先）
          - Makefile 含 `test:` 目标 → `make test`
        识别不到返回 None（前端跳过，不报错）。
        """
        root = Path(repo_path)
        if not root.is_dir():
            return None
        try:
            names = {p.name for p in root.iterdir()}
        except OSError:
            return None

        def _read(name: str) -> str:
            try:
                return (root / name).read_text(encoding="utf-8", errors="replace")
            except OSError:
                return ""

        # Python：优先 pytest，次之 unittest。命令首词优先 python3（macOS / 新镜像常见
        # 只有 python3；_missing_tools 已对 python 做 python3 兜底，反过来不成立）。
        _py = "python3"
        if "pytest.ini" in names:
            return f"{_py} -m pytest -q"
        pyproject = _read("pyproject.toml")
        setup_cfg = _read("setup.cfg")
        tox_ini = _read("tox.ini")
        if ("[tool.pytest" in pyproject) or ("[pytest]" in setup_cfg) or ("[pytest]" in tox_ini):
            return f"{_py} -m pytest -q"
        has_test_dir = (root / "tests").is_dir()
        has_test_files = any(
            p.name.startswith("test_") or p.name.endswith("_test.py")
            for p in root.iterdir() if p.is_file() and p.name.endswith(".py")
        )
        if has_test_dir or has_test_files:
            if "pytest" in (setup_cfg + tox_ini + pyproject):
                return f"{_py} -m pytest -q"
            return (f"{_py} -m unittest discover -s tests -v" if has_test_dir
                    else f"{_py} -m unittest discover -v")
        if "go.mod" in names:
            return "go test ./..."
        if "Cargo.toml" in names:
            return "cargo test"
        if "package.json" in names:
            try:
                pkg = json.loads(_read("package.json") or "{}")
                scripts = pkg.get("scripts") or {}
                if scripts.get("test") and _is_real_test_script(scripts.get("test")):
                    return "npm test"
            except Exception:
                pass
            if "jest" in _read("package.json") or any(
                n.startswith("jest.config") for n in names
            ):
                return "npx jest"
            # 无 test 脚本也没有 jest 配置：不回落 `npm test`（见 docstring）
            return None
        if "pom.xml" in names:
            return "./mvnw -q test" if (root / "mvnw").exists() else "mvn -q test"
        if "build.gradle" in names or "build.gradle.kts" in names:
            return ("./gradlew test" if (root / "gradlew").exists() else "gradle test")
        if "Makefile" in names and "test:" in _read("Makefile"):
            return "make test"
        return None

    def _run_test_verification_sync(self, valid: List[dict],
                                    plan_commands: Optional[List[Dict[str, Any]]] = None
                                    ) -> Dict[str, Any]:
        """在绑定代码库真实目录执行测试命令，采集客观「自动化测试是否通过」。

        命令来源优先级（建议 4：计划 / 执行对齐）：
          1) 计划命令 `plan_commands`（《自动化测试计划》的「自动化执行命令」节，
             由 `parse_plan_test_commands` 解析）：带 `cd <dir>` 的命令只在 cwd 指向的仓库
             执行；不带 cd 的命令在每个可用绑定仓库各执行一次（结果要回答「本次需求能否
             发布」，不是「哪个仓库碰巧有 test 脚本」）。
          2) 绑定上显式配置的 `test_command`；
          3) 按仓库标记自动探测（`_detect_test_command`）。
          计划给了命令就**只用计划命令**（不再叠加探测）：两套命令混跑会出现「计划命令
          跑过了、探测命令又跑一遍」的重复执行与互相矛盾的结果。

        返回结构同 `_run_build_verification_sync`：{checked, per_repo:[{repo, command?,
        passed?, exit_code?, stdout_tail?, stderr_tail?, output_tail?, error?, skipped?,
        expected_exit?, source?}]}。任何异常都在内部降级为 skipped/error，绝不外抛
        （非致命）：测试验证只是给「验收反思」提供客观证据，不影响阶段运行与产出保存。

        返回字典额外带 `source`: `"plan"` / `"probe"`（前端与证据文本据此说明命令来源）。
        """
        per_repo: List[Dict[str, Any]] = []
        checked = False
        plan_cmds = [c for c in (plan_commands or [])
                     if isinstance(c, dict) and (c.get("command") or "").strip()]
        source = "plan" if plan_cmds else "probe"
        for cb in valid:
            repo = cb.get("name") or Path(cb["local_path"]).name
            repo_path = cb["local_path"]
            if plan_cmds:
                # 计划命令：cwd 的目录名 / 路径能对到某仓库时，作为该仓库的命令
                mine = _plan_commands_for_repo(plan_cmds, repo, repo_path)
                if not mine:
                    per_repo.append({
                        "repo": repo, "command": None, "source": "plan",
                        "skipped": "《自动化测试计划》的「自动化执行命令」未指向本仓库"
                                   "（cd 路径与它无关），本次不在该仓库执行",
                    })
                    continue
                for pc in mine:
                    entry = self._run_one_test_cmd(
                        repo, repo_path, pc["command"],
                        expected_exit=pc.get("expected_exit", 0),
                        source="plan", needs="",
                        run_cwd=_resolve_plan_cwd(pc.get("cwd"), repo_path))
                    if not entry.get("skipped"):
                        checked = True
                    per_repo.append(entry)
                continue
            override = (cb.get("test_command") or "").strip() if isinstance(cb, dict) else ""
            cmd = override or self._detect_test_command(repo_path)
            if not cmd:
                per_repo.append({
                    "repo": repo, "command": None,
                    "skipped": "未识别到可自动探测的测试命令（pytest / unittest / go test / "
                               "cargo test / npm test / mvn test / gradle test / make test）"
                               "——可在《自动化测试计划》的「自动化执行命令」里声明，"
                               "或在代码库绑定里配置 test_command",
                })
                continue
            checked = True
            per_repo.append(self._run_one_test_cmd(
                repo, repo_path, cmd, expected_exit=0, source="probe",
                needs=(cb.get("needs") or "") if isinstance(cb, dict) else ""))
        if plan_cmds and not per_repo:
            # 计划声明了命令，但 cwd 一个绑定仓库都对不上：不能静默当成「没跑」。
            per_repo.append({
                "repo": "（未匹配到绑定仓库）", "command": plan_cmds[0]["command"],
                "passed": None, "inconclusive": True, "source": "plan",
                "error": "计划《自动化执行命令》的 cwd 与任何绑定代码库都对不上，命令未执行——"
                         "本次为「验不了」，不代表未通过。请把 cd 路径改成绑定代码库的 local_path 或其子目录，"
                         "或去掉 cd 前缀（默认在仓库根执行）。",
            })
            checked = True
        return {"checked": checked, "per_repo": per_repo, "source": source}

    def _run_one_test_cmd(self, repo: str, repo_path: str, cmd: str,
                          expected_exit: int = 0, source: str = "probe",
                          needs: str = "", run_cwd: Optional[str] = None) -> Dict[str, Any]:
        """执行单条测试命令并归一化结果（三态：通过 / 未通过 / 验不了）。

        run_cwd：命令实际执行目录（计划命令可指定仓库内子目录 / 子模块）；缺省 = 仓库根。
        """
        cwd = run_cwd or repo_path
        risk = command_risk(cmd)
        if risk:
            return {
                "repo": repo, "command": cmd, "passed": None, "inconclusive": True,
                "source": source, "blocked": True,
                "error": f"命令被安全策略拦截（{risk}），未执行（命令不在允许范围）。"
                         "请改用不含破坏性操作的测试命令后重跑。",
            }
        missing = _missing_tools(cmd, cwd, needs)
        if missing:
            return {
                "repo": repo, "command": cmd, "passed": None, "inconclusive": True,
                "missing_tools": missing, "source": source,
                "error": "环境预检未通过：本机缺少 " + "、".join(missing)
                         + "，命令未执行（「验不了」，不代表未通过）。请安装对应工具，"
                           "或在代码库绑定中配置 needs（所需工具）后重跑。",
            }
        try:
            code, stdout, stderr, err = self._run_verify_cmd_sync(
                cmd, cwd, common.TEST_VERIFY_TIMEOUT)
        except Exception as e:  # noqa: BLE001
            return {"repo": repo, "command": cmd, "passed": False, "source": source,
                    "error": f"执行异常：{e}"}
        if err == "timeout":
            return {
                "repo": repo, "command": cmd, "passed": None, "inconclusive": True,
                "source": source,
                "error": f"执行超时（>{common.TEST_VERIFY_TIMEOUT}s）——可能是测试套件庞大或首次拉取依赖；"
                         f"可在不依赖重型安装的前提下改用更轻量的测试命令，或调大 "
                         f"FORGE_TEST_VERIFY_TIMEOUT。本次为「验不了」，不代表未通过。",
            }
        out = stdout + ("\n" + stderr if stderr else "")
        if code != 0 and _cmd_unavailable(code, stderr):
            # 环境缺构建/测试工具（如本机未装 maven）：命令根本没跑起来，属于
            # 「验不了」，不是「未通过」——报未通过会把环境问题算到产出头上（红线 6）。
            return {
                "repo": repo, "command": cmd, "passed": None, "inconclusive": True,
                "source": source,
                "stdout_tail": stdout[-1200:], "stderr_tail": stderr[-1200:],
                "error": f"本机环境中找不到命令 `{cmd}`（退出码 127）——"
                         "缺构建/测试工具导致命令无法执行，本次为「验不了」，不代表未通过。"
                         "安装对应工具（或仓库内提供 mvnw / gradlew 包装器）后重跑即可验证。",
            }
        if code != 0 and _is_missing_test_script(code, stdout, stderr):
            # npm 无 test 脚本 / jest 未配置：命令没跑到任何测试，属于「验不了」，
            # 不是「未通过」——判未通过会把「项目没写测试脚本」算成代码质量失败。
            return {
                "repo": repo, "command": cmd, "passed": None, "inconclusive": True,
                "source": source,
                "stdout_tail": stdout[-1200:], "stderr_tail": stderr[-1200:],
                "error": "测试脚本缺失（Missing script: test / no test specified）——"
                         "命令没有执行任何测试，本次为「验不了」，不代表未通过。"
                         "可在 package.json 补 test 脚本，或在代码库绑定里配置 test_command 后重跑。",
            }
        if code != 0:
            dep_missing = self._missing_node_deps(cwd, cmd)
            if dep_missing:
                # 红线 6（不编数）：隔离副本是 HEAD 干净检出，.gitignore 排除的
                # node_modules 不在副本里，命令注定跑不起来。这是「验不了」，
                # 不是「未通过」——报成未通过会误导反思与人工判断。
                return {
                    "repo": repo, "command": cmd, "passed": None, "inconclusive": True,
                    "source": source,
                    "stdout_tail": stdout[-1200:], "stderr_tail": stderr[-1200:],
                    "error": "隔离副本为 HEAD 干净检出，缺少 node_modules/"
                             ".gitignore 排除的本地依赖，命令在此环境无法运行"
                             "——本次结果为「验不了」，不代表未通过。"
                             "可让执行器在副本内安装依赖后重跑，或临时关闭隔离"
                             "（FORGE_BUILD_SANDBOX=0）在真实目录验证。",
                }
        ok = code == expected_exit
        entry = {
            "repo": repo, "command": cmd, "exit_code": code,
            "passed": ok, "source": source,
            "stdout_tail": stdout[-1200:],
            "stderr_tail": stderr[-1200:],
            "output_tail": out[-2000:],
        }
        if expected_exit:
            entry["expected_exit"] = expected_exit
        counts = parse_test_counts(out, "", cwd)
        if counts:
            entry["counts"] = counts
        return entry



_SUREFIRE_RE = re.compile(
    r"Tests run:\s*(\d+),\s*Failures:\s*(\d+),\s*Errors:\s*(\d+),\s*Skipped:\s*(\d+)",
    re.I)
_SUMMARY_LINE_RE = re.compile(
    r"\b\d+\s+(?:passed|failed|errors?|skipped|xfailed|xpassed)\b", re.I)
_COUNT_TOKEN_RE = re.compile(
    r"\b(\d+)\s+(passed|failed|errors?|skipped|xfailed|xpassed)\b", re.I)


def parse_test_counts(stdout: str, stderr: str = "", cwd: Optional[str] = None
                      ) -> Optional[Dict[str, Any]]:
    """从真实测试输出 / JUnit XML 解析用例级计数 `{passed, failed, skipped, total, source}`。

    支持 pytest / vitest / jest 摘要行、Maven surefire 文本报告，以及 JUnit XML
    （`TEST-*.xml` / `junit.xml`）。解析不到返回 None——不编数（红线 6）。
    """
    text = "\n".join(p for p in (stdout or "", stderr or "") if p)
    surefire_lines = [m for m in _SUREFIRE_RE.finditer(text)]
    if surefire_lines:
        m = surefire_lines[-1]
        run, failures, errors, skipped = (int(m.group(i)) for i in range(1, 5))
        failed = failures + errors
        return {"passed": run - failed - skipped, "failed": failed,
                "skipped": skipped, "total": run, "source": "surefire"}

    summary_lines = [ln for ln in text.splitlines() if _SUMMARY_LINE_RE.search(ln)]
    if summary_lines:
        # 多行摘要（如各子目录 + 总计）取最后一行，避免重复累加
        passed = failed = skipped = 0
        for n, kind in _COUNT_TOKEN_RE.findall(summary_lines[-1]):
            k = kind.lower()
            if k == "passed":
                passed += int(n)
            elif k in ("failed", "error", "errors"):
                failed += int(n)
            elif k in ("skipped", "xfailed", "xpassed"):
                skipped += int(n)
        return {"passed": passed, "failed": failed, "skipped": skipped,
                "total": passed + failed + skipped, "source": "summary"}

    if not cwd or not Path(cwd).is_dir():
        return None
    # 不用裸 rglob：大仓库（node_modules 里常带假 TEST-*.xml 夹具、.git/.venv 巨量
    # 目录）会把扫描拖成秒级且采到污染计数。os.walk 逐目录剪枝——注意 surefire 报告
    # 本身在 target/ 下，构建输出目录不能剪，只剪依赖与缓存目录。
    _skip_dirs = {"node_modules", ".git", ".venv", "venv", "__pycache__",
                  "vendor", ".gradle", ".next", ".cache"}
    xmls: List[Path] = []
    junit_xmls: List[Path] = []
    try:
        for dirpath, dirnames, filenames in os.walk(cwd):
            dirnames[:] = [d for d in dirnames if d not in _skip_dirs]
            for fn in filenames:
                if fn.startswith("TEST-") and fn.endswith(".xml"):
                    xmls.append(Path(dirpath) / fn)
                elif fn == "junit.xml":
                    junit_xmls.append(Path(dirpath) / fn)
            # 收集量超过消费上限即可停（多扫无益，sorted 后仍取同样的前 50/10 条）
            if len(xmls) >= 100 and len(junit_xmls) >= 10:
                break
    except OSError:
        return None
    xmls = sorted(xmls)[:50]
    xmls += sorted(junit_xmls)[:10]
    passed = failed = skipped = 0
    found = False
    for xp in xmls:
        try:
            if xp.stat().st_size > 5 * 1024 * 1024:
                continue
            root = ET.parse(xp).getroot()
        except (OSError, ET.ParseError):
            continue
        suites = [root] if root.tag == "testsuite" else root.findall(".//testsuite")
        for s in suites:
            attrs = s.attrib
            if "tests" not in attrs:
                continue
            found = True
            total = int(attrs.get("tests") or 0)
            err = int(attrs.get("errors") or 0)
            fail = int(attrs.get("failures") or 0)
            skip = int(attrs.get("skipped") or 0)
            failed += fail + err
            skipped += skip
            passed += max(0, total - fail - err - skip)
    if not found:
        return None
    return {"passed": passed, "failed": failed, "skipped": skipped,
            "total": passed + failed + skipped, "source": "junit_xml"}


def format_test_evidence(result: Optional[Dict[str, Any]]) -> str:
    """把 `_run_test_verification_sync` 的结构化结果渲染成提示词可读的客观证据文本。

    这是 test 阶段「执行结果」唯一可信的事实来源（系统在真实代码库里跑过测试命令）。
    三态必须与后端判定口径一致，严禁把「验不了 / 未识别命令 / 无绑定库」写成像「未通过」
    或像「没有测试」：只有「无记录」才允许模型写「未执行」，并且必须说明缺的是哪类记录。

    - checked=False 且 per_repo 为空 → 无任何执行记录（无可用绑定代码库 / 全部跳过）
    - 每条 per_repo 分别标注：✅ 通过 / ❌ 未通过 / ⚠️ 验不了（环境缺工具、缺依赖、超时） / 跳过
    """
    if not result or not isinstance(result, dict):
        return ("【系统未注入任何自动化测试执行记录】本阶段无可用的真实执行记录。"
                "《执行结果》须写「未执行」并说明：系统未产出任何自动化测试执行记录（未绑定可用代码库或无探测结果），"
                "不得填写通过率或任何用例结论。")

    per_repo = result.get("per_repo") or []
    if not per_repo:
        return ("【系统未注入任何自动化测试执行记录】当前没有可用绑定代码库，"
                "或绑定代码库均未产出执行记录（checked="
                + ("true" if result.get("checked") else "false")
                + "）。《执行结果》须写「未执行」并说明：无可用绑定代码库 / 无可执行测试命令，"
                "不得填写通过率或任何用例结论。")

    lines: List[str] = []
    lines.append("以下为 forge 系统在真实代码库上实际执行的客观记录（命令 / 退出码 / 输出尾），"
                 "是《测试执行报告》唯一可信的执行事实来源：")
    lines.append("")
    for i, r in enumerate(per_repo, 1):
        repo = r.get("repo") or "未知仓库"
        cmd = r.get("command")
        lines.append(f"### 记录 {i}：仓库 {repo}")
        if cmd:
            lines.append(f"- 执行命令：`{cmd}`")
        if r.get("skipped"):
            lines.append(f"- 状态：⏭️ 跳过——{r['skipped']}")
            lines.append("- 判定：本次「未执行」（系统未识别到可自动探测的测试命令），"
                         "不代表代码没有测试，也不代表通过。")
        elif r.get("inconclusive"):
            lines.append("- 状态：⚠️ 验不了（非未通过）——" + str(r.get("error") or "环境原因导致命令无法执行"))
            if r.get("missing_tools"):
                lines.append("- 缺失工具：" + "、".join(r["missing_tools"]))
            lines.append("- 判定：本次「未执行」（环境问题导致命令没跑起来），不得当成通过或未通过。")
        elif r.get("passed") is True:
            lines.append(f"- 状态：✅ 通过（退出码 {r.get('exit_code', 0)}）")
        elif r.get("passed") is False:
            lines.append(f"- 状态：❌ 未通过（退出码 {r.get('exit_code')}）")
            if r.get("error"):
                lines.append(f"- 原因：{r['error']}")
        else:
            lines.append("- 状态：⚠️ 结果不明（无 passed 字段）——" + str(r.get("error") or ""))
        counts = r.get("counts")
        if counts:
            lines.append(f"- 用例计数（来自 {counts.get('source')}）："
                         f"通过 {counts.get('passed')} / 失败 {counts.get('failed')} / "
                         f"跳过 {counts.get('skipped')} / 合计 {counts.get('total')}")
            denom = counts.get("passed", 0) + counts.get("failed", 0)
            if denom > 0:
                lines.append(f"- 客观用例通过率：{counts['passed'] / denom * 100:.1f}%"
                             f"（分母为通过+失败，不含跳过）")
        out_tail = (r.get("output_tail") or "").strip()
        if out_tail:
            lines.append("- 输出尾（原样摘录，可能被截断）：")
            lines.append("```")
            lines.append(out_tail)
            lines.append("```")
        lines.append("")

    lines.append("使用纪律（必须遵守）：")
    lines.append("1) 每条用例结论都必须回指上面的记录编号（如「记录 1」）与命令/退出码；无对应记录的一律写「未执行」。")
    lines.append("2) 通过率必须按记录里的真实结果计算，或如实写为「未执行」；严禁编造数字或估算。")
    lines.append("3) 状态为 ⚠️ 验不了 / ⏭️ 跳过的仓库，不是「通过」也不是「未通过」，须在报告中单列并说明原因。")
    lines.append("4) 若记录显示 ❌ 未通过，须在《失败项与阻塞》表格中如实列出报错信息与影响，不得隐去。")
    return "\n".join(lines)
