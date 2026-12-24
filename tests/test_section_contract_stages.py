"""章节契约（section contract）覆盖 design / review / test 阶段的测试。

背景：章节契约最初只在 research 实证启用。design 的产出会直接写入构建工作区 CLAUDE.md，
review 是进测试前最后一道人工门，test 是唯一产出「执行证据」的阶段——这三处的结构项若也
交给 LLM 反思自评，模型漏写整章时反思只能模糊判「未满足」，且判定随轮次漂移。

覆盖：
1) 声明有效性：design / review / test 均已声明 required_sections，且满足纪律
   （每阶段 ≤5 项、id 唯一、guidance 非空、match / must_contain 正则可编译）；
2) 门禁 ↔ 提示词一致：每条契约的 match 备选词必须真的出现在该阶段提示词或验收标准里，
   防止「门禁要求一个提示词从未要求过的章节」（这类不一致会让每轮必拦）；
3) 纯函数行为：齐全放行 / 缺章 kind=missing / 有标题缺表格或判定词 kind=malformed；
4) 确认门禁集成：design 缺章 → confirm_stage 抛 UpstreamPendingError 且带
   RESEARCH_SECTIONS_KEY + section_id；齐全时正常放行。
"""

import asyncio
import re

import pytest

from forge.stage_config import RESEARCH_SECTIONS_KEY
from forge.stage_gate import UpstreamPendingError
from forge.stage_sections import validate_required_sections

from conftest import CB_ORDER, CB_PAY, REQ, make_orchestrator

GATED_STAGES = ("research", "design", "review", "test", "plan")

# ---- 各阶段的「结构齐全」样例（形态刻意贴近各阶段提示词要求的产出）----
DESIGN_OK = """# 技术方案（写入 CLAUDE.md）

## 代码分析
现状切入点：PayDeductController 已有扣款入口。

## 接口契约
| 接口 | 方法 | 请求字段 | 响应字段 | 错误码 |
| --- | --- | --- | --- | --- |
| /api/pay/deduct | POST | orderNo, amount | tradeNo | 4001 余额不足 |

## 数据模型
pay_trade 表：tradeNo / orderNo / amount / status，status 新增索引 idx_status。

## 模块改动点
- pay-core/src/main/java/com/x/pay/controller/PayDeductController.java：扩展现有文件（加幂等校验）

## 上下文文件引用清单
- /tmp/pay/pay-core/src/main/java/com/x/pay/controller/PayDeductController.java

## 前端原型
### 页面清单
- 收银台页（路由 /cashier）
"""

REVIEW_OK = """# 业务逻辑审查报告

## 综合评审结论
结论：有条件通过。条件：测试前补齐 orderNo 幂等校验。

## 需求一致性核查
| 需求条目 | 实现位置（真实路径） | 一致性判定 | 说明 |
| --- | --- | --- | --- |
| 扣款 | pay-core/.../PayDeductController.java | 已实现 | 字段一致 |

## 阻塞项清单
- [严重] pay-core/.../PayDeductService.java：缺幂等键，重复扣款风险

## 回归风险
- 下单主流程、退款流程
"""

TEST_OK = """# 自动化测试计划

## 测试范围与环境
被测：pay 分支 main，环境 dev。

## 用例清单
| 用例ID | 场景 | 前置条件 | 步骤 | 预期结果 | 优先级 |
| --- | --- | --- | --- | --- | --- |
| TC-1 | 扣款成功 | 已登录 | 下单支付 | 支付成功 | P0 |

## 执行方式与自动化步骤
playwright 脚本 /tmp/pay/tests/pay.spec.ts。

## 自动化执行命令
```
cd /tmp/pay && npx playwright test   # 预期退出码 0
```

# 测试执行报告

## 执行结果
执行用例 12，通过 11，失败 1，跳过 0，通过率 91.7%。

## 失败项与阻塞
| 用例ID | 报错信息 | 原因 | 影响 | 是否阻塞 |
| --- | --- | --- | --- | --- |
| TC-7 | 请求超时 | 环境网络抖动 | 低 | 否 |
"""

GOOD = {"design": DESIGN_OK, "review": REVIEW_OK, "test": TEST_OK}

PLAN_OK = """# 产品规划文档（PRD）

## 代码库现状分析
现有模块与需求相关能力梳理如下，现状流程图：

```mermaid
flowchart LR
  A[用户] --> B[订单服务]
  B --> C[支付服务]
```
改动时序图见下。

```mermaid
sequenceDiagram
  participant U as 用户
  participant O as 订单服务
  O->>P: 创建支付
```

## 需求规模评估
判定为 Feature + Enhancement：订单与支付链路只需扩展现有能力，不新建独立服务，
影响面限于单一系统，无需拆分为多个 Epic。
"""

PLAN_NO_MERMAID = """# 产品规划文档（PRD）

## 代码库现状分析
现有模块与需求相关能力梳理如下，无图（漏画了 Mermaid）。
"""


def _stage(stage_id: str):
    return make_orchestrator().get_stage(stage_id)


def _by_id(stage_id: str, content: str):
    return {r["id"]: r for r in validate_required_sections(_stage(stage_id), content)}


# ---------------------------------------------------------------- 1) 声明有效性
@pytest.mark.parametrize("stage_id", ("design", "review", "test", "plan"))
def test_stage_declares_sections(stage_id):
    secs = _stage(stage_id).get("required_sections") or []
    assert secs, f"{stage_id} 应声明 required_sections"


@pytest.mark.parametrize("stage_id", GATED_STAGES)
def test_declarations_follow_discipline(stage_id):
    secs = _stage(stage_id).get("required_sections") or []
    ids = [s.get("id") for s in secs]
    assert len(ids) == len(set(ids)), f"{stage_id} 的 section id 重复：{ids}"
    assert len(secs) <= 5, f"{stage_id} 声明了 {len(secs)} 项，超出「每阶段 ≤5 项」纪律"
    for s in secs:
        assert s.get("guidance"), f"{stage_id}/{s.get('id')} 缺 guidance（无法作为补写指令）"
        assert re.compile(s["match"]), s["id"]          # 正则必须可编译
        if s.get("must_contain"):
            re.compile(s["must_contain"])


# ------------------------------------------------- 2) 门禁 ↔ 提示词一致性
@pytest.mark.parametrize("stage_id", GATED_STAGES)
def test_section_keywords_are_required_by_prompt(stage_id):
    """门禁要求的章节，必须是提示词（或验收标准）真的要求模型写的。

    否则会出现「提示词从不要求 X 章节，门禁却每轮都拦 X」——用户无论怎么重跑都过不去。
    """
    stage = _stage(stage_id)
    texts = [stage.get("prompt") or ""]
    texts += [p.get("prompt") or "" for p in (stage.get("phases") or [])]
    texts += list(stage.get("acceptance") or [])   # 验收标准运行期会拼进提示词
    blob = "\n".join(texts)
    for sec in stage.get("required_sections") or []:
        alts = [a for a in sec["match"].split("|") if a]
        assert any(re.search(a, blob) for a in alts), (
            f"{stage_id}/{sec['id']} 的 match 备选 {alts} 均未出现在该阶段提示词/验收标准中")


# ---------------------------------------------------------------- 3) 纯函数行为
@pytest.mark.parametrize("stage_id", ("design", "review", "test"))
def test_complete_content_passes(stage_id):
    res = validate_required_sections(_stage(stage_id), GOOD[stage_id])
    assert res, f"{stage_id} 应返回校验结果"
    assert all(r["ok"] for r in res), [r for r in res if not r["ok"]]


def test_design_missing_section_is_missing_kind():
    # 标题层级不同仍算命中（关键词级匹配）：三级标题「数据模型」照样通过
    res = _by_id("design", DESIGN_OK.replace("## 数据模型", "### 数据模型（重排为子标题）"))
    assert res["data_model"]["ok"] is True
    # 真正删掉该章节 → kind=missing（可自动补写）
    res2 = _by_id("design", DESIGN_OK.replace("## 数据模型", "## 其它说明"))
    assert res2["data_model"]["ok"] is False
    assert res2["data_model"]["kind"] == "missing"
    assert res2["api_contract"]["ok"] is True


def test_design_frontend_decision_accepts_heading_variants():
    """分支 B（不涉及前端）的各种常见写法都必须放行。

    踩过的坑：match 只对**标题文本**做正则，若备选里只有「需求不涉及到前端变动」，
    模型按提示词把该结论写在正文、标题写成「前端结论」时会被误判缺章 —— 而提示词明明
    要求的就是这句话，用户看到「缺前端结论」却找不到缺什么（真机上复现过）。
    """
    for heading in ("## 前端结论", "## 前端变动结论", "## 前端页面清单",
                    "## 六、前端原型（多端）", "## 结论：需求不涉及到前端变动"):
        res = _by_id("design", DESIGN_OK.replace("## 前端原型", heading))
        assert res["frontend_decision"]["ok"] is True, f"标题写法 {heading!r} 应被接受"
        assert res["api_contract"]["ok"] is True      # 改动标题不影响其它契约


def test_design_without_frontend_section_is_blocked():
    # 必须同时去掉「前端原型」与其「页面清单」子标题——`页面.{0,10}清单` 备选本身也算命中
    content = (DESIGN_OK.replace("## 前端原型", "## 其它说明")
                        .replace("### 页面清单", "### 其它清单之外"))
    res = _by_id("design", content)
    assert res["frontend_decision"]["ok"] is False
    assert res["frontend_decision"]["kind"] == "missing"


# ------------------------------------------- 5) 409 的 blocked_by 优先级
def test_blocked_by_prefers_structural_blocks():
    """同时存在结构类与反思类阻塞时，blocked_by 必须指向结构类。

    否则前端被反复引导去「重新反思 / 带责豁免」，而豁免解不掉结构阻塞（其余阻塞仍在），
    用户会陷入「点了豁免还是 409、提示词没变」的死循环（真机上复现过）。
    """
    try:
        from forge.api.confirm import _dominant_blocked_by
        from forge.stage_config import (
            LEDGER_RESEARCH_FORMAT_KEY, LEDGER_STAGE_ID, REFLECTION_GATE_KEY,
        )
    except Exception:  # 模块级初始化需要本地 DB 时跳过
        pytest.skip("forge.api.confirm 初始化需要本地 SurrealDB")

    # 只有反思门 → 交给反思门（保持「可豁免」语义，不改变原行为）
    assert _dominant_blocked_by({REFLECTION_GATE_KEY: {"blocked_by": "reflection_unmet"}}) is None
    # 章节契约 + 反思门 → 结构类优先
    assert (_dominant_blocked_by({REFLECTION_GATE_KEY: {}, RESEARCH_SECTIONS_KEY: {"entries": []}})
            == "research_sections")
    # 交互格式 > 台账；台账 > 反思
    assert (_dominant_blocked_by({LEDGER_STAGE_ID: {}, LEDGER_RESEARCH_FORMAT_KEY: {}})
            == "research_interaction_format")
    assert _dominant_blocked_by({LEDGER_STAGE_ID: {}, REFLECTION_GATE_KEY: {}}) == "interaction_ledger"
    # 空 pending 不应炸
    assert _dominant_blocked_by({}) is None


def test_review_verdict_requires_decision_word():
    content = REVIEW_OK.replace("结论：有条件通过。条件：测试前补齐 orderNo 幂等校验。",
                                "结论：本次改动问题较多，需进一步整改后再评审。")
    res = _by_id("review", content)
    assert res["verdict"]["ok"] is False
    assert res["verdict"]["kind"] == "malformed"     # 有标题但缺判定词 → 转人工，不自动补写


def test_review_trace_requires_table():
    content = REVIEW_OK.replace(
        "| 需求条目 | 实现位置（真实路径） | 一致性判定 | 说明 |\n"
        "| --- | --- | --- | --- |\n"
        "| 扣款 | pay-core/.../PayDeductController.java | 已实现 | 字段一致 |",
        "扣款对应 PayDeductController，已实现，字段一致。")
    res = _by_id("review", content)
    assert res["requirement_trace"]["ok"] is False
    assert res["requirement_trace"]["kind"] == "malformed"


def test_test_plan_requires_case_table():
    content = TEST_OK.replace(
        "| 用例ID | 场景 | 前置条件 | 步骤 | 预期结果 | 优先级 |\n"
        "| --- | --- | --- | --- | --- | --- |\n"
        "| TC-1 | 扣款成功 | 已登录 | 下单支付 | 支付成功 | P0 |",
        "共设计 12 条用例，覆盖扣款与退款。")
    res = _by_id("test", content)
    assert res["use_cases"]["ok"] is False
    assert res["use_cases"]["kind"] == "malformed"


def test_test_report_requires_result_verdict():
    content = TEST_OK.replace("执行用例 12，通过 11，失败 1，跳过 0，通过率 91.7%。",
                              "已按计划完成测试。")
    res = _by_id("test", content)
    assert res["execution_result"]["ok"] is False
    assert res["execution_result"]["kind"] == "malformed"


def test_test_not_run_is_explicitly_allowed():
    """环境起不来时「未执行」是合法结论——门禁不应逼模型编造通过率。"""
    content = TEST_OK.replace("执行用例 12，通过 11，失败 1，跳过 0，通过率 91.7%。",
                              "未执行：测试环境 500，联系运维中，本次无执行结果。")
    res = _by_id("test", content)
    assert res["execution_result"]["ok"] is True


# ---------------------------------------------------------------- 4) 门禁集成
def _seed_plan(orch, content="# 规划\n\n需求基线内容。\n"):
    orch.state.put("plan", "", content, status="confirmed")


def test_confirm_design_blocked_when_sections_missing():
    orch = make_orchestrator(bindings=[])
    _seed_plan(orch)
    content = DESIGN_OK.replace("## 上下文文件引用清单", "## 其它\n\n无。")
    orch.state.put("design", "", content, status="draft")
    with pytest.raises(UpstreamPendingError) as exc:
        asyncio.run(orch.confirm_stage(REQ, "design", by="human", codebase_id=""))
    pending = exc.value.pending
    assert RESEARCH_SECTIONS_KEY in pending
    entries = pending[RESEARCH_SECTIONS_KEY]["entries"]
    assert "context_files" in {e["section_id"] for e in entries}
    assert all(e.get("guidance") for e in entries)


def test_confirm_design_passes_when_sections_complete():
    orch = make_orchestrator(bindings=[])
    _seed_plan(orch)
    # 台账时序闸门：design 是台账消费方，两个绑定系统都完成 research 后台账才定稿，
    # 否则会被 blocked_by=ledger_provisional 拦下（本用例只关心章节契约是否放行）。
    for cb in (CB_ORDER, CB_PAY):
        orch.state.put("research", cb, "# 调研\n\n结论：可实现。", status="confirmed")
    orch.state.put("design", "", DESIGN_OK, status="draft")
    res = asyncio.run(orch.confirm_stage(REQ, "design", by="human", codebase_id=""))
    assert res.get("status") == "confirmed"


def test_build_sections_now_gated():
    """build 已声明 required_sections（2026-12-13 P2-D：构建变更说明 / 验证结果）——
    六个内置阶段中最后一个补上的。缺章必须给出带 guidance 的校验结果；
    此前「build 无契约 → noop」的断言随声明生效而失效。"""
    res = validate_required_sections(_stage("build"), DESIGN_OK)
    missing = {r["id"] for r in res if not r["ok"]}
    assert {"change_summary", "verify_result"} <= missing
    assert all(r.get("guidance") for r in res if not r["ok"])

    # 补齐两章后放行
    ok_doc = DESIGN_OK + "\n\n## 构建变更说明\n\n见变更清单。\n\n## 验证结果\n\n通过。\n"
    res_ok = validate_required_sections(_stage("build"), ok_doc)
    assert res_ok and all(r["ok"] for r in res_ok)


# ------------------------------------------------- plan 专属（L9：Mermaid 图门禁）
def test_plan_with_mermaid_passes():
    res = validate_required_sections(_stage("plan"), PLAN_OK)
    assert res, "plan 应返回校验结果"
    assert all(r["ok"] for r in res), [r for r in res if not r["ok"]]


def test_plan_missing_mermaid_is_blocked():
    """现状分析章节存在但缺 mermaid 图 → 门禁拦截（kind=malformed：有标题但形态不符，
    不自动补写，转人工）。这正是对「忘了画 Mermaid 图」这一最常见疏漏的拦截。"""
    res = _by_id("plan", PLAN_NO_MERMAID)
    assert res["status_analysis_with_diagram"]["ok"] is False
    assert res["status_analysis_with_diagram"]["kind"] == "malformed"


def test_plan_without_status_analysis_heading_is_missing():
    """连「代码库现状分析」章节都没写 → 纯缺章（kind=missing，可自动补写）。"""
    res = _by_id("plan", "# 产品规划文档\n\n## 功能清单\n- 登录\n")
    assert res["status_analysis_with_diagram"]["ok"] is False
    assert res["status_analysis_with_diagram"]["kind"] == "missing"
