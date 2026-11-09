"""缺章自愈环（第三批）测试：section_fill 模式下的「纯缺章自动补写 + 合并 + 复检」。

覆盖：
1) 纯函数：_build_section_fill_block（只列 kind=missing）/ _merge_fill（锚点合并、只抽缺失章节、
   不改其余内容、原文空时退化为 filled、补写无匹配区则原文不变）。
2) kind 判别：malformed（有标题无表格）不进入自愈候选集合。
3) 集成（mock LLM/网关）：
   - 纯缺章 → 自动补写 → 复检通过（section_fill_applied=True，内容补齐且原文其余章节不变）；
   - 补写后仍缺 → 停止自愈（最多 1 次）转人工（section_fill_applied=True + 停止提示）；
   - 无纯缺章（仅 malformed）→ 不自愈、不改写、提示「无纯缺章可补」；
   - 已自愈过 1 次 → 拒绝二次自愈（section_fill_applied 已置位时直接拦截）。
"""

import asyncio

from forge.stage_config import SECTION_FILL_KEY
from forge.stage_sections import validate_required_sections

from conftest import REQ, make_orchestrator

# ---- 样本：缺「业务影响范围」章节（纯 missing）----
BASE_MISSING_BI = """# 需求调研报告

## 一、可行性结论

结论：已实现（主体已实现），缺口如下。

## 三、需求功能点 ↔ 参考借鉴实现 对照分析

| 需求功能点 | 参考实现 | 判定 |
| --- | --- | --- |
| 扣款 | YeshangCardPayService | 直接复用 |

## 五、冲突识别

需求要求 X，代码实现 Y。
"""

# ---- 样本：capability_gap 有标题但无表格（malformed，非纯缺章）----
MALFORMED_CAP = """# 需求调研报告

## 一、可行性结论

结论：可实现。

## 三、需求功能点 ↔ 参考借鉴实现 对照

扣款对应 YeshangCardPayService，直接复用。

## 四、业务影响范围

影响订单域。

## 五、冲突识别

需求要求 X，代码实现 Y。
"""

# ---- 补写产出：仅含缺失的「业务影响范围」章节（其余章节即使被模型乱改也不入库）----
FILLED_BI = """## 四、业务影响范围

影响订单域与支付域联调，涉及跨服务调用，高风险点为支付链路。

（模型可能在此处乱改了其它已存在章节，但合并只抽取缺失章节）
"""

# 仅含不相关文本、不含业务影响范围 → 补写后仍缺失
FILLED_IRRELEVANT = "模型补写了一段不相关的内容，但没有业务影响范围章节。"


def _setup_mocks(orch, filled_text):
    """绕过真实 LLM / 网关：注入「返回指定补写文本」的 _run_doc 与其它无副作用依赖。"""
    orch._probe_proxy = lambda: True  # 免探活网络

    async def _realized_verdict(*a, **k):  # research 专用，免 DB/LLM
        return None

    orch._realized_verdict = _realized_verdict

    async def _no_reflection(*a, **k):  # 运行后反思，免 LLM
        if False:
            yield

    orch._reflect_on_acceptance = _no_reflection

    async def _fake_run_doc(stage, requirement_id, provider=None, model=None,
                            code_changes="", codebase_id=None, fix_feedback=""):
        yield {"type": "content", "text": filled_text}

    orch._run_doc = _fake_run_doc


async def _collect(orch, fix_mode):
    out = []
    async for ch in orch.run_stage("research", REQ, codebase_id="", fix_mode=fix_mode):
        out.append(ch)
    return out


# ============ 1) 纯函数：_build_section_fill_block ============
def test_build_section_fill_block_lists_missing():
    orch = make_orchestrator()
    block = orch._build_section_fill_block(
        [{"id": "business_impact", "guidance": "缺业务影响范围章节"}], "既有产出")
    assert "完全缺失" in block  # 提示词明确：纯缺章（标题都不存在）
    assert "business_impact" in block
    assert "既有产出" in block  # 上一轮产出被回灌


def test_build_section_fill_block_empty():
    orch = make_orchestrator()
    assert orch._build_section_fill_block([], "x") == ""


# ============ 2) 纯函数：_merge_fill ============
def test_merge_fill_anchors_only_missing_keeps_original():
    orch = make_orchestrator()
    stage = orch.get_stage("research")
    bi_def = next(s for s in stage["required_sections"] if s["id"] == "business_impact")
    original = BASE_MISSING_BI
    merged = orch._merge_fill(original, FILLED_BI, [bi_def])
    # 原文其余章节原封不动
    assert "可行性结论" in merged
    assert "对照分析" in merged
    # 缺失章节被锚定追加
    assert "业务影响范围" in merged
    assert merged.index("可行性结论") < merged.index("业务影响范围")
    # 补写的业务影响范围块（含高风险点说明）已并入
    assert "高风险点为支付链路" in merged


def test_merge_fill_no_matching_block_keeps_original():
    orch = make_orchestrator()
    stage = orch.get_stage("research")
    bi_def = next(s for s in stage["required_sections"] if s["id"] == "business_impact")
    original = BASE_MISSING_BI
    merged = orch._merge_fill(original, FILLED_IRRELEVANT, [bi_def])
    assert merged == original  # 补写无缺失区 → 原文不变


def test_merge_fill_empty_original_returns_filled():
    orch = make_orchestrator()
    stage = orch.get_stage("research")
    bi_def = next(s for s in stage["required_sections"] if s["id"] == "business_impact")
    merged = orch._merge_fill("", FILLED_BI, [bi_def])
    assert "业务影响范围" in merged


def test_merge_fill_ignores_rewritten_other_sections():
    """结构性保证：模型即使重写其它章节，合并也只抽缺失章节，原文不被改。"""
    orch = make_orchestrator()
    stage = orch.get_stage("research")
    bi_def = next(s for s in stage["required_sections"] if s["id"] == "business_impact")
    # filled 里既有缺失章，又重写了「可行性结论」——后者不得入库
    filled = ("## 一、可行性结论\n\n" + "模型把结论改成了胡说八道。\n\n"
              + FILLED_BI)
    merged = orch._merge_fill(BASE_MISSING_BI, filled, [bi_def])
    assert "胡说八道" not in merged  # 被改写的结论未入库
    assert "业务影响范围" in merged


# ============ 3) kind 判别：malformed 不进自愈候选 ============
def test_malformed_not_self_healable():
    orch = make_orchestrator()
    stage = orch.get_stage("research")
    res = {r["id"]: r for r in validate_required_sections(stage, MALFORMED_CAP)}
    assert res["capability_gap"]["ok"] is False
    assert res["capability_gap"]["kind"] == "malformed"
    # 自愈筛选：只认纯缺章（kind=missing）
    healable = [r for r in res.values() if (not r["ok"]) and r.get("kind") == "missing"]
    assert healable == []


# ============ 4) 集成：纯缺章 → 自动补写 → 复检通过 ============
def test_section_fill_run_pure_missing_then_passes():
    orch = make_orchestrator()
    orch.state.put("research", "", BASE_MISSING_BI, status="draft")
    _setup_mocks(orch, FILLED_BI)
    asyncio.run(_collect(orch, "section_fill"))

    st = orch.state.records[("research", "")]
    assert st.get(SECTION_FILL_KEY) is True
    # 合并后通过结构校验
    stage = orch.get_stage("research")
    merged = st["draft_content"]
    res = {r["id"]: r for r in validate_required_sections(stage, merged)}
    assert all(r["ok"] for r in res.values()), res
    # 原文其余章节未被改动
    assert "可行性结论" in merged
    assert "对照分析" in merged


# ============ 5) 集成：补写后仍缺 → 停止自愈（最多 1 次）转人工 ============
def test_section_fill_run_still_missing_stops():
    orch = make_orchestrator()
    orch.state.put("research", "", BASE_MISSING_BI, status="draft")
    _setup_mocks(orch, FILLED_IRRELEVANT)
    chunks = asyncio.run(_collect(orch, "section_fill"))

    st = orch.state.records[("research", "")]
    assert st.get(SECTION_FILL_KEY) is True  # 已执行一次自愈（即使失败也置位，防无限循环）
    # 停止自愈提示
    assert any(isinstance(c, dict) and "停止自愈" in (c.get("text") or "") for c in chunks)
    # 内容仍未补齐
    stage = orch.get_stage("research")
    bi = next(r for r in validate_required_sections(stage, st["draft_content"])
              if r["id"] == "business_impact")
    assert bi["ok"] is False


# ============ 6) 集成：无纯缺章（仅 malformed）→ 不自愈、不改写 ============
def test_section_fill_no_pure_missing():
    orch = make_orchestrator()
    orch.state.put("research", "", MALFORMED_CAP, status="draft")
    _setup_mocks(orch, "无关补写")
    chunks = asyncio.run(_collect(orch, "section_fill"))

    st = orch.state.records[("research", "")]
    assert st.get(SECTION_FILL_KEY) is None  # 未触发自愈
    assert st["draft_content"] == MALFORMED_CAP  # 原文未变
    assert any("纯缺章" in str(c) for c in chunks)  # 给出「无纯缺章」提示


# ============ 7) 集成：已自愈 1 次 → 拒绝二次自愈 ============
def test_section_fill_already_healed_refuses():
    orch = make_orchestrator()
    orch.state.put("research", "", BASE_MISSING_BI, status="draft",
                   section_fill_applied=True)
    _setup_mocks(orch, FILLED_BI)
    chunks = asyncio.run(_collect(orch, "section_fill"))

    st = orch.state.records[("research", "")]
    assert st.get(SECTION_FILL_KEY) is True  # 仍为首次置位值
    assert st["draft_content"] == BASE_MISSING_BI  # 未改动原文
    assert any("缺章自愈已达上限" in str(c) for c in chunks)  # 拒绝提示
