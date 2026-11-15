"""forge · 提示词解析与 LLM / 执行模式选型。

以 Mixin 形式提供，由 StageOrchestrator 多重继承组合；依赖的共享实例属性
（self.state / self.default_provider）由主类 __init__ 设置。
"""

import logging
import re
from typing import Dict, Any, List, Optional, Tuple

from .stage_constants import SHELL_CLIS
from .stage_config import REVIEWER_SOURCE_LABELS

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
        source ∈ {'requirement'(需求级覆盖), 'default'(sdlc.yaml 默认)}。
        优先级：需求覆盖（requirement_stage_overrides.prompts[key]）> sdlc.yaml 默认。
        （旧版「全局即时覆盖 stage_prompts 表」已退役，改为管理员阶段模板，
         仅在创建需求时播种到需求覆盖层，不影响已存在需求，也不在运行时即时全局生效。）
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
        # 2) sdlc.yaml 默认：清掉该阶段的历史退化记录（覆盖被删 / 恢复默认后不应再补）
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

    async def _effective_reviewer(self, stage: dict, requirement_id: str = None,
                                  param_provider: str = None,
                                  param_model: str = None,
                                  override: Dict[str, Any] = None) -> Tuple[str, str, str, str, dict]:
        """解析**验收方案**（执行器 / 供应商 / 模型），返回 `(mode, cli, provider, model, meta)`。

        与执行方案（`_effective_llm` / `_effective_mode`）**完全解耦**：执行方案决定谁写产出，
        验收方案决定谁判产出是否达标。两者可分别选执行器与模型（例如：用本地 14B 做执行器
        写草稿、用云端大模型做验收裁判，或用自研轻量模型验收以省执行器开销）。

        优先级（逐字段回落，空值不覆盖外层）：
          需求级覆盖（reviewer_*） > 阶段定义 `acceptance_llm` > 全局 `policies.reflection_reviewer`
          > **跟随执行方案**（缺省，等价于拆分前行为 —— 零配置零变化）。

        `meta` 随反思结论落库，供前端展示「谁在判我」：
          - `mode`：independent=独立裁判 / self_review=同模型自评（沿用既有字段语义，勿改）；
          - `execution_mode` / `shell_cli`：验收侧使用的执行器；
          - `source` / `source_label`：该方案来自哪一层（需求定制 / 阶段定义 / 全局策略 / 跟随执行方案）；
          - `generator`：执行侧的完整方案，便于对照「谁写的 / 谁评的」。

        `override` 非 None 时直接使用调用方已取到的需求覆盖记录，不再查库（列表接口
        逐阶段调用时可避免 N 次 DB 往返）。传 `{}` 表示「已确认无覆盖」。
        """
        if override is not None:
            ov = override or {}
        else:
            ov = None
            if requirement_id:
                try:
                    ov = await self.state.forge_db.get_stage_override(requirement_id, stage["id"])
                except Exception:
                    ov = None
            ov = ov or {}
        stage_cfg = self.acceptance_llm(stage)
        try:
            policy = dict(self.reflection_reviewer() or {})
        except Exception:
            policy = {}

        # 执行方案（最底层兜底；也用于判定「是否同源自评」）
        gen_mode, gen_cli = await self._effective_mode(stage, requirement_id)
        gen_provider, gen_model = await self._effective_llm(
            stage, requirement_id, param_provider=param_provider, param_model=param_model)

        # 三层显式配置 + 一层兜底；逐字段取第一个非空值，实现「只配模型、其余照旧」的局部覆盖
        layers = [
            ("requirement", {
                "execution_mode": ov.get("reviewer_execution_mode"),
                "shell_cli": ov.get("reviewer_shell_cli"),
                "provider": ov.get("reviewer_provider"),
                "model": ov.get("reviewer_model"),
            }),
            ("stage", stage_cfg),
            ("policy", {
                "execution_mode": policy.get("execution_mode"),
                "shell_cli": policy.get("shell_cli"),
                "provider": policy.get("provider"),
                "model": policy.get("model"),
            }),
        ]
        fallback = {
            "execution_mode": gen_mode,
            "shell_cli": gen_cli or "",
            "provider": gen_provider or "",
            "model": gen_model or "",
        }
        resolved: Dict[str, str] = {}
        sources: Dict[str, str] = {}
        for field in ("execution_mode", "shell_cli", "provider", "model"):
            val, src = "", "generator"
            for name, layer in layers:
                v = str(layer.get(field) or "").strip()
                if v:
                    val, src = v, name
                    break
            if not val:
                val = str(fallback.get(field) or "").strip()
            resolved[field], sources[field] = val, src

        mode = resolved["execution_mode"] or "self"
        if mode not in ("self", "shell"):
            mode = "self"
        if mode == "shell":
            cli = resolved["shell_cli"] or "claude"
            if cli not in SHELL_CLIS:
                cli = "claude"
        else:
            cli = None
        provider = resolved["provider"] or self.default_provider
        model = resolved["model"]

        # 来源标签：取第一个「真的配置过」的层（按优先级），全跟随执行方案则标 generator
        source = "generator"
        for name, _layer in layers:
            if any(sources[f] == name for f in ("execution_mode", "shell_cli", "provider", "model")):
                source = name
                break

        # 独立性判定：**以模型为主**。模型相同即同源自评（哪怕换了执行器 —— 同一模型换个
        # 壳子评自己仍是自恋偏差）；模型不同即真独立。双方模型都未显式给出时才退回比较
        # (provider, 执行器) 组合。
        if model and gen_model:
            independent = model != gen_model
        else:
            independent = (provider, mode) != (gen_provider, gen_mode)
        return mode, cli, provider, model, {
            "execution_mode": mode,
            "shell_cli": cli,
            "provider": provider,
            "model": model,
            "source": source,
            "source_label": REVIEWER_SOURCE_LABELS.get(source, source),
            "independent": independent,
            "mode": "independent" if independent else "self_review",
            "generator": {
                "provider": gen_provider,
                "model": gen_model,
                "execution_mode": gen_mode,
                "shell_cli": gen_cli,
            },
        }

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
            # 生效提示词：需求覆盖 > 默认（全局即时覆盖已退役，改由阶段模板在创建需求时播种）
            custom = None
            if isinstance(req_override.get("prompts"), dict) and req_override["prompts"].get(key):
                custom = req_override["prompts"][key]
            prompts.append({
                "key": key,
                "label": label,
                "prompt": custom or default,
                "custom": bool(custom),
                "default_prompt": default,
                "source": "requirement" if custom else "default",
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
