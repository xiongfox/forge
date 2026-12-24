"""检测器变异回归：对每个**干净样本**注入一类已知错误，要求**指定检测器**必中。

为什么需要（2026-12-06 台账准确性方案 L4，借 mutmut / stryker 的思想）
--------------------------------------------------------------------
「判定变准了」不能靠自述。这里给每个检测器配一组机械变异体：
  - 干净样本必须产生 **0 条 finding**（噪声基线，否则「命中」毫无意义）；
  - 每个变异体必须被**指定的那一个**检测器命中（不是「随便哪道门拦下了」）。

不需要真实仓库、不需要模型 —— 全部在临时目录里构造最小样本，可进 CI。
"""

import json

from pathlib import Path
from typing import Any, Callable, Dict, List, Tuple

from forge.ledger.contract import entry_contract
from forge.ledger.endpoints import clear_iface_cache, verify_iface
from forge.ledger.evidence import (
    fabricated_code_lines,
    fabricated_evidence,
    planning_in_research,
    reset_index_cache,
)
from forge.ledger.flow import iface_key, same_iface
from forge.ledger.merge import merge_entries

CORPUS = Path(__file__).parent / "corpus"


# ---------------------------------------------------------------------------
# 干净样本：所有检测器都必须「静默」
# ---------------------------------------------------------------------------

CLEAN_SIDES = {
    "订单系统": ("字段：orderNo、amount；时机：同步返回；幂等：以 orderNo 去重；"
               "补偿：失败重试 3 次"),
    "支付系统": ("字段：orderNo、amount；时机：同步返回；幂等：以 orderNo 去重；"
               "补偿：失败重试 3 次"),
}
CLEAN_ENTRY = {"iface": "POST /pay/pos", "details": dict(CLEAN_SIDES)}

CLEAN_SERVICE_REL = "jy-pay/src/main/java/com/jy/pay/PosPayController.java"
CLEAN_SERVICE_SRC = (
    "package com.jy.pay;\n"                                     # L1
    "\n"                                                        # L2
    "@RestController\n"                                         # L3
    "@RequestMapping(\"/pos\")\n"                               # L4
    "public class PosPayController {\n"                         # L5
    "    @PostMapping(\"/pay\")\n"                              # L6
    "    public Resp singlePay(Body body) { return null; }\n"   # L7
    "}\n"
)


def _repo(tmp: Path) -> Dict[str, Any]:
    root = tmp / "t-payment"
    p = root / CLEAN_SERVICE_REL
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(CLEAN_SERVICE_SRC, encoding="utf-8")
    return {"id": "codebase:pay", "name": "支付系统", "local_path": str(root)}


def _entries_two_sides(**over: Any) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """一对「同一端点、两侧各报一次」的条目（归并变异体的基底）。"""
    base = {
        "iface": "POST /pay/pos", "detail": CLEAN_SIDES["支付系统"],
        "source": "支付系统", "source_id": "codebase:pay",
        "caller_id": "codebase:order", "callee_id": "codebase:pay",
        "pair": ["codebase:order", "codebase:pay"],
        "status": "draft", "version": 1,
    }
    existing = [{"id": "C-1", **base}]
    incoming = {
        "iface": "POST /pay/pos", "detail": CLEAN_SIDES["订单系统"],
        "source": "订单系统", "source_id": "codebase:order",
        "caller_id": "codebase:order", "callee_id": "codebase:pay",
        "pair": ["codebase:order", "codebase:pay"],
    }
    incoming.update(over)
    return incoming, existing


def _rule_ids(entry: Dict[str, Any]) -> List[str]:
    return [f.get("rule_id") or "" for f in (entry_contract(entry).get("findings") or [])]


# ---------------------------------------------------------------------------
# 15 个变异体（每个返回 None；失败时抛 AssertionError）
# ---------------------------------------------------------------------------

def muted_clean_sample(tmp: Path) -> None:
    """前置：干净样本 0 条 finding（噪声基线）。"""
    ids = _rule_ids(CLEAN_ENTRY)
    assert ids == [], f"干净样本不该有任何 finding，实际 {ids}"
    v = verify_iface("POST /pos/pay (PosPayController.singlePay)", [_repo(tmp)])
    assert v["verdict"] is True, v


def mutant_1_verb_swap(tmp: Path) -> None:
    """换动词 GET→POST：REST_VERB_CONFLICT（规则）+ verify_iface 判否（代码只有 GET）。"""
    entry = {"iface": "POST /pay/pos", "details": {
        "订单系统": "接口：GET /pay/pos；字段：orderNo",
        "支付系统": "接口：POST /pay/pos；字段：orderNo",
    }}
    assert "REST_VERB_CONFLICT" in _rule_ids(entry), _rule_ids(entry)
    root = tmp / "get-only"
    f = root / "A.java"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text('@RestController\nclass A {\n  @GetMapping("/pay/pos")\n  void q() {}\n}\n',
                 encoding="utf-8")
    clear_iface_cache()
    v = verify_iface("POST /pay/pos", [{"id": "codebase:a", "name": "A", "local_path": str(root)}])
    assert v["verdict"] is False, v


def mutant_2_path_order(tmp: Path) -> None:
    """段序颠倒：iface 身份判不同。"""
    assert iface_key("POST /pay/pos")[1] != iface_key("POST /pos/pay")[1]
    assert same_iface("POST /pay/pos", "POST /pos/pay") is False


def mutant_3_param_rename(tmp: Path) -> None:
    """参数改名：必须**不**判不同（参数名不改变端点身份）。"""
    assert same_iface("POST /pay/pos/{orderId}", "POST /pay/pos/{id}") is True


def mutant_4_gateway_prefix(tmp: Path) -> None:
    """加/删网关前缀：必须**不**判不同。"""
    assert same_iface("POST /api/v1/pay/pos", "POST /pay/pos") is True
    assert same_iface("POST /jy-oms/pay/pos", "POST /pay/pos") is True


def mutant_5_topic_separator(tmp: Path) -> None:
    """topic `.` → `_`：判不同（三个不同 topic）。"""
    assert iface_key("topic: order.paid")[1] != iface_key("topic: order_paid")[1]
    assert same_iface("topic: order.paid", "topic: order_paid") is False


def mutant_6_topic_env_prefix(tmp: Path) -> None:
    """topic 加环境前缀 `prod.`：不判同一，也不静默并。"""
    incoming, existing = _entries_two_sides()
    incoming["iface"] = "topic: prod.order.paid"
    existing[0]["iface"] = "topic: order.paid"
    entries, changes, _ = merge_entries(existing, {"C-1": "draft"}, [incoming])
    assert len(entries) == 2 and changes["added"] == ["C-2"], (len(entries), changes)


def mutant_7_direction_reversed(tmp: Path) -> None:
    """方向反转：判争议（不静默并成一条）。"""
    incoming, existing = _entries_two_sides()
    incoming["caller_id"], incoming["callee_id"] = "codebase:pay", "codebase:order"
    incoming["direction"] = "outbound"
    existing[0]["direction"] = "outbound"
    entries, changes, _ = merge_entries(existing, {"C-1": "draft"}, [incoming])
    assert entries[0]["status"] == "conflict", entries[0].get("status")


def mutant_8_system_names_swapped(tmp: Path) -> None:
    """两侧系统名互换：判争议，不静默并。

    细节：`merge_entries` 的「同一系统重报」与「另一侧报了不同说法」靠 `details[source]`
    比对。构造时既换 `details` 的键、也让 `detail` 与本侧基线不同——否则会命中
    「本系统说的与上次一样」而静默通过（那正是这个变异体要防的）。
    """
    incoming, existing = _entries_two_sides()
    incoming["detail"] = "字段：orderNo、amount；时机：异步回调；幂等：以流水号去重"
    incoming["details"] = {"支付系统": "字段：orderNo、amount；时机：异步回调"}
    entries, changes, _ = merge_entries(existing, {"C-1": "draft"}, [incoming])
    assert entries[0]["status"] == "conflict", (entries[0].get("status"), changes)


def mutant_9_line_number(tmp: Path) -> None:
    """行号 +100：fabricated_code_lines 必中。"""
    reset_index_cache()
    bad = fabricated_code_lines([f"{CLEAN_SERVICE_REL}:107"], [_repo(tmp)],
                                iface="PosPayController.singlePay")
    assert bad and ("越界" in bad[0] or "无引用符号" in bad[0]), bad


def mutant_10_class_name_typo(tmp: Path) -> None:
    """类名改一个字母：verify_iface 判 absent（符号不存在）。"""
    clear_iface_cache()
    v = verify_iface("POST /pos/pay (PosPayControlle.singlePay)", [_repo(tmp)])
    assert v["verdict"] is False, v


def mutant_11_real_file_fake_dir(tmp: Path) -> None:
    """真文件名 + 编造目录：fabricated_evidence 必中（不得走同名兜底）。"""
    reset_index_cache()
    fake = "com/jy/wrong/PosPayController.java:7"
    out = fabricated_evidence([fake], [_repo(tmp)])
    assert out, out


def mutant_12_idempotency_key(tmp: Path) -> None:
    """幂等键换 `orderNo → 流水号`：IDEMPOTENCY_KEY_DIFFERS 必中。"""
    entry = {"details": {
        "订单系统": "字段：orderNo；幂等：以 orderNo 去重",
        "支付系统": "字段：orderNo；幂等：以流水号去重",
    }}
    assert "IDEMPOTENCY_KEY_DIFFERS" in _rule_ids(entry), _rule_ids(entry)


def mutant_13_field_missing(tmp: Path) -> None:
    """字段少一个必填：FIELD_SUBSET 必中，且列出缺的字段。"""
    entry = {"details": {
        "订单系统": "字段：orderNo、amount、status",
        "支付系统": "字段：orderNo、amount",
    }}
    c = entry_contract(entry)
    hits = [f for f in c["findings"] if f["rule_id"] == "FIELD_SUBSET"]
    assert hits and "status" in (hits[0].get("missing") or []), c["findings"]


def mutant_14_timing_sync_to_async(tmp: Path) -> None:
    """时机 同步→异步：TIMING_SYNC_VS_ASYNC 必中。"""
    entry = {"details": {
        "订单系统": "字段：orderNo；时机：异步回调",
        "支付系统": "字段：orderNo；时机：同步返回",
    }}
    assert "TIMING_SYNC_VS_ASYNC" in _rule_ids(entry), _rule_ids(entry)


def mutant_15_planning_in_research(tmp: Path) -> None:
    """写入「需新建」：planning_in_research 必中（调研阶段不做规划）。"""
    out = planning_in_research(["需新建 OrderPayClient.java"])
    assert out == ["需新建"], out


Mutant = Tuple[str, Callable[[Path], None]]

MUTANTS: List[Mutant] = [
    ("1 换动词 GET→POST", mutant_1_verb_swap),
    ("2 路径段序颠倒", mutant_2_path_order),
    ("3 路径参数改名（必须不命中）", mutant_3_param_rename),
    ("4 网关前缀（必须不命中）", mutant_4_gateway_prefix),
    ("5 topic 分隔符 . → _", mutant_5_topic_separator),
    ("6 topic 加环境前缀", mutant_6_topic_env_prefix),
    ("7 方向反转", mutant_7_direction_reversed),
    ("8 两侧系统名互换", mutant_8_system_names_swapped),
    ("9 行号 +100", mutant_9_line_number),
    ("10 类名改一个字母", mutant_10_class_name_typo),
    ("11 真文件名 + 编造目录", mutant_11_real_file_fake_dir),
    ("12 幂等键换成流水号", mutant_12_idempotency_key),
    ("13 字段少一个", mutant_13_field_missing),
    ("14 时机同步→异步", mutant_14_timing_sync_to_async),
    ("15 写入「需新建」", mutant_15_planning_in_research),
]


def run_all(tmp: Path) -> List[Dict[str, Any]]:
    """跑全部变异体，返回 `[{id, name, ok, error}]`（不抛，便于一次看全）。"""
    rows: List[Dict[str, Any]] = []
    muted_clean_sample(tmp)
    for name, fn in MUTANTS:
        ok, err = True, ""
        try:
            fn(tmp)
        except Exception as e:      # 变异体失败要留证据，不能只报「有一条红了」
            ok, err = False, f"{type(e).__name__}: {e}"
        rows.append({"id": name.split(" ")[0], "name": name, "ok": ok, "error": err})
    return rows


def load_corpus(name: str) -> Dict[str, Any]:
    return json.loads((CORPUS / f"{name}.json").read_text(encoding="utf-8"))
