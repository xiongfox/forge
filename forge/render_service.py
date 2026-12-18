"""渲染、技能注入与 token 计量：提示词装配的公共底座（组合式服务）。

**为什么从 Mixin 里搬出来**：这里有两条「预算」口径——技能正文预算、提示词占位符
补全——它们决定**模型实际看到什么**。埋在 `self` 里时，唯一能验证的办法是渲染一遍
完整提示词；而这段逻辑恰恰最容易在小窗口下静默丢内容（技能被省略、占位符被覆盖
吞掉）。现在四个依赖都从构造函数进：

- `skills_resolver`：技能取生效值（需求覆盖 > 阶段定义）的口径来源。传的是**可调用**，
  而不是 prompt 服务本身——这样 `orch._effective_skills = fake` 这类实例级替换依然生效
  （测试与个别定制路径依赖这个能力）；
- `prompt_health`：退化记录（与 `ConfigCache.prompt_health` 同一份 dict）；
- `state`：token 累计的读写面。

纪律：技能放不下时**整份省略并显式声明**，绝不静默丢弃——半份方法论比没有更误导。
"""

from __future__ import annotations

import logging
import re

from datetime import datetime
from typing import Any, Dict, Optional

from .prompts_service import SYSTEM_PLACEHOLDERS
from .runners.common import PROJECT_ROOT
from .skills_catalog import split_by_execution_need

logger = logging.getLogger(__name__)

# 技能正文被预算放不下时的最小保留长度（字符）。低于它整份省略——半句话的方法论
# 只会误导模型，不如让它照自己的常识做。
SKILL_TRUNCATE_MIN_CHARS = 800
# 截断尾部标记（同时用于计算可用正文长度）
SKILL_CUT_MARK = "\n\n> ⚠️ 以上技能正文因当前模型上下文预算被截断。"


class RenderService:
    """渲染、技能注入与 token 计量。"""

    SKILL_TRUNCATE_MIN_CHARS = SKILL_TRUNCATE_MIN_CHARS
    SKILL_CUT_MARK = SKILL_CUT_MARK

    def __init__(self, skills_resolver=None, prompt_health: Optional[Dict[Any, Any]] = None,
                 state=None):
        self._skills = skills_resolver
        self._health = prompt_health if prompt_health is not None else {}
        self._state = state

    @staticmethod
    def strip_frontmatter(text: str) -> str:
        """去掉 SKILL.md 的 YAML frontmatter（--- … ---），返回正文。"""
        if not text.startswith("---"):
            return text
        lines = text.splitlines()
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                return "\n".join(lines[i + 1:])
        return text

    async def stage_skills_context(self, stage: dict, requirement_id: str = None,
                                   budget_chars: int = None, tool_less: bool = False) -> str:
        """加载本阶段引用的技能，拼成「方法指引」文本注入给 LLM。

        只内联各 SKILL.md 正文（方法论本体）。不列出 references/scripts/templates：
        纯 LLM 文档阶段模型无文件系统访问能力，「按需查阅」是无法兑现的空头指令；
        构建阶段（CLI）由原生技能目录自行发现配套资源。

        **tool_less**：本次调用走的是自研无工具路径（`runners_doc._run_doc` /
        `_run_multi_doc`，即 execution_mode 生效值为 self）。此时**不注入依赖本机执行的技能**
        ——注入一本「怎么用 CLI / 怎么控制桌面」的手册给一个没有命令行的模型，等于把
        「编造执行证据」合理化。判定口径见 `forge.skills_catalog`（技能自带 scripts/ 或
        声明 allowed-tools）。被跳过的技能**显式声明**在提示词里，绝不静默丢弃。

        为什么由调用方传而不是在这里查 effective_mode：走哪个 runner 方法就是本次的
        生效模式（`stage_orchestrator` 已按三层覆盖算过），再查一遍会引入第二个判据源，
        且容易漏掉「doc 阶段被切成 shell」这类反向情形。

        budget_chars：技能段落的**字符预算**（None = 不限制）。技能正文此前**无任何上限**，
        research 阶段两份技能就内联 12,980 字符；窗口越小占比越高，叠加执行器固有开销后
        会把提示词预算挤到负数。给定预算后按声明顺序装填：放不下的整份省略并显式声明，
        首份就超预算时才截断（保证至少有一部分方法论）。绝不静默丢弃。
        """
        names = []
        if callable(self._skills):
            names = await self._skills(stage, requirement_id)
        if not names:
            return ""
        skipped = []
        if tool_less:
            names, skipped = split_by_execution_need(names)
            if skipped:
                logger.info(
                    "阶段 %s 走无工具路径（self）：跳过依赖本机执行的技能 %s", 
                    stage.get("id"), skipped)
            if not names:
                return self._no_tool_skills_note(skipped)
        base = PROJECT_ROOT / "config" / "skills"
        budget = None if budget_chars is None else max(0, int(budget_chars))
        if budget == 0:
            # 窗口已被「固有开销 + 输出预留 + 提示词」占满：此时连一段说明都别再塞，
            # 由预检直接报错说明（该阶段跑不起来与技能无关）。
            logger.warning("技能注入预算为 0（窗口已占满），本阶段不注入任何技能正文")
            return ""
        parts = []
        used = 0
        truncated = []
        omitted = []
        for name in names:
            sk = base / name / "SKILL.md"
            if not sk.is_file():
                logger.warning(f"阶段 {stage.get('id')} 引用的技能不存在: {name}")
                continue
            body = self.strip_frontmatter(
                sk.read_text(encoding="utf-8", errors="replace")
            ).strip()
            head = f"### 技能 · {name}\n\n"
            entry = head + body
            if budget is not None and used + len(entry) > budget:
                remain = budget - used
                # 首份技能放不下 → 截断（否则整段方法论全丢）；后续技能放不下 → 整份省略。
                if not parts and remain >= SKILL_TRUNCATE_MIN_CHARS:
                    keep = remain - len(head) - len(SKILL_CUT_MARK)
                    if keep > 0:
                        entry = head + body[:keep] + SKILL_CUT_MARK
                        truncated.append(name)
                    else:
                        omitted.append(name)
                        continue
                else:
                    omitted.append(name)
                    continue
            parts.append(entry)
            used += len(entry)
        notes = ""
        if truncated:
            notes += (f"\n（技能正文已按当前模型上下文预算截断：{'、'.join(truncated)}；"
                      f"完整方法论见 config/skills/<技能名>/SKILL.md）\n")
        if omitted:
            notes += (f"\n（因当前模型上下文预算，以下技能未注入：{'、'.join(omitted)}；"
                      f"如需其方法论，请改用更大窗口的模型，或减少本阶段关联技能）\n")
        if truncated or omitted:
            logger.warning(
                "技能注入受上下文预算限制（budget=%s 字符，实际 %d）：截断 %s；省略 %s",
                budget, used, truncated or "无", omitted or "无")
        if not parts:
            # 一份都装不下：仍回一段说明，避免「配了技能却毫无痕迹」的静默丢失。
            if not notes:
                return ""
            return "\n\n# 参考技能（方法指引）\n" + notes
        if skipped:
            notes += (
                f"\n（本阶段由自研 runner 单次调用完成，没有命令行 / 浏览器 / 桌面控制权限："
                f"以下依赖本机可执行环境的技能未注入正文——{'、'.join(skipped)}。"
                f"不要据此声称你执行过命令、运行过测试或看过屏幕；"
                f"产出只能基于输入里已有的真实记录。）\n"
            )
        preamble = (
            "下方技能提供了经过验证的方法论，请在完成本阶段任务时优先采用其思路与步骤；"
            "本阶段没有本机执行能力，技能里提到的命令 / CLI / 脚本只能作为理解参考，"
            "不要声称执行过。"
            if tool_less else
            "下方技能提供了经过验证的方法论，请在完成本阶段任务时优先采用其思路与步骤；"
            "若技能提到外部工具 / CLI（如 ast-grep、agent-browser、claude 钩子等），"
            "在你可用的范围内尽量遵循，不可用则以其思路替代。"
        )
        return (
            "\n\n# 参考技能（方法指引）\n"
            + preamble
            + "\n\n"
            + "\n\n---\n\n".join(parts)
            + "\n"
            + notes
        )

    @staticmethod
    def _no_tool_skills_note(names) -> str:
        """全部技能都因「本阶段无工具」被跳过时的唯一注入内容（绝不返回空串静默丢失）。"""
        return (
            "\n\n# 参考技能（本阶段无本机执行能力）\n"
            "本阶段由自研 runner 单次调用完成，没有命令行、浏览器或桌面控制权限。\n"
            f"以下技能依赖本机可执行环境，未注入正文：{'、'.join(names)}。\n"
            "不要按这些技能的方法去运行任何操作，也不要声称你执行过命令、运行过测试或"
            "看到过屏幕——本阶段的产出只能基于输入里已有的真实记录。\n"
        )

    def patch_missing_placeholders(self, stage: dict, key: str, tpl: str) -> str:
        """覆盖退化时，把被丢掉的系统注入占位符补到模板末尾，保证上下文不丢。

        「需求级 / 全局」自定义提示词若来自旧版快照，往往缺 `{multi_codebase_guidance}`、
        `{realized}` 等占位符。尊重用户的定制正文（不擅自替换成默认模板），但系统注入的
        上下文必须补回——否则多代码库需求永远拿不到跨系统要求，模型也就永远不产出交互专章。

        仅在检测到退化时生效（无退化时缓存无记录，直接原样返回）。
        """
        h = self._health.get((stage.get("id"), key))
        if not h:
            return tpl
        missing = h.get("missing_placeholders") or []
        if not missing:
            return tpl
        lines = [tpl.rstrip(), "",
                 "# 系统注入补充（自定义提示词缺少以下占位符，由系统追加；请据此完成本阶段任务）", ""]
        for ph in missing:
            label = SYSTEM_PLACEHOLDERS.get(ph.split(".")[0], ph)
            lines += [f"## {label}", f"{{{ph}}}", ""]
        return "\n".join(lines)

    def prompt_health_notice(self, stage: dict, key: str) -> str:
        """提示词覆盖退化时给运行日志加一条显式警告（前端 notice 可见）。

        覆盖缺系统注入占位符（如 `{multi_codebase_guidance}`）不会报错，但会让
        多代码库专项、代码库现状等内容整段消失——必须让用户当场看到，否则会误判成
        「模板写了但模型不听话」。
        """
        h = self._health.get((stage.get("id"), key))
        if not h:
            return ""
        return f"\n⚠️ 提示词覆盖已退化：{h.get('warning', '')}\n"

    @staticmethod
    def render(template: str, **ctx) -> str:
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

    async def record_token_usage(self, requirement_id: str, stage_id: str,
                                 delta: Dict[str, Any],
                                 codebase_id: str = None) -> None:
        """把本次运行的 token 消耗累加进「(阶段, 系统)」状态（跨多次运行累计）。

        供应商未返回 usage 时 delta 全为 0，直接跳过，不写库、不覆盖已有统计。
        delta 可携带 cost_usd（CLI 路径经 Claude Code 的 total_cost_usd 上报）一并累计；
        也可携带 cache_read_tokens / cache_creation_tokens（prompt cache 命中率相关）。
        """
        has_tokens = any(int(delta.get(k) or 0)
                         for k in ("prompt_tokens", "completion_tokens", "total_tokens"))
        cost = delta.get("cost_usd")
        cache_read = delta.get("cache_read_tokens")
        cache_creation = delta.get("cache_creation_tokens")
        if not has_tokens and not cost and not cache_read and not cache_creation:
            return
        if self._state is None:
            return
        state = await self._state.get_state(requirement_id, stage_id, codebase_id) or {}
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
        # prompt cache 累计 + 派生命中率。命中率 = 缓存命中读 token / 输入 token 总量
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
        await self._state._persist(requirement_id, stage_id, state, codebase_id)

    @staticmethod
    def render_run_chunk(ev: dict) -> str:
        """把 run_agent_stream 产出的事件字典渲染为控制台文本。

        - thought：返回空串（思考过程已由 run_stage 以独立事件透传前端折叠展示）；
        - usage：返回空串（token 统计仅由 run_stage 累计，不进控制台正文）；
        - content / error：原样透传正文（正文会被调用方累积进草稿）。
        """
        if ev.get("type", "content") == "thought":
            return ""
        return ev.get("text", "")
