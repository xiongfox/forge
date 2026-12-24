"""需求贯通 P0：需求级事实投影（rq_view / research_test_view / build_change）。

## 这份测试守住什么

三个都是**真实跑出来的坑**，不是假想：

1. **投影不能走 `input_doc_types`**。需求级 `input_doc_types` 只等于显式 `needs`
   （`pipeline_service.effective_pipeline`：「未声明即无上游」），库里 11 个需求 0 个把
   research 声明进 build/test。若挂在 `inputs` 字典上，真实管道永远生成不出来，模板里的
   `{inputs.rq_view}` 会原样漏进提示词（`RenderService.render` 对未知占位符保留字面量）。
   这里用「空 input_doc_types 的阶段也能取到」来锁死这一点。
2. **章节关键词必须与门禁同一套**。真实调研产出写成「参考借鉴实现的代码事实与对比分析」
   「3.2 需求功能点 ↔ 参考借鉴实现对照表」，只认「能力缺口」会 4/4 抽空。
3. **子标题必须归父块**。影响模块 / 高风险改动点写在 `###` 子节里，按行切分会整段丢。

另有一条**文案守护**：两个阶段提示词必须真的引用这些占位符——否则服务算出来了，
模板不写等于零（这正是原方案的病：数据可用 ≠ 数据被消费）。
"""

import asyncio
from pathlib import Path

from forge.content_service import ContentService
from forge.stage_sections import extract_section_blocks

FORGE_ROOT = Path(__file__).resolve().parents[1]
STAGE_CONTENT = FORGE_ROOT / "config" / "stage_content"


# ----------------------- 桩 -----------------------

class _State:
    """只实现投影用到的两个读口；记录调用次数，便于断言「没声明依赖也照读」。"""

    def __init__(self, confirmed=None):
        self._confirmed = confirmed or {}
        self.calls = []

    async def get_confirmed_input(self, rid, stage_id, codebase_id=None):
        self.calls.append((rid, stage_id, codebase_id))
        return self._confirmed.get((stage_id, codebase_id))


RESEARCH_MD = """## 可行性结论
可实现。

## 参考借鉴实现的代码事实与对比分析

### 3.2 需求功能点 ↔ 参考借鉴实现对照表
| 需求条目ID | 功能点 | 判定 |
|---|---|---|
| RQ-01 | 券核销 | 需改造 |
| RQ-02 | 券退款 | 缺口 |

### 判定总结
两条均需本次实现。

## 4. 业务影响范围

### 4.1 影响模块（订单系统内）
订单、支付。

### 4.2 高风险改动点
核销幂等。

## 待确认事项
- [x] 券面额上限取 500 —— 确认：按 500
- [ ] 退款是否走原路 —— 建议：确认支付侧回调时机
"""


def _svc(confirmed):
    return ContentService(state=_State(confirmed))


def _views(confirmed, codebase_id=None):
    return asyncio.run(_svc(confirmed).research_views("req:1", codebase_id=codebase_id))


# ----------------------- ① 章节抽取 -----------------------

def test_gap_table_found_by_gate_keywords_not_only_capability_gap():
    """门禁认「对照」，投影就抽「对照」——只认「能力缺口」会 4/4 抽空。"""
    got = extract_section_blocks(RESEARCH_MD, ContentService.GAP_SECTION_MATCH)
    assert "参考借鉴实现的代码事实与对比分析" in got
    assert "RQ-01" in got and "RQ-02" in got


def test_subsection_belongs_to_parent_block():
    """`###` 子节归属父块：高风险改动点 / 影响模块不能被按行切开丢掉。"""
    got = extract_section_blocks(RESEARCH_MD, ContentService.TEST_VIEW_MATCH)
    assert "业务影响范围" in got
    assert "高风险改动点" in got, "子标题被丢了——这正是按行切成兄弟节点的老 bug"
    assert "核销幂等" in got
    assert "RQ-01" in got, "缺口表与影响范围应同时抽到"


def test_parent_block_not_duplicated_by_child():
    """父块已经吃掉的子标题不再单独输出一遍（白占预算）。"""
    got = extract_section_blocks(RESEARCH_MD, ContentService.TEST_VIEW_MATCH)
    assert got.count("判定总结") == 1


def test_adjacent_sibling_sections_all_extracted_without_blank_line():
    """正文末尾无空行、下一个标题紧挨着时，匹配的兄弟章节一个都不能漏。

    老实现用 `body.splitlines()` 反推块尾，末尾没空行时会多吃一行，把下一个
    匹配的兄弟章节整个吞掉（实测 `对照一/二/三` 只抽到一、三）。有空行时
    恰好抵消，所以必须显式测「无空行」这种更紧的形态。
    """
    dense = "## 对照一\nA。\n## 对照二\nB。\n## 对照三\nC。\n"
    got = extract_section_blocks(dense, "对照")
    for tag in ("对照一", "对照二", "对照三"):
        assert tag in got, f"{tag} 被相邻块吞掉了"
    assert got.count("## 对照") == 3, "兄弟章节必须各出现一次"


def test_build_change_match_covers_all_gate_aliases():
    """投影关键词与 sdlc.yaml:change_summary.match 逐字一致，定制别名也能抽到。"""
    assert ContentService.BUILD_CHANGE_MATCH == "构建变更说明|变更说明|改动说明"
    for title in ("构建变更说明", "改动说明", "变更说明"):
        views = _views({("build", None): f"## {title}\n改了 A.java。"})
        assert "A.java" in views["build_change"]
        assert "未找到「构建变更说明」章节" not in views["build_change"]


def test_no_match_returns_empty_not_none():
    assert extract_section_blocks(RESEARCH_MD, "不存在的章节名") == ""
    assert extract_section_blocks("", "能力缺口") == ""
    assert extract_section_blocks(RESEARCH_MD, "") == ""


def test_illegal_regex_degrades_to_empty():
    """正则非法（如用户把 match 配坏）只降级为空，不抛异常打断运行。"""
    assert extract_section_blocks(RESEARCH_MD, "([unclosed") == ""


# ----------------------- ② 需求级投影 -----------------------

def test_projection_reads_without_any_dependency_declaration():
    """核心断言：没有任何 needs 声明时也能拿到三个视图（台账同款口径）。

    这里连 `stage` 都没传——投影只看需求，不看执行图。若哪天有人把它改成遍历
    `input_doc_types`，本用例会直接红。
    """
    views = _views({
        ("research", None): RESEARCH_MD,
        ("build", None): "## 构建变更说明\n改了 OrderService.submit，新增幂等键。",
    })
    assert "RQ-01" in views["rq_view"]
    assert "业务影响范围" in views["research_test_view"]
    assert "OrderService.submit" in views["build_change"]


def test_upstream_pending_section_is_stripped_before_projection():
    """已闭环项（`- [x]`）不得随投影流向下游——否则模型把它当待办重列一遍。"""
    views = _views({("research", None): RESEARCH_MD})
    assert "- [x]" not in views["rq_view"]
    assert "- [ ]" not in views["research_test_view"]


def test_missing_research_says_why_instead_of_empty_string():
    """取不到数据要写明原因，不能给空串让整节静默消失。"""
    views = _views({})
    assert views["rq_view"].strip(), "空串会让模板整节消失，问题重新变静默"
    assert "未运行或未定稿" in views["rq_view"]
    assert "未运行或未定稿" in views["build_change"]


def test_research_without_gap_table_reports_instead_of_faking():
    """有定稿但没对照表：如实说抽不到，且不编造条目。"""
    views = _views({("research", None): "## 可行性结论\n可实现，但没有对照表。\n"})
    assert "未找到能力缺口对照表章节" in views["rq_view"]
    assert "RQ-" not in views["rq_view"]


def test_build_without_change_section_marks_provenance():
    """build 产出里没有「构建变更说明」章节时，整篇截断并标注来源，不装成该章节。"""
    views = _views({("build", None): "## 验证结果\nmvn -q compile 通过。\n"})
    assert "未找到「构建变更说明」章节" in views["build_change"]
    assert "mvn -q compile" in views["build_change"]


def test_clip_keeps_line_boundary_and_marks_truncation():
    """预算截断按行切 + 显式留标记（半行表格比没有更误导）。"""
    long_table = "\n".join(f"| RQ-{i:02d} | 功能点{i} | 需改造 |" for i in range(400))
    out = ContentService.clip_injection(long_table, 500)
    assert out.endswith("（已按注入预算截断，完整内容见该阶段产出）")
    body = out.rsplit("\n…", 1)[0]
    assert all(ln.startswith("|") and ln.endswith("|") for ln in body.splitlines())


def test_codebase_id_isolation_kept():
    """多系统隔离：A 系统的调研产出不会喂给 B 系统的投影。"""
    views = _views({
        ("research", "cb:order"): RESEARCH_MD,
        ("research", "cb:pay"): "## 可行性结论\n支付侧无缺口。\n",
    }, codebase_id="cb:pay")
    assert "RQ-01" not in views["rq_view"]
    assert "未找到能力缺口对照表章节" in views["rq_view"]


# ----------------------- ③ 文案守护（服务算了，模板必须引用） -----------------------

def test_build_prompt_consumes_rq_view():
    tpl = (STAGE_CONTENT / "build.prompt.md").read_text(encoding="utf-8")
    assert "{rq_view}" in tpl
    assert "禁止据此自行扩展实现" in tpl, "用途边界被删 → 校验参照会被当成实现依据"


def test_test_architect_prompt_consumes_three_anchors():
    tpl = (STAGE_CONTENT / "test.test_architect.prompt.md").read_text(encoding="utf-8")
    for ph in ("{requirement_content}", "{build_change}", "{research_test_view}"):
        assert ph in tpl, f"{ph} 缺失：该依赖会静默失效（数据到了但没人用）"
