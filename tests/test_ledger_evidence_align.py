"""证据臆造唯一判据 + 候选路径建议 + 入账准入降级的回归锁（2026-11-19）。

背景：research 产出里模型会编造「仓库里根本不存在」的代码路径（实测
`jy-oms-service/...PayResultNotifyDto.java`）。三道能力共用 evidence.fabricated_evidence
这一条判据，避免 research 门禁与入账准入各写一套而漂移：
  1. fabricated_evidence：确证臆造才返回缺失路径，宁可不判不可误杀；
  2. suggest_paths：给出仓库内最可能的真实路径（仅提示，不改写）；
  3. LedgerSyncMixin._downgrade_fabricated：假证据的正式条目降候选池。
"""

from pathlib import Path

from forge.ledger.evidence import (
    fabricated_evidence,
    reset_index_cache,
    suggest_paths,
)
from forge.ledger.mixin_sync import LedgerSyncMixin
from forge.ledger.common import ADMISSION_ABSENT, ADMISSION_BILATERAL

SRC = {"id": "cb_pay", "name": "支付系统"}
PEER = {"id": "cb_order", "name": "订单系统"}


def _repo(tmp_path: Path, name: str, files: dict) -> Path:
    root = tmp_path / name
    for rel, body in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")
    return root


def _bindings(tmp_path: Path):
    pay = _repo(tmp_path, "pay", {
        "t_pay_service/src/main/java/com/jy/pay/YeshangCardPayService.java": "class A {}",
    })
    order = _repo(tmp_path, "order", {
        "jy-oms-client/src/main/java/com/jy/oms/client/order/dto/PayResultNotifyDto.java": "class DTO {}",
    })
    return [dict(SRC, local_path=str(pay)), dict(PEER, local_path=str(order))]


# ----------------------- fabricated_evidence -----------------------

def test_real_path_not_fabricated(tmp_path):
    reset_index_cache()
    got = fabricated_evidence(
        ["t_pay_service/src/main/java/com/jy/pay/YeshangCardPayService.java:doPre()"],
        _bindings(tmp_path))
    assert got == []


def test_fabricated_path_detected(tmp_path):
    reset_index_cache()
    got = fabricated_evidence(
        ["jy-oms-service/src/main/java/com/jy/oms/biz/OrderPayCallbackServiceImpl.java"],
        _bindings(tmp_path))
    assert got and "OrderPayCallbackServiceImpl.java" in got[0]


def test_peer_unresearched_is_exempt(tmp_path):
    """对端待调研豁免：即使路径找不到也不判臆造。"""
    reset_index_cache()
    got = fabricated_evidence(
        ["jy-oms-service/src/main/java/com/jy/oms/biz/OrderPayCallbackServiceImpl.java"],
        _bindings(tmp_path), peer_unresearched=True)
    assert got == []


def test_one_real_path_among_fakes_is_not_fabricated(tmp_path):
    """本侧真实 + 对端假路径是合规写法，found>0 不判臆造。"""
    reset_index_cache()
    got = fabricated_evidence([
        "t_pay_service/src/main/java/com/jy/pay/YeshangCardPayService.java",
        "jy-oms-service/src/main/java/com/jy/oms/biz/OrderPayCallbackServiceImpl.java",
    ], _bindings(tmp_path))
    assert got == []


def test_empty_evidence_not_fabricated(tmp_path):
    """纯类名 / 无证据不在这判（交给「缺少代码依据」门禁）。"""
    reset_index_cache()
    assert fabricated_evidence([], _bindings(tmp_path)) == []


# ----------------------- suggest_paths -----------------------

def test_suggest_paths_returns_real_nearby_path(tmp_path):
    """写歪的路径给出仓库内真实相近路径（basename 命中）。"""
    reset_index_cache()
    sugg = suggest_paths(
        ["src/main/java/com/jy/oms/client/order/dto/PayResultNotifyDto.java"],
        _bindings(tmp_path))
    assert "src/main/java/com/jy/oms/client/order/dto/PayResultNotifyDto.java" in sugg
    picks = sugg["src/main/java/com/jy/oms/client/order/dto/PayResultNotifyDto.java"]
    assert any("PayResultNotifyDto.java" in p for p in picks)


def test_suggest_paths_no_match_returns_empty(tmp_path):
    reset_index_cache()
    sugg = suggest_paths(["com/zzz/NoSuchThing.java"], _bindings(tmp_path))
    assert sugg.get("com/zzz/NoSuchThing.java", []) == []


# ----------------------- 入账准入降级 -----------------------

def _formal_entry(**overrides):
    entry = {
        "admission": ADMISSION_BILATERAL,
        "iface_verified": None,
        "peer_unresearched": False,
        "detail": "方向：支付系统 → 订单系统；证据：jy-oms-service/src/main/java/com/jy/oms/biz/OrderPayCallbackServiceImpl.java",
        "evidence": ["jy-oms-service/src/main/java/com/jy/oms/biz/OrderPayCallbackServiceImpl.java"],
    }
    entry.update(overrides)
    return entry


def test_fabricated_formal_entry_downgraded(tmp_path):
    reset_index_cache()
    out = LedgerSyncMixin._downgrade_fabricated(_formal_entry(), _bindings(tmp_path))
    assert out["admission"] == ADMISSION_ABSENT
    assert "疑似臆造" in out["admission_reason"]


def test_real_evidence_formal_entry_kept(tmp_path):
    reset_index_cache()
    entry = _formal_entry(
        detail="方向：支付系统 → 订单系统；证据：t_pay_service/src/main/java/com/jy/pay/YeshangCardPayService.java",
        evidence=["t_pay_service/src/main/java/com/jy/pay/YeshangCardPayService.java"])
    out = LedgerSyncMixin._downgrade_fabricated(entry, _bindings(tmp_path))
    assert out["admission"] == ADMISSION_BILATERAL


def test_iface_verified_entry_not_downgraded(tmp_path):
    """接口本体已被代码双侧命中：证据路径写歪也不误杀。"""
    reset_index_cache()
    entry = _formal_entry(iface_verified=True)
    out = LedgerSyncMixin._downgrade_fabricated(entry, _bindings(tmp_path))
    assert out["admission"] == ADMISSION_BILATERAL


def test_peer_unresearched_entry_not_downgraded(tmp_path):
    reset_index_cache()
    entry = _formal_entry(peer_unresearched=True)
    out = LedgerSyncMixin._downgrade_fabricated(entry, _bindings(tmp_path))
    assert out["admission"] == ADMISSION_BILATERAL
