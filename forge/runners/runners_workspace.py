"""统一工作区：符号链接聚合多代码库并生成 CLAUDE.md。"""

import asyncio
import logging
import re
import shutil
import tempfile

from pathlib import Path
from typing import List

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
        link_mapping = {}
        # 原始路径 → 目录名：设计文档里写的是**真实仓库绝对路径**，隔离时若不一起改写，
        # 执行器照着文档往绝对路径写文件，就绕过副本直接改了原件（隔离形同虚设）。
        alias_mapping = {}
        used = set()
        for cb in codebases:
            cwd = cb.get("local_path", "")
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
            (workspace_dir / slug).symlink_to(cwd)
            link_mapping[slug] = cwd
            if real and real != cwd:
                alias_mapping[real] = slug
        mapped = dev_doc
        for name, real in sorted(link_mapping.items(), key=lambda x: len(x[1]), reverse=True):
            mapped = mapped.replace(f"@{real}", f"@./{name}").replace(real, f"./{name}")
        # 隔离副本：把文档里的原始绝对路径也指向副本目录（否则提示词仍在指路原件）
        for real, name in sorted(alias_mapping.items(), key=lambda x: len(x[0]), reverse=True):
            mapped = mapped.replace(f"@{real}", f"@./{name}").replace(real, f"./{name}")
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
        from ..build_sandbox import prepare_for_build, sandbox_enabled

        plain = [{**cb, "sandboxed": False} for cb in codebases]
        if not sandbox_enabled():
            return plain, []
        try:
            sb = await asyncio.to_thread(prepare_for_build, requirement_id, codebases, codebase_id)
        except Exception as e:  # noqa: BLE001 —— 隔离失败必须降级而非阻断
            logger.warning(f"创建构建隔离副本失败（降级为直接改真实目录）: {e}")
            return plain, []
        boxes = sb.get("sandboxes") or {}
        out = []
        for cb in codebases:
            meta = boxes.get(cb.get("id") or "")
            if meta:
                out.append({**cb, "real_local_path": cb.get("local_path"),
                            "local_path": meta["path"], "sandboxed": True})
            else:
                out.append({**cb, "sandboxed": False})
        return out, sb.get("skipped") or []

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

