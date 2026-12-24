"""内置资产（角色人格 / 阶段提示词 / 验收标准）的结构性守护。

审查报告：`designs/builtin-assets-audit-v1.md` 第 1 步「先立守护，不改行为」。
这里全部是**静态配置校验**（不依赖 LLM / DB / 网络），只读
`config/agents.yaml`（种子）+ `config/sdlc.yaml`（经 `resolve_sdlc_config` 注入外置正文）。

为什么单开一个文件而不并进既有两个：
- `test_prompt_config_invariants.py` 守的是「提示词内部一致性」（占位符副本、字面 `\\n`、
  Mermaid 语法单一源）；`test_section_contract_stages.py` 守的是「章节契约的判据行为」。
- 本文件守的是**三类资产之间的边界**：人格不该写结构、提示词不该允诺做不到的能力、
  门禁要求的章节形态必须被提示词要求、配置引用的角色必须存在。

每条测试都带**正向对照**（positive control）：断言集合里至少有一个已知**该被抓到**的样本。
否则哪天有人把标记词删空，测试会安静地永远通过——这比没有测试更危险。

⚠️ 这里校验的是**种子文件**。运行时事实源是 `roles` 表，改完 `agents.yaml` 必须跑
`scripts/sync_builtin_roles.py --apply` 才生效（红线 12）；本文件绿了不代表线上人格已更新。
"""

import re
from pathlib import Path

import pytest

from forge.role_service import load_roles
from forge.skills_catalog import requires_local_execution
from forge.stage_config import resolve_sdlc_config

ROOT = Path(__file__).resolve().parent.parent
STAGES = resolve_sdlc_config(ROOT / "config" / "sdlc.yaml")["stages"]
ROLES = load_roles(ROOT / "config" / "agents.yaml")

# 无工具阶段 = 自研 runner 单次调用（kind 为 doc / multi_doc）+ execution_mode=self。
# 注意：`effective_mode()` 允许需求级覆盖，本文件只能看**默认配置**；覆盖后的能力断言
# 需运行期校验，不在静态守护范围（红线 21：别把默认配置当不变量）。
TOOL_LESS = {
    sid: st for sid, st in STAGES.items()
    if st.get("execution_mode") == "self" and st.get("kind") in ("doc", "multi_doc")
}


def _stage_texts(stage: dict):
    """阶段实际下发给模型的全部正文（main + 各子阶段），返回 [(key, text)]。"""
    out = []
    if stage.get("prompt"):
        out.append(("main", stage["prompt"]))
    for ph in stage.get("phases") or []:
        out.append((ph.get("role") or "?", ph.get("prompt") or ""))
    return out


def _personas():
    """非空人格（`dev_engineer` 刻意无人格：build 走 shell，身份锚点在 CLAUDE.md）。"""
    for name, body in ROLES.items():
        sp = (body.get("system_prompt") or "").strip() if isinstance(body, dict) else ""
        if sp:
            yield name, sp


# ---------------------------------------------------------------- 1) 阶段提示词非空
# 覆盖 B2：`stage_config._inject_stage_content` 在正文文件缺失时「保留内联 prompt」——
# 而内联已随「内容外置」删除，实际得到空串；`prompt_health_of` 对空 default 直接返回 {}，
# 不告警。改名 / 漏提交 / 镜像漏拷（红线 23 记录过同类事故）都会让某阶段变成
# 「只有人格、没有任务」，且没有任何测试失败。

MIN_PROMPT_CHARS = 200


def _all_prompts():
    for sid, st in STAGES.items():
        if st.get("prompt"):
            yield sid, "main", st["prompt"]
        for ph in st.get("phases") or []:
            yield sid, ph.get("role") or "?", ph.get("prompt") or ""


@pytest.mark.parametrize("stage_id,key", [(s, k) for s, k, _ in _all_prompts()])
def test_every_stage_has_nonempty_prompt(stage_id, key):
    """每个阶段的提示词正文必须存在且足够长（≥200 字）。

    空串的典型成因不是「作者忘了写」，而是 `config/stage_content/<sid>.<role>.prompt.md`
    丢了却没人发现——加载器静默留空，运行期模型只收到人格 + 注入材料，
    产出看起来「还挺像」，缺的正是本阶段的任务契约。
    """
    text = next(t for s, k, t in _all_prompts() if (s, k) == (stage_id, key))
    assert text.strip(), (
        f"{stage_id}/{key} 的提示词为空——检查 config/stage_content/ 下对应正文文件是否存在"
        f"（外置文件缺失时加载器静默留空，没有任何告警）"
    )
    assert len(text.strip()) >= MIN_PROMPT_CHARS, (
        f"{stage_id}/{key} 提示词仅 {len(text.strip())} 字符，低于 {MIN_PROMPT_CHARS}："
        f"疑似正文文件被截断或只剩占位符"
    )


def test_prompt_inventory_is_complete():
    """阶段清单本身也是断言：漏一个阶段（比如新增阶段没写提示词）不该静默从参数化里消失。"""
    assert set(TOOL_LESS) >= {"research", "plan", "design", "review", "test"}, (
        f"无工具阶段清单异常: {sorted(TOOL_LESS)}"
    )
    pairs = {(s, k) for s, k, _ in _all_prompts()}
    assert ("build", "main") in pairs, "build 提示词未纳入清单"


# ---------------------------------------------------------------- 2) 角色引用完整性
# 覆盖 B8：反向（删角色 → 拦引用）已实现；正向（stage_catalog 写错 role 名）无校验，
# 运行期只是「没有 system message」，静默裸跑（`role_service.py:16-26` 明写此风险）。


def test_sdlc_roles_exist_in_agents():
    """阶段声明的角色 / 子阶段角色必须都能在 agents.yaml 里找到。"""
    missing = []
    for sid, st in STAGES.items():
        for role in st.get("roles") or []:
            if role not in ROLES:
                missing.append(f"{sid}.roles → {role}")
        for ph in st.get("phases") or []:
            role = ph.get("role")
            if role and role not in ROLES:
                missing.append(f"{sid}.phases → {role}")
    assert not missing, (
        f"阶段引用了 agents.yaml 中不存在的角色（运行期静默无人格、不报错）: {missing}"
    )


def test_multi_doc_phase_roles_match_declared_roles():
    """multi_doc 阶段的 `roles` 声明与 `phases[].role` 必须一致，否则「谁参与」有两套答案。

    不一致的实际后果：`roles` 被用于并行度 / 泳道 / 权限派生，`phases` 被用于执行顺序，
    两处不同 → 某个子阶段没人格或某个角色占据执行位却不在声明里。
    """
    bad = []
    for sid, st in STAGES.items():
        if st.get("kind") != "multi_doc":
            continue
        declared = set(st.get("roles") or [])
        phases = {ph.get("role") for ph in st.get("phases") or []}
        if declared != phases:
            bad.append(f"{sid}: roles={sorted(declared)} phases={sorted(phases)}")
    assert not bad, f"multi_doc 阶段声明与子阶段不一致: {bad}"


# ------------------------------------------------- 3) 人格档位 ⊇ 验收标准档位
# 覆盖 A2：`requirement_researcher` 人格只写「可实现 / 有条件实现 / 不可实现」三档，
# 而 research 验收标准首条要四档（含「已实现」）、提示词整节讲「已实现判定强制规则」。
# 判错档位没有兜底：章节契约 `must_contain` 是**择一**（已实现|可实现|有条件实现|不可实现），
# 写哪档都能过契约，acceptance 由 LLM 反思判——于是「判错不会被发现」。

# 只认「判定 / 结论 / 档位…（A / B / C）」这种**结论档位**括号组；
# 「现状分析（定位 / 技术栈 / 缺口）」「静态审查（安全 / 健壮性 / 性能 / 架构）」是清单不是档位。
_LADDER_RE = re.compile(r"(判定|结论|档|定级|属于)[^（(]{0,10}[（(]([^（）()]*?/[^（）()]*?)[）)]")
_LADDER_SUFFIX = re.compile(r"(及原因|等原因|等|之一|任一|择一)$")


def _verdict_ladder(acceptance_first: str):
    """从验收标准首条抽出「结论档位」词表；没有档位括号组返回 []。"""
    m = _LADDER_RE.search(acceptance_first or "")
    if not m:
        return []
    tiers = []
    for raw in m.group(2).split("/"):
        t = _LADDER_SUFFIX.sub("", raw.strip().strip("「」*`"))
        if t:
            tiers.append(t)
    return tiers if len(tiers) >= 2 else []


def _stage_ladders():
    """[(stage_id, role, tiers)]——只收有结论档位的阶段。"""
    out = []
    for sid, st in STAGES.items():
        acc = st.get("acceptance") or []
        if not acc:
            continue
        tiers = _verdict_ladder(acc[0])
        if not tiers:
            continue
        for role in st.get("roles") or []:
            out.append((sid, role, tiers))
    return out


def test_ladder_extraction_finds_known_research_ladder():
    """正向对照：提取器必须能抓到 research 的四档，否则下面的断言会静默变成空转。"""
    tiers = _verdict_ladder((STAGES["research"].get("acceptance") or [""])[0])
    assert set(tiers) == {"已实现", "可实现", "有条件实现", "不可实现"}, (
        f"research 档位提取失败（验收标准措辞变了？）: {tiers}"
    )


@pytest.mark.parametrize("stage_id,role,tiers", _stage_ladders())
def test_persona_verdict_ladder_matches_stage_acceptance(stage_id, role, tiers):
    """人格里写的档位必须覆盖该阶段验收标准首条要求的**每一档**。

    历史事故形态（`product_designer` 注释记录）：人格自带一套判据，与阶段契约/验收标准
    各写一份且不一致 → 产出反复被判不合格，用户只看到「打回」看不到原因。
    这里是同一形态在可行性判档上的复发：人格缺「已实现」档 ⇒ research 首阶段结论基线漂移。
    """
    sp = (ROLES[role].get("system_prompt") or "") if role in ROLES else ""
    missing = [t for t in tiers if t not in sp]
    assert not missing, (
        f"{stage_id}/{role} 人格缺可行性/结论档位 {missing}（验收标准要求 {tiers}）。"
        f"档位是判据定义，必须与验收标准同源；判错不会被任何门禁发现"
    )


# ------------------------------------------------- 4) 人格不得拥有输出章节结构
# 覆盖 B1 / D4：`code_analyst` 人格写「### 输出格式（《代码分析报告》，以下 5 部分作为一级标题）」
# 并列出 5 章，与子阶段提示词的 5 章完全不同；模型只能二选一，产出结构不可预期。
# 同类形态还有 `test_architect` / `test_executor_webview`（`## 输出格式 (Markdown)` 骨架，
# 且标题名与阶段契约不同：人格写「测试数据 / 测试步骤」，提示词要「用例清单」）。

_SKELETON_HEADING = re.compile(
    r"^\s*#{1,6}\s*(.*(?:输出格式|产出格式|输出结构|文档结构).*)$", re.M
)
_EXPLICIT_STRUCTURE = re.compile(r"作为[一二三四五]级标题")
_ENUMERATED_SECTIONS = re.compile(r"《[^》]{2,40}》\s*[，,]?\s*含[:：]|含以下小节")
# 豁免：人格显式把结构权威交给任务提示词（product_designer 已按此改写，是正例）
_STRUCTURE_HANDOFF = ("唯一来源", "以任务提示词为准", "任务提示词统一规定")


def _skeleton_ownership(sp: str):
    """返回人格里「自己定义产出结构」的证据行；空表示干净。"""
    hits = []
    for m in _SKELETON_HEADING.finditer(sp):
        line = m.group(1).strip()
        if any(k in line for k in _STRUCTURE_HANDOFF):
            continue
        hits.append(f"输出格式章节头：{line[:50]}")
    for m in _EXPLICIT_STRUCTURE.finditer(sp):
        hits.append(f"显式结构声明：{sp[max(0, m.start() - 24):m.end()][:60]}")
    for m in _ENUMERATED_SECTIONS.finditer(sp):
        hits.append(f"枚举章节：{sp[max(0, m.start() - 20):m.end()][:60]}")
    return hits


@pytest.mark.parametrize("role_name,sp", list(_personas()))
def test_persona_does_not_own_output_structure(role_name, sp):
    """产出骨架只在阶段提示词一处维护，人格只留身份 / 职责 / 专业纪律。

    为什么不能两处都写：人格是 system、提示词是 user，模型会挑一套跟随；两套结构若是
    不同章节名，产出就随「哪条更靠后 / 更具体」漂移，而章节契约只认其中一套 ⇒ 反复缺章。
    """
    hits = _skeleton_ownership(sp)
    assert not hits, (
        f"角色 {role_name} 的人格在定义产出结构（应由阶段提示词唯一维护）: {hits}"
    )


def test_skeleton_guard_has_positive_control():
    """正向对照：标记词必须真的能抓到已知的两种历史形态，否则本组断言形同虚设。"""
    historical = "### 输出格式（《代码分析报告》，以下 5 部分作为一级标题）"
    assert _skeleton_ownership(historical), "未能识别「作为一级标题」形态"
    assert _skeleton_ownership("## 输出格式 (Markdown)\n输出一份完整的测试计划："), (
        "未能识别「## 输出格式」骨架"
    )
    assert _skeleton_ownership("- 输出一份结构化《需求调研报告》，含：可行性结论、代码定位"), (
        "未能识别「《…》含：」枚举形态"
    )
    # 反例：纯粹的「遵循任务提示词的输出格式」不该被误伤（general_doc_writer 的写法）
    assert not _skeleton_ownership(
        "1. 严格遵循任务提示词指定的输出格式、章节结构与篇幅要求——提示词是第一准则。"
    ), "把「遵循提示词」误判成「自己定义结构」"
    # 正例：显式交接结构权威的人格必须豁免
    assert not _skeleton_ownership(
        "### 输出结构以任务提示词为唯一来源\n本阶段章节结构由任务提示词统一规定。"
    ), "已把结构权威交给提示词的人格被误伤"


# ------------------------------------------------- 5) 门禁要求的章节必须被要求「成节」
# 覆盖 B3：research 提示词一处要求「上述分析部分…作为一级标题」，
# 另一处却建议「可行性结论用醒目位置呈现（建议文档开头用一句结论 + 理由）」；
# 门禁 `stage_sections._PENDING_SECTION_RE` 只认 `#` 开头的标题行 ⇒ 模型听后者就判缺章，
# 而缺章自愈会改写既有草稿（`test_prompt_config_invariants` 已记录该副作用）。
# 既有守护 `test_section_keywords_are_required_by_prompt` 只验证「词出现过」，测不出这个。

_HEADING_CUE = ("标题", "成节", "## ")
_NON_HEADING_CUE = ("一句结论", "开头用一句", "不单独成节", "不必成节")


def _prompt_items(text: str):
    """把提示词切成「条目」：以列表项 / 编号 / 标题开头的行另起一条，续行并入上一条。

    必须按条目而不是按行判：提示词里长句会折行，「…作为一级标题」常常落在下一行，
    按行判会把合规写法误判成缺提示。
    """
    items, cur = [], []
    for ln in text.splitlines():
        if re.match(r"^\s*(?:[-*]\s|\d+[.、]\s*|#{1,6}\s)", ln):
            if cur:
                items.append("\n".join(cur))
            cur = [ln]
        elif not ln.strip():
            if cur:
                items.append("\n".join(cur))
                cur = []
        else:
            cur.append(ln)
    if cur:
        items.append("\n".join(cur))
    return items


def _section_shape_issues():
    """[(stage_id, section_id, 问题)]——章节契约在提示词侧找不到「成节」要求。"""
    issues = []
    for sid, st in STAGES.items():
        secs = st.get("required_sections") or []
        if not secs:
            continue
        items = [it for _, t in _stage_texts(st) for it in _prompt_items(t)]
        for sec in secs:
            mre = re.compile(sec["match"], re.IGNORECASE)
            mentions = [it for it in items if mre.search(it)]
            if not mentions:
                issues.append((sid, sec["id"], "提示词从未提到该章节"))
                continue
            if not any(c in it for it in mentions for c in _HEADING_CUE):
                issues.append((sid, sec["id"], "提到了但没要求成节（门禁只认标题行）"))
                continue
            bad = [c for it in mentions for c in _NON_HEADING_CUE if c in it]
            if bad:
                issues.append((sid, sec["id"], f"另有一处要求写成非标题形态: {sorted(set(bad))}"))
    return issues


@pytest.mark.parametrize("stage_id", [s for s, st in STAGES.items() if st.get("required_sections")])
def test_section_requirements_are_heading_shaped(stage_id):
    """每条章节契约的替代词，在提示词里必须被要求成节，且不得同时给出非标题写法。"""
    issues = [i for i in _section_shape_issues() if i[0] == stage_id]
    assert not issues, (
        f"{stage_id} 的章节契约与提示词口径不一致（会出现「明明写了还判缺章」或反向自愈改写）: {issues}"
    )


def test_heading_shape_parser_has_positive_control():
    """正向对照：条目切分与正负标记必须真的能判对——这是本组断言的地基。"""
    items = _prompt_items("- 上述部分（可行性结论 / 业务影响范围）作为\n  一级标题；\n- 另一条")
    assert len(items) == 2, f"条目切分错误: {items}"
    assert "标题" in items[0], "折行后的「作为一级标题」没有被并入上一条"

    sample_bad = "- 可行性结论用醒目位置呈现（建议文档开头用一句结论 + 理由）。"
    assert any(c in sample_bad for c in _NON_HEADING_CUE), "非成节措辞标记失效"
    sample_good = "- `## 用例清单`：**必须用表格**"
    assert any(c in sample_good for c in _HEADING_CUE), "成节标记失效"


# ------------------------------------------------- 6) 无工具阶段的提示词不得许诺能力
# 覆盖 A1：`test` 执行子阶段的提示词写「作为独立机器人自动在环境中执行」
# 「遇到环境阻塞须主动重试（亮屏 / 拉起应用 / 视觉坐标）」，而该阶段
# `execution_mode: self`——自研 runner 单次调用，`llm_client.py` 的调用签名里没有工具参数，
# 系统还会在提示词末位追加「本阶段没有给你工具」（`runners/guidance.py:_DOC_OUTPUT_RULES`）。
# 于是模型处在「被要求做一件做不到的事」的位置：如实写「未执行」被
# `verdict_policy.rate_absent_fail_text` 拦，编一个通过率才放行——配置在奖励编造。

_CAPABILITY_CLAIMS = (
    "主动重试", "亮屏", "拉起应用", "视觉坐标", "自动在环境中执行",
    "独立机器人", "操作设备", "点击屏幕", "打开浏览器", "自动执行",
)


# 否定窗口：人格与提示词会写「你**无法**亲自操作设备或浏览器」「**严禁**主动重试」——
# 这些是正确口径，不能算能力许诺。标记词前 8 个字符内出现否定词即跳过该次命中。
_NEGATIONS = ("无法", "不能", "不得", "不要", "禁止", "严禁", "没有给", "不提供")


def _capability_claims(text: str):
    """抓「要求模型亲自执行」的断言；同一标记出现在否定语境里不算。

    一个标记可能既出现于否定句、又出现于祈使句（如「你无法截图，遇到阻塞须主动重试（视觉坐标）」），
    所以按**每次出现**判，而不是「出现过就判」。
    """
    hits = []
    for marker in _CAPABILITY_CLAIMS:
        start = text.find(marker)
        while start != -1:
            window = text[max(0, start - 8):start]
            if not any(n in window for n in _NEGATIONS):
                hits.append(marker)
                break
            start = text.find(marker, start + len(marker))
    return hits


@pytest.mark.parametrize("stage_id", sorted(TOOL_LESS))
def test_tool_less_stage_prompt_has_no_capability_claim(stage_id):
    """self 模式的 doc / multi_doc 阶段，提示词不得要求模型「亲自执行」。

    正确写法是「依据注入的真实执行记录出具报告；无记录时如实写未执行」——
    人格侧（如 `test_executor_webview`）已经是这个口径，提示词要跟上。
    """
    bad = []
    for key, text in _stage_texts(TOOL_LESS[stage_id]):
        claims = _capability_claims(text)
        if claims:
            bad.append(f"{key}: {claims}")
    assert not bad, (
        f"{stage_id}（execution_mode=self，无工具）的提示词在要求模型亲自执行: {bad}；"
        f"模型只能编造执行证据，而编造恰好能通过 verdict_policy"
    )


def test_capability_guard_has_positive_control():
    """正向对照：历史缺陷原文必须被抓到，否则标记词被删空也没人发现。"""
    historical = "作为独立机器人自动在环境中执行。遇到环境阻塞须主动重试（亮屏 / 拉起应用 / 视觉坐标）"
    hits = _capability_claims(historical)
    assert len(hits) >= 3, f"能力断言标记失效，只抓到 {hits}"
    # 正确写法不得被误伤（人格侧现有口径）
    honest = "你无法亲自操作设备或浏览器；若输入未提供执行记录，须明确写「未执行」。"
    assert not _capability_claims(honest), f"诚实口径被误判: {_capability_claims(honest)}"


# --------------------------------------- 6b) 无工具阶段不得注入「自带执行产物」的技能
# 提示词改干净还不够：`_run_multi_doc` / `_run_doc` 会把本阶段 `skills` 的 SKILL.md 正文
# 整段追加到提示词（`render_service.stage_skills_context`）。test 阶段实测注入 **40,259 字符**，
# 其中 `drive-screen`（21.6KB）是「聚焦窗口 / 发送按键 / 点击 / 截图 / 驱动另一个 agent 会话」
# 的桌面控制手册，`agent-browser` 是浏览器 CDP 自动化 CLI 手册——而该阶段 `execution_mode: self`
# 根本没有命令行。于是模型一边被系统告知「没有工具」，一边拿到 40KB 操作手册，
# 编造执行证据反而成了「按手册办事」。
#
# 判定用**结构化信号**（技能自带 `scripts/` 可执行产物，或 frontmatter 声明 `allowed-tools`），
# 不靠关键词扫描正文——否则改一句措辞就会让守护失效（红线 16 同类纪律）。

_SKILLS_DIR = ROOT / "config" / "skills"


@pytest.mark.parametrize("stage_id", sorted(TOOL_LESS))
def test_tool_less_path_does_not_inject_execution_skills(stage_id):
    """自研无工具路径（`_run_doc` / `_run_multi_doc`）不得把执行类技能正文注入提示词。

    注意断言是**行为层**而不是「声明里不许出现」：本项目的处置是**保留声明 + 注入侧按
    生效模式过滤**（切 shell 模式时方法论自动回来），所以只看声明会把正确实现判成失败。
    这里跑真实注入函数，检查声明里的执行类技能是否真的没进来。
    """
    import asyncio

    import forge.runners  # noqa: F401  先初始化包，避免 render_service 的循环导入
    from forge.render_service import RenderService

    stage = STAGES[stage_id]
    exec_skills = [s for s in (stage.get("skills") or [])
                   if requires_local_execution(s, _SKILLS_DIR)]

    async def _resolver(st, rid=None):
        return st.get("skills") or []

    svc = RenderService(skills_resolver=_resolver)
    no_tool = asyncio.run(svc.stage_skills_context(stage, budget_chars=300_000, tool_less=True))

    leaked = [s for s in exec_skills if f"### 技能 · {s}" in no_tool]
    assert not leaked, (
        f"{stage_id} 走无工具路径时仍注入了执行类技能 {leaked}："
        f"模型会拿到一份它用不上的操作手册，并把「编造执行证据」合理化"
    )
    if exec_skills:
        assert "未注入正文" in no_tool, (
            f"{stage_id} 跳过了 {exec_skills} 却没有显式声明（静默丢弃违反技能注入纪律）"
        )
        assert "没有本机执行能力" in no_tool, "缺少「本阶段无工具」的口径声明"


def test_shell_path_still_gets_execution_skills():
    """反向对照：shell 路径必须照旧注入执行类技能，否则 build 阶段会静默丢方法论。

    这条与上面那条一起把过滤条件钉在「生效模式」上：写死成「无条件跳过」会让
    build / 切成 shell 的 doc 阶段拿不到它该有的方法论。
    """
    import asyncio

    import forge.runners  # noqa: F401
    from forge.render_service import RenderService

    stage = STAGES["build"]

    async def _resolver(st, rid=None):
        return st.get("skills") or []

    svc = RenderService(skills_resolver=_resolver)
    with_tools = asyncio.run(svc.stage_skills_context(stage, budget_chars=300_000))
    declared = stage.get("skills") or []
    assert declared, "build 阶段应声明技能"
    assert all(f"### 技能 · {s}" in with_tools for s in declared), (
        "shell 路径丢了技能正文：过滤条件写成了无条件跳过"
    )


def test_execution_skill_detector_has_positive_control():
    """正向对照：检测器必须真的能分辨「自带脚本 / 声明工具」与「纯方法论」。

    判据实现只有一份（`forge.skills_catalog`），测试直接 import 它——若测试自己
    复制一份判定，生产逻辑漂移时测试会继续绿（这正是本轮审计反复看到的形态）。
    """
    assert requires_local_execution("drive-screen", _SKILLS_DIR), "未识别自带 scripts/ 的技能"
    assert requires_local_execution("agent-browser", _SKILLS_DIR), "未识别声明 allowed-tools 的技能"
    assert not requires_local_execution("ast-grep", _SKILLS_DIR), "把纯方法论技能误判为执行依赖"


def test_doc_path_skills_context_actually_filters():
    """走自研无工具路径时，注入侧必须真的过滤掉执行类技能，并**显式声明**。

    上面那条只校验「声明层面没有执行类技能」——两个阶段都可以绿，而注入逻辑照样把
    40KB 手册塞进去（P0 事故形态：配置对了、行为没变）。所以这里跑真实注入函数。
    """
    import asyncio

    import forge.runners  # noqa: F401  先初始化包，避免 render_service 的循环导入
    from forge.render_service import RenderService

    stage = STAGES["test"]

    async def _resolver(st, rid=None):
        return st.get("skills") or []

    svc = RenderService(skills_resolver=_resolver)
    no_tool = asyncio.run(svc.stage_skills_context(stage, budget_chars=300_000, tool_less=True))
    assert "### 技能 · drive-screen" not in no_tool, "无工具路径仍注入了桌面控制手册"
    assert "### 技能 · agent-browser" not in no_tool, "无工具路径仍注入了浏览器自动化手册"
    assert "未注入正文" in no_tool, "被跳过的技能没有显式声明（静默丢弃违反注入纪律）"
    assert "没有本机执行能力" in no_tool, "缺少「本阶段无工具」的口径声明"

    # 反向对照：shell 路径（tool_less=False）必须照旧注入——否则 build 阶段会丢方法论
    with_tools = asyncio.run(svc.stage_skills_context(stage, budget_chars=300_000))
    assert "### 技能 · drive-screen" in with_tools, (
        "过滤条件被写成了「无条件跳过」：切到 shell 模式后将拿不到方法论"
    )
