"""
forge · 运行后验收反思（Stage Reflection Mixin）

每个阶段运行产出草稿后、保存之前，依据本阶段「验收标准」对产出发起一次**独立的
评审 LLM 调用**（reviewer 视角），逐条判定验收标准是否满足，给出依据 / 缺失点 /
改进建议与整体结论（pass / partial / fail）。

产出两份：
  - 控制台：把结构化结论渲染为简洁 Markdown，随运行流实时展示——用户在「运行结束
    之前」即可看到「产出是否满足验收标准」的逐条判定（不计入草稿正文 full，full
    始终是纯净的阶段产出文档）；
  - 持久化：结构化结论随草稿写入阶段状态 `reflection` 字段，供看板 StageCard 常驻展示。

设计要点：
  - 反思是「检查」而非「门禁」：不影响草稿保存、不阻塞运行；即便反思 LLM 调用失败，
    也只降级为一条 notice，阶段产出照常保存（杜绝因评审调用故障丢失阶段产出）。
  - 复用 run_agent_stream（OpenAI 兼容 /chat/completions），对自研（self）与执行器
    （shell，claude_cli 经 LiteLLM）两种模式通用——反思直接用阶段自身解析出的
    provider / model 即可，无需额外配置。
  - 严格 JSON 输出 + 容错解析：模型偶尔包裹 ```json 围栏或夹带说明文字时，抽取首个
    JSON 对象；解析失败回落为 narrative（overall=unknown）并保留原文，绝不抛异常。
"""

# 2026-12-05 结构债拆分：本文件按「提示词组装 / 判定解析 / 执行落库」三段拆到
# `reflection_prompts.py` / `reflection_verdict.py` / `reflection_run.py`，
# 方法体零改写；`StageReflectionMixin` 保持类名与模块路径不变（MRO 守卫同步更新）。
# 历史引用路径（`from .stage_reflection import reflection_has_judgment` 等）经下方再导出全部保持。

import logging

from .reflection_prompts import (  # noqa: F401  历史路径再导出，勿删
    ReflectionPromptsMixin,
    _OVERALL_LABEL,
    _STRICT_EVIDENCE_DISCIPLINE,
    _extract_confirmed_section,
    _extract_pending_section,
    _extract_sections,
    _reflection_system_prompt,
)
from .reflection_run import ReflectionRunMixin
from .reflection_verdict import (  # noqa: F401  历史路径再导出，勿删
    ReflectionVerdictMixin,
    preserve_objective_unmet,
    reflection_channel_failed,
    reflection_empty_hint,
    reflection_has_judgment,
)

logger = logging.getLogger(__name__)  # noqa: F821  兼容历史引用


class StageReflectionMixin(ReflectionRunMixin, ReflectionVerdictMixin, ReflectionPromptsMixin):
    """运行后验收反思（组合入口）：三段子 Mixin 见各模块。"""
