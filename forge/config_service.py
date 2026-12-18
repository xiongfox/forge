"""sdlc.yaml 配置装载与阶段级策略判定（组合式服务）。

**为什么从 Mixin 里搬出来**：这 18 个方法是「所有阶段级判定的唯一口径」——
台账模式、反思策略、验收方案、章节契约都从这里读。此前它们靠
`getattr(self, "ledger_config", None)` 直接摸编排器实例属性，导致：

- 判据分散在 6 个模块里各自 `getattr`，换个字段名不会报错、只会静默回落默认值；
- 无法在不构造编排器（要拉起 LLMClient / ForgeDB / sdlc.yaml）的前提下测这条口径。

现在依赖只有两个，都从构造函数进：`config_path` 与「自定义阶段取数器」。
`stage_config.py` 保留同名方法做转发，调用点一字未改。

口径提醒：`ledger_mode()` 是台账参与模式的**唯一**判定点，提示词注入 / 确认门禁 /
契约修订传导都只读它。不要在别处再判一套（否则会出现「界面上关了、提示词还在注入」）。
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .stage_config import (
    CODE_CITE_MODES,
    FACTS_MODE_CONSUME,
    FACTS_MODE_OFF,
    FACTS_MODES,
    LEDGER_MODES,
    LEDGER_MODE_CONSUME,
    LEDGER_MODE_OFF,
    LEDGER_MODE_REQUIRE,
    RESEARCH_STAGE_ID,
    _ACCEPTANCE_LLM_DEFAULT,
    _CODE_FACTS_POLICY_DEFAULT,
    _REFLECTION_POLICY_DEFAULT,
    _REFLECTION_REVIEWER_DEFAULT,
    resolve_sdlc_config,
)

logger = logging.getLogger(__name__)


class ConfigService:
    """sdlc.yaml 的装载结果 + 阶段元数据查询。

    `custom_stages` 是一个无参取数器（返回 `{stage_id: 定义}`），由调用方注入——
    自定义阶段定义存在实例级缓存里（`ConfigCache.custom_stages`），配置服务不自己
    持有它，否则「管道注册了自定义阶段、get_stage 却不认识」这类漂移会再次出现。
    """

    def __init__(self, config_path, custom_stages: Optional[Callable[[], Dict[str, Any]]] = None):
        self._path = Path(config_path)
        self._custom_stages = custom_stages or (lambda: {})
        # reload() 会填这六项；先声明以便类型/属性存在性可枚举
        self.seed: Dict[str, Any] = {}
        self.stages: Dict[str, Dict[str, Any]] = {}
        self.stage_order: List[Dict[str, Any]] = []
        self.ledger_config: Dict[str, Any] = {}
        self.facts_config: Dict[str, Any] = dict(_CODE_FACTS_POLICY_DEFAULT)
        self.reflection_reviewer_config: Dict[str, Any] = dict(_REFLECTION_REVIEWER_DEFAULT)
        # research「已实现判定」的业务角色 / 意图信号覆盖（空 = 用 research_service 内置默认）
        self.realized_detection_config: Dict[str, Any] = {}
        self.reload()

    # ---------------- 装载 ----------------
    def reload(self) -> "ConfigService":
        res = resolve_sdlc_config(self._path)
        self.seed = res["seed"]
        self.stages = res["stages"]
        self.stage_order = res["stage_order"]
        self.ledger_config = res["ledger_config"]
        self.facts_config = res["facts_config"]
        self.reflection_reviewer_config = res["reflection_reviewer_config"]
        self.realized_detection_config = res["realized_detection_config"]
        return self

    @property
    def path(self) -> Path:
        return self._path

    # ---------------- 阶段查询 ----------------
    def get_stage(self, stage_id: str) -> dict:
        if stage_id in self.stages:
            return self.stages[stage_id]
        # 需求级自定义阶段：id 全局唯一，定义由 effective_pipeline / 启动预热
        # 注册进实例缓存，故此处无需 requirement_id 即可命中（见 pipeline_service）。
        custom = (self._custom_stages() or {}).get(stage_id)
        if custom:
            return custom
        raise KeyError(f"未知阶段: {stage_id}")

    def stage_or_empty(self, stage_id: str) -> Dict[str, Any]:
        """同步取阶段定义：catalog 优先，其次实例级自定义阶段缓存；取不到返回 {}。

        策略读取函数历史上只查 catalog，导致自定义阶段的所有阶段级策略恒为默认值
        （台账门禁被静默绕过）。统一走 get_stage 即可同时覆盖两类阶段。
        """
        try:
            return dict(self.get_stage(stage_id) or {})
        except (KeyError, AttributeError):
            return {}

    # ---------------- 验收反思：独立裁判配置 ----------------
    def reflection_reviewer(self) -> Dict[str, Any]:
        """验收反思裁判配置（已与默认值合并）。

        返回字段：provider / model（空串 = 沿用阶段自身）、execution_mode / shell_cli、
        require_independent、strict_evidence。
        """
        cfg = getattr(self, "reflection_reviewer_config", None)
        if not cfg:
            return dict(_REFLECTION_REVIEWER_DEFAULT)
        return dict(cfg)

    def reflection_strict_evidence(self) -> bool:
        """是否要求反思评审员给出「可定位依据」（默认开）。

        开启后 `met=true` 必须能在产出里定位到具体章节 / 表格行 / 条目，否则判未满足。
        这堵的是「作者自己写了『已完成』就被放行」的自评漏洞。
        """
        return bool(self.reflection_reviewer().get("strict_evidence", True))

    def acceptance_llm(self, stage: dict) -> Dict[str, str]:
        """某阶段声明的验收方案（`acceptance_llm`），归一化为四字段字典。

        非法执行模式视为未声明（回落外层），不抛错——阶段定义是数据，
        坏数据不应炸掉整条流水线。
        """
        raw = (stage or {}).get("acceptance_llm")
        cfg = dict(_ACCEPTANCE_LLM_DEFAULT)
        if not isinstance(raw, dict):
            return cfg
        mode = str(raw.get("execution_mode") or "").strip().lower()
        cfg["execution_mode"] = mode if mode in ("self", "shell") else ""
        cfg["shell_cli"] = str(raw.get("shell_cli") or "").strip()
        cfg["provider"] = str(raw.get("provider") or "").strip()
        cfg["model"] = str(raw.get("model") or "").strip()
        return cfg

    # ---------------- 跨系统交互契约台账：全局策略 ----------------
    def ledger_enabled(self) -> bool:
        return bool((getattr(self, "ledger_config", None) or {}).get("enabled"))

    def ledger_gate_enabled(self) -> bool:
        return bool((getattr(self, "ledger_config", None) or {}).get("gate", True))

    def ledger_source_stage(self) -> str:
        # 默认取默认工作流首阶段（resolve_sdlc_config 已写入 ledger_config），
        # 不在代码里写死 "research"；显式配置优先。
        cfg = getattr(self, "ledger_config", None) or {}
        order = [s["id"] for s in (getattr(self, "stage_order", None) or [])]
        fallback = order[0] if order else RESEARCH_STAGE_ID
        return cfg.get("source_stage") or fallback

    def ledger_consumer_stages(self) -> List[str]:
        return list((getattr(self, "ledger_config", None) or {}).get("consumers") or [])

    def ledger_min_systems(self) -> int:
        return int((getattr(self, "ledger_config", None) or {}).get("min_systems", 2) or 0)

    def ledger_stale_from_stage(self) -> str:
        """契约修订传导的起始阶段：默认取默认工作流的次阶段（来源阶段的下一环）。"""
        cfg = getattr(self, "ledger_config", None) or {}
        order = [s["id"] for s in (getattr(self, "stage_order", None) or [])]
        fallback = order[1] if len(order) > 1 else (order[0] if order else "plan")
        return cfg.get("stale_from_stage") or fallback

    def ledger_require_research_table(self) -> bool:
        """research 确认时是否强制校验「交互专章 + 指定表头」（默认 true）。"""
        cfg = getattr(self, "ledger_config", None) or {}
        return bool(cfg.get("require_research_table", True))

    def ledger_require_direction(self) -> bool:
        """契约是否必须写明「调用方 → 被调方」（默认 true）。

        方向不能按「谁做的调研」推断：支付系统调研「订单系统调用我」时，产出方是支付系统，
        但调用方是订单系统——用产出方当方向会让下游把调用方实现成服务端。
        """
        cfg = getattr(self, "ledger_config", None) or {}
        return bool(cfg.get("require_direction", True))

    def ledger_require_evidence(self) -> bool:
        """契约是否必须带真实代码依据（路径 / 接口或 DTO 类名，默认 true）。"""
        cfg = getattr(self, "ledger_config", None) or {}
        return bool(cfg.get("require_evidence", True))

    # ---------------- 跨系统交互契约台账：阶段级模式 ----------------
    def ledger_require_confirmed(self, stage_id: str, stage: Dict[str, Any] = None) -> bool:
        """该阶段是否受台账门禁约束（等价于 `ledger_mode(...) == "require"`）。"""
        return self.ledger_mode(stage_id, stage) == LEDGER_MODE_REQUIRE

    def ledger_mode(self, stage_id: str, stage: Dict[str, Any] = None) -> str:
        """该阶段参与跨系统契约台账的模式（off / consume / require）。

        **单一判定口径**：提示词注入、确认门禁、契约修订传导都只读这里。

        优先级：
          1) 全局 `interaction_ledger.enabled=false` → 恒 off；
          2) 阶段 / 覆盖层显式 `ledger_mode`（合法值才算）；
          3) 旧字段 `require_ledger_confirmed`（true→require / false→consume）；
          4) 全局 `consumers` 白名单命中 → require；
          5) 其它 → consume（注入但不拦）。
        """
        if not self.ledger_enabled():
            return LEDGER_MODE_OFF
        st = stage if stage is not None else self.stage_or_empty(stage_id)
        raw = str(st.get("ledger_mode") or "").strip().lower()
        if raw in LEDGER_MODES:
            return raw
        if "require_ledger_confirmed" in st:
            return (LEDGER_MODE_REQUIRE if st.get("require_ledger_confirmed")
                    else LEDGER_MODE_CONSUME)
        if stage_id in set(self.ledger_consumer_stages()):
            return LEDGER_MODE_REQUIRE
        return LEDGER_MODE_CONSUME

    # ---------------- 代码事实清单：全局策略与阶段级模式 ----------------
    # 口径提醒（与 `ledger_mode` 同等地位）：**清单不受台账开关与多库判定影响**。
    # 单库需求是常态，而杜撰引用在单库里同样发生；把 facts 挂在 `ledger_enabled` 或
    # `is_multi_codebase` 上，等于让绝大多数需求继续裸奔。
    def facts_config_of(self) -> Dict[str, Any]:
        cfg = getattr(self, "facts_config", None)
        return dict(cfg) if isinstance(cfg, dict) else dict(_CODE_FACTS_POLICY_DEFAULT)

    def facts_enabled(self) -> bool:
        return bool(self.facts_config_of().get("enabled", True))

    def facts_strict_enabled(self) -> bool:
        """全局是否允许引用判定（`gate`）：关掉时 strict 阶段也退化为只注入。

        判定与物化解耦的用意：清单缺料（仓库未 clone / 超文件数上限）时，注入本身
        仍是净收益，而判定会大量落到「无法判定」——先留一个不改代码就能收口的开关。
        """
        return self.facts_enabled() and bool(self.facts_config_of().get("gate", False))

    def facts_source_stages(self) -> List[str]:
        """事实来源阶段（读它们的产出抽引用）；缺省由默认工作流首阶段推导。"""
        cfg = self.facts_config_of()
        stages = [str(s) for s in (cfg.get("source_stages") or []) if s]
        if stages:
            return stages
        order = [s["id"] for s in (getattr(self, "stage_order", None) or [])]
        return [order[0]] if order else [RESEARCH_STAGE_ID]

    def facts_policy_value(self, key: str, default: Any = None) -> Any:
        """策略原值读取（数值项在此归一，坏配置回落默认而不是抛错——配置是数据）。"""
        cfg = self.facts_config_of()
        if key not in cfg or cfg[key] is None:
            return default
        return cfg[key]

    def facts_int(self, key: str, default: int, minimum: int = 0) -> int:
        try:
            n = int(self.facts_policy_value(key, default))
        except (TypeError, ValueError):
            return default
        return n if n >= minimum else default

    def facts_mode(self, stage_id: str, stage: Dict[str, Any] = None) -> str:
        """该阶段参与代码事实清单的模式（off / consume / strict）。

        **单一判定口径**：投影注入、引用门禁、失效重算都只读这里。
        优先级与 `ledger_mode` 同构：
          1) 全局 `code_facts.enabled=false` → 恒 off；
          2) 阶段 / 需求级覆盖里显式 `facts_mode`（合法值才算）；
          3) 全局 `stage_modes` 命中；
          4) 其它 → consume（注入但不拦）。
        """
        if not self.facts_enabled():
            return FACTS_MODE_OFF
        st = stage if stage is not None else self.stage_or_empty(stage_id)
        raw = str((st or {}).get("facts_mode") or "").strip().lower()
        if raw in FACTS_MODES:
            return raw
        mode = str((self.facts_config_of().get("stage_modes") or {}).get(stage_id) or "").strip()
        if mode in FACTS_MODES:
            return mode
        return FACTS_MODE_CONSUME

    def facts_granularity(self, stage_id: str, stage: Dict[str, Any] = None) -> str:
        """判定粒度：`symbol`（引用的类/方法都要核到）| `concept`（只校文件路径存在）。

        规划与设计阶段的区别不在阶段 id，而在**该阶段的产出该以什么粒度引用代码**：
        plan 写「订单侧调用支付预扣接口」是概念，design 写 `PayFeignClient.deduct()` 是符号。
        所以粒度是阶段属性，由配置声明，绝不在代码里按 `stage_id == "plan"` 硬编码。
        """
        st = stage if stage is not None else self.stage_or_empty(stage_id)
        raw = str((st or {}).get("facts_granularity") or "").strip().lower()
        if raw in ("symbol", "concept"):
            return raw
        return str(self.facts_policy_value("granularity", "symbol") or "symbol").lower()

    def code_cite_mode(self, stage_id: str, stage: Dict[str, Any] = None) -> str:
        """该阶段「引用形态不合格」的拦截强度：`enforce` / `observe` / `off`。

        与 `facts_mode` 正交且判据唯一：
          1) 阶段 / 需求级覆盖里显式 `cite_mode`（合法值才算）；
          2) 全局 `code_facts.cite_stage_modes` 命中；
          3) 全局 `code_facts.cite_mode`（缺省 enforce：任何阶段的产出只要引用了代码，
             就必须能定位到 文件 / 相对路径 / 行号）。
        不做「按阶段 id 硬编码」——build / test 要不要拦是部署口径，由配置说。
        """
        st = stage if stage is not None else self.stage_or_empty(stage_id)
        raw = str((st or {}).get("cite_mode") or "").strip().lower()
        if raw in CODE_CITE_MODES:
            return raw
        mode = str((self.facts_config_of().get("cite_stage_modes") or {})
                   .get(stage_id) or "").strip().lower()
        if mode in CODE_CITE_MODES:
            return mode
        fallback = str(self.facts_policy_value("cite_mode", "enforce") or "enforce").lower()
        return fallback if fallback in CODE_CITE_MODES else "enforce"

    # ---------------- 验收反思闭环：reflection_policy ----------------
    def reflection_policy(self, stage_id: str, stage: Dict[str, Any] = None) -> Dict[str, Any]:
        """某阶段的反思闭环策略：阶段级 `reflection_policy` 覆盖全局默认。

        auto_fix: off | on_format | always；max_auto_fix: 重跑上限；
        gate_on_confirm: 确认门是否检查反思质量。
        """
        merged = dict(_REFLECTION_POLICY_DEFAULT)
        st = stage if stage is not None else self.stage_or_empty(stage_id)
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
