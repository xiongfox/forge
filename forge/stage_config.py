"""forge · 阶段配置与元数据（sdlc.yaml 加载、阶段查询、阶段 id 常量）。

以 Mixin 形式提供，由 StageOrchestrator 多重继承组合；共享实例属性
（self.sdlc_config_path / self.seed / self.stages / self.stage_order）由主类 __init__ 设置。
"""

import logging
import yaml
from pathlib import Path
from typing import Dict, Any, List

from .stage_context import StageContextMixin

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
# 通用机制：任意阶段声明 required_sections 都会被校验，当前 research（3 条）与
# plan（现状分析含 Mermaid / 规模评估 2 条）实证启用。
RESEARCH_SECTIONS_KEY = "research_sections"

# 台账**未定稿**门禁（时序闸门）在 pending 清单里使用的键：还有绑定系统没完成来源阶段
# （默认 research）确认时，台账只有单侧依据，不允许下游阶段确认。与 LEDGER_STAGE_ID 严格分开：
#   - ledger_provisional：动作是「去把那几个系统调研完」，条目本身没问题；
#   - interaction_ledger：动作是「去台账逐条确认」，调研已齐备。
# 混成一个 key 会让用户在不可能判断对错的时刻被要求裁决单侧编造的契约。
LEDGER_PROVISIONAL_KEY = "ledger_provisional"

# Build 后契约回归核验门禁在 pending 清单里使用的键：确认会改码的阶段时，把台账条目的
# 「确认时快照」与「当前代码事实」重算一遍，**承诺失效**（确认时核到、构建后核不到）即拦。
# 与 LEDGER_STAGE_ID 的区别：
#   - interaction_ledger：确认**下游阶段**前，台账条目本身还没闭环；
#   - contract_regression：台账早已闭环，是**实现**把已闭环的承诺弄丢了。
# 前者动作是「去台账确认」，后者动作是「把实现补回去 / 修订契约」，不能共用文案。
CONTRACT_REGRESSION_KEY = "contract_regression"

# Build 变更一致性门禁在 pending 清单里使用的键：确认会改码的阶段时，若执行器声称完成、
# 但 git 工作区检测到**零变更**（checked=true 且 added/modified/deleted 全空），说明
# 「声称已完成」与「磁盘真实状态」矛盾——最贵的一类假成功（执行器跑完却没产出任何代码改动）。
# 这是确定性事实（git status --porcelain），**不可豁免**：零变更就是零变更，不存在
# 「带责放行」的判断空间。与 contract_regression 的区别：
#   - contract_regression：改了码，但把已闭环的契约弄丢了（内容问题）；
#   - build_change：根本没改码，却声称完成（存在性问题）。
# 前者动作「补实现/修订契约」，后者动作「重跑构建」，不能共用文案。
BUILD_CHANGE_KEY = "build_change"

# 结论值门禁在 pending 清单里使用的键：章节契约只校「有没有这一章」，这里读
# 「这一章写了什么值」——评审结论写「不通过」、执行通过率低于阈值时拦确认。
# 判据唯一源 `stage_verdict.evaluate_verdict`（策略来自阶段定义的 verdict_policy）。
# 允许带责放行（accept_verdict + 理由），留痕写入 stage_states 的 VERDICT_ACK_KEY。
VERDICT_GATE_KEY = "stage_verdict"
VERDICT_ACK_KEY = "verdict_ack"

# ---------------------------------------------------------------------------
# 代码事实清单（需求级派生产物，虚拟阶段 `code_facts`）
# ---------------------------------------------------------------------------
# 与台账同为「不在 stages 列表里的虚拟阶段」，但语义正交：台账是**跨系统约定**（需人工
# 闭环、有文档确认面），事实清单是**单系统代码现状**（系统自己核得出，无人工确认面）。
# 详见 forge/facts/。
FACTS_STAGE_ID = "code_facts"

# 阶段产出「代码引用完整性」门禁在 pending 清单里使用的键：产出正文引用了仓库里核不到、
# 且上游事实清单里也没有的代码标识时拦确认。与 LEDGER_RESEARCH_FORMAT_KEY / VERDICT_GATE_KEY
# 并列但判据不同：
#   - research_interaction_format：只校来源阶段交互专章的**格式与证据**；
#   - code_fact_alignment：校 plan / design / build / review / test **正文里的代码引用**；
#   前者是「台账原料合不合格」，后者是「下游有没有拿既有代码的名号编造」。
DOC_REFERENCE_KEY = "code_fact_alignment"
# 带责放行留痕键（用户读过差异清单仍决定放行时写入，与 verdict_ack 同构）
DOC_REFERENCE_ACK_KEY = "code_facts_ack"
# 运行期注入水位线：本次产出**确实拿到过**清单时，由运行链路写入阶段状态
# （`{"sig": 清单签名, "at": 时间, "chars": 投影长度}`）。确认门用它做**存量豁免**：
# 没有这个标记的产出，是模型在「没有真引用可抄」的条件下写的，判它臆造等于事后追责。
FACTS_STAMP_KEY = "facts_stamp"

# 事实清单的**阶段级参与模式**（与台账的 ledger_mode 独立：一个阶段可以「对齐契约」但
# 「不背引用门禁」——契约是跨系统的事，引用是本系统代码的事，两件事没有蕴含关系）。
#   off     不注入、不判定；
#   consume 只注入：把已核验事实清单投影进提示词（给模型可抄的真引用），不拦确认；
#   strict  注入 + 判定：产出里出现「清单外且仓库核不到」的代码引用即拦确认。
# 默认 consume：先把「有真引用可抄」这一步的收益拿到手，判定口径经实证后再逐阶段收紧。
FACTS_MODE_OFF = "off"
FACTS_MODE_CONSUME = "consume"
FACTS_MODE_STRICT = "strict"
FACTS_MODES = (FACTS_MODE_OFF, FACTS_MODE_CONSUME, FACTS_MODE_STRICT)
FACTS_MODE_LABELS = {
    FACTS_MODE_OFF: "不注入",
    FACTS_MODE_CONSUME: "只注入",
    FACTS_MODE_STRICT: "注入并核验引用",
}

# 代码事实清单策略（sdlc.yaml → sdlc.policies.code_facts 覆盖）。
# 注意与 ledger_config 的关系：清单**不受** `interaction_ledger.enabled` 与
# `is_multi_codebase` 影响——单库需求才是常态，杜撰引用在单库里同样发生。
_CODE_FACTS_POLICY_DEFAULT = {
    "enabled": True,            # 物化 + 注入总开关（关闭时投影恒为空串）
    "source_stages": [],        # 事实来源阶段；空 = 由 default_workflow 顺序推导首阶段
    "stage_modes": {},          # {stage_id: off|consume|strict}，与阶段定义里的 facts_mode 合并
    "granularity": "symbol",    # symbol（引用类/方法须核到）| concept（只校文件路径存在性）
    "min_facts": 1,             # 清单条目少于该值时**不判定**（空清单不足以证明产出在编造）
    "max_flag": 12,             # 单轮最多回指几条臆造引用（防止反馈块本身撑爆提示词）
    "max_facts": 120,           # 清单条目上限
    "budget_chars": 6000,       # 模型窗口未声明 context_limit 时的投影预算（字符）
    "budget_ratio": 0.35,       # 有窗口上限时占「代码库现状」预算的比例（与其余注入项分摊）
    "inject_new": True,         # 是否投影 ④ 层「声明为新增」的目标路径
    # ---- 引用完整性（`facts/cites.py`）：与上面的「真伪判定」正交 ----
    # `cite_mode` 管「引用形态不合格时拦不拦」，与 `stage_modes`（注入 / 判假）分开：
    # 注入错了只是提示词长一点，拦错了会让整条需求确认不了，两者代价不同量级。
    "cite_mode": "enforce",     # enforce=拦 | observe=只记入度量 | off=完全不做
    "cite_stage_modes": {},     # {stage_id: enforce|observe|off} 阶段级覆盖
    "require_path": True,       # 引用须给仓库内相对路径（只写文件名 / 类名不合格）
    "require_line": True,       # 引用须带行号
    "cite_fences": True,        # 代码围栏须标出处且首行与文件该行对得上
    "fence_slack": 20,          # 行号漂移容差（±N 行内找到同一段代码 → 报「偏移」并给出真行号）
}

# 引用完整性拦截强度（唯一取值集合，配置里的非法值一律按未声明处理）
CODE_CITE_MODES = ("enforce", "observe", "off")

# 跨系统契约台账的**阶段级参与模式**（流程编排里可改，需求级覆盖 > 阶段定义 > 默认）。
#   off     不参与：不向提示词注入投影、不做台账门禁、不被契约修订标脏；
#   consume 只读对齐：把已确认契约投影进本阶段提示词，但未闭环不拦运行 / 确认；
#   require 强制对齐：投影 + 未闭环（含未定稿）拦截，确认这类阶段前必须先把台账收干净。
# 不是所有阶段都该背契约：build / review / test 往往是「按已有契约执行 / 复核」，
# 用 require 会把它们卡在台账面板上；反过来「自研阶段没有任何契约约束」也不对，
# 因此默认 consume（与引入本字段之前的行为一致：注入但不拦）。
LEDGER_MODE_OFF = "off"
LEDGER_MODE_CONSUME = "consume"
LEDGER_MODE_REQUIRE = "require"
LEDGER_MODES = (LEDGER_MODE_OFF, LEDGER_MODE_CONSUME, LEDGER_MODE_REQUIRE)
LEDGER_MODE_LABELS = {
    LEDGER_MODE_OFF: "不涉及",
    LEDGER_MODE_CONSUME: "只读对齐",
    LEDGER_MODE_REQUIRE: "强制对齐",
}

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

# 人工逐项确认过的条目文案（`- [x] ...` 主项文本，追加去重）。**唯一写入点**是
# `confirm_pending_item`（用户在卡片上逐条点确认）。反思评审员据此区分「人工确认」
# 与「模型自己写的 [x]」——后者不得作为验收达标的正向证据，否则作者可以给自己判卷。
# 阶段级整份确认不写入本键：那是整篇接受，与「逐条拍板某条决策」不是同一件事。
HUMAN_CONFIRMED_ITEMS_KEY = "human_confirmed_items"

# 缺章自愈环（第三批）：单次自愈标记。置 True 表示本阶段已执行过一次自动补章（最多 1 次），
# 再次触发自愈时由 run_stage 直接拒绝，避免无限循环。前端据此隐藏「自动补章」按钮。
SECTION_FILL_KEY = "section_fill_applied"

# 确认门驳回反馈闭环：确认被人工确认门（结构类门禁）拦下时，把驳回意见落在本键；
# 下次 run_stage 读取并注入提示词（模型定向修复既有产出），新草稿落库后清除。
# 只存「改产出能解决」的自阶段门禁（章节契约 / 交互格式 / 结论值）；上游待确认类
# 阻塞不落——重跑本阶段解不了它，注入只会误导模型。
GATE_FEEDBACK_KEY = "gate_feedback"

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
      ledger_config / facts_config / reflection_reviewer_config（均已与默认值合并）。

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

    # 代码事实清单：来源阶段同样按默认工作流顺序推导（首阶段的产出是唯一带「已核验代码
    # 证据」的产物）；`stage_modes` 逐个归一化，非法值按未声明处理（回落默认 consume），
    # 不让一个手滑的 yaml 值把某阶段变成「完全不注入」。
    facts_cfg = dict(_CODE_FACTS_POLICY_DEFAULT)
    raw_cfg = policies.get("code_facts") or {}
    if isinstance(raw_cfg, dict):
        for k in ("enabled", "granularity", "min_facts", "max_flag", "max_facts",
                  "budget_chars", "budget_ratio", "inject_new", "gate",
                  "cite_mode", "require_path", "require_line", "cite_fences",
                  "fence_slack"):
            if k in raw_cfg:
                facts_cfg[k] = raw_cfg[k]
        modes = {}
        for sid, mode in (raw_cfg.get("stage_modes") or {}).items():
            v = str(mode or "").strip().lower()
            if v in FACTS_MODES:
                modes[str(sid)] = v
        facts_cfg["stage_modes"] = modes
        cite_modes = {}
        for sid, mode in (raw_cfg.get("cite_stage_modes") or {}).items():
            v = str(mode or "").strip().lower()
            if v in CODE_CITE_MODES:
                cite_modes[str(sid)] = v
        facts_cfg["cite_stage_modes"] = cite_modes
    facts_cfg["enabled"] = bool(facts_cfg.get("enabled", True))
    facts_cfg["gate"] = bool(facts_cfg.get("gate", False))
    if str(facts_cfg.get("granularity") or "").strip().lower() not in ("symbol", "concept"):
        facts_cfg["granularity"] = "symbol"
    if str(facts_cfg.get("cite_mode") or "").strip().lower() not in CODE_CITE_MODES:
        facts_cfg["cite_mode"] = "enforce"
    if order_ids and not (facts_cfg.get("source_stages") or []):
        facts_cfg["source_stages"] = [order_ids[0]]

    return {
        "seed": seed,
        "stages": stages,
        "stage_order": [stages[sid] for sid in order_ids],
        "ledger_config": ledger_cfg,
        "facts_config": facts_cfg,
        "realized_detection_config": dict(policies.get("realized_detection") or {}),
        "reflection_reviewer_config": {
            **_REFLECTION_REVIEWER_DEFAULT,
            **(policies.get("reflection_reviewer") or {}),
        },
    }


class StageConfigMixin(StageContextMixin):
    """sdlc.yaml 配置装载与阶段元数据查询（薄转发到 `ConfigService`）。

    方法名 / 签名与拆分前完全一致，`self.get_stage(...)`、`self.ledger_mode(...)`
    等 60+ 处调用点无需改动。新增能力请加在 `forge/config_service.py` 上并写独立
    测试，这里只补一行转发（`test_architecture.py` 的 `THIN_FORWARDERS` 会拦）。
    """

    def _config_service(self):
        """取配置服务（`_load_sdlc()` 时装配，此处只读）。"""
        svc = getattr(self, "config", None)
        if svc is not None:
            return svc
        return self._load_sdlc()

    def _load_sdlc(self):
        """重新解析 sdlc.yaml 并重建配置服务。

        兼容既有调用点：外部（API 层 / 测试）长期直接读 `orch.stages` /
        `orch.stage_order`，故仍把服务里的**同一份对象**挂到实例上——
        是引用而非拷贝，服务内部重算后这里同步可见。
        """
        # 延迟导入：本模块持有 ConfigService 需要的常量与 resolve_sdlc_config，
        # 模块级互相导入会成环（见文件头注释）。
        from .config_service import ConfigService

        svc = ConfigService(
            self.sdlc_config_path,
            lambda: (self.ctx.cache.custom_stages or {}),
        )
        self.config = svc
        return svc

    # ---- 装载结果的读写代理：存储位置唯一（服务里那份），实例上不存副本 ----
    # 外部（API 层 / 测试）长期直接读写 `orch.ledger_config` 一类字段；做成代理后
    # 读写都落在 ConfigService 上，不会出现「实例上改了、服务里还是旧的」。
    @property
    def seed(self) -> Dict[str, Any]:
        return self._config_service().seed

    @seed.setter
    def seed(self, value: Dict[str, Any]) -> None:
        self._config_service().seed = value

    @property
    def stages(self) -> Dict[str, Dict[str, Any]]:
        return self._config_service().stages

    @stages.setter
    def stages(self, value: Dict[str, Dict[str, Any]]) -> None:
        self._config_service().stages = value

    @property
    def stage_order(self) -> List[Dict[str, Any]]:
        return self._config_service().stage_order

    @stage_order.setter
    def stage_order(self, value: List[Dict[str, Any]]) -> None:
        self._config_service().stage_order = value

    @property
    def ledger_config(self) -> Dict[str, Any]:
        return self._config_service().ledger_config

    @ledger_config.setter
    def ledger_config(self, value: Dict[str, Any]) -> None:
        self._config_service().ledger_config = value

    @property
    def facts_config(self) -> Dict[str, Any]:
        return self._config_service().facts_config

    @facts_config.setter
    def facts_config(self, value: Dict[str, Any]) -> None:
        self._config_service().facts_config = value

    @property
    def reflection_reviewer_config(self) -> Dict[str, Any]:
        return self._config_service().reflection_reviewer_config

    @reflection_reviewer_config.setter
    def reflection_reviewer_config(self, value: Dict[str, Any]) -> None:
        self._config_service().reflection_reviewer_config = value

    # ---- 阶段查询 ----
    def get_stage(self, stage_id: str) -> dict:
        return self._config_service().get_stage(stage_id)

    def _stage_or_empty(self, stage_id: str) -> Dict[str, Any]:
        return self._config_service().stage_or_empty(stage_id)

    # ---- 验收反思：独立裁判配置 ----
    def reflection_reviewer(self) -> Dict[str, Any]:
        return self._config_service().reflection_reviewer()

    def reflection_strict_evidence(self) -> bool:
        return self._config_service().reflection_strict_evidence()

    # ---- 阶段级验收方案 ----
    def acceptance_llm(self, stage: dict) -> Dict[str, str]:
        return self._config_service().acceptance_llm(stage)

    # ---- 跨系统交互契约台账：全局策略 ----
    def ledger_enabled(self) -> bool:
        return self._config_service().ledger_enabled()

    def ledger_gate_enabled(self) -> bool:
        return self._config_service().ledger_gate_enabled()

    def ledger_source_stage(self) -> str:
        return self._config_service().ledger_source_stage()

    def ledger_consumer_stages(self) -> List[str]:
        return self._config_service().ledger_consumer_stages()

    def ledger_min_systems(self) -> int:
        return self._config_service().ledger_min_systems()

    def ledger_stale_from_stage(self) -> str:
        return self._config_service().ledger_stale_from_stage()

    def ledger_require_research_table(self) -> bool:
        return self._config_service().ledger_require_research_table()

    def ledger_require_direction(self) -> bool:
        return self._config_service().ledger_require_direction()

    def ledger_require_evidence(self) -> bool:
        return self._config_service().ledger_require_evidence()

    # ---- 跨系统交互契约台账：阶段级模式 ----
    def ledger_mode(self, stage_id: str, stage: Dict[str, Any] = None) -> str:
        return self._config_service().ledger_mode(stage_id, stage)

    def ledger_require_confirmed(self, stage_id: str, stage: Dict[str, Any] = None) -> bool:
        return self._config_service().ledger_require_confirmed(stage_id, stage)

    # ---- 代码事实清单：全局策略与阶段级模式（判据唯一源在 ConfigService）----
    def facts_enabled(self) -> bool:
        return self._config_service().facts_enabled()

    def facts_gate_enabled(self) -> bool:
        return self._config_service().facts_strict_enabled()

    def facts_source_stages(self) -> List[str]:
        return self._config_service().facts_source_stages()

    def facts_int(self, key: str, default: int, minimum: int = 0) -> int:
        return self._config_service().facts_int(key, default, minimum)

    def facts_policy_value(self, key: str, default: Any = None) -> Any:
        return self._config_service().facts_policy_value(key, default)

    def facts_mode(self, stage_id: str, stage: Dict[str, Any] = None) -> str:
        return self._config_service().facts_mode(stage_id, stage)

    def facts_granularity(self, stage_id: str, stage: Dict[str, Any] = None) -> str:
        return self._config_service().facts_granularity(stage_id, stage)

    def code_cite_mode(self, stage_id: str, stage: Dict[str, Any] = None) -> str:
        return self._config_service().code_cite_mode(stage_id, stage)

    # ---- 验收反思闭环 ----
    def reflection_policy(self, stage_id: str, stage: Dict[str, Any] = None) -> Dict[str, Any]:
        return self._config_service().reflection_policy(stage_id, stage)
