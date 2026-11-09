"""forge · 提示词解析与 LLM / 执行模式选型。

以 Mixin 形式提供，由 StageOrchestrator 多重继承组合；依赖的共享实例属性
（self.state / self.default_provider）由主类 __init__ 设置。
"""

import logging
import re
from typing import Dict, Any, List, Optional, Tuple

from .stage_constants import SHELL_CLIS

logger = logging.getLogger(__name__)

# 系统能力注入占位符：这些占位符由运行时注入关键上下文，模板里一旦缺失，
# 对应能力就会被**静默丢弃**（典型后果：多代码库需求的跨系统契约要求、代码库现状、
# 上游已确认结论根本不会进入提示词，模型自然不产出对应章节）。
# 常用于「全局自定义提示词」是旧版模板快照的场景——yaml 后续演进对该阶段永久失效。
_SYSTEM_PLACEHOLDERS: Dict[str, str] = {
    "requirement_content": "原始需求正文",
    "codebase": "代码库现状（仓库结构 / README 摘要）",
    "multi_codebase_guidance": "多代码库调研专项指引",
    "realized": "代码库已存在实现注入",
    "interaction_ledger": "跨系统交互契约台账",
    "prior_confirmed": "上游已确认结论",
    "inputs": "上游阶段产出",
    # 「待确认事项 / 已确认事项」统一格式规范（单一事实源，正文见 stage_runners._PENDING_FORMAT_GUIDE）。
    # 自定义覆盖若缺该占位符，说明它自带一份（很可能已过期的）格式要求 → 由 _patch_missing_placeholders
    # 追加权威规范；此时两版并存，运行日志会给出退化提示，建议「恢复默认」。
    "pending_format_guide": "待确认 / 已确认事项格式规范",
}

_PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_.]*)\}")


class StagePromptsMixin:
    """阶段提示词覆盖解析、实际生效的供应商/模型/执行模式/验收/技能解析。"""

    # ---- 提示词：自定义覆盖优先，缺省回落 sdlc.yaml ----
    @staticmethod
    def _prompt_health(default: str, custom: str) -> Dict[str, Any]:
        """比对「自定义覆盖」与「默认模板」，找出被覆盖丢掉的系统注入占位符。

        只关心「默认有、覆盖没有」的占位符；用户新增内容不参与判断。
        返回空 dict 表示健康（或本就无覆盖）。
        """
        if not (custom or "").strip():
            return {}

        def _ph(t: str) -> set:
            return set(_PLACEHOLDER_RE.findall(t or ""))

        missing = sorted(_ph(default) - _ph(custom))
        sys_missing = [p for p in missing if p.split(".")[0] in _SYSTEM_PLACEHOLDERS]
        if not sys_missing:
            return {}
        names = "、".join(
            f"{p}（{_SYSTEM_PLACEHOLDERS[p.split('.')[0]]}）" for p in sys_missing
        )
        return {
            "missing_placeholders": sys_missing,
            "degraded": True,
            "warning": (
                f"当前自定义提示词缺少系统注入占位符：{names}。这些内容不会进入提示词，"
                f"相关能力（如多代码库专项指引、代码库现状、上游已确认结论）将失效。"
                f"建议「恢复默认」或把占位符补回模板。"
            ),
        }

    async def _warn_if_degraded(self, stage: dict, key: str, custom: str,
                               source_label: str, requirement_id: str = None) -> None:
        """覆盖生效但已退化（缺系统注入占位符）时记 warning，并缓存给运行期 notice 用。

        这是「旧版提示词覆盖劫持 yaml 演进」的唯一可见线索——不报错、不阻断，
        但如果不在日志与前端暴露，用户会一直以为是模板没写好。
        """
        try:
            default = await self._default_prompt(stage, key)
        except Exception:
            return
        h = self._prompt_health(default, custom)
        cache = getattr(self, "_prompt_health_cache", None)
        if not h:
            # 覆盖已修好 / 已恢复默认：清掉旧记录，避免运行期误补或误报
            if cache:
                cache.pop((stage["id"], key), None)
            return
        if cache is None:
            cache = {}
            self._prompt_health_cache = cache
        cache[(stage["id"], key)] = h
        logger.warning(
            f"阶段提示词覆盖退化（{stage['id']}/{key}，{source_label}"
            + (f"，需求 {requirement_id}" if requirement_id else "")
            + f"）：{h['warning']}"
        )

    async def _prompt_tpl(self, stage: dict, key: str, requirement_id: str = None) -> tuple:
        """取某阶段的提示词模板与其生效来源。返回 (prompt, source)。
        key：doc 类阶段为 'main'；multi_doc 类为子阶段角色名。
        source ∈ {'requirement'(需求级覆盖), 'global'(全局自定义), 'default'(sdlc.yaml 默认)}。
        优先级：需求覆盖（requirement_stage_overrides.prompts[key]）> 全局覆盖（stage_prompts 表）
        > sdlc.yaml 默认。
        """
        # 1) 需求级覆盖（每需求 × 每阶段）
        if requirement_id:
            try:
                ov = await self.state.forge_db.get_stage_override(requirement_id, stage["id"])
                if ov and isinstance(ov.get("prompts"), dict) and ov["prompts"].get(key):
                    await self._warn_if_degraded(stage, key, ov["prompts"][key], "需求级覆盖", requirement_id)
                    return ov["prompts"][key], "requirement"
            except Exception as e:
                logger.warning(f"读取需求提示词覆盖失败（用默认）: {e}")
        # 2) 全局覆盖（stage_prompts 表）
        try:
            rec = await self.state.forge_db.get_stage_prompt(stage["id"], key)
            if rec and rec.get("prompt"):
                await self._warn_if_degraded(stage, key, rec["prompt"], "全局自定义", requirement_id)
                return rec["prompt"], "global"
        except Exception as e:
            logger.warning(f"读取自定义提示词失败（用默认）: {e}")
        # 3) sdlc.yaml 默认：清掉该阶段的历史退化记录（覆盖被删 / 恢复默认后不应再补）
        cache = getattr(self, "_prompt_health_cache", None)
        if cache:
            cache.pop((stage["id"], key), None)
        if stage.get("kind") == "multi_doc":
            for ph in stage.get("phases", []):
                if ph["role"] == key:
                    return ph["prompt"], "default"
        return stage.get("prompt", ""), "default"

    @staticmethod
    def _prompt_source_label(source: str) -> str:
        return {
            "requirement": "需求级覆盖（阶段定制）",
            "global": "全局自定义（阶段提示词维护）",
            "default": "sdlc.yaml 默认模板",
        }.get(source, source)

    # ---- 每需求 × 每阶段 覆盖层生效值 ----
    async def _effective_llm(self, stage: dict, requirement_id: str = None,
                             param_provider: str = None, param_model: str = None):
        """解析某阶段实际使用的供应商 / 模型。
        优先级：调用参数 > 需求覆盖 > 阶段 sdlc.yaml 配置 > 全局默认供应商。"""
        provider = param_provider
        model = param_model
        ov = None
        if requirement_id:
            try:
                ov = await self.state.forge_db.get_stage_override(requirement_id, stage["id"])
            except Exception:
                ov = None
        if not provider:
            provider = (ov or {}).get("provider") or stage.get("provider") or self.default_provider
        if not model:
            # 模型仅在显式指定或需求/阶段覆盖中提供时生效；否则交给供应商默认模型
            model = (ov or {}).get("model") or stage.get("model")
        return provider, model

    async def _effective_mode(self, stage: dict, requirement_id: str = None,
                              param_mode: str = None, param_shell_cli: str = None):
        """解析某阶段实际使用的执行模式与执行器 CLI。

        执行模式 execution_mode：
          - self  自研：forge 自带 LLM 调用器（OpenAI 兼容，统一经 LiteLLM 代理）
          - shell 执行器：借用外部 CLI（Claude Code）的执行能力

        优先级：调用参数 > 需求覆盖（requirement_stage_overrides）> 阶段 sdlc.yaml 配置
                > 默认（kind=claude_code 默认 shell+claude；其余默认 self）。

        执行器 CLI shell_cli（仅 shell 模式有意义）：claude（默认）。
        兼容旧逻辑：kind=claude_code 但阶段未显式写 execution_mode 时，视为 shell+claude。
        """
        # 需求覆盖优先
        ov = None
        if requirement_id:
            try:
                ov = await self.state.forge_db.get_stage_override(requirement_id, stage["id"])
            except Exception:
                ov = None
        ov_mode = (ov or {}).get("execution_mode")
        ov_cli = (ov or {}).get("shell_cli")

        stage_mode = stage.get("execution_mode")
        stage_cli = stage.get("shell_cli")
        # 旧兼容：claude_code 阶段默认「执行器 · claude」
        if not stage_mode:
            if stage.get("kind") == "claude_code":
                stage_mode = "shell"
            else:
                stage_mode = "self"
        if not stage_cli:
            stage_cli = "claude" if stage_mode == "shell" else None

        mode = param_mode or ov_mode or stage_mode
        if mode not in ("self", "shell"):
            mode = "self"
        # 执行器 CLI：仅 shell 模式生效
        if mode == "shell":
            cli = param_shell_cli or ov_cli or stage_cli or "claude"
            if cli not in SHELL_CLIS:
                cli = "claude"
        else:
            cli = None
        return mode, cli

    async def _effective_acceptance(self, stage: dict, requirement_id: str = None) -> List[str]:
        """某阶段实际生效的验收标准：需求覆盖优先，否则 sdlc.yaml 默认。"""
        if requirement_id:
            try:
                ov = await self.state.forge_db.get_stage_override(requirement_id, stage["id"])
                if ov and ov.get("acceptance") is not None:
                    return list(ov["acceptance"])
            except Exception:
                pass
        return list(stage.get("acceptance", []))

    async def _effective_skills(self, stage: dict, requirement_id: str = None) -> List[str]:
        """某阶段实际生效的技能列表：需求覆盖（override.skills）优先，否则 sdlc.yaml 默认。

        覆盖值可为 []（表示该需求下不使用任何技能），因此用 `is not None` 判定而非真值判定。
        """
        if requirement_id:
            try:
                ov = await self.state.forge_db.get_stage_override(requirement_id, stage["id"])
                if ov and ov.get("skills") is not None:
                    return list(ov["skills"])
            except Exception:
                pass
        return list(stage.get("skills", []))

    async def get_stage_prompts(self, stage_id: str, requirement_id: str = None) -> Dict[str, object]:
        """给看板的提示词维护接口：默认模板 + 自定义状态。
        requirement_id 传入时，会以「需求覆盖」优先展示并标记 custom。"""
        stage = self.get_stage(stage_id)
        kind = stage.get("kind", "doc")
        if kind == "multi_doc":
            # key 用子阶段角色名（提示词覆盖的存储键）；展示名优先用 phase.label（如「静态审查」）
            keys = [(ph["role"], f"子阶段 · {ph.get('label') or ph['role']}") for ph in stage.get("phases", [])]
        else:
            keys = [("main", "主提示词")]

        # 需求覆盖（整体一条记录）
        req_override: Dict[str, Any] = {}
        if requirement_id:
            try:
                req_override = await self.state.forge_db.get_stage_override(requirement_id, stage_id) or {}
            except Exception:
                req_override = {}

        prompts = []
        for key, label in keys:
            default = await self._default_prompt(stage, key)
            # 生效提示词：需求覆盖 > 全局覆盖 > 默认
            custom = None
            if isinstance(req_override.get("prompts"), dict) and req_override["prompts"].get(key):
                custom = req_override["prompts"][key]
            else:
                try:
                    rec = await self.state.forge_db.get_stage_prompt(stage_id, key)
                    custom = (rec or {}).get("prompt")
                except Exception:
                    pass
            prompts.append({
                "key": key,
                "label": label,
                "prompt": custom or default,
                "custom": bool(custom),
                "default_prompt": default,
                "source": "requirement" if (isinstance(req_override.get("prompts"), dict) and req_override["prompts"].get(key))
                          else ("global" if custom else "default"),
                # 覆盖健康度：缺系统注入占位符时返回 degraded + warning，前端据此提示「建议恢复默认」
                "health": self._prompt_health(default, custom or ""),
            })

        return {
            "stage": stage_id,
            "name": stage.get("name"),
            "kind": kind,
            "roles": stage.get("roles", []),
            "skills": stage.get("skills", []),
            "prompts": prompts,
        }

    async def _default_prompt(self, stage: dict, key: str) -> str:
        if stage.get("kind") == "multi_doc":
            for ph in stage.get("phases", []):
                if ph["role"] == key:
                    return ph["prompt"]
            return ""
        return stage.get("prompt", "")
