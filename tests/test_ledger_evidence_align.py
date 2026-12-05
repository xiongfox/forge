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


def test_peer_unresearched_is_no_longer_exempt(tmp_path):
    """2026-11-24 反转：标了「未调研」不再是编造假路径的免检令牌。

    截图臆造条目的形态：一边标「⚠️ 未验证（本次未调研）」，一边填
    `AfterSaleOrderNoticeListener.java` 这种不存在的精确路径。这类必须照判臆造。
    """
    reset_index_cache()
    got = fabricated_evidence(
        ["jy-oms-service/src/main/java/com/jy/oms/biz/OrderPayCallbackServiceImpl.java"],
        _bindings(tmp_path), peer_unresearched=True)
    assert got and "OrderPayCallbackServiceImpl.java" in got[0]


def test_one_real_path_among_fakes_is_fabricated(tmp_path):
    """2026-11-24 二次收紧：引用的代码要先验证存在性——found>0 不再整体豁免。

    本侧真路径 + 对端假路径混在一条里，假路径照样判臆造。合法写法是根本不写核不到的
    引用（对端标「待对端调研确认」文字），而不是靠同行的真路径替假路径背书。
    """
    reset_index_cache()
    got = fabricated_evidence([
        "t_pay_service/src/main/java/com/jy/pay/YeshangCardPayService.java",
        "jy-oms-service/src/main/java/com/jy/oms/biz/OrderPayCallbackServiceImpl.java",
    ], _bindings(tmp_path))
    assert got and "OrderPayCallbackServiceImpl.java" in " ".join(got)
    # 真路径不应被误报
    assert not any("YeshangCardPayService" in g for g in got)


def test_symbol_only_fabricated_is_caught(tmp_path):
    """截图臆造：光写类名（无路径扩展名）也要核存在性，不能放过。"""
    reset_index_cache()
    got = fabricated_evidence(["AfterSaleNotifyReqDto、AfterSaleOrderNoticeListener"],
                              _bindings(tmp_path))
    assert "AfterSaleNotifyReqDto" in got
    assert "AfterSaleOrderNoticeListener" in got


def test_real_symbol_not_fabricated(tmp_path):
    """真实类名（库里有同名文件）核得到，不误杀。"""
    reset_index_cache()
    got = fabricated_evidence(["PayResultNotifyDto"], _bindings(tmp_path))
    assert got == []


def test_verified_path_covers_its_own_symbol(tmp_path):
    """真路径 + 同名符号不重复计缺失：`YeshangCardPayService.java` 里的同名类已核实。"""
    reset_index_cache()
    got = fabricated_evidence(
        ["t_pay_service/src/main/java/com/jy/pay/YeshangCardPayService.java:doPre()"],
        _bindings(tmp_path))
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


def test_peer_unresearched_entry_with_fake_path_downgraded(tmp_path):
    """2026-11-24 反转：带未调研标注但证据全假，照样降候选（不再是免检令牌）。"""
    reset_index_cache()
    entry = _formal_entry(peer_unresearched=True)
    out = LedgerSyncMixin._downgrade_fabricated(entry, _bindings(tmp_path))
    assert out["admission"] == ADMISSION_ABSENT
    assert "疑似臆造" in out["admission_reason"]


def test_screenshot_fabricated_entry_downgraded(tmp_path):
    """回归截图事故：对端未调研 + 借真实仓库名的精确假类路径 + 字段齐全 → 降候选。

    条目形态逐字复刻用户指出的臆造：
      `OMS_AFTERSALE_APPROVE_TOPIC` / `AfterSaleOrderNoticeListener.java` /
      `AfterSaleNotifyReqDto.java` / 「⚠️ 未验证（本次未调研该系统的代码）」。
    """
    reset_index_cache()
    fake_detail = (
        "字段：orderNo/afterSaleId/approveStatus（AfterSaleNotifyReqDto）；"
        "方向：售后服务 → 订单系统；时机：售后审批通过后；幂等：按 afterSaleId 去重；"
        "补偿：消费失败进重试队列；"
        "证据：jy-oms-open-platform/jy-oms-cloudt-adapter/src/main/java/com/jy/oms/"
        "openplatform/cloudt/listener/AfterSaleOrderNoticeListener.java、"
        "jy-oms-base-client/src/main/java/com/jy/oms/client/aftersale/dto/"
        "AfterSaleNotifyReqDto.java；⚠️ 未验证（本次未调研该系统的代码）"
    )
    entry = _formal_entry(
        iface="topic: OMS_AFTERSALE_APPROVE_TOPIC（AfterSaleOrderNoticeListener）",
        detail=fake_detail,
        evidence=[
            "jy-oms-open-platform/jy-oms-cloudt-adapter/src/main/java/com/jy/oms/"
            "openplatform/cloudt/listener/AfterSaleOrderNoticeListener.java",
            "jy-oms-base-client/src/main/java/com/jy/oms/client/aftersale/dto/"
            "AfterSaleNotifyReqDto.java",
        ],
        peer_unresearched=True,
    )
    out = LedgerSyncMixin._downgrade_fabricated(entry, _bindings(tmp_path))
    assert out["admission"] == ADMISSION_ABSENT
    assert "疑似臆造" in out["admission_reason"]


def test_bare_class_name_entry_downgraded(tmp_path):
    """截图臆造的另一种形态：证据栏只有光类名（无路径），也必须降候选。

    过去纯类名不产生缺失项 → 走「缺少证据」而非「臆造」；现在按文件 stem 核存在性，
    光写 `AfterSaleNotifyReqDto` 而库里无同名文件即臆造。
    """
    reset_index_cache()
    entry = _formal_entry(
        detail="字段：orderNo/approveStatus（AfterSaleNotifyReqDto）；方向：售后服务 → 订单系统；"
               "证据：AfterSaleNotifyReqDto；待对端调研确认",
        evidence=["AfterSaleNotifyReqDto"],
        peer_unresearched=True,
    )
    out = LedgerSyncMixin._downgrade_fabricated(entry, _bindings(tmp_path))
    assert out["admission"] == ADMISSION_ABSENT
    assert "疑似臆造" in out["admission_reason"]


def test_mixed_real_and_fake_path_entry_downgraded(tmp_path):
    """本侧真路径 + 对端假路径混在一条：假路径不再被真路径豁免，整条降候选。"""
    reset_index_cache()
    entry = _formal_entry(
        detail="方向：支付系统 → 订单系统；证据："
               "t_pay_service/src/main/java/com/jy/pay/YeshangCardPayService.java、"
               "jy-ass/src/main/java/com/jy/ass/PickupRequestDto.java",
        evidence=[
            "t_pay_service/src/main/java/com/jy/pay/YeshangCardPayService.java",
            "jy-ass/src/main/java/com/jy/ass/PickupRequestDto.java",
        ],
    )
    out = LedgerSyncMixin._downgrade_fabricated(entry, _bindings(tmp_path))
    assert out["admission"] == ADMISSION_ABSENT
    assert "疑似臆造" in out["admission_reason"]


