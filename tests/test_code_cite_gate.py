"""引用完整性门禁（`GateService._refs_gate` + `code_cite_mode`）：全阶段按形态拦。

用户口径（2026-12-06）：产出文档里凡引用代码，必须能定位到 文件 / 相对路径 / 行号，
贴出的代码块必须真是那个文件那一段。强度与注入分离：

  - `facts_mode`（off / consume / strict）：注入 + 按清单判「真不真」；
  - `code_cite_mode`（enforce / observe / off）：形态不合格时拦不拦。

本文件锁强度语义与三道豁免（存量 ≠ 造假、仓库不可读 ≠ 造假、清单式文件列表 ≠ 引用）。
"""

import pytest

from forge.stage_config import DOC_REFERENCE_KEY, FACTS_STAGE_ID
from conftest import CB_ORDER, REQ, make_orchestrator

SRC = "svc/src/main/java/com/x/order/OrderService.java"
BODY = (
    "package com.x.order;\n"
    "\n"
    "public class OrderService {\n"
    "    public String create(String no) { return no; }\n"
    "}\n"
)
_STAMP = {"sig": "a1b2c3d4e5f6", "chars": 120, "at": "2026-12-06T10:00:00"}


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    fp = root / SRC
    fp.parent.mkdir(parents=True, exist_ok=True)
    fp.write_text(BODY, encoding="utf-8")
    return root


@pytest.fixture
def bindings(repo):
    return [{"id": CB_ORDER, "name": "订单系统", "git_url": "git@example.com:o.git",
             "branch": "main", "local_path": str(repo)}]


@pytest.fixture
def orch(bindings):
    o = make_orchestrator(bindings=bindings[:1])
    o.state.put("research", CB_ORDER, f"# 调研\n\n结论：可实现。证据：{SRC}:4(create)\n",
                status="confirmed")
    o.state.put(FACTS_STAGE_ID, "", "", facts=[], new_decls=[], contract_only=[],
                signature="sig-1", status="materialized")
    return o


def _seed(o, stage_id: str, content: str, stamp=_STAMP, codebase_id: str = ""):
    rec = {"status": "draft"}
    if stamp is not None:
        rec["facts_stamp"] = dict(stamp)
    o.state.put(stage_id, codebase_id, content, **rec)


async def _block(o, stage_id: str):
    return await o._gate_service()._refs_gate(REQ, stage_id, o.get_stage(stage_id), None)


# ---------------------------------------------------------------------------
# 强度：enforce / observe / off
# ---------------------------------------------------------------------------

async def test_enforce_blocks_shape_issue_in_non_strict_stage(orch):
    """plan 是 consume（不按清单判假），但形态不全照样拦——这是本次改动的核心。"""
    _seed(orch, "plan", f"# 规划\n\n改造点见 `{SRC}`，需扩展 create 方法。\n")
    stage = orch.get_stage("plan")
    assert orch.facts_mode("plan", stage=stage) == "consume"
    block = await _block(orch, "plan")
    assert block and block["cite_mode"] == "enforce"
    assert [c["kind"] for c in block["cites"]] == ["no_line"]
    assert block["refs"] == []


async def test_observe_records_but_does_not_block(orch, monkeypatch):
    monkeypatch.setattr(orch, "facts_config",
                        dict(orch.facts_config or {}, cite_mode="observe"))
    _seed(orch, "design", f"# 设计\n\n见 `{SRC}`。\n")
    assert await _block(orch, "design") is None


async def test_off_does_not_block_consume_stage(orch, monkeypatch):
    monkeypatch.setattr(orch, "facts_config",
                        dict(orch.facts_config or {}, cite_mode="off"))
    _seed(orch, "plan", f"# 规划\n\n见 `{SRC}`。\n")
    assert await _block(orch, "plan") is None


async def test_stage_override_beats_global(orch, monkeypatch):
    """build 正文多由执行器产出、常含新建文件：给它 observe 就不拦，别改全局。"""
    monkeypatch.setattr(orch, "facts_config",
                        dict(orch.facts_config or {},
                             cite_mode="enforce", cite_stage_modes={"build": "observe"}))
    _seed(orch, "build", f"# 构建\n\n改 `{SRC}`。\n")
    assert await _block(orch, "build") is None


async def test_code_cite_is_orthogonal_to_facts_gate_switch(orch, monkeypatch):
    """总闸 `gate=false` 关的是「真伪判定」，各阶段一起收口（口径与旧版一致）。"""
    _seed(orch, "plan", f"# 规划\n\n见 `{SRC}`。\n")
    monkeypatch.setattr(orch, "facts_config", dict(orch.facts_config or {}, gate=False))
    assert await _block(orch, "plan") is None


# ---------------------------------------------------------------------------
# 三道豁免：不判就绝不拦
# ---------------------------------------------------------------------------

async def test_legacy_draft_without_stamp_is_not_judged(orch):
    """存量豁免：写作时手里没有清单 → 不追责（否则一开开关全库变红）。"""
    _seed(orch, "plan", f"# 规划\n\n见 `{SRC}`。\n", stamp=None)
    assert await _block(orch, "plan") is None


async def test_unreadable_repo_still_checks_shape(orch, monkeypatch):
    """仓库读不到只是「不能判存在性」，形态判据不需要仓库——该拦还得拦。"""
    async def _no_bindings(requirement_id):
        return []
    monkeypatch.setattr(orch, "ledger_bindings", _no_bindings)
    _seed(orch, "plan", f"# 规划\n\n见 `{SRC}`。\n")
    block = await _block(orch, "plan")
    assert block and [c["kind"] for c in block["cites"]] == ["no_line"]


async def test_file_list_section_is_not_a_reference(orch):
    """「上下文文件清单」列的是范围，不是「这里有一段代码」——不按引用要求行号。"""
    _seed(orch, "plan", f"# 规划\n\n## 涉及文件\n- {SRC}\n- {SRC}\n")
    assert await _block(orch, "plan") is None


async def test_decision_sections_are_not_judged(orch):
    """「待确认事项 / 已确认事项」是决策留痕，不是本阶段对既有代码的断言——
    真伪层与形态层都不得据此拦确认（遮罩边界必须同源）。

    2026-12-20 实测：用户确认过的旧待确认项原文引用了当初臆造的路径，重跑后由
    reconcile 回填进「已确认事项」；形态层若照判 file_missing，每次重跑都原样回填，
    确认被永久卡死。
    """
    _seed(orch, "plan",
          "# 规划\n\n## 方案\n改造 `svc/src/main/java/com/x/order/OrderService.java:4`。\n\n"
          "## 待确认事项\n- [ ] 是否复用 `svc/src/main/java/com/x/GhostService.java:9`？\n\n"
          "## 已确认事项\n"
          "- [x] `AlipayPayCallbackHandler`类的`handle()`方法"
          "（`src/main/java/com/pay/AlipayPayCallbackHandler.java:42`）处理支付宝支付回调\n"
          "  - 决策意见：与本次需求无关\n")
    assert await _block(orch, "plan") is None


async def test_design_planned_new_files_are_exempt_from_cite_gate(orch):
    """设计阶段「规划新增」的类不判缺行号（形态层与真伪层同一豁免边界）。

    设计稿按章节契约写 `[新建独立文件]` / `path（新增）`：文件尚未创建，既无行号
    也不在仓库里，不能按既有引用拦；未声明新增的路径仍按缺行号拦。
    """
    new = "svc/src/main/java/com/x/order/OrderPageVO.java"
    _seed(orch, "design", (
        "# 设计\n\n## 模块改动点\n"
        f"- 文件：`{new}` → 改动：`[新建独立文件]`。\n\n"
        "## 接口契约\n"
        f"响应改为新增 `{new}`（新增），承载订单分页数据。\n"
    ))
    assert await _block(orch, "design") is None

    # 对照：没声明新增的路径（段落里，非清单行）仍按缺行号拦
    _seed(orch, "design",
          "# 设计\n\n见 `svc/src/main/java/com/x/order/GhostService.java`。\n")
    block = await _block(orch, "design")
    assert block and [c["kind"] for c in block["cites"]] == ["no_line"]


# ---------------------------------------------------------------------------
# 代码围栏：贴出的代码必须真是那段
# ---------------------------------------------------------------------------

async def test_code_fence_without_citation_blocks(orch):
    _seed(orch, "design", "# 设计\n\n改造如下：\n\n```java\npublic class OrderService {}\n```\n")
    block = await _block(orch, "design")
    assert block and [c["kind"] for c in block["cites"]] == ["block_uncited"]


async def test_code_fence_with_citation_passes(orch):
    _seed(orch, "design",
          f"# 设计\n\n出处：{SRC}:3\n\n```java\npublic class OrderService {{\n```\n")
    assert await _block(orch, "design") is None


async def test_fence_mismatch_is_reported_as_such(orch):
    """文件真、行号在范围内，但贴的不是这段代码——必须与「文件不存在」可辨。"""
    _seed(orch, "design",
          f"# 设计\n\n出处：{SRC}:4\n\n```java\npublic class TotallyDifferent {{\n```\n")
    block = await _block(orch, "design")
    assert [c["kind"] for c in block["cites"]] == ["block_mismatch"]


# ---------------------------------------------------------------------------
# 反馈与放行
# ---------------------------------------------------------------------------

async def test_block_payload_carries_structured_cites(orch):
    """409 必须带结构化明细（kind / token / suggest），否则前端只能报「有 N 条」。"""
    _seed(orch, "plan", f"# 规划\n\n见 `{SRC}`。\n")
    block = await _block(orch, "plan")
    assert block["name"] == "代码引用完整性"
    assert block["cite_counts"]["no_line"] == 1
    assert block["items"] and "行号" in block["items"][0]["text"]
    assert block["cites"][0]["path"] == SRC


_PLAN_DOC = (
    "# 规划\n\n"
    "## 一、代码库现状分析\n\n"
    "```mermaid\nflowchart LR\n  A-->B\n```\n\n"
    "## 二、需求规模评估\n\n"
    "判定：Feature。影响面集中在订单侧，无新建能力。\n\n"
    f"改造点见 `{SRC}`，需扩展 create 方法。\n"
)


async def test_accept_refs_still_releases(orch):
    """带责放行通道不变：形态问题也能放行，理由留痕。"""
    _seed(orch, "plan", _PLAN_DOC)
    res = await orch.confirm_stage(REQ, "plan", by="human",
                                   accept_refs=True, accept_refs_reason="先放行，下一轮补行号")
    assert res["status"] == "confirmed"
