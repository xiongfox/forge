"""脱敏导出器：真实台账 → 可进基线的黄金集（系统名 / 路径 / 需求名必须消失）。

这条守的是「开源同步」红线：黄金集要能复现判定（接口名 / 文件名保留），
但不能带出内网系统名、目录结构与需求信息。
"""

import importlib.util
import json
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "export_ledger_corpus.py"
_spec = importlib.util.spec_from_file_location("export_ledger_corpus", _SCRIPT)
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)


PAYLOAD = {
    "requirement": {"id": "req-9f3c", "name": "云流支付改造"},
    "entries": [
        {
            "id": "C-7", "iface": "POST /pos/pay",
            "detail": "方向：订单系统 → 支付系统；字段：orderNo；证据："
                      "acme-oms/src/main/java/com/acme/oms/OrderClient.java:42",
            "details": {"订单系统": "字段：orderNo", "支付系统": "字段：orderNo"},
            "caller": "订单系统", "callee": "支付系统",
            "caller_id": "codebase:oms", "callee_id": "codebase:pay",
            "evidence": ["acme-oms/src/main/java/com/acme/oms/OrderClient.java:42"],
            "status": "confirmed", "edited_by": "human", "version": 3,
            "evidence_sides": {"codebase:oms": ["acme-oms/.../OrderClient.java"],
                               "codebase:pay": ["t-payment/.../PosPayController.java"]},
        }
    ],
    "removed_history": [{"iface": "POST /notify/vendorx", "fingerprint": "abc123"}],
}


def test_export_desensitizes_names_paths_and_ids():
    corpus = _mod.export([PAYLOAD])
    text = json.dumps(corpus, ensure_ascii=False)
    # 真实系统名 / 需求名 / 内网目录 / 包路径都不许出现
    for leaked in ("订单系统", "支付系统", "云流", "req-9f3c", "acme-oms", "com/acme", "com.acme"):
        assert leaked not in text, f"脱敏失败：{leaked} 仍在导出里"
    # 判定特征必须保留：接口名 + 文件名（类名是判定依据）
    case = corpus["cases"][0]
    assert case["entries"][0]["iface"] == "POST /pos/pay"
    assert any("OrderClient.java" in str(x) for x in case["entries"][0]["evidence"])
    # 系统名占位化且与 details 的键一致
    assert set(case["entries"][0]["details"]) == {"S1", "S2"}


def test_export_keeps_labels_from_existing_evidence():
    """标签复用现成留痕（confirmed / edited / conflict），不另做标注工具。"""
    corpus = _mod.export([PAYLOAD])
    assert corpus["cases"][0]["labels"] == {"C-7": ["confirmed", "edited"]}
    assert corpus["cases"][0]["removed"][0]["iface"] == "POST /notify/vendorx"


def test_export_is_deterministic():
    a = json.dumps(_mod.export([PAYLOAD]), ensure_ascii=False, sort_keys=True)
    b = json.dumps(_mod.export([PAYLOAD]), ensure_ascii=False, sort_keys=True)
    assert a == b
