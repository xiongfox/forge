"""渲染、技能注入与 token 计量：提示词装配的公共底座。"""

import logging
import re

from datetime import datetime
from typing import (
    Dict,
    Any,
)
from ..stage_prompts import _SYSTEM_PLACEHOLDERS
from .common import PROJECT_ROOT

logger = logging.getLogger(__name__)


class RunnersRenderMixin:
    """渲染、技能注入与 token 计量：提示词装配的公共底座。"""

    @staticmethod
    def _strip_frontmatter(text: str) -> str:
        """去掉 SKILL.md 的 YAML frontmatter（--- … ---），返回正文。"""
        if not text.startswith("---"):
            return text
        lines = text.splitlines()
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                return "\n".join(lines[i + 1:])
        return text

    async def _stage_skills_context(self, stage: dict, requirement_id: str = None) -> str:
        """加载本阶段引用的技能，拼成「方法指引」文本注入给 LLM。

        只内联各 SKILL.md 正文（方法论本体）。不列出 references/scripts/templates：
        纯 LLM 文档阶段模型无文件系统访问能力，“按需查阅”是无法兑现的空头指令；
        构建阶段（CLI）由原生技能目录（.claude/skills）自行发现配套资源，无需 prompt 指引。
        技能目录见 config/skills/<name>/SKILL.md；技能取「生效值」：需求覆盖 > sdlc.yaml 默认。
        """
        names = await self._effective_skills(stage, requirement_id)
        if not names:
            return ""
        base = PROJECT_ROOT / "config" / "skills"
        parts = []
        for name in names:
            sk = base / name / "SKILL.md"
            if not sk.is_file():
                logger.warning(f"阶段 {stage.get('id')} 引用的技能不存在: {name}")
                continue
            body = self._strip_frontmatter(
                sk.read_text(encoding="utf-8", errors="replace")
            ).strip()
            # 仅内联 SKILL.md 正文（方法论本体）。不列 references/scripts/templates：
            # 纯 LLM 阶段模型无文件访问、“按需查阅”是空头指令；构建 CLI 则由原生技能目录自行发现。
            # 若确需纯 LLM 用到某份关键 reference，应把内容直接写进该技能的 SKILL.md 正文。
            entry = f"### 技能 · {name}\n\n{body}"
            parts.append(entry)
        if not parts:
            return ""
        return (
            "\n\n# 参考技能（方法指引）\n"
            "下方技能提供了经过验证的方法论，请在完成本阶段任务时优先采用其思路与步骤；"
            "若技能提到外部工具 / CLI（如 ast-grep、agent-browser、claude 钩子等），"
            "在你可用的范围内尽量遵循，不可用则以其思路替代。\n\n"
            + "\n\n---\n\n".join(parts)
            + "\n"
        )

    def _patch_missing_placeholders(self, stage: dict, key: str, tpl: str) -> str:
        """覆盖退化时，把被丢掉的系统注入占位符补到模板末尾，保证上下文不丢。

        「需求级 / 全局」自定义提示词若来自旧版快照，往往缺 `{multi_codebase_guidance}`、
        `{realized}` 等占位符。尊重用户的定制正文（不擅自替换成默认模板），但系统注入的
        上下文必须补回——否则多代码库需求永远拿不到跨系统要求，模型也就永远不产出交互专章。

        仅在检测到退化时生效（无退化时 `_prompt_health_cache` 无记录，直接原样返回）。
        """
        h = (getattr(self, "_prompt_health_cache", None) or {}).get((stage.get("id"), key))
        if not h:
            return tpl
        missing = h.get("missing_placeholders") or []
        if not missing:
            return tpl
        lines = [tpl.rstrip(), "",
                 "# 系统注入补充（自定义提示词缺少以下占位符，由系统追加；请据此完成本阶段任务）", ""]
        for ph in missing:
            label = _SYSTEM_PLACEHOLDERS.get(ph.split(".")[0], ph)
            lines += [f"## {label}", f"{{{ph}}}", ""]
        return "\n".join(lines)

    def _prompt_health_notice(self, stage: dict, key: str) -> str:
        """提示词覆盖退化时给运行日志加一条显式警告（前端 notice 可见）。

        覆盖缺系统注入占位符（如 `{multi_codebase_guidance}`）不会报错，但会让
        多代码库专项、代码库现状等内容整段消失——必须让用户当场看到，否则会误判成
        「模板写了但模型不听话」。
        """
        h = (getattr(self, "_prompt_health_cache", None) or {}).get((stage.get("id"), key))
        if not h:
            return ""
        return f"\n⚠️ 提示词覆盖已退化：{h.get('warning', '')}\n"

    @staticmethod
    def _render(template: str, **ctx) -> str:
        """简单的 {key} / {a.b} 占位符渲染。"""
        def repl(m):
            key = m.group(1)
            if "." in key:
                head, tail = key.split(".", 1)
                val = ctx.get(head, {})
                if isinstance(val, dict):
                    return str(val.get(tail, m.group(0)))
                return str(val)
            return str(ctx.get(key, m.group(0)))
        return re.sub(r"\{(\w+(?:\.\w+)?)\}", repl, template)

    async def _record_token_usage(self, requirement_id: str, stage_id: str,
                                  delta: Dict[str, Any],
                                  codebase_id: str = None) -> None:
        """把本次运行的 token 消耗累加进「(阶段, 系统)」状态（跨多次运行累计，供看板徽章展示）。

        供应商未返回 usage 时 delta 全为 0，直接跳过，不写库、不覆盖已有统计。
        delta 可携带 cost_usd（CLI 路径经 Claude Code 的 total_cost_usd 上报）一并累计；
        也可携带 cache_read_tokens / cache_creation_tokens（A2，prompt cache 命中率相关）。
        """
        has_tokens = any(int(delta.get(k) or 0) for k in ("prompt_tokens", "completion_tokens", "total_tokens"))
        cost = delta.get("cost_usd")
        cache_read = delta.get("cache_read_tokens")
        cache_creation = delta.get("cache_creation_tokens")
        if not has_tokens and not cost and not cache_read and not cache_creation:
            return
        state = await self.state.get_state(requirement_id, stage_id, codebase_id) or {}
        cur = state.get("token_usage") or {}
        new_prompt = int(cur.get("prompt_tokens") or 0) + int(delta.get("prompt_tokens") or 0)
        state["token_usage"] = {
            "prompt_tokens": new_prompt,
            "completion_tokens": int(cur.get("completion_tokens") or 0) + int(delta.get("completion_tokens") or 0),
            "total_tokens": int(cur.get("total_tokens") or 0) + int(delta.get("total_tokens") or 0),
        }
        # cost_usd 浮点累计：CLI 路径经 Claude Code 的 total_cost_usd 上报，自研路径不报（保持 0）。
        if cost is not None:
            state["token_usage"]["cost_usd"] = float(cur.get("cost_usd") or 0) + float(cost)
        # A2: prompt cache 累计 + 派生命中率。命中率 = 缓存命中读 token / 输入 token 总量
        # （含缓存命中 + 缓存写 + 未缓存），表示「输入中有多大比例由 prompt cache 直接提供」（0~1）；
        # 输入为 0 时不计算（避免除零）。自研路径不报 cache 字段，保持不写。
        if cache_read is not None or cache_creation is not None:
            new_cache_read = int(cur.get("cache_read_tokens") or 0) + int(cache_read or 0)
            new_cache_creation = int(cur.get("cache_creation_tokens") or 0) + int(cache_creation or 0)
            state["token_usage"]["cache_read_tokens"] = new_cache_read
            state["token_usage"]["cache_creation_tokens"] = new_cache_creation
            if new_prompt > 0:
                state["token_usage"]["cache_hit_rate"] = round(new_cache_read / new_prompt, 4)
        state["updated_at"] = datetime.now().isoformat()
        await self.state._persist(requirement_id, stage_id, state, codebase_id)

    def _render_run_chunk(self, ev: dict) -> str:
        """把 run_agent_stream 产出的事件字典渲染为控制台文本。

        - thought：返回空串（思考过程已由 run_stage 以独立事件透传前端折叠展示，此处不重复）；
        - usage：返回空串（token 统计仅由 run_stage 累计，不进控制台正文）；
        - content / error：原样透传正文（正文会被调用方累积进草稿）。
        """
        if ev.get("type", "content") == "thought":
            return ""
        return ev.get("text", "")

