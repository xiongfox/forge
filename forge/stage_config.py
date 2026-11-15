"""forge · 阶段配置与元数据（sdlc.yaml 加载、阶段查询、阶段 id 常量）。

以 Mixin 形式提供，由 StageOrchestrator 多重继承组合；共享实例属性
（self.sdlc_config_path / self.seed / self.stages / self.stage_order）由主类 __init__ 设置。
"""

import logging
import yaml
from pathlib import Path
from typing import Dict, Any, List

logger = logging.getLogger(__name__)

# 阶段 id 常量（与 config/sdlc.yaml 的 stage_catalog[].id 对齐）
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

# 验收反思的「独立裁判」配置（sdlc.yaml → sdlc.policies.reflection_reviewer 覆盖）。
# 缺省全部为空/保守值 → 完全沿用阶段自身 provider/model（与拆分前行为一致）。
# 生产级清单要求「禁止模型自评」：把反思交给与生成不同的模型，可显著降低自恋偏差
# （self-preference bias）——同一模型倾向于认可自己刚写的内容。
_REFLECTION_REVIEWER_DEFAULT = {
    "provider": "",                # 空 = 沿用阶段自身 provider
    "model": "",                   # 空 = 沿用阶段自身 model
    # 验收方案与执行方案解耦：验收侧可独立选择执行器（self 自研 / shell 外部 CLI）。
    # 留空 = 跟随执行方案（与拆分前行为完全一致，零配置零变化）。
    "execution_mode": "",          # 空 = 沿用阶段执行的 execution_mode
    "shell_cli": "",               # 空 = 沿用阶段执行的 shell_cli（claude）
    "require_independent": False,  # true = 与生成同源时在运行流显式告警
    "strict_evidence": True,       # true = 每条 met=true 必须给出可定位依据
}

# 阶段级验收方案（sdlc.yaml 阶段定义 acceptance_llm / 需求级覆盖 reviewer_*）。
# 与执行方案（provider / model / execution_mode / shell_cli）**完全独立**：
# 执行方案决定「谁写产出」，验收方案决定「谁判产出是否达标」。
# 逐字段空值回落，故阶段只声明 model 时 provider / 执行器仍可来自更外层。
_ACCEPTANCE_LLM_DEFAULT = {
    "execution_mode": "",
    "shell_cli": "",
    "provider": "",
    "model": "",
}

# 需求级覆盖记录里「验收方案」的字段前缀（requirement_stage_overrides 同一条记录内，
# 与执行方案的 provider / model / execution_mode / shell_cli 并存，故必须带前缀区分）。
REVIEWER_OVERRIDE_KEYS = (
    "reviewer_provider", "reviewer_model",
    "reviewer_execution_mode", "reviewer_shell_cli",
)

# 验收方案来源标签（随结论落库，供前端显示「谁在用哪套方案判我」）
REVIEWER_SOURCE_LABELS = {
    "requirement": "需求定制",
    "stage": "阶段定义",
    "policy": "全局策略",
    "generator": "跟随执行方案",
}


def _inject_stage_content(stages: Dict[str, Dict[str, Any]], content_dir: Path) -> None:
    """把 config/stage_content/*.md 注入到各阶段的 prompt 正文。

    doc 阶段：<id>.prompt.md → stage.prompt；
    multi_doc 阶段：<id>.<role>.prompt.md → phase.prompt。
    文件缺失时保留阶段内联的 prompt（若有），便于增量迁移与单测不依赖文件落盘。
    """
    for sid, st in stages.items():
        if st.get("kind") == "multi_doc":
            for ph in st.get("phases", []) or []:
                p = content_dir / f"{sid}.{ph.get('role')}.prompt.md"
                if p.exists():
                    ph["prompt"] = p.read_text(encoding="utf-8")
        else:
            p = content_dir / f"{sid}.prompt.md"
            if p.exists():
                st["prompt"] = p.read_text(encoding="utf-8")


def resolve_sdlc_config(path) -> Dict[str, Any]:
    """解析 sdlc.yaml（catalog + default_workflow + policies 新布局）为运行期结构。

    返回：
      seed / stages(id->def，已注入 prompt 并推导 order / input_doc_types) /
      stage_order(按 default_workflow 顺序的 stage 列表) /
      ledger_config / reflection_reviewer_config（已与默认值合并）。

    依赖由 default_workflow 顺序唯一推导：排在后面的阶段，其 input_doc_types =
    它之前全部生效阶段——catalog 不再写死依赖，运行时也不再从第二份来源推导
    （彻底消除「目录写死」与「运行期推导」双份来源）。供 _load_sdlc 装配，
    也供测试直接取「解析后阶段」做静态不变量校验。
    """
    path = Path(path)
    with open(path, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    sdlc = cfg.get("sdlc", {}) or {}
    seed = sdlc.get("seed", {"type": "requirement", "label": "原始需求"})
    policies = sdlc.get("policies", {}) or {}
    catalog = sdlc.get("stage_catalog", []) or []
    workflow = (sdlc.get("default_workflow") or {}).get("stages", []) or []

    stages = {s["id"]: dict(s) for s in catalog}
    order_ids = list(workflow)
    extra = [sid for sid in stages if sid not in set(order_ids)]
    if extra:
        logger.warning(
            "stage_catalog 有 %d 个阶段未列入 default_workflow（不进入默认管道）：%s",
            len(extra), extra)
        order_ids = order_ids + extra
    unknown = [sid for sid in workflow if sid not in stages]
    if unknown:
        raise RuntimeError(
            f"default_workflow 引用了未知阶段（不在 stage_catalog）：{unknown}")

    # 注入提示词正文（与 sdlc.yaml 同级 config/stage_content/）
    _inject_stage_content(stages, path.parent / "stage_content")

    # 依赖由编排顺序唯一推导（catalog 不再携带 order / input_doc_types）
    for i, sid in enumerate(order_ids):
        st = stages[sid]
        st["order"] = i + 1
        st["input_doc_types"] = list(order_ids[:i])

    # 台账「来源阶段 / 契约修订传导起点」按默认工作流顺序推导，不在配置里写死
    # 内置阶段 id：首阶段沉淀契约、次阶段起才按契约做事。显式配置仍优先
    # （兼容既有部署），未配置时由这里补齐；改 default_workflow 顺序会自动跟随。
    ledger_cfg = dict(policies.get("interaction_ledger") or {})
    if order_ids and not ledger_cfg.get("source_stage"):
        ledger_cfg["source_stage"] = order_ids[0]
    if len(order_ids) > 1 and not ledger_cfg.get("stale_from_stage"):
        ledger_cfg["stale_from_stage"] = order_ids[1]

    return {
        "seed": seed,
        "stages": stages,
        "stage_order": [stages[sid] for sid in order_ids],
        "ledger_config": ledger_cfg,
        "reflection_reviewer_config": {
            **_REFLECTION_REVIEWER_DEFAULT,
            **(policies.get("reflection_reviewer") or {}),
        },
    }


class StageConfigMixin:
    """sdlc.yaml 配置加载与阶段元数据查询。"""

    def _load_sdlc(self):
        res = resolve_sdlc_config(self.sdlc_config_path)
        self.seed = res["seed"]
        self.stages = res["stages"]
        self.stage_order = res["stage_order"]
        # 跨系统交互契约台账配置（sdlc.yaml → sdlc.policies.interaction_ledger）
        self.ledger_config: Dict[str, Any] = res["ledger_config"]
        # 验收反思的独立裁判配置（sdlc.yaml → sdlc.policies.reflection_reviewer，已与默认值合并）
        self.reflection_reviewer_config: Dict[str, Any] = res["reflection_reviewer_config"]

    def get_stage(self, stage_id: str) -> dict:
        if stage_id in self.stages:
            return self.stages[stage_id]
        # 需求级自定义阶段：id 全局唯一，定义由 effective_pipeline / 启动预热
        # 注册进实例缓存，故此处无需 requirement_id 即可命中（见 stage_pipeline.py）。
        custom = (getattr(self, "_all_custom_stages", None) or {}).get(stage_id)
        if custom:
            return custom
        raise KeyError(f"未知阶段: {stage_id}")

    # ---- 验收反思：独立裁判配置（集中在此，避免反射模块直接摸 dict）----
    def reflection_reviewer(self) -> Dict[str, Any]:
        """验收反思裁判配置（sdlc.yaml → sdlc.policies.reflection_reviewer，已与默认值合并）。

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

    # ---- 阶段级验收方案（执行器 / 供应商 / 模型，与执行方案解耦）----
    def acceptance_llm(self, stage: dict) -> Dict[str, str]:
        """某阶段在 sdlc.yaml 里声明的验收方案（`acceptance_llm`）。

        归一化为与 `_ACCEPTANCE_LLM_DEFAULT` 同构的四字段字典；非法执行模式视为未声明
        （回落外层），不抛错——阶段定义是数据，坏数据不应炸掉整条流水线。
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

    # ---- 跨系统交互契约台账：配置读取（集中在此，避免各模块各自读 dict）----
    def ledger_enabled(self) -> bool:
        return bool((getattr(self, "ledger_config", None) or {}).get("enabled"))

    def ledger_gate_enabled(self) -> bool:
        return bool((getattr(self, "ledger_config", None) or {}).get("gate", True))

    def _stage_or_empty(self, stage_id: str) -> Dict[str, Any]:
        """同步取阶段定义：catalog 优先，其次实例级自定义阶段缓存；取不到返回 {}。

        策略读取函数历史上只查 self.stages，导致自定义阶段的所有阶段级策略恒为
        默认值（台账门禁被静默绕过）。统一走 get_stage 即可同时覆盖两类阶段。
        """
        try:
            return dict(self.get_stage(stage_id) or {})
        except (KeyError, AttributeError):
            return {}

    def ledger_source_stage(self) -> str:
        # 默认取默认工作流首阶段（resolve_sdlc_config 已写入 ledger_config），
        # 不再把 "research" 写死在代码里；显式配置优先。
        cfg = getattr(self, "ledger_config", None) or {}
        order = [s["id"] for s in (getattr(self, "stage_order", None) or [])]
        fallback = order[0] if order else RESEARCH_STAGE_ID
        return cfg.get("source_stage") or fallback

    def ledger_consumer_stages(self) -> List[str]:
        return list((getattr(self, "ledger_config", None) or {}).get("consumers") or [])

    def ledger_min_systems(self) -> int:
        return int((getattr(self, "ledger_config", None) or {}).get("min_systems", 2) or 0)

    def ledger_require_confirmed(self, stage_id: str, stage: Dict[str, Any] = None) -> bool:
        """该阶段是否受台账门禁约束（阶段级 `require_ledger_confirmed`）。

        规格以**阶段开关**为主：显式声明 `require_ledger_confirmed: true` 才拦截；
        未写该字段的阶段回落到全局 `consumers` 兼容白名单。

        `stage` 可传「有效管道下的阶段定义」——自定义阶段不在 self.stages 里，
        只读 catalog 会让台账门禁对其静默绕过。未传时经 get_stage() 命中实例级
        自定义阶段缓存，保证同步调用点也能读到自定义定义。
        """
        st = stage if stage is not None else self._stage_or_empty(stage_id)
        if "require_ledger_confirmed" in st:
            return bool(st.get("require_ledger_confirmed"))
        return stage_id in set(self.ledger_consumer_stages())

    def ledger_stale_from_stage(self) -> str:
        """契约修订传导的起始阶段：默认取默认工作流的次阶段（来源阶段的下一环）。"""
        cfg = getattr(self, "ledger_config", None) or {}
        order = [s["id"] for s in (getattr(self, "stage_order", None) or [])]
        fallback = order[1] if len(order) > 1 else (order[0] if order else "plan")
        return cfg.get("stale_from_stage") or fallback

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
    def reflection_policy(self, stage_id: str, stage: Dict[str, Any] = None) -> Dict[str, Any]:
        """某阶段的反思闭环策略：阶段级 `reflection_policy` 覆盖全局默认。

        auto_fix: off | on_format | always —— 是否（及何时）自动发起「修复性重跑」；
        max_auto_fix: 自动修复重跑次数上限；
        gate_on_confirm: 确认门是否检查反思质量（unmet>0 时拦截 + 豁免逃生口）。

        `stage` 传有效管道定义时优先读它；否则经 get_stage 覆盖自定义阶段缓存。
        """
        merged = dict(_REFLECTION_POLICY_DEFAULT)
        st = stage if stage is not None else self._stage_or_empty(stage_id)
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
