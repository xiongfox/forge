"""forge · research 阶段专属逻辑（薄转发层）。

## 状态：试点已迁移

实现已搬到 `forge/research_service.py::ResearchService`（组合式服务，依赖从构造函数注入）。
本 Mixin 现在只做转发，**方法名与签名一字未改**，所以：

- `stage_orchestrator` / `runners_doc` / `runners_shell` 的调用点无需改动。

这是「去 Mixin」的第一步试点：先把实现变成**可独立构造、可独立测试**的服务，再逐步把
调用方从 `self._xxx` 改成显式注入。等其余关注点也搬完，本转发层可以整块删掉。

新代码请直接依赖 `ResearchService`，不要再往这个 Mixin 里加方法。
"""

from .research_service import ResearchService


class StageResearchMixin:
    """research 阶段：扫描绑定代码库，产出代码事实清单与提示词注入（转发到 ResearchService）。

    档位判定已不在本层：M1 起交给模型基于代码事实自行判定 + R2 断言级自查核对。
    """

    def _research_service(self) -> ResearchService:
        """按当前实例装配服务。

        依赖都从 self 上取，缺哪个就回落默认：
        - `state.forge_db`：绑定读写（没有 state 时传 None，服务侧按「无绑定」处理）；
        - `_walk_feature`：仓库扫描（`StageRepoMixin` 的 staticmethod；测试可替换）；
        - `policies.realized_detection`：业务角色 / 意图信号覆盖（sdlc.yaml，
          P1-9 外置——通用层不再硬编码某业务域的角色名）。

        每次调用都现取而非缓存：`_walk_feature` 常被测试替换，缓存会让替换失效。
        """
        overrides = {}
        try:
            overrides = dict(getattr(self._config_service(), "realized_detection_config", None) or {})
        except Exception:  # noqa: BLE001 - 配置缺失回落内置默认
            overrides = {}
        return ResearchService(
            db=getattr(getattr(self, "state", None), "forge_db", None),
            walk_feature=getattr(self, "_walk_feature", None),
            core_roles=overrides.get("core_roles") or None,
            outbound_intent_markers=overrides.get("outbound_intent_markers") or None,
            inbound_role_markers=overrides.get("inbound_role_markers") or None,
        )

    async def _realized_detection(self, requirement_id: str, codebase_id: str = None):
        """扫描绑定代码库 → (lines, all_roles, any_hit)。详见 ResearchService。"""
        return await self._research_service().realized_detection(
            requirement_id, codebase_id=codebase_id)

    async def _realized_implementation(self, requirement_id: str,
                                       codebase_id: str = None) -> str:
        """「代码库已存在的实现」摘要 + 强制结论引导（research 提示词前置注入）。"""
        return await self._research_service().realized_implementation(
            requirement_id, codebase_id=codebase_id)

    # 说明（2026-11-21）：`_verdict_realized` / `_prepend_verdict_banner` 两个转发已随
    # 最小 loop 改造删除——它们的实现（正则强制改写结论）在 research_service.py 中被移除，
    # 档位判据改由 `runners_doc._run_assertion_self_check`（R2 断言自查）承接。
    # 说明（2026-11-22）：`_realized_verdict` 转发也已删除——该方法在 M1 后已无生产调用者，
    # 仅剩死方法与测试桩，整体清理。
