"""统一工作区：符号链接聚合多代码库并生成 CLAUDE.md。"""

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
        used = set()
        for cb in codebases:
            cwd = cb.get("local_path", "")
            if not cwd or not Path(cwd).exists():
                continue
            raw = Path(cwd).name or cb.get("name", "repo")
            slug = re.sub(r"[^a-zA-Z0-9_-]", "_", raw).strip("_") or "repo"
            orig = slug
            i = 1
            while slug in used:
                slug = f"{orig}_{i}"
                i += 1
            used.add(slug)
            (workspace_dir / slug).symlink_to(cwd)
            link_mapping[slug] = cwd
        mapped = dev_doc
        for name, real in sorted(link_mapping.items(), key=lambda x: len(x[1]), reverse=True):
            mapped = mapped.replace(f"@{real}", f"@./{name}").replace(real, f"./{name}")
        lines = ["# 统一工作区说明", "", "本工作区通过符号链接聚合多个代码库，可在同一会话中跨库查看和修改代码。", "", "## 代码库目录结构", ""]
        for name, real in link_mapping.items():
            lines.append(f"- **`./{name}/`** → 真实路径: `{real}`")
        notes = ["1. 通过上述目录名访问各代码库文件。", "2. 所有修改直接反映到真实路径（符号链接透传）。", "3. 多库联动时保持接口定义、数据结构一致。"]
        if stage_prompt and stage_prompt.strip():
            notes.append("4. 「阶段执行要求」是本阶段的指令（支持用户自定义），优先遵循。")
        lines += ["", "## 注意事项", *notes, "", "---", ""]
        if stage_prompt and stage_prompt.strip():
            lines += ["# 阶段执行要求（阶段提示词，自定义后优先遵循）", "", stage_prompt.strip(), "", "---", ""]
        lines += ["# 开发任务", "", mapped]
        (workspace_dir / "CLAUDE.md").write_text("\n".join(lines), encoding="utf-8")
        return str(workspace_dir), link_mapping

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

