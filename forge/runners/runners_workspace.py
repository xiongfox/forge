"""统一工作区：符号链接聚合多代码库并生成 CLAUDE.md。"""

import asyncio
import logging
import re
import shutil
import tempfile

from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from .common import PROJECT_ROOT

logger = logging.getLogger(__name__)


class RunnersWorkspaceMixin:
    """统一工作区：符号链接聚合多代码库并生成 CLAUDE.md。"""

    def _workspace_dir_for(self, requirement_id: str, codebase_id: str = None) -> Path:
        """生成统一工作区的磁盘目录路径。

        C1 隔离：路径维度含 codebase_id（无系统维度时用 `_all`），使多系统并行 build
        同一需求时各自拥有独立工作区目录，避免符号链接 / CLAUDE.md / 改码互相破坏。
        """
        safe_id = requirement_id.replace(":", "_").replace("/", "_")
        cb_part = f"_{codebase_id}" if codebase_id else "_all"
        return Path(tempfile.gettempdir()) / f"forge_workspace_{safe_id}{cb_part}"

    def _build_unified_workspace(self, requirement_id, codebases, dev_doc, stage_prompt: str = "",
                                 codebase_id: str = None):
        """构建统一工作区（符号链接聚合多代码库）并生成 CLAUDE.md。

        stage_prompt: build 阶段生效的提示词（需求覆盖 > 全局自定义 > sdlc.yaml 默认），
            非空时作为「阶段执行要求」写入 CLAUDE.md，使自定义提示词对 Claude Code 生效。
        codebase_id: 选中单一「系统」运行时传入，使工作区目录按系统隔离（C1）。
        """
        workspace_dir = self._workspace_dir_for(requirement_id, codebase_id)
        if workspace_dir.exists():
            shutil.rmtree(workspace_dir)
        workspace_dir.mkdir(parents=True, exist_ok=True)
        link_mapping = self._workspace_link_mapping(codebases)
        for slug, cwd in link_mapping.items():
            (workspace_dir / slug).symlink_to(cwd)
        # 原始路径 → 目录名：设计文档里写的是**真实仓库绝对路径**，隔离时若不一起改写，
        # 执行器照着文档往绝对路径写文件，就绕过副本直接改了原件（隔离形同虚设）。
        alias_mapping = self._workspace_path_aliases(codebases, link_mapping)
        mapped = self._rewrite_workspace_doc(dev_doc, link_mapping, alias_mapping)
        lines = ["# 统一工作区说明", "", "本工作区通过符号链接聚合多个代码库，可在同一会话中跨库查看和修改代码。", "", "## 代码库目录结构", ""]
        sandbox_of = {name: real for real, name in alias_mapping.items()}
        for name, real in link_mapping.items():
            if name in sandbox_of:
                # **不写原始路径**：写出来等于给执行器指了一条绕过副本的路（它会照着写文件）。
                # 追溯原始路径请查 GET /api/requirements/{id}/build-sandbox。
                lines.append(f"- **`./{name}/`** → 隔离副本（git worktree）：`{real}`")
            else:
                lines.append(f"- **`./{name}/`** → 真实路径: `{real}`")
        notes = ["1. 通过上述目录名访问各代码库文件。", "2. 所有修改直接反映到真实路径（符号链接透传）。", "3. 多库联动时保持接口定义、数据结构一致。"]
        sandboxed = any(cb.get("sandboxed") for cb in codebases if isinstance(cb, dict))
        if sandboxed:
            notes[1] = ("2. 目录是 **git worktree 隔离副本**：改动只落在副本，**不会**立即影响原检出；"
                        "人工确认构建后才快进合入原分支。")
            notes[2] = ("3. 多库联动时保持接口定义、数据结构一致；隔离副本以构建开始时的 HEAD 为基线，"
                        "原仓库未提交的改动物理上不在副本里。")
        if stage_prompt and stage_prompt.strip():
            notes.append("4. 「阶段执行要求」是本阶段的指令（支持用户自定义），优先遵循。")
        lines += ["", "## 注意事项", *notes, "", "---", ""]
        if stage_prompt and stage_prompt.strip():
            lines += ["# 阶段执行要求（阶段提示词，自定义后优先遵循）", "", stage_prompt.strip(), "", "---", ""]
        lines += ["# 开发任务", "", mapped]
        (workspace_dir / "CLAUDE.md").write_text("\n".join(lines), encoding="utf-8")
        return str(workspace_dir), link_mapping

    @staticmethod
    def design_digest(doc: str, per_section: int = 120) -> str:
        """把技术方案压成「章节目录 + 每节首句」的摘要（build 自研模式提示词用）。

        为什么需要：技术方案全文常见 5-6 万字 ≈ 3 万 tokens，加上模板 / 事实清单 /
        工具定义后总提示词会超过本地模型窗口（ollama qwen3 窗口 32768，2026-12-21 实测
        prompt=41,101 → 被 Ollama 截断 `truncating input prompt`，首轮 prefill 数分钟）。
        提示词只放摘要，全文写入工作区 `./DESIGN.md`，由模型用 read_file 分段读取。
        """
        doc = (doc or "").strip()
        if not doc:
            return ""
        sections = []          # [(标题行, 该节首段正文)]
        cur_title = None
        cur_body = []
        for ln in doc.splitlines():
            if ln.startswith("## ") or ln.startswith("### "):
                if cur_title is not None:
                    sections.append((cur_title, " ".join(cur_body).strip()))
                cur_title = ln.strip()
                cur_body = []
            elif cur_title is not None:
                s = ln.strip()
                if s and not s.startswith("```"):
                    cur_body.append(s)
        if cur_title is not None:
            sections.append((cur_title, " ".join(cur_body).strip()))
        if not sections:
            # 没有二级标题的短文档：直接截断保留开头
            if len(doc) <= 2000:
                return doc
            return doc[:2000] + "\n…（以下略，完整正文见 ./DESIGN.md）"
        out = []
        for title, body in sections:
            brief = body[:per_section] + ("…" if len(body) > per_section else "")
            out.append(f"- {title}：{brief}" if brief else f"- {title}")
        return (
            f"技术方案全文约 {len(doc):,} 字符，已写入工作区根目录的 `./DESIGN.md`。\n"
            "改码前必须用 `read_file` 分段读取相关章节原文（按 `start_line` / `end_line` 分页），"
            "不得只凭下面目录猜测实现细节。\n\n## 技术方案章节目录（每节附首句摘要）\n\n"
            + "\n".join(out)
        )

    @staticmethod
    def _workspace_link_mapping(codebases) -> Dict[str, str]:
        """工作区目录名 → 代码库路径（按 basename 生成 slug，同名去重）。

        与 `_build_unified_workspace` 共用：build 指令渲染前需要提前知道映射，
        才能把设计文档里的路径改写成工作区相对路径（见 `_rewrite_workspace_doc`）。
        """
        link_mapping: Dict[str, str] = {}
        used = set()
        for cb in codebases or []:
            if not isinstance(cb, dict):
                continue
            cwd = cb.get("local_path") or ""
            if not cwd or not Path(cwd).exists():
                continue
            real = cb.get("real_local_path") or ""
            raw = Path(real or cwd).name or cb.get("name", "repo")
            slug = re.sub(r"[^a-zA-Z0-9_-]", "_", raw).strip("_") or "repo"
            orig = slug
            i = 1
            while slug in used:
                slug = f"{orig}_{i}"
                i += 1
            used.add(slug)
            link_mapping[slug] = cwd
        return link_mapping

    @staticmethod
    def _workspace_path_aliases(codebases, link_mapping: Dict[str, str]) -> Dict[str, str]:
        """隔离副本的「原仓库真实路径 → 工作区目录名」别名表。

        仅隔离场景有内容（local_path 是 worktree 副本、real_local_path 是原仓库）；
        非隔离时为空。
        """
        cwd_to_slug = {cwd: slug for slug, cwd in (link_mapping or {}).items()}
        alias: Dict[str, str] = {}
        for cb in codebases or []:
            if not isinstance(cb, dict):
                continue
            real = cb.get("real_local_path") or ""
            cwd = cb.get("local_path") or ""
            slug = cwd_to_slug.get(cwd)
            if real and slug and real != cwd:
                alias[real] = slug
        return alias

    @staticmethod
    def _rewrite_workspace_doc(doc: str, link_mapping: Dict[str, str],
                               alias_mapping: Dict[str, str]) -> str:
        """把文档里的仓库真实路径改写为工作区相对路径（`./slug` / `@./slug`）。

        工作区 CLAUDE.md 与 build 提示词里的 `{inputs.design}`（`_render_shell` 侧）共用
        这一份改写（唯一判据源）：隔离副本时若设计文本仍带原仓库绝对路径，执行器照文档
        写文件会绕过隔离直接改原件。
        """
        mapped = doc
        for name, real in sorted((link_mapping or {}).items(), key=lambda x: len(x[1]), reverse=True):
            mapped = mapped.replace(f"@{real}", f"@./{name}").replace(real, f"./{name}")
        # 隔离副本：把文档里的原始绝对路径也指向副本目录（否则提示词仍在指路原件）
        for real, name in sorted((alias_mapping or {}).items(), key=lambda x: len(x[0]), reverse=True):
            mapped = mapped.replace(f"@{real}", f"@./{name}").replace(real, f"./{name}")
        return mapped

    def _prepare_readonly_workspace(self, requirement_id: str, codebases: List[dict],
                                    codebase_id: str = None):
        """doc 类阶段（research/plan）的**只读探索**工作区：绑定代码库 symlink 进临时目录。

        背景（2026-11-24 事故）：doc 分支此前以空 scratch 目录运行执行器 CLI——绑定代码库
        根本不在工作区，模型想读也读不到，只能把拟执行的探索写成伪工具标签（产出空话）。
        本方法把绑定库以真实目录名 symlink 进临时工作区，配合描述符 readonly_tools 让
        Read/Grep/Glob 真实可用；目录命名规则与 build 统一工作区一致（真实目录名 slug），
        research 证据里的相对路径在两个阶段语义相同。

        返回 (workspace_path, mounted_names)；无可挂载库时返回 (None, [])——调用方回落
        旧行为（scratch + 禁工具文案），不阻断执行。
        """
        valid = [cb for cb in (codebases or [])
                 if isinstance(cb, dict) and cb.get("local_path") and Path(cb["local_path"]).exists()]
        if not valid:
            return None, []
        workspace_dir = Path(tempfile.mkdtemp(prefix="forge_ro_"))
        mounted = []
        used = set()
        for cb in valid:
            cwd = cb["local_path"]
            real = cb.get("real_local_path") or ""
            raw = Path(real or cwd).name or cb.get("name", "repo")
            slug = re.sub(r"[^a-zA-Z0-9_-]", "_", raw).strip("_") or "repo"
            orig = slug
            i = 1
            while slug in used:
                slug = f"{orig}_{i}"
                i += 1
            used.add(slug)
            try:
                (workspace_dir / slug).symlink_to(cwd)
                mounted.append(slug)
            except OSError as e:
                logger.warning("只读工作区挂载失败 %s -> %s：%s", slug, cwd, e)
        if not mounted:
            shutil.rmtree(workspace_dir, ignore_errors=True)
            return None, []
        return str(workspace_dir), mounted

    async def _prepare_build_sandbox(self, requirement_id: str, codebases: List[dict],
                                     codebase_id: str = None):
        """为构建准备 git worktree 隔离副本。

        返回 `(供工作区使用的 codebases, 降级清单)`：已隔离的条目 `local_path` 指向副本，
        并带 `sandboxed=True` / `real_local_path`（原件路径，供提示与排障）。

        设计取舍：这里只做「副本 + 快照」，不做容器 / 资源限额。降级（非 git / 游离 HEAD /
        git 不可用）**不阻断构建**，但把原因原样返回给调用方展示——「以为隔离了其实没有」
        比不隔离更危险。任何异常都按降级处理：隔离是增强项，不该让构建跑不起来。
        """
        from ..build_sandbox import PendingSandboxError, prepare_for_build, sandbox_enabled

        plain = [{**cb, "sandboxed": False} for cb in codebases]
        if not sandbox_enabled():
            return plain, []
        try:
            sb = await asyncio.to_thread(prepare_for_build, requirement_id, codebases, codebase_id)
        except PendingSandboxError:
            # 有未合入改动时**绝不能**降级成直接改真实目录——那会把「不想丢副本」变成
            # 「直接写主仓库」。原样上抛，让本次运行明确失败并提示先合入/丢弃。
            raise
        except Exception as e:  # noqa: BLE001 —— 隔离失败必须降级而非阻断
            logger.warning(f"创建构建隔离副本失败（降级为直接改真实目录）: {e}")
            return plain, []
        boxes = sb.get("sandboxes") or {}
        out = []
        for cb in codebases:
            cid = cb.get("id") or ""
            meta = boxes.get(cid)
            if meta:
                item = {**cb, "real_local_path": cb.get("local_path"),
                        "local_path": meta["path"], "sandboxed": True}
                # P1 环境约定：副本内依赖准备（setup）。失败不阻断构建，结果带出供提示与验证三态使用。
                setup_result = await self._run_sandbox_setup(requirement_id, cid, cb, meta)
                if setup_result is not None:
                    item["setup_result"] = setup_result
                out.append(item)
            else:
                out.append({**cb, "sandboxed": False})
        return out, sb.get("skipped") or []

    async def _run_sandbox_setup(self, requirement_id: str, codebase_id: str,
                                 cb: dict, meta: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """在隔离副本内执行代码库绑定的依赖准备命令（`setup`，如 `npm ci --prefer-offline`）。

        - 未配置 setup → 返回 None（走零配置老行为）；
        - 副本是复用且上次 setup 已成功、命令未变 → 直接沿用结果（`reused: True`），不重跑；
        - setup 失败 / 超时**不阻断构建**：记下原因，后续编译验证将其标为「验不了」；
        - 结果写回构建副本清单（`build_sandbox.record_setup`），供状态展示与后续复用判断。
        """
        cmd = ((cb.get("setup") or "") if isinstance(cb, dict) else "").strip()
        if not cmd:
            return None
        prev = meta.get("setup") if isinstance(meta, dict) else None
        if (isinstance(meta, dict) and meta.get("reused")
                and isinstance(prev, dict) and prev.get("ok") is True
                and (prev.get("command") or "").strip() == cmd):
            return {**prev, "reused": True}

        from . import common as _common
        from .runners_verify import _cmd_unavailable

        path = (meta.get("path") or "") if isinstance(meta, dict) else ""
        timeout = _common.BUILD_SETUP_TIMEOUT
        ran_at = datetime.now().isoformat()
        if not path or not Path(path).is_dir():
            result: Dict[str, Any] = {
                "command": cmd, "ok": False, "ran_at": ran_at,
                "error": f"构建副本目录不存在，无法执行依赖准备（{path or '空路径'}）",
            }
        else:
            try:
                code, stdout, stderr, err = await asyncio.to_thread(
                    self._run_verify_cmd_sync, cmd, path, timeout)
            except Exception as e:  # noqa: BLE001 —— 依赖准备异常绝不打断构建
                result = {"command": cmd, "ok": False, "ran_at": ran_at,
                          "error": f"依赖准备命令执行异常：{e}"}
            else:
                if err == "timeout":
                    result = {
                        "command": cmd, "ok": False, "ran_at": ran_at,
                        "error": f"依赖准备命令执行超时（>{timeout}s），可调大 FORGE_BUILD_SETUP_TIMEOUT",
                    }
                elif code != 0:
                    tail = ((stderr or "") + "\n" + (stdout or "")).strip()[-300:]
                    if _cmd_unavailable(code, stderr):
                        reason = (f"依赖准备命令找不到可执行程序（退出码 127）：{tail or cmd}"
                                  "。请安装对应工具（或改用仓库自带包装器，如 ./mvnw / ./gradlew）")
                    else:
                        reason = f"依赖准备命令失败（退出码 {code}）：{tail or '无输出'}"
                    result = {"command": cmd, "ok": False, "exit_code": code,
                              "ran_at": ran_at, "error": reason,
                              "stdout_tail": (stdout or "")[-1200:],
                              "stderr_tail": (stderr or "")[-1200:]}
                else:
                    result = {"command": cmd, "ok": True, "exit_code": 0,
                              "ran_at": ran_at, "stdout_tail": (stdout or "")[-600:]}

        try:
            from ..build_sandbox import record_setup
            await asyncio.to_thread(record_setup, requirement_id, codebase_id, result)
        except Exception as e:  # noqa: BLE001 —— 清单写回失败只告警（结果仍随本次运行生效）
            logger.warning(f"写入依赖准备结果失败（非致命，{codebase_id}）：{e}")
        return result

    def _cleanup_workspace(self, workspace_path):
        try:
            if Path(workspace_path).exists():
                shutil.rmtree(workspace_path)
        except Exception as e:
            logger.warning(f"清理 Workspace 失败（非致命）: {e}")

    def _inject_build_skills(self, workspace_path: str, names: List[str]):
        """把 build 阶段引用的技能注入统一工作区，供执行器 CLI 消费。

        注入到工作区 `.claude/skills/<name>/`：Claude Code 原生技能发现机制（CLI 可主动读
        SKILL.md、references/scripts/templates 并按其方法论改码）。

        names 为「生效技能列表」（需求覆盖 > sdlc.yaml 默认），由调用方解析后传入。"""
        names = list(names or [])
        if not names:
            return
        skills_src = PROJECT_ROOT / "config" / "skills"
        # Claude Code 原生技能目录（执行器用）
        target = Path(workspace_path) / ".claude" / "skills"
        target.mkdir(parents=True, exist_ok=True)
        for name in names:
            src = skills_src / name
            if not src.is_dir():
                logger.warning(f"构建技能不存在，跳过: {name}")
                continue
            dst = target / name
            if dst.exists():
                shutil.rmtree(dst)
            shutil.copytree(src, dst)
            logger.info(f"已注入构建技能到工作区 .claude/skills: {name}")

