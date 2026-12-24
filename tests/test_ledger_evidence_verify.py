"""台账层两道「确定性」防线：

1. **证据真实性**（`ledger/evidence.py`）：写了证据 ≠ 证据真实。模型会给出
   `order-api/src/main/java/com/x/order/dto/OrderCreateReq.java` 这种编造路径
   （`com/x/order` 是占位包名），假契约入账后下游会照着不存在的接口施工。
2. **未调研系统不得判缺口**（`ledger/research.py::_scope_verdict_lines`）：按系统推进时
   上下文只有本系统代码，对端系统「没看到」不等于「不存在」。实测结论写
   「缺口主要集中在订单系统侧的支付方式字段扩展」、影响范围写
   「订单系统：需扩展支付方式字段（PaymentWayEnum.YESHANG_CARD_PAY(56)）」——
   而列出的正是对端已存在的枚举。
"""

from pathlib import Path

from forge.ledger.evidence import unverifiable_evidence, reset_index_cache
from forge.ledger.research import _scope_verdict_lines, inspect_research_interaction

SRC = {"id": "cb_pay", "name": "支付系统"}
PEER = {"id": "cb_order", "name": "订单系统"}


# ----------------------- 假仓库 -----------------------

def _repo(tmp_path: Path, name: str, files: dict) -> Path:
    root = tmp_path / name
    for rel, body in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")
    return root


def _bindings(tmp_path: Path):
    pay = _repo(tmp_path, "pay", {
        # 行 1 含 doPre / doPay 两个方法名，供「证据:行号(方法)」的符号交叉核对
        "t_pay_service/src/main/java/com/jy/pay/YeshangCardPayService.java":
            "class YeshangCardPayService { void doPre() {} void doPay() {} }",
        "t_pay_common/src/main/resources/sql/yeshang_card_migration.sql": "-- sql",
    })
    order = _repo(tmp_path, "order", {
        "jy-oms-client/src/main/java/com/jy/oms/client/order/enumerate/PaymentWayEnum.java": "enum B {}",
        "order-core/src/main/java/com/jy/oms/mq/listener/OrderRefundListener.java": "class C {}",
    })
    return [dict(SRC, local_path=str(pay)), dict(PEER, local_path=str(order))]


# ----------------------- 证据真实性 -----------------------

def test_real_path_passes(tmp_path):
    reset_index_cache()
    checked, missing = unverifiable_evidence(
        ["t_pay_service/src/main/java/com/jy/pay/YeshangCardPayService.java:doPre()"],
        _bindings(tmp_path))
    assert checked is True
    assert missing == []


def test_fabricated_paths_are_all_caught(tmp_path):
    """三条编造路径必须全部检出——不能靠「文件名存在」放行。"""
    reset_index_cache()
    fake = [
        "order-api/src/main/java/com/x/order/dto/OrderCreateReq.java",
        # 文件名真实但目录编造（真实在 jy-oms/mq/listener/ 下）
        "order-core/src/main/java/com/x/order/mq/OrderRefundListener.java",
        "order-core/src/main/java/com/x/order/controller/PayQueryController.java",
    ]
    checked, missing = unverifiable_evidence(fake, _bindings(tmp_path))
    assert checked is True
    # 三条假路径必须全部出现在缺失里；2026-11-24 起纯类名符号也核，可能同时报符号，
    # 所以按「每条假路径都在」断言，而不是精确计数。
    for rel in ("OrderCreateReq.java", "OrderRefundListener.java", "PayQueryController.java"):
        assert any(rel in m for m in missing), (rel, missing)


def test_missing_module_prefix_still_passes(tmp_path):
    """模型漏写模块前缀（只给 src/main/java/...）时应容忍，不误杀真实证据。"""
    reset_index_cache()
    checked, missing = unverifiable_evidence(
        ["src/main/java/com/jy/pay/YeshangCardPayService.java"], _bindings(tmp_path))
    assert checked is True and missing == []


def test_gives_up_when_a_binding_has_no_local_path(tmp_path):
    """任一绑定库没 clone 时无法排除「路径属于那个库」，必须放弃判定而不是误杀。"""
    reset_index_cache()
    binds = _bindings(tmp_path)
    binds[0] = dict(SRC)          # 支付系统没给 local_path
    checked, missing = unverifiable_evidence(
        ["t_pay_service/src/main/java/com/jy/pay/YeshangCardPayService.java"], binds)
    assert checked is False and missing == []


def test_symbol_only_evidence_is_existence_checked(tmp_path):
    """2026-11-24 收紧：纯类名也按库内文件 stem 核存在性——真实类名核得到。"""
    reset_index_cache()
    checked, missing = unverifiable_evidence(["YeshangCardPayService"], _bindings(tmp_path))
    assert checked is True and missing == []


def test_fabricated_symbol_is_caught(tmp_path):
    """光写不存在的类名（`AfterSaleNotifyReqDto`）必须被核出，不再跳过。"""
    reset_index_cache()
    checked, missing = unverifiable_evidence(["AfterSaleNotifyReqDto"], _bindings(tmp_path))
    assert checked is True and "AfterSaleNotifyReqDto" in missing


def test_external_class_symbol_is_not_missing(tmp_path):
    """JDK / 第三方类的符号（`HttpServletRequest` 等）本地仓库本就没有定义，不判缺失。"""
    reset_index_cache()
    checked, missing = unverifiable_evidence(["HttpServletRequest"], _bindings(tmp_path))
    assert checked is True and missing == []
    checked, missing = unverifiable_evidence(["AfterSaleNotifyReqDto"], _bindings(tmp_path))
    assert checked is True and "AfterSaleNotifyReqDto" in missing


def test_repo_imported_external_symbol_is_not_missing(tmp_path):
    """仓库 import 过的内部框架类（`FrameworkClient`）：没有同名本地文件也不算缺失。"""
    reset_index_cache()
    binds = _bindings(tmp_path)
    checked, missing = unverifiable_evidence(["FrameworkClient"], binds)
    assert checked is True and "FrameworkClient" in missing

    p = (Path(binds[0]["local_path"]) / "t_pay_service/src/main/java/com/jy/pay/UseFramework.java")
    p.write_text("import com.jy.framework.FrameworkClient;\n"
                 "class UseFramework { FrameworkClient client; }\n", encoding="utf-8")
    reset_index_cache()
    checked, missing = unverifiable_evidence(["FrameworkClient"], binds)
    assert checked is True and missing == []


def test_one_real_path_does_not_cover_fake_path(tmp_path):
    """真路径 + 对端假路径：假路径不再被 found>0 豁免。"""
    reset_index_cache()
    checked, missing = unverifiable_evidence([
        "t_pay_service/src/main/java/com/jy/pay/YeshangCardPayService.java",
        "order-core/src/main/java/com/x/order/dto/OrderCreateReq.java",
    ], _bindings(tmp_path))
    assert checked is True
    assert any("OrderCreateReq.java" in m for m in missing)
    assert not any("YeshangCardPayService" in m for m in missing)


# ----------------------- 未调研系统判缺口 -----------------------

def test_verdict_in_conclusion_chapter_is_caught():
    """「可行性结论」章**必须**参与扫描——它是最容易下越界结论的地方。"""
    text = (
        "# 报告\n\n## 可行性结论\n"
        "结论：已实现，缺口如下。缺口主要集中在订单系统侧的支付方式字段扩展。\n\n"
        "## 业务影响范围\n- 支付系统：复用现有实现\n"
    )
    hits = _scope_verdict_lines(text, SRC, [SRC, PEER])
    assert len(hits) == 1 and "订单系统" in hits[0]


def test_verdict_in_impact_chapter_is_caught():
    text = ("# 报告\n\n## 业务影响范围\n"
            "- **订单系统**：需扩展支付方式字段（PaymentWayEnum.YESHANG_CARD_PAY(56)）\n")
    hits = _scope_verdict_lines(text, SRC, [SRC, PEER])
    assert len(hits) == 1 and "需扩展" in hits[0]


def test_interaction_chapter_is_exempt():
    """交互章必须能提对端系统（台账素材来源），不参与越界扫描。"""
    text = (
        "# 报告\n\n## 跨代码库数据交互\n"
        "| 接口/事件 | 对端系统 | 契约要点 |\n| --- | --- | --- |\n"
        "| 订单创建 | 订单系统 | 待对端调研确认，订单系统侧字段缺失 |\n"
    )
    assert _scope_verdict_lines(text, SRC, [SRC, PEER]) == []


def test_explicit_unverified_wording_is_exempt():
    """已按新规则标注「未验证 / 待确认」的，不算违规——否则合规改写也会被拦。"""
    text = ("# 报告\n\n## 可行性结论\n"
            "订单系统侧是否有缺口：⚠️ 未验证（本次未调研该系统的代码）。\n"
            "订单系统是否需要新增字段：待确认。\n")
    assert _scope_verdict_lines(text, SRC, [SRC, PEER]) == []


def test_single_system_requirement_has_no_peers():
    """需求只绑一个系统时不存在「未调研对端」，不应产生任何结论。"""
    text = "# 报告\n\n## 可行性结论\n本系统存在缺口，需新增接口。\n"
    assert _scope_verdict_lines(text, SRC, [SRC]) == []


# ----------------------- 门禁集成 -----------------------

def _report(extra: str = "") -> str:
    return (
        "# 需求调研报告\n\n## 可行性结论\n结论：已实现。\n\n"
        "## 跨代码库数据交互\n"
        "| 接口/事件 | 对端系统 | 契约要点 |\n| --- | --- | --- |\n"
        "| POST /api/order/create | 订单系统 | 方向：支付系统 → 订单系统；"
        "证据：t_pay_service/src/main/java/com/jy/pay/YeshangCardPayService.java:1(doPre) |\n"
        + extra
    )


def test_gate_passes_clean_report(tmp_path):
    reset_index_cache()
    res = inspect_research_interaction(
        _report(), SRC, _bindings(tmp_path), require_evidence=True, require_direction=True)
    assert res["ok"] is True, res["issues"]
    assert res["scope_ok"] is True


def test_gate_blocks_fabricated_evidence(tmp_path):
    reset_index_cache()
    text = _report().replace(
        "t_pay_service/src/main/java/com/jy/pay/YeshangCardPayService.java:1(doPre)",
        "order-api/src/main/java/com/x/order/dto/OrderCreateReq.java")
    res = inspect_research_interaction(
        text, SRC, _bindings(tmp_path), require_evidence=True, require_direction=True)
    assert res["ok"] is False
    hit = next(i for i in res["issues"] if "找不到" in i and "疑似臆造" in i)
    assert "疑似 / 可能 / 推测" in hit  # 反馈里明确堵住 hedge 前缀


def test_gate_blocks_peer_fake_path_even_when_own_side_verified(tmp_path):
    """2026-11-24 二次收紧：本侧真路径 + 对端假路径混写，假的照样打回。

    对端未调研的正确写法是标「待对端调研确认」文字、不写具体路径/类名；写了一个核不到的
    对端路径，就是在引用未经核实的代码，同行有真路径也不豁免。
    """
    reset_index_cache()
    text = _report().replace(
        "YeshangCardPayService.java:1(doPre)",
        "YeshangCardPayService.java:1(doPre)、t_order_common/src/main/java/com/jy/order/"
        "dto/OrderCreateReq.java")
    res = inspect_research_interaction(
        text, SRC, _bindings(tmp_path), require_evidence=True, require_direction=True)
    assert any("疑似臆造" in i and "OrderCreateReq" in i for i in res["issues"]), res["issues"]


def test_negated_gap_wording_is_not_a_violation(tmp_path):
    """「（当前无缺口）」说的是没问题，不能被关键词一刀切成违规。"""
    reset_index_cache()
    text = _report("\n## 业务影响范围\n"
                   "- 变更：若需新增字段，需同步更新订单系统（当前无缺口）\n")
    res = inspect_research_interaction(
        text, SRC, _bindings(tmp_path), require_evidence=True, require_direction=True)
    assert res["scope_ok"] is True, res["issues"]


def test_gate_blocks_verdict_on_unscanned_system(tmp_path):
    reset_index_cache()
    # 必须落在交互章之外（交互章提对端系统是合法的），单独起「业务影响范围」章
    text = _report("\n## 业务影响范围\n- **订单系统**：需扩展支付方式字段\n")
    res = inspect_research_interaction(
        text, SRC, _bindings(tmp_path), require_evidence=True, require_direction=True)
    assert res["ok"] is False
    assert res["scope_ok"] is False
    assert any("未调研的系统" in i for i in res["issues"])


def test_gate_allows_own_side_evidence_with_peer_pending(tmp_path):
    """2026-11-24：合法写法是「本侧真实证据 + 对端细节标待确认」，不是「对端假路径 + 标注」。

    靠 found>0 幸免——本侧路径可核实，不需要「未调研」标注豁免。
    """
    reset_index_cache()
    text = _report("| 订单回调 | 订单系统 | 方向：订单系统 → 支付系统；"
                   "证据：t_pay_service/src/main/java/com/jy/pay/YeshangCardPayService.java:1(doPay)；"
                   "对端接口 / 字段待对端调研确认 |\n")
    res = inspect_research_interaction(
        text, SRC, _bindings(tmp_path), require_evidence=True, require_direction=True)
    assert res["scope_ok"] is True
    assert not any("疑似臆造" in i for i in res["issues"]), res["issues"]


def test_gate_rejects_fake_path_even_with_unverified_note(tmp_path):
    """2026-11-24 反转：标了「待对端调研确认」却填不存在的路径，照样打回（臆造）。

    截图事故形态：`AfterSaleOrderNoticeListener.java` 这类精确假路径 + 「本次未调研」标注。
    """
    reset_index_cache()
    text = _report("| 售后审批通知 | 订单系统 | 方向：售后系统 → 订单系统；"
                   "字段：orderNo/afterSaleId（AfterSaleNotifyReqDto）；"
                   "证据：jy-oms-open-platform/src/main/java/com/x/AfterSaleOrderNoticeListener.java；"
                   "本次未调研该系统的代码 |\n")
    res = inspect_research_interaction(
        text, SRC, _bindings(tmp_path), require_evidence=True, require_direction=True)
    assert any("疑似臆造" in i for i in res["issues"]), res["issues"]
