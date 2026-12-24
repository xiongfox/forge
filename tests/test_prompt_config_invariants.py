"""阶段提示词配置的静态不变量测试（纯配置校验，不依赖 LLM / DB）。

锁住两个曾经真实踩过的坑：

1. **失效的供应商 / 模型引用**：`test` 阶段曾写 `provider: qwen` / `model: qwen-plus`，
   而 `config/providers.yaml` 从未有过 `qwen` 供应商 —— 运行期
   `LLMClient.get_provider('qwen')` 直接抛 `KeyError: 未知供应商`，test 阶段起跑即崩
   （只有前端显式传参时才侥幸不报错）。这里对全阶段做静态校验，让同类错误在 CI 就暴露。

2. **「待确认事项」规范被复制粘贴**：该规范曾在 7 个子提示词里各存一份
   （「待确认事项」提法 21 处、「严禁跨项串内容」5 份副本、「章节分离约定」6 份），
   改一处要改 7 处且措辞已漂移；副本里还混进 4 处字面量 `\\n`（YAML `|` 块里误写转义），
   模型收到的是「反斜杠 + 缩进」拼成的长行。现在统一走 `{pending_format_guide}` 占位符
   （正文见 `forge.stage_runners._PENDING_FORMAT_GUIDE`），本测试保证不会回潮。
"""

import re
from pathlib import Path

import pytest
import yaml

from forge.stage_runners import _PENDING_FORMAT_GUIDE, StageRunnersMixin
from forge.stage_prompts import _SYSTEM_PLACEHOLDERS, StagePromptsMixin
from forge.stage_constants import (
    _PENDING_SUGGEST_RE, _PENDING_IMPACT_RE, _PENDING_INPUT_RE,
    _PENDING_UNCHECKED_RE, _PENDING_CHECKED_RE,
)
from forge.stage_config import resolve_sdlc_config

ROOT = Path(__file__).resolve().parent.parent
PROVIDERS = yaml.safe_load((ROOT / "config" / "providers.yaml").read_text(encoding="utf-8"))
# 走加载器解析而非读原始 YAML：sdlc.yaml 已改为 stage_catalog + default_workflow，
# 提示词正文外置到 config/stage_content/*.md，只有 resolve_sdlc_config 会把正文注入
# stage.prompt / stage.phases[].prompt——本文件校验的正是「运行期真正下发给模型」的模板。
STAGES = list(resolve_sdlc_config(ROOT / "config" / "sdlc.yaml")["stages"].values())

# 收口「待确认事项」的子提示词（其余子阶段刻意不含：如 static_reviewer 明确「不列待确认事项」）
GUIDE_PROMPT_KEYS = [
    ("research", "main"),
    ("plan", "main"),
    ("design", "system_architect"),
    ("design", "frontend_prototype"),
    ("build", "main"),
    ("review", "business_reviewer"),
    ("test", "test_architect"),
]


def _prompt(stage_id: str, key: str) -> str:
    stage = next(s for s in STAGES if s["id"] == stage_id)
    if key == "main":
        return stage.get("prompt") or ""
    return next(p["prompt"] for p in stage.get("phases") or [] if p["role"] == key)


def _all_prompts():
    for s in STAGES:
        if s.get("prompt"):
            yield s["id"], "main", s["prompt"]
        for p in s.get("phases") or []:
            yield s["id"], p["role"], p.get("prompt") or ""


# ---------------------------------------------------------------- 供应商 / 模型引用


def test_every_stage_provider_exists():
    """每个阶段声明的 provider 必须真实存在于 providers.yaml。"""
    known = set(PROVIDERS["providers"])
    bad = [(s["id"], s.get("provider")) for s in STAGES
           if s.get("provider") and s["provider"] not in known]
    assert not bad, f"阶段引用了不存在的供应商（运行期会 KeyError）: {bad}；可用: {sorted(known)}"


def test_every_stage_model_belongs_to_its_provider():
    """阶段声明的 model 必须在该供应商的 models / default_model / 别名里，否则同样跑不通。"""
    bad = []
    for s in STAGES:
        provider, model = s.get("provider"), s.get("model")
        if not provider or not model:
            continue
        conf = PROVIDERS["providers"][provider]
        allowed = set(conf.get("models") or [])
        allowed.add(conf.get("default_model"))
        allowed.update((conf.get("model_aliases") or {}).keys())
        if model not in allowed:
            bad.append((s["id"], provider, model, sorted(a for a in allowed if a)))
    assert not bad, f"阶段声明的模型不属于对应供应商: {bad}"


# ------------------------------------------------------- 待确认规范：单一事实源


def test_pending_guide_placeholder_is_registered_as_system_placeholder():
    """占位符须登记为系统注入占位符，否则自定义覆盖丢掉它时不会告警 / 不会被补回。"""
    assert "pending_format_guide" in _SYSTEM_PLACEHOLDERS


@pytest.mark.parametrize("stage_id,key", GUIDE_PROMPT_KEYS)
def test_guide_prompts_reference_single_source(stage_id, key):
    """收口子提示词只引用占位符，不再内联通用规范。"""
    text = _prompt(stage_id, key)
    assert "{pending_format_guide}" in text, f"{stage_id}/{key} 未引用统一格式占位符"
    # 通用规范的核心表述不得再出现在模板里（否则就是又复制了一份）
    for dup in ("严禁跨项串内容", "章节分离约定", "必须紧跟一行 `- 建议：…`"):
        assert dup not in text, f"{stage_id}/{key} 仍内联了通用规范片段：{dup}"


def test_no_prompt_contains_literal_backslash_n():
    """YAML `|` 块里的 `\\n` 是字面量（不换行），会把缩进拼成长行喂给模型。"""
    bad = [(sid, key) for sid, key, t in _all_prompts() if "\\n" in t]
    assert not bad, f"提示词含字面量 \\n: {bad}"


def test_guide_constant_has_no_literal_backslash_n():
    assert "\\n" not in _PENDING_FORMAT_GUIDE


def test_acceptance_not_duplicated_as_prompt_text():
    """提示词里不该再出现成段的「待确认事项」格式说明（章节名会由占位符注入）。"""
    # 允许出现「待确认事项」这个词（用于指代），但每个提示词内不应重复讲格式
    for sid, key, text in _all_prompts():
        assert text.count("{pending_format_guide}") <= 1, f"{sid}/{key} 重复引用了占位符"


# ------------------------------------------------- 规范正文与解析器 / 渲染器一致


def test_guide_renders_into_prompt():
    out = StageRunnersMixin._render("A\n{pending_format_guide}\nB",
                                    pending_format_guide=_PENDING_FORMAT_GUIDE)
    assert "{pending_format_guide}" not in out
    assert "## 待确认事项" in out and "## 已确认事项" in out


def test_guide_lines_are_parsable_by_pending_parsers():
    """规范里的示例行必须能被工作台的解析正则识别（否则模型照格式写也解析不出来）。"""
    todo = [ln for ln in _PENDING_FORMAT_GUIDE.splitlines() if "待确认事项".startswith(ln.strip()[:1])]
    assert todo, "规范缺少待确认事项章节"

    # 模板示例行（`- [ ] <…>` / 缩进的 `- 建议：` 等）逐行过正则
    sample_todo = next(ln for ln in _PENDING_FORMAT_GUIDE.splitlines() if ln.strip().startswith("- [ ]"))
    sample_checked = next(ln for ln in _PENDING_FORMAT_GUIDE.splitlines() if ln.strip().startswith("- [x]"))
    sample_suggest = next(ln for ln in _PENDING_FORMAT_GUIDE.splitlines() if "建议：" in ln)
    sample_impact = next(ln for ln in _PENDING_FORMAT_GUIDE.splitlines() if "影响：" in ln)
    sample_input = next(ln for ln in _PENDING_FORMAT_GUIDE.splitlines() if "需输入：" in ln)

    assert _PENDING_UNCHECKED_RE.match(sample_todo), f"未勾选项示例无法解析: {sample_todo!r}"
    assert _PENDING_CHECKED_RE.match(sample_checked), f"已勾选项示例无法解析: {sample_checked!r}"
    assert _PENDING_SUGGEST_RE.match(sample_suggest), f"建议子行无法解析: {sample_suggest!r}"
    assert _PENDING_IMPACT_RE.match(sample_impact), f"影响子行无法解析: {sample_impact!r}"
    assert _PENDING_INPUT_RE.match(sample_input), f"需输入子行无法解析: {sample_input!r}"


def test_override_missing_guide_is_flagged_degraded():
    """需求级 / 全局自定义提示词丢掉占位符时应被判为退化（并可由 patch 补回）。"""
    default = "分析\n{pending_format_guide}\n{codebase}\n"
    custom = "分析\n{codebase}\n"
    health = StagePromptsMixin._prompt_health(default, custom)
    assert health.get("degraded") is True
    assert "pending_format_guide" in (health.get("missing_placeholders") or [])
    # 覆盖齐全时不告警
    assert StagePromptsMixin._prompt_health(default, default) == {}


# ------------------------------------- 提示词 vs 角色人格：身份声明单一事实源


def test_prompts_do_not_restate_persona_identity():
    """doc / multi_doc 阶段提示词不得内联「你是产研工作台的…」身份句。

    身份 / 职责 / 全局纪律由 agents.yaml 的人格承担（system message），提示词只写
    「本阶段要做什么 + 输入注入 + 输出契约」（user message）。否则同一句人设在 system
    和 user 各出现一次：token 重复，且改人格时提示词里的旧说法不同步。

    例外：claude_code / shell 阶段（build）不叠加人格，身份句写在 its CLAUDE.md 里，
    是唯一的身份锚点，保留。
    """
    offenders = []
    for st in STAGES:
        if st.get("kind") == "claude_code" or st.get("execution_mode") == "shell":
            continue
        texts = []
        if st.get("prompt"):
            texts.append((st["id"], "main", st["prompt"]))
        for ph in st.get("phases") or []:
            if ph.get("prompt"):
                texts.append((st["id"], ph.get("role"), ph["prompt"]))
        for sid, key, text in texts:
            first = text.strip().splitlines()[0] if text.strip() else ""
            if "你是产研工作台" in first:
                offenders.append(f"{sid}/{key}: {first[:40]}")
    assert not offenders, f"提示词内联了人格身份句: {offenders}"


# ------------------------------------- Mermaid 语法规范：单一事实源


def test_mermaid_syntax_rules_single_source():
    """ELK / 自闭合 <br/> 等 Mermaid 语法规范只在 guidance.py 一处维护。

    曾经 product_designer persona、plan.prompt.md、guidance.py 三处各写一份且细节漂移
    （persona 有 ELK、统一源却缺）。统一源 _MERMAID_GUIDANCE 注入全部 doc/multi_doc 阶段，
    任何在 persona / 提示词里再内联语法细节都会造成「改一处漏两处」。
    任务层仍可写「必须画两张 Mermaid 图」这类产出契约——本测试只禁止语法细节复述。
    """
    from forge.runners.guidance import _MERMAID_GUIDANCE
    from forge.role_service import load_roles

    assert "defaultRenderer" in _MERMAID_GUIDANCE, "统一源必须含 ELK 规则"
    assert "<br/>" in _MERMAID_GUIDANCE, "统一源必须含自闭合换行规则"

    SYNTAX_MARKERS = ["defaultRenderer", "%%{init:", "Syntax error in text"]
    for role_name, body in load_roles().items():
        sp = (body.get("system_prompt") or "") if isinstance(body, dict) else ""
        bad = [m for m in SYNTAX_MARKERS if m in sp]
        assert not bad, f"角色 {role_name} 的 persona 内联了 Mermaid 语法细节: {bad}"
    for st in STAGES:
        texts = [("main", st.get("prompt") or "")] + [
            (ph.get("role"), ph.get("prompt") or "") for ph in (st.get("phases") or [])
        ]
        for key, text in texts:
            bad = [m for m in SYNTAX_MARKERS if m in text]
            assert not bad, f"{st['id']}/{key} 的提示词内联了 Mermaid 语法细节: {bad}"


def test_research_hard_constraint_markup_single_source():
    """research 提示词的红线用统一声明 + 【硬约束】标记，不再逐标题重复长句。

    曾有 5 处标题各写「（最高优先级，违反即视为产出不合格）」，措辞漂移且稀释重点。
    现在只保留开头一条声明 + 标题级【硬约束】标记。
    功能性的优先级表述（占位符「勿删」、多代码库条件性优先级等）不受此约束。
    """
    research = next(st for st in STAGES if st["id"] == "research")
    t = research["prompt"] or ""
    assert "硬约束声明" in t, "缺少统一硬约束声明"
    assert t.count("【硬约束】") >= 4, "硬约束标记丢失"
    assert t.count("违反即视为产出不合格") <= 1, "标题级长句重复未清理"


# ------------------------------------- 输出章节骨架：只在 prompt 侧，persona 纯身份+纪律


def test_output_skeleton_only_in_prompt():
    """产出文档的章节骨架只在 stage prompt 维护，persona 不得内嵌 Markdown 章节模板。

    曾经四份 persona（system_architect / frontend_prototype / static_reviewer /
    business_reviewer）各带一份完整「输出格式（Markdown）」章节模板，与 prompt 的产出契约
    结构性重复；persona 多出「总体设计」「设计范围」等独有节，prompt 多出门禁分级，改一处漏一处。
    现在骨架统一在 prompt 侧，persona 只保留身份 / 职责 / 专业纪律。
    """
    from forge.role_service import load_roles

    # 四份 prompt 必须含各自完整骨架（此前缺「总体设计」「设计范围与平台差异」等，已补齐）
    expected = {
        "design.system_architect.prompt.md": ["总体设计", "接口契约", "数据模型", "模块改动点", "上下文文件引用"],
        "design.frontend_prototype.prompt.md": ["设计范围与平台差异", "Web 页面原型", "小程序页面原型",
                                                  "Android 原型", "iOS 原型", "跨端一致性与差异汇总"],
        "review.static_reviewer.prompt.md": ["审查范围", "分维度审查结论", "静态审查问题清单", "静态审查小结"],
        "review.business_reviewer.prompt.md": ["综合评审结论", "需求一致性核查", "阻塞项清单", "回归风险"],
    }
    for fname, sections in expected.items():
        text = (ROOT / "config" / "stage_content" / fname).read_text(encoding="utf-8")
        missing = [s for s in sections if s not in text]
        assert not missing, f"{fname} 缺章节骨架: {missing}"

    # 本轮处置的四份 persona 不得再内嵌「输出格式（Markdown）」模板或编号章节标题。
    # 注：product_designer（plan 阶段）也带双分支输出模板，但它是 Epic/BugFix 两套模板、
    # plan prompt 无对应骨架，属另一类改造，不在本轮范围，故此处只查这四份。
    skeleton_markers = ["输出格式（Markdown", "## 1.", "## 2.", "## 3.", "## 4.", "## 5."]
    scoped = ["system_architect", "frontend_prototype", "static_reviewer", "business_reviewer"]
    roles = load_roles()
    for role_name in scoped:
        sp = roles[role_name].get("system_prompt") or ""
        bad = [m for m in skeleton_markers if m in sp]
        assert not bad, f"角色 {role_name} 的 persona 内嵌了输出章节骨架: {bad}"


def test_persona_keeps_professional_discipline():
    """砍输出模板只删结构骨架，不得误删 persona 的专业纪律（prompt 未覆盖的角色知识）。"""
    from forge.role_service import load_roles

    keep = {
        "system_architect": ["信任分析报告", "优先扩展现有文件", "切忌过度设计", "移动端原生 App"],
        "frontend_prototype": ["前置判断", "复用优先", "低保真"],
        "static_reviewer": ["四个审查维度", "已核查未见异常", "只评审、不改码"],
        "business_reviewer": ["静态审查结果只汇总", "禁止编造", "只评审、不改码"],
    }
    roles = load_roles()
    for name, markers in keep.items():
        sp = roles[name].get("system_prompt") or ""
        missing = [m for m in markers if m not in sp]
        assert not missing, f"{name} 的 persona 丢失专业纪律: {missing}"


def test_research_has_semantic_equivalence_gate():
    """research 的「已实现」判定必须先过业务语义等价门禁。

    真实事故：需求「三方履约改造」（出站推配送单给外部三方平台）被判「已实现」，
    理由是命中历史「三方渠道订单同步」（入站拉取）的同名包 + 同步五件套。
    根因是判定规则只看「同名模块 + 链路齐全」，不核对业务动作方向是否等价。
    此处锁定三条防线，防止后续瘦身时误删。
    """
    research = next(st for st in STAGES if st["id"] == "research")
    t = research["prompt"] or ""
    for marker in [
        "业务语义等价性",
        "业务动作 / 方向一致",
        "同名异业务隔离",
        "链路形态必须与需求一致",
        "为何**不作为**本次已实现依据",
    ]:
        assert marker in t, f"research 前置门禁缺失: {marker}"


def test_research_acceptance_cannot_override_semantic_gate():
    """验收标准 / 章节指引不得在 prompt 尾部另立「已实现优先」强规则。

    真实事故（三方履约改造需求）：语义门禁写在 prompt 正文，但 sdlc.yaml 的
    acceptance 被 runner 追加到 prompt 尾部，内容却是「代码已实现主体功能必须
    判定为已实现」，与门禁冲突且位置更靠后。模型据此把历史入站同步链路当成
    本次出站履约需求的实现，重启重跑结果不变。
    单一判据源：判档规则只在 config/stage_content/research.prompt.md。
    """
    research = next(st for st in STAGES if st["id"] == "research")
    banned = [
        "必须判定为「已实现」",
        "不得写成「需新建」",
        "若代码已实现需求主体功能",
    ]
    tail_texts = list(research.get("acceptance") or [])
    tail_texts += [
        s.get("guidance") or ""
        for s in (research.get("required_sections") or [])
    ]
    for text in tail_texts:
        for marker in banned:
            assert marker not in text, (
                f"research 验收/章节指引另立了与语义门禁冲突的判据: {marker}"
            )

    first = (research.get("acceptance") or [""])[0]
    assert "业务语义等价性" in first, "research 验收标准未把判档指回唯一判据源"
    conclusion_guide = next(
        (s.get("guidance") or "" for s in (research.get("required_sections") or [])
         if s.get("id") == "conclusion"),
        "",
    )
    assert "语义等价门禁" in conclusion_guide, "conclusion 章节指引未引用语义等价门禁"


def test_research_requires_business_flow_diagram():
    """research 须产出业务流转图，但不复述 Mermaid 语法（统一源在 guidance.py）。

    只做提示词侧【硬约束】，不进 required_sections：后者会触发缺章自愈，
    把历史已确认调研判为缺图并改写既有草稿（副作用远大于收益）。
    """
    research = next(st for st in STAGES if st["id"] == "research")
    t = research["prompt"] or ""
    assert "业务流转图" in t, "research 提示词未要求业务流转图"
    assert "【硬约束】同时必须产出一张《业务流转图》" in t, "业务流转图须标为硬约束"
    assert "不绘制代码结构图" in t, "须明确排除代码结构/时序图，避免与设计阶段重复"


def test_phase_placeholders_are_in_declared_needs():
    """提示词里的 `{phase.X}` 必须落在对应子阶段的**直接** needs 内。

    `run_phase_graph` 只把 `node["needs"]` 的产出注入 `phase` 上下文；若声明
    `needs: []` 却引用 `{phase.X}`，渲染器原样保留占位符，下游永远拿不到上游结论。
    review 阶段曾真实踩坑：business_reviewer 声明并发却要求「汇总静态审查结果」。
    """
    from forge.runners.phase_graph import normalize_phases

    bad = []
    for stage in STAGES:
        phases = stage.get("phases") or []
        if not phases:
            continue
        nodes = {n["role"]: n for n in normalize_phases(phases)}
        for ph in phases:
            refs = set(re.findall(r"\{phase\.([A-Za-z0-9_]+)\}",
                                  ph.get("prompt") or ""))
            for ref in sorted(refs):
                if ref not in nodes[ph["role"]]["needs"]:
                    bad.append(f"{stage['id']}.{ph['role']} → {ref}")
    assert not bad, "子阶段引用了未在 needs 声明的前置产出: " + "；".join(bad)


def test_review_and_test_skills_are_actionable_methodology():
    """审查 / 测试阶段挂的技能不得留占位命令，也不得要求另写 .claude/ 报告文件。

    占位模板会让模型照抄 `<your test command>` 这类不可兑现指令；要求把报告写到
    `.claude/...` 与 forge「阶段产出落库」机制冲突，还会制造第二份正文。
    """
    bad = []
    for stage in STAGES:
        if stage["id"] not in ("review", "test"):
            continue
        for sk in stage.get("skills") or []:
            p = ROOT / "config" / "skills" / sk / "SKILL.md"
            if not p.is_file():
                bad.append(f"{stage['id']} 技能目录缺失：{sk}")
                continue
            text = p.read_text(encoding="utf-8")
            if re.search(r"<your [^>]+ command>|REPLACE:", text, re.I):
                bad.append(f"{sk} 仍含未定制的命令占位符")
            if re.search(r"(?:Save|Write)[^\n]*\.claude/", text, re.I):
                bad.append(f"{sk} 仍要求把报告写到 .claude/ 独立文件")
    assert not bad, "；".join(bad)
