"""「需求调研阶段不做规划」职责边界判据的回归锁（2026-11-20 反转）。

原则：调研只记录现状事实；「需新建 / 需改造 / 新增待实现」等规划内容由 Plan / Design
阶段完成，不属调研产出。上一轮曾试图「让规划内容合规化」（补词表 + 找假路径），
方向错误已回退；本文件锁住反转后的语义：

  1. planning_in_research：纯文本判据，带规划标记即命中——**真实路径的规划内容也命中**
     （核心反转：不再是"路径真就放行"），不依赖代码库、不看对端豁免；
  2. 现状真实路径、对端待确认标注（无规划标记）不命中，不误伤；
  3. research 门禁：规划内容被拦，报「规划内容」而非「疑似臆造」；
  4. 入账准入：规划内容（含 designed 通道）降为候选，进不了正式契约表；
  5. NEW_IFACE_HINT_RE 已回退，不再认「需新建 / 需改造」。
"""

from pathlib import Path

from forge.ledger.evidence import planning_in_research
from forge.ledger.endpoints import NEW_IFACE_HINT_RE
from forge.ledger.mixin_sync import LedgerSyncMixin
from forge.ledger.common import ADMISSION_ABSENT, ADMISSION_DESIGNED


# 截图三条臆测接口的证据原文（真实路径写法 + 规划标记）
FAKE_PUSH = ("需新建 jy-oms-open-platform/jy-oms-cloudt-adapter/src/main/java/"
             "com/jy/oms/openplatform/jpy/client/JpyFulfillmentOpenPlatformClient.java")
FAKE_CALLBACK = ("需新建 jy-oms-open-platform/jy-oms-cloudt-adapter/src/main/java/"
                 "com/jy/oms/openplatform/jpy/controller/JpyFulfillController.java")
FAKE_REFUND = ("需改造 jy-oms-service-refund/src/main/java/"
               "com/jy/oms/biz/refund/annotation/AfterSaleProcessor.java")
# 真实存在的现状路径（无规划标记）—— 必须不命中
REAL_PATH = ("jy-oms-service-refund/src/main/java/"
             "com/jy/oms/biz/refund/annotation/RefundProcessor.java")


# ----------------------- planning_in_research -----------------------

def test_three_planning_entries_detected():
    """截图三条规划内容全部命中，返回命中的规划标记词。"""
    for fake in (FAKE_PUSH, FAKE_CALLBACK, FAKE_REFUND):
        marks = planning_in_research([fake])
        assert marks, f"应判规划内容：{fake}"


def test_real_path_with_new_marker_still_detected(tmp_path):
    """核心反转：路径真实存在 + 需改造标记，仍判规划（阶段错位与路径真假无关）。"""
    root = tmp_path / "jy-oms"
    real = REAL_PATH
    p = root / real
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("class RefundProcessor {}\n", encoding="utf-8")
    marked = "需改造 " + real
    assert planning_in_research([marked])  # 判据纯文本，不看路径是否存在


def test_canonical_status_declaration_also_detected():
    """状态声明占位「新增（代码中尚无，待实现）」也属于规划，命中。"""
    assert planning_in_research(["新增（代码中尚无，待实现）"])
    assert planning_in_research(["改造（代码中尚无，待实现）"])


def test_real_current_path_not_detected():
    """现状真实路径（无规划标记）—— 不命中，不误伤。"""
    assert planning_in_research([REAL_PATH]) == []


def test_peer_unresearched_marker_not_detected():
    """对端未调研的合法标注「待对端调研确认」不含规划标记——不命中。"""
    assert planning_in_research(["待对端调研确认 peer-system/src/main/java/com/peer/XClient.java"]) == []
    assert planning_in_research(["本次未调研该系统的代码，字段待确认"]) == []


def test_no_bindings_needed():
    """判据不依赖代码库：空 bindings 场景下依然能判（签名已不带 bindings）。"""
    assert planning_in_research([FAKE_PUSH])


# ----------------------- research 门禁集成 -----------------------

def _doc(evidence_line: str) -> str:
    return """# 跨代码库数据交互

flow 三方履约 = 订单系统 → 鲸品云

| 接口/事件 | 对端系统 | 契约要点 |
| --- | --- | --- |
| POST /fulfillment/pushOrder | 鲸品云 | 字段：orderNo；方向：订单系统 → 鲸品云；证据：""" + evidence_line + " |\n"


def _bindings():
    source = {"id": "cb_order", "name": "订单系统", "local_path": ""}
    peer = {"id": "cb_jp", "name": "鲸品云", "local_path": ""}
    return source, [source, peer]


def test_research_gate_blocks_planning_content():
    """集成后：规划内容被拦，报「规划内容」而非「疑似臆造」。"""
    from forge.ledger.research import inspect_research_interaction

    source, binds = _bindings()
    res = inspect_research_interaction(_doc(FAKE_PUSH), source, binds,
                                       require_evidence=True, require_direction=False)
    assert res["ok"] is False
    assert any("规划内容" in i for i in res["issues"])


def test_research_gate_allows_real_current_interaction():
    """集成后：现状真实交互（无规划标记）放行，不报规划也不报臆造。"""
    from forge.ledger.research import inspect_research_interaction

    source, binds = _bindings()
    res = inspect_research_interaction(_doc("待对端调研确认"), source, binds,
                                       require_evidence=True, require_direction=False)
    assert not any("规划内容" in i for i in res["issues"])
    assert not any("疑似臆造" in i for i in res["issues"])


# ----------------------- 入账准入降级 -----------------------

def test_designed_entry_with_planning_content_downgraded():
    """designed 通道（新增接口）的规划内容也要降候选——进不了正式契约表。"""
    entry = {
        "admission": ADMISSION_DESIGNED,
        "iface_verified": None,
        "peer_unresearched": True,
        "detail": "方向：订单系统 → 鲸品云；证据：" + FAKE_PUSH,
        "evidence": [FAKE_PUSH],
    }
    out = LedgerSyncMixin._downgrade_fabricated(entry, [])
    assert out["admission"] == ADMISSION_ABSENT
    assert "规划内容" in out["admission_reason"]


def test_real_current_entry_not_downgraded():
    """现状真实条目（无规划标记）不被降级。"""
    entry = {
        "admission": ADMISSION_DESIGNED,
        "iface_verified": True,
        "detail": "方向：订单系统 → 鲸品云；证据：" + REAL_PATH,
        "evidence": [REAL_PATH],
    }
    out = LedgerSyncMixin._downgrade_fabricated(entry, [])
    assert out["admission"] == ADMISSION_DESIGNED


# ----------------------- NEW_IFACE_HINT_RE 词表已回退 -----------------------

def test_new_iface_hint_no_longer_matches_planning_wording():
    """「需新建 / 需改造」不再是豁免词——规划内容不该出现在调研产出。"""
    assert not NEW_IFACE_HINT_RE.search("需新建")
    assert not NEW_IFACE_HINT_RE.search("需改造")
    assert not NEW_IFACE_HINT_RE.search("待新建")


def test_new_iface_hint_still_matches_original_wording():
    """原词表仍认「新增 / 待实现」等（下游契约语境的合法声明）。"""
    assert NEW_IFACE_HINT_RE.search("新增（代码中尚无，待实现）")
    assert NEW_IFACE_HINT_RE.search("新增接口")
    assert NEW_IFACE_HINT_RE.search("待实现")
