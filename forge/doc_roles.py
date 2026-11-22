"""doc 阶段执行角色的唯一判据源。

背景：自定义阶段经 UI 创建时 roles 字段已下线（webui stageForm.ts），
落库可能为 []；内置阶段 roles 来自 sdlc.yaml。运行侧取角色与写入侧
落库收敛必须共用同一套「什么算合法角色」判定，否则会出现「配置存得下、
跑起来才炸」或「两处默认角色漂移」。

本模块无状态、无依赖，写入侧（pipeline_service）与运行侧（runners_doc）
都从这里取判据，避免服务层反向依赖执行层。
"""

from typing import Any, Dict, List, Optional, Tuple

# doc 阶段缺省执行角色。须在 config/agents.yaml 登记且有非空 system_prompt
# （由 tests/test_doc_agent_type.py::test_default_doc_role_is_registered_with_prompt 守护）。
DEFAULT_DOC_ROLE = "general_doc_writer"


def _valid_role(role) -> Optional[str]:
    """合法角色判据（唯一）：非空字符串且 strip 后有内容。"""
    if isinstance(role, str) and role.strip():
        return role.strip()
    return None


def resolve_doc_role(stage: dict) -> str:
    """运行侧：解析 doc 阶段的执行角色。

    取 roles 中第一个合法角色（内置阶段 / 历史自定义阶段行为不变）；
    roles 缺失 / None / 空列表 / 空串 / 非 list 一律回退 DEFAULT_DOC_ROLE，
    绝不让 `roles[0]` 抛 IndexError（用户表现为「list index out of range」）。
    """
    roles = (stage or {}).get("roles")
    if isinstance(roles, (list, tuple)):
        for role in roles:
            valid = _valid_role(role)
            if valid:
                return valid
    return DEFAULT_DOC_ROLE


def normalize_doc_roles(stage: dict) -> List[str]:
    """写入侧：doc 阶段落库的 roles 列表。

    有合法角色 → 保留（仅 strip + 去掉空项，不删多角色）；
    完全无合法角色 → 写入 [DEFAULT_DOC_ROLE]，让数据落库即合法，
    不再把 [] 存下去等运行时兜底。历史 [] 数据在下一次保存时被此函数修正，
    未保存的仍靠 resolve_doc_role 读时兜底，两条路径共用同一判据。
    """
    roles = (stage or {}).get("roles")
    if isinstance(roles, (list, tuple)):
        cleaned = [v for r in roles if (v := _valid_role(r))]
        if cleaned:
            return cleaned
    return [DEFAULT_DOC_ROLE]


def resolve_persona(stage: dict, agents_config: Optional[Dict[str, Any]] = None
                    ) -> Tuple[str, Optional[str]]:
    """运行侧：解析 doc 阶段最终生效的 (agent_type, system_prompt_override)。

    三级优先级（人格来源唯一判据）：
      1. 阶段 `persona_override`（自定义人格全文，存阶段定义 DB）——最高优先级；
      2. 阶段关联的内置角色（resolve_doc_role）在 agents_config 里的人格；
      3. 都取不到 → agent_type 回落 DEFAULT_DOC_ROLE、override=None，
         由 llm_client._system_prompt 用默认角色人格（灵异角色防护同上）。

    关联角色若是「幽灵角色」（未在 agents_config 登记 / 人格为空），人格取不到，
    回落默认——绝不把空人格当成功。override 一旦给出即原样透传，不 strip 内部换行
    （人格文本的格式是作者刻意写的），只判「是否非空」。
    """
    stage = stage or {}
    override = stage.get("persona_override")
    if isinstance(override, str) and override.strip():
        return resolve_doc_role(stage), override

    agent_type = resolve_doc_role(stage)
    cfg = agents_config or {}
    entry = cfg.get(agent_type)
    if isinstance(entry, dict):
        prompt = entry.get("system_prompt") or ""
        if isinstance(prompt, str) and prompt.strip():
            return agent_type, None  # 用注册表人格：不传 override，让 _system_prompt 按 agent_type 取

    # 关联角色无人格（幽灵 / dev_engineer 只有 allowed_tools）→ 回落默认角色人格
    return DEFAULT_DOC_ROLE, None
