"""自研构建（self 模式）的文件 / 命令工具：让 forge 自带 LLM 真正改工作区代码。

设计要点
--------
- **工具是受限的**：所有路径都必须落在统一工作区或绑定的代码库根之内（`_resolve`），
  写入只允许落在代码库根内且不得触碰 `.git`；越界路径直接返回错误文本给模型，不抛异常。
- **路径以工作区为根**：模型看到的是 `./<slug>/...`（与 shell 执行器的统一工作区一致），
  而不是机器绝对路径；单仓库工作区容忍省略 `./<slug>/` 前缀的写法，隔离副本场景把
  「原仓库真实绝对路径」自动映射到副本（设计文档 / 代码事实清单里可能残留原路径）。
- **命令执行有超时且可收回**：`run_command` 以独立进程组启动，超时先杀整组再杀单进程
  （与执行器看门狗同口径），输出截断后回传。
- 本模块不依赖编排器 / LLM，纯同步实现（异步侧用 `asyncio.to_thread` 调用），可直接单测。
"""

import json
import os
import re
import signal
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

# 列目录 / 搜索时跳过的目录（依赖目录 / 构建产物 / 元数据）
_IGNORED_DIRS = {
    ".git", ".svn", ".hg", "node_modules", ".venv", "venv", "env",
    "__pycache__", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".idea", ".vscode",
    "dist", "build", "target", "out", ".next", ".nuxt", ".gradle", ".tox",
}

# 工具参数 schema（OpenAI function calling 格式）
TOOL_SPECS: List[dict] = [
    {
        "type": "function",
        "function": {
            "name": "list_files",
            "description": "列出工作区或某个目录下的文件结构（自动跳过 .git / node_modules / target 等目录）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "目录相对路径（相对工作区根，如 ./repo 或 ./repo/src，缺省为工作区根）"},
                    "max_depth": {"type": "integer", "description": "遍历深度，默认 2，最大 5"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "读取文件内容（带行号）。大文件请用 start_line / end_line 分段读取。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "文件相对路径（相对工作区根）"},
                    "start_line": {"type": "integer", "description": "起始行号（从 1 开始，缺省 1）"},
                    "end_line": {"type": "integer", "description": "结束行号（含，缺省最多返回 250 行）"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_code",
            "description": "在目录内用正则表达式搜索文本 / 代码，返回 路径:行号: 内容。",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "正则表达式"},
                    "path": {"type": "string", "description": "搜索目录（相对工作区根，缺省工作区根）"},
                    "max_results": {"type": "integer", "description": "最多返回命中行数，默认 40，最大 100"},
                },
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "新建文件或整文件覆盖写入。父目录不存在会自动创建。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "文件相对路径（相对工作区根）"},
                    "content": {"type": "string", "description": "完整文件内容"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "replace_in_file",
            "description": ("在文件内做一次精确替换：old 必须与文件原文逐字一致（含缩进与换行）且在文件中"
                            "只出现一次；不确定原文时先 read_file。"),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "文件相对路径（相对工作区根）"},
                    "old": {"type": "string", "description": "要被替换的原文片段（必须唯一）"},
                    "new": {"type": "string", "description": "替换后的新内容"},
                },
                "required": ["path", "old", "new"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_file",
            "description": "删除一个文件（不可恢复）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "文件相对路径（相对工作区根）"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_command",
            "description": ("在工作区内执行一条 shell 命令（编译 / 测试 / 构建等），返回退出码与输出。"
                            "默认超时 120 秒，最大 600 秒。"),
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "要执行的 shell 命令"},
                    "cwd": {"type": "string", "description": "工作目录（相对工作区根；缺省为代码库根）"},
                    "timeout_s": {"type": "integer", "description": "超时秒数，默认 120，最大 600"},
                },
                "required": ["command"],
            },
        },
    },
]

# 工具名 → WorkspaceTools 方法名
_TOOL_METHODS = {
    "list_files": "list_files",
    "read_file": "read_file",
    "search_code": "search_code",
    "write_file": "write_file",
    "replace_in_file": "replace_in_file",
    "delete_file": "delete_file",
    "run_command": "run_command",
}


class ToolPathError(ValueError):
    """路径越界 / 非法访问（返回给模型的可读错误，不直接上抛终止循环）。"""


def _within(path: Path, root: Path) -> bool:
    try:
        return path.is_relative_to(root)
    except ValueError:
        return False


def _is_probably_binary(data: bytes) -> bool:
    return b"\x00" in data[:8192]


class WorkspaceTools:
    """绑定到统一工作区的一组受限文件 / 命令工具。

    workspace: 统一工作区目录（符号链接聚合代码库，CLAUDE.md 也在这里）
    link_mapping: 工作区目录名 → 代码库路径（隔离副本时为副本路径，未隔离时为真实路径）
    aliases: 原仓库真实路径 → 当前代码库路径（仅隔离副本场景有值，用于把模型从
        设计文档 / 代码事实清单里带出来的原路径落到副本内）
    """

    def __init__(self, workspace: str, link_mapping: Dict[str, str],
                 aliases: Optional[Dict[str, str]] = None,
                 default_cwd: Optional[str] = None,
                 max_output_chars: int = 4000):
        self.workspace = Path(workspace)
        self.workspace_resolved = self.workspace.resolve()
        self.link_mapping: Dict[str, Path] = {
            slug: Path(p).resolve() for slug, p in (link_mapping or {}).items() if p
        }
        self.roots: List[Path] = list(self.link_mapping.values())
        self.aliases: Dict[str, str] = dict(aliases or {})
        self._aliases_sorted = sorted(
            ((Path(k).as_posix(), v) for k, v in self.aliases.items()),
            key=lambda x: len(x[0]), reverse=True)
        self.default_cwd = Path(default_cwd).resolve() if default_cwd else (
            self.roots[0] if len(self.roots) == 1 else self.workspace_resolved)
        self.max_output_chars = int(max_output_chars or 4000)

    # ---------------- 路径解析 ----------------
    def _candidates(self, rel: str) -> List[Path]:
        raw = (rel or ".").strip()
        if raw in ("", "."):
            return [self.workspace]
        p = Path(raw)
        out: List[Path] = []
        if p.is_absolute():
            out.append(p)
            # 隔离副本：设计文档 / 事实清单里的「原仓库真实路径」映射到副本路径
            posix = p.as_posix()
            for real, target in self._aliases_sorted:
                if posix == real or posix.startswith(real.rstrip("/") + "/"):
                    rest = posix[len(real):].lstrip("/")
                    out.append(Path(target) / rest if rest else Path(target))
                    break
        else:
            out.append(self.workspace / p)
            # 单仓库工作区：容忍省略 ./<slug>/ 前缀的写法（`src/x.java` → 仓库内 src/x.java）
            if len(self.link_mapping) == 1:
                slug, root = next(iter(self.link_mapping.items()))
                first = p.parts[0] if p.parts else ""
                if first != slug:
                    out.append(self.workspace / slug / p)
                    out.append(root / p)
        return out

    def _resolve(self, rel: str, write: bool = False) -> Path:
        allowed_read = [self.workspace_resolved] + self.roots
        roots_note = "、".join(f"./{s}" for s in self.link_mapping) or "（无绑定代码库）"
        contained: List[Path] = []
        for cand in self._candidates(rel):
            try:
                resolved = cand.resolve(strict=False)
            except OSError:
                continue
            if ".git" in resolved.parts:
                raise ToolPathError(f"禁止访问 .git 目录：{rel}")
            if write:
                # 写入必须严格落在某个绑定的代码库根之内（不能改工作区根自身文件）
                if any(_within(resolved, r) and resolved != r for r in self.roots):
                    contained.append(resolved)
            else:
                if any(_within(resolved, r) for r in allowed_read):
                    contained.append(resolved)
        if contained:
            # 优先取实际存在的路径：单仓库省略 ./slug/ 前缀时，`src/x` 在
            # 「工作区根/src/x（不存在）」与「代码库根/src/x（存在）」之间要用后者
            for p in contained:
                if p.exists():
                    return p
            return contained[0]
        raise ToolPathError(
            f"路径不在允许范围：{rel}。请使用相对工作区根的路径，代码库根：{roots_note}")

    def _display(self, path: Path) -> str:
        """把绝对路径显示为模型视角的路径（优先 `./slug/...`，其次工作区相对路径）。"""
        for slug, root in self.link_mapping.items():
            if _within(path, root):
                rel = path.relative_to(root).as_posix()
                return f"./{slug}/{rel}" if rel and rel != "." else f"./{slug}"
        try:
            return "./" + path.relative_to(self.workspace_resolved).as_posix()
        except ValueError:
            return path.as_posix()

    # ---------------- 各工具实现 ----------------
    def _collect_entries(self, start: Path, depth_limit: int, entries: List[str],
                         limit: int) -> None:
        base_depth = len(start.parts)
        for dirpath, dirnames, filenames in os.walk(start):
            cur = Path(dirpath)
            if len(cur.parts) - base_depth >= depth_limit:
                dirnames[:] = []
            dirnames[:] = sorted(d for d in dirnames if d not in _IGNORED_DIRS)
            for d in dirnames:
                entries.append(self._display(cur / d) + "/")
                if len(entries) >= limit:
                    return
            for fn in sorted(filenames):
                if fn.endswith((".pyc", ".class", ".jar", ".so", ".dylib")):
                    continue
                entries.append(self._display(cur / fn))
                if len(entries) >= limit:
                    return

    def list_files(self, path: str = ".", max_depth: int = 2) -> str:
        target = self._resolve(path)
        if not target.exists():
            return f"错误：目录不存在：{path}"
        if target.is_file():
            return self._display(target)
        try:
            depth_limit = max(1, min(int(max_depth or 2), 5))
        except (TypeError, ValueError):
            depth_limit = 2
        entries: List[str] = []
        limit = 300
        if target == self.workspace_resolved:
            # 工作区根下的代码库是符号链接：os.walk 默认不跟随，逐根分别展开
            for slug, root in self.link_mapping.items():
                entries.append(f"./{slug}/")
                self._collect_entries(root, depth_limit, entries, limit)
        else:
            self._collect_entries(target, depth_limit, entries, limit)
        if not entries:
            return f"（目录为空或无可列出的文件）{self._display(target)}"
        head = f"[目录] {self._display(target)}（深度 ≤ {depth_limit}）"
        tail = ""
        if len(entries) >= limit:
            tail = f"\n…（条目过多，仅显示前 {limit} 条；请缩小目录或加深 max_depth 后逐个子目录查看）"
        return head + "\n" + "\n".join(entries) + tail

    def read_file(self, path: str, start_line: int = None, end_line: int = None) -> str:
        target = self._resolve(path)
        if not target.is_file():
            return f"错误：文件不存在或不是普通文件：{path}"
        try:
            raw = target.read_bytes()
        except OSError as e:
            return f"错误：读取失败：{e}"
        if _is_probably_binary(raw):
            return f"错误：{self._display(target)} 看起来是二进制文件，无法按文本读取"
        try:
            text = raw.decode("utf-8", errors="replace")
        except Exception as e:  # noqa: BLE001
            return f"错误：解码失败：{e}"
        lines = text.splitlines()
        total = len(lines)
        if total == 0:
            return f"[文件] {self._display(target)}（空文件）"
        try:
            s = max(1, int(start_line or 1))
        except (TypeError, ValueError):
            s = 1
        hard_cap = 400
        default_span = 250
        if end_line is not None:
            try:
                e = max(s, int(end_line))
            except (TypeError, ValueError):
                e = s + default_span - 1
        else:
            e = s + default_span - 1
        e = min(total, e, s + hard_cap - 1)
        if s > total:
            return f"错误：start_line={s} 超过文件总行数 {total}（{self._display(target)}）"
        width = len(str(e))
        out_lines = []
        for i in range(s, e + 1):
            ln = lines[i - 1]
            if len(ln) > 2000:
                ln = ln[:2000] + " …（本行过长已截断）"
            out_lines.append(f"{str(i).rjust(width)}\t{ln}")
        header = f"[文件] {self._display(target)} 行 {s}-{e} / 共 {total} 行"
        footer = ""
        if e < total:
            footer = f"\n…（未显示 {total - e} 行；需要时用 start_line/end_line 继续读取）"
        return header + "\n" + "\n".join(out_lines) + footer

    def search_code(self, pattern: str, path: str = ".", max_results: int = 40) -> str:
        if not pattern:
            return "错误：pattern 不能为空"
        try:
            rx = re.compile(pattern)
        except re.error as e:
            return f"错误：正则表达式非法（{e}）：{pattern}"
        target = self._resolve(path)
        if not target.exists():
            return f"错误：路径不存在：{path}"
        try:
            limit = max(1, min(int(max_results or 40), 100))
        except (TypeError, ValueError):
            limit = 40
        hits: List[str] = []
        roots_to_scan = ([target] if target.is_file()
                         else (list(self.link_mapping.values())
                               if target == self.workspace_resolved else [target]))
        files: List[Path] = []
        if target.is_file():
            files = [target]
        else:
            for scan_root in roots_to_scan:
                for dirpath, dirnames, filenames in os.walk(scan_root):
                    dirnames[:] = sorted(d for d in dirnames if d not in _IGNORED_DIRS)
                    for fn in sorted(filenames):
                        files.append(Path(dirpath) / fn)
        scanned = 0
        for fp in files:
            if hits and len(hits) >= limit:
                break
            try:
                if fp.stat().st_size > 1024 * 1024:
                    continue
                raw = fp.read_bytes()
            except OSError:
                continue
            if _is_probably_binary(raw):
                continue
            scanned += 1
            text = raw.decode("utf-8", errors="replace")
            for idx, line in enumerate(text.splitlines(), 1):
                if rx.search(line):
                    snippet = line.strip()
                    if len(snippet) > 240:
                        snippet = snippet[:240] + " …"
                    hits.append(f"{self._display(fp)}:{idx}: {snippet}")
                    if len(hits) >= limit:
                        break
        if not hits:
            return f"（未命中）pattern={pattern!r} path={path!r}（已扫描 {scanned} 个文件）"
        tail = ""
        if len(hits) >= limit:
            tail = f"\n…（已达上限 {limit} 条，请缩小范围或换更精确的 pattern）"
        return "\n".join(hits) + tail

    def write_file(self, path: str, content: str) -> str:
        if not isinstance(content, str):
            return "错误：content 必须是字符串"
        if len(content) > 2 * 1024 * 1024:
            return "错误：单次写入内容过大（>2MB），请拆分或改用 replace_in_file"
        target = self._resolve(path, write=True)
        existed = target.exists()
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        except OSError as e:
            return f"错误：写入失败：{e}"
        action = "已覆盖写入" if existed else "已新建"
        return f"✅ {action} {self._display(target)}（{len(content)} 字符）"

    def replace_in_file(self, path: str, old: str, new: str) -> str:
        if not old:
            return "错误：old 不能为空（整文件覆盖请用 write_file）"
        if not isinstance(new, str):
            return "错误：new 必须是字符串"
        target = self._resolve(path, write=True)
        if not target.is_file():
            return f"错误：文件不存在：{path}"
        try:
            text = target.read_text(encoding="utf-8")
        except OSError as e:
            return f"错误：读取失败：{e}"
        count = text.count(old)
        if count == 0:
            return ("错误：未找到待替换片段（old 必须与文件原文逐字一致，含缩进与换行）。"
                    "请先用 read_file 查看原文。")
        if count > 1:
            return (f"错误：待替换片段在文件中出现 {count} 次，无法确定替换位置。"
                    "请提供更长的上下文使 old 唯一。")
        try:
            target.write_text(text.replace(old, new, 1), encoding="utf-8")
        except OSError as e:
            return f"错误：写入失败：{e}"
        return f"✅ 已替换 {self._display(target)}（1 处，-{len(old)} / +{len(new)} 字符）"

    def delete_file(self, path: str) -> str:
        target = self._resolve(path, write=True)
        if not target.exists():
            return f"错误：文件不存在：{path}"
        if target.is_dir():
            return "错误：delete_file 只能删除文件，不能删除目录"
        try:
            target.unlink()
        except OSError as e:
            return f"错误：删除失败：{e}"
        return f"✅ 已删除 {self._display(target)}"

    def run_command(self, command: str, cwd: str = None,
                    timeout_s: int = 120) -> str:
        cmd = (command or "").strip()
        if not cmd:
            return "错误：command 不能为空"
        if cwd:
            workdir = self._resolve(cwd)
            if not workdir.is_dir():
                return f"错误：cwd 不是目录：{cwd}"
        else:
            workdir = self.default_cwd
        try:
            timeout = max(1, min(int(timeout_s or 120), 600))
        except (TypeError, ValueError):
            timeout = 120
        env = dict(os.environ)
        env.setdefault("GIT_TERMINAL_PROMPT", "0")
        popen_kwargs: Dict[str, Any] = dict(
            shell=True, cwd=str(workdir), stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, errors="replace", env=env)
        if os.name == "posix":
            # 独立进程组：超时必须杀整组，否则 shell 的子进程会存活继续写盘
            popen_kwargs["start_new_session"] = True
        try:
            proc = subprocess.Popen(cmd, **popen_kwargs)  # noqa: S602 —— 自研构建需要执行构建/测试命令
            try:
                out, _ = proc.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                _kill_process_group(proc)
                try:
                    out, _ = proc.communicate(timeout=5)
                except Exception:  # noqa: BLE001
                    out = ""
                tail = (out or "")[-self.max_output_chars:]
                return (f"⏱️ 命令超时（>{timeout}s，已终止）：{cmd}\n"
                        f"--- 输出（截断）---\n{tail}")
        except OSError as e:
            return f"错误：命令启动失败：{e}"
        code = proc.returncode
        text = out or ""
        truncated = False
        if len(text) > self.max_output_chars:
            text = text[-self.max_output_chars:]
            truncated = True
        head = f"退出码: {code}（命令：{cmd}，cwd={self._display(workdir)}）"
        if truncated:
            head += f"\n（输出过长，仅保留最后 {self.max_output_chars} 字符）"
        return head + "\n" + text

    # ---------------- 统一执行入口 ----------------
    def execute(self, name: str, arguments) -> str:
        """执行一次工具调用，返回给模型的文本结果（任何错误都转成可读文本，不抛出）。"""
        method_name = _TOOL_METHODS.get(name or "")
        if not method_name:
            return f"错误：未知工具 {name!r}；可用工具：{', '.join(_TOOL_METHODS)}"
        if isinstance(arguments, str):
            try:
                args = json.loads(arguments) if arguments.strip() else {}
            except json.JSONDecodeError as e:
                return f"错误：工具参数不是合法 JSON：{e}"
        elif isinstance(arguments, dict):
            args = arguments
        else:
            return "错误：工具参数格式错误（应为 JSON 对象）"
        if not isinstance(args, dict):
            return "错误：工具参数格式错误（应为 JSON 对象）"
        # 只允许 schema 中声明的参数名，避免把模型幻觉字段直接透传成 TypeError
        spec = next((t.get("function") or {} for t in TOOL_SPECS
                     if (t.get("function") or {}).get("name") == name), {})
        allowed = set(((spec.get("parameters") or {}).get("properties") or {}).keys())
        clean = {k: v for k, v in args.items() if k in allowed}
        try:
            return getattr(self, method_name)(**clean)
        except ToolPathError as e:
            return f"错误：{e}"
        except TypeError as e:
            return f"错误：工具参数不匹配（{name}）：{e}"
        except Exception as e:  # noqa: BLE001 —— 工具失败不能让整个构建循环崩掉
            return f"错误：工具执行失败（{name}）：{type(e).__name__}: {e}"


def _kill_process_group(proc: subprocess.Popen) -> None:
    """终止命令进程组：先杀整组（POSIX），组杀失败再杀单进程（父活才 killpg）。"""
    if os.name == "posix":
        try:
            if proc.poll() is None:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            pass
        try:
            proc.wait(timeout=2)
            return
        except subprocess.TimeoutExpired:
            pass
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
    try:
        proc.kill()
    except OSError:
        pass
