"""forge · 阶段配置与元数据（sdlc.yaml 加载、阶段查询、阶段 id 常量）。

以 Mixin 形式提供，由 StageOrchestrator 多重继承组合；共享实例属性
（self.sdlc_config_path / self.seed / self.stages / self.stage_order）由主类 __init__ 设置。
"""

import yaml
from pathlib import Path
from typing import Dict, Any, List

# 阶段 id 常量（与 config/sdlc.yaml 的 stages[].id 对齐）
RESEARCH_STAGE_ID = "research"
BUILD_STAGE_ID = "build"
TEST_STAGE_ID = "test"

# 跨系统交互契约台账：**虚拟阶段**，不在 stages 列表里（不参与管道顺序 / 前端环节导航），
# 但作为 (需求, 阶段, 系统=None) 的共享记录落进 stage_states —— 复用既有存储与确认机制。
# 详见 stage_ledger.py。
LEDGER_STAGE_ID = "interaction_ledger"

# research 产出格式门禁在 pending 清单里使用的键（与 LEDGER_STAGE_ID 并列，但语义不同：
# 前者是「本阶段产出不合格」，后者是「台账条目未闭环」）。服务端据此返回不同的 blocked_by。
LEDGER_RESEARCH_FORMAT_KEY = "research_interaction_format"

# 章节契约（section contract）门禁在 pending 清单里使用的键：本阶段声明了 required_sections
# 却缺必备章节时，确认被拦。服务端据此返回 blocked_by="research_sections" 与逐项 guidance。
# 通用机制：任意阶段声明 required_sections 都会被校验，当前仅 research 实证启用。
RESEARCH_SECTIONS_KEY = "research_sections"

# 验收反思闭环：确认门在 pending 清单里使用的键（reflection 门禁，与 RESEARCH_SECTIONS_KEY 并列）。
# 后端把 {reflection_stale / reflection_unmet} 两种阻塞统一装进这一个键，由 server.py 的 409
# 映射按 info["blocked_by"] 区分具体阻塞类型（reflection_stale / reflection_unmet）。
REFLECTION_GATE_KEY = "reflection_gate"

# 反思闭环迭代 / 历史 / 豁免等 stage_states 扩展字段键名（与落库字段对齐，集中常量避免散串）
ITERATION_KEY = "iteration"
REFLECTION_HISTORY_KEY = "reflection_history"
REFLECTION_STALE_KEY = "reflection_stale"
REFLECTION_STALLED_KEY = "reflection_stalled"
FIX_MODE_KEY = "fix_mode"
CONFIRM_EXEMPTIONS_KEY = "confirm_exemptions"

# 缺章自愈环（第三批）：单次自愈标记。置 True 表示本阶段已执行过一次自动补章（最多 1 次），
# 再次触发自愈时由 run_stage 直接拒绝，避免无限循环。前端据此隐藏「自动补章」按钮。
SECTION_FILL_KEY = "section_fill_applied"

# reflection_policy 默认值（sdlc.yaml 每阶段可覆盖；见 StageConfigMixin.reflection_policy）
_REFLECTION_POLICY_DEFAULT = {
    "auto_fix": "on_format",   # off | on_format | always（默认 on_format）
    "max_auto_fix": 1,         # 自动修复重跑次数上限
    "gate_on_confirm": True,   # 确认门是否检查反思质量（默认 true）
}

# 验收反思的「独立裁判」配置（sdlc.yaml → sdlc.reflection_reviewer 覆盖）。
# 缺省全部为空/保守值 → 完全沿用阶段自身 provider/model（与拆分前行为一致）。
# 生产级清单要求「禁止模型自评」：把反思交给与生成不同的模型，可显著降低自恋偏差
# （self-preference bias）——同一模型倾向于认可自己刚写的内容。
_REFLECTION_REVIEWER_DEFAULT = {
    "provider": "",                # 空 = 沿用阶段自身 provider
    "model": "",                   # 空 = 沿用阶段自身 model
    "require_independent": False,  # true = 与生成同源时在运行流显式告警
    "strict_evidence": True,       # true = 每条 met=true 必须给出可定位依据
}


class StageConfigMixin:
    """sdlc.yaml 配置加载与阶段元数据查询。"""

    def _load_sdlc(self):
        with open(self.sdlc_config_path, "r", encoding="utf-8") as f:
            cfg = yaml.safe_load(f)
        sdlc = cfg.get("sdlc", {}) or {}
        self.seed = sdlc.get("seed", {"type": "requirement", "label": "原始需求"})
        self.stages = {s["id"]: s for s in sdlc.get("stages", [])}
        self.stage_order = sorted(self.stages.values(), key=lambda x: x.get("order", 0))
        # 跨系统交互契约台账配置（sdlc.yaml → sdlc.interaction_ledger）：
        # enabled / gate / source_stage / consumers / min_systems / propagate_stale
        self.ledger_config: Dict[str, Any] = sdlc.get("interaction_ledger") or {}
        # 验收反思的独立裁判配置（sdlc.yaml → sdlc.reflection_reviewer）。
        # 与默认值合并：未配置时得到「沿用阶段自身模型 + 严格证据纪律」，即拆分前行为。
        self.reflection_reviewer_config: Dict[str, Any] = {
            **_REFLECTION_REVIEWER_DEFAULT,
            **(sdlc.get("reflection_reviewer") or {}),
        }

    def get_stage(self, stage_id: str) -> dict:
        if stage_id not in self.stages:
            raise KeyError(f"未知阶段: {stage_id}")
        return self.stages[stage_id]

    # ---- 验收反思：独立裁判配置（集中在此，避免反射模块直接摸 dict）----
    def reflection_reviewer(self) -> Dict[str, Any]:
        """验收反思裁判配置（sdlc.yaml → sdlc.reflection_reviewer，已与默认值合并）。

        返回字段：provider / model（空串=沿用阶段自身）、require_independent、strict_evidence。
        """
        cfg = getattr(self, "reflection_reviewer_config", None)
        if not cfg:
            return dict(_REFLECTION_REVIEWER_DEFAULT)
        return dict(cfg)

    def reflection_strict_evidence(self) -> bool:
        """是否要求反思评审员给出「可定位依据」（默认开）。

        开启后，`met=true` 必须能在产出里定位到具体章节 / 表格行 / 条目，否则判未满足。
        这堵的是「作者自己写了『已完成』就被放行」的自评漏洞。
        """
        return bool(self.reflection_reviewer().get("strict_evidence", True))

    # ---- 跨系统交互契约台账：配置读取（集中在此，避免各模块各自读 dict）----
    def ledger_enabled(self) -> bool:
        return bool((getattr(self, "ledger_config", None) or {}).get("enabled"))

    def ledger_gate_enabled(self) -> bool:
        return bool((getattr(self, "ledger_config", None) or {}).get("gate", True))

    def ledger_source_stage(self) -> str:
        return (getattr(self, "ledger_config", None) or {}).get("source_stage") or RESEARCH_STAGE_ID

    def ledger_consumer_stages(self) -> List[str]:
        return list((getattr(self, "ledger_config", None) or {}).get("consumers") or [])

    def ledger_min_systems(self) -> int:
        return int((getattr(self, "ledger_config", None) or {}).get("min_systems", 2) or 0)

    def ledger_require_confirmed(self, stage_id: str) -> bool:
        """该阶段是否受台账门禁约束（sdlc.yaml 阶段级 `require_ledger_confirmed`）。

        规格以**阶段开关**为主：plan / design 显式 `require_ledger_confirmed: true` 才拦截。
        未写该字段的阶段回落到全局 `consumers` 列表——保证只服务于「开关加在阶段上」的
        新写法，同时不打破既有配置（consumers 里列出的阶段仍按开关处理）。
        """
        stage = self.stages.get(stage_id) or {}
        if "require_ledger_confirmed" in stage:
            return bool(stage.get("require_ledger_confirmed"))
        return stage_id in set(self.ledger_consumer_stages())

    def ledger_stale_from_stage(self) -> str:
        """契约修订传导的起始阶段（默认 plan：research 是台账来源，不该被自己的修订标脏）。"""
        return ((getattr(self, "ledger_config", None) or {}).get("stale_from_stage")
                or "plan")

    def ledger_require_research_table(self) -> bool:
        """research 确认时是否强制校验「交互专章 + 指定表头」（默认 true）。

        这是把「验收标准」变成可执行门禁的开关：多代码库需求若 research 产出里没有
        `接口/事件 | 对端系统 | 契约要点` 表格（典型失真：`数据流 | 方向 | 影响`），
        确认会被拦下。默认开启——否则验收条款只是纸面文字。单库 / 未启用台账时不生效。
        紧急情况下可在 sdlc.yaml 置 false 关闭。
        """
        cfg = getattr(self, "ledger_config", None) or {}
        return bool(cfg.get("require_research_table", True))

    # ---- 验收反思闭环：reflection_policy（sdlc.yaml 每阶段可覆盖，缺省走全局默认）----
    def reflection_policy(self, stage_id: str) -> Dict[str, Any]:
        """某阶段的反思闭环策略：阶段级 `reflection_policy` 覆盖全局默认。

        auto_fix: off | on_format | always —— 是否（及何时）自动发起「修复性重跑」；
        max_auto_fix: 自动修复重跑次数上限；
        gate_on_confirm: 确认门是否检查反思质量（unmet>0 时拦截 + 豁免逃生口）。
        """
        merged = dict(_REFLECTION_POLICY_DEFAULT)
        st = self.stages.get(stage_id) or {}
        rp = st.get("reflection_policy") or {}
        if isinstance(rp, dict):
            for k in ("auto_fix", "max_auto_fix", "gate_on_confirm"):
                if k in rp:
                    merged[k] = rp[k]
        # 归一化：auto_fix 不在白名单 → 回落 on_format；max_auto_fix 非正整数 → 1
        if merged["auto_fix"] not in ("off", "on_format", "always"):
            merged["auto_fix"] = "on_format"
        try:
            m = int(merged["max_auto_fix"])
            merged["max_auto_fix"] = m if m > 0 else 1
        except (TypeError, ValueError):
            merged["max_auto_fix"] = 1
        merged["gate_on_confirm"] = bool(merged["gate_on_confirm"])
        return merged

    def ledger_require_direction(self) -> bool:
        """契约是否必须写明「调用方 → 被调方」（默认 true）。

        方向不能按「谁做的调研」推断：支付系统调研「订单系统调用我」时，产出方是支付系统，
        但调用方是订单系统——用产出方当方向会让下游把调用方实现成服务端。
        """
        cfg = getattr(self, "ledger_config", None) or {}
        return bool(cfg.get("require_direction", True))

    def ledger_require_evidence(self) -> bool:
        """契约是否必须带真实代码依据（路径 / 接口或 DTO 类名，默认 true）。

        跨系统契约的字段必须能落到 DTO / 请求体定义或校验逻辑上；没有代码依据的条目
        不允许确认，避免「凭需求文档推测的字段」被下游当既成事实施工。
        """
        cfg = getattr(self, "ledger_config", None) or {}
        return bool(cfg.get("require_evidence", True))
