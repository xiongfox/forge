"""构建 / 测试命令的零配置探测与客观验证实跑。"""

import asyncio
import json
import logging
import os
import re
import shlex
import signal
import subprocess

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


def _is_artifact(path: str) -> bool:
    return bool(_ARTIFACT_DIR_RE.match(path) or _ARTIFACT_FILE_RE.match(path))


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
            return "mvn -q -DskipTests compile"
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
            cmd = self._detect_build_command(repo_path, per_repo_map.get(repo, {}) or {})
            if not cmd:
                per_repo.append({
                    "repo": repo, "command": None,
                    "skipped": "未识别到可自动探测的构建/编译命令（package.json / tsconfig.json / go.mod / "
                               "Cargo.toml / pom.xml / build.gradle* / Makefile / Python 源文件）",
                })
                continue
            checked = True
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
            → `python -m pytest -q`（无 pytest 时回落 `python -m unittest discover`）；
          - Go（go.mod）→ `go test ./...`
          - Rust（Cargo.toml）→ `cargo test`
          - Node（package.json 含非空 test 脚本）→ `npm test`；否则 jest 配置 → `npx jest`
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

        # Python：优先 pytest，次之 unittest
        if "pytest.ini" in names:
            return "python -m pytest -q"
        pyproject = _read("pyproject.toml")
        setup_cfg = _read("setup.cfg")
        tox_ini = _read("tox.ini")
        if ("[tool.pytest" in pyproject) or ("[pytest]" in setup_cfg) or ("[pytest]" in tox_ini):
            return "python -m pytest -q"
        has_test_dir = (root / "tests").is_dir()
        has_test_files = any(
            p.name.startswith("test_") or p.name.endswith("_test.py")
            for p in root.iterdir() if p.is_file() and p.name.endswith(".py")
        )
        if has_test_dir or has_test_files:
            if "pytest" in (setup_cfg + tox_ini + pyproject):
                return "python -m pytest -q"
            return "python -m unittest discover -s tests -v" if has_test_dir else "python -m unittest discover -v"
        if "go.mod" in names:
            return "go test ./..."
        if "Cargo.toml" in names:
            return "cargo test"
        if "package.json" in names:
            try:
                pkg = json.loads(_read("package.json") or "{}")
                scripts = pkg.get("scripts") or {}
                if scripts.get("test"):
                    return "npm test"
            except Exception:
                pass
            if "jest" in _read("package.json") or any(
                n.startswith("jest.config") for n in names
            ):
                return "npx jest"
            return "npm test"
        if "pom.xml" in names:
            return "mvn -q test"
        if "build.gradle" in names or "build.gradle.kts" in names:
            return ("./gradlew test" if (root / "gradlew").exists() else "gradle test")
        if "Makefile" in names and "test:" in _read("Makefile"):
            return "make test"
        return None

    def _run_test_verification_sync(self, valid: List[dict]) -> Dict[str, Any]:
        """在绑定代码库真实目录执行探测到的测试命令，采集客观「自动化测试是否通过」。

        返回结构同 `_run_build_verification_sync`：{checked, per_repo:[{repo, command?,
        passed?, exit_code?, stdout_tail?, stderr_tail?, output_tail?, error?, skipped?}]}。
        任何异常都在内部降级为 skipped/error，绝不外抛（非致命）：测试验证只是给「验收反思」
        提供客观证据，不影响阶段运行与产出保存。
        """
        per_repo: List[Dict[str, Any]] = []
        checked = False
        for cb in valid:
            repo = cb.get("name") or Path(cb["local_path"]).name
            repo_path = cb["local_path"]
            cmd = self._detect_test_command(repo_path)
            if not cmd:
                per_repo.append({
                    "repo": repo, "command": None,
                    "skipped": "未识别到可自动探测的测试命令（pytest / unittest / go test / "
                               "cargo test / npm test / mvn test / gradle test / make test）",
                })
                continue
            checked = True
            try:
                code, stdout, stderr, err = self._run_verify_cmd_sync(
                    cmd, repo_path, common.TEST_VERIFY_TIMEOUT)
                if err == "timeout":
                    per_repo.append({
                        "repo": repo, "command": cmd, "passed": False,
                        "error": f"执行超时（>{common.TEST_VERIFY_TIMEOUT}s）——可能是测试套件庞大或首次拉取依赖；"
                                 f"可在不依赖重型安装的前提下改用更轻量的测试命令，或调大 "
                                 f"FORGE_TEST_VERIFY_TIMEOUT。",
                    })
                    continue
                out = stdout + ("\n" + stderr if stderr else "")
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

