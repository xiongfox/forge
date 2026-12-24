"""「带反馈重跑仍修不掉代码引用」的回归锁：清单与门禁必须同一判据。

2026-12-18 实测设计稿在 gate_fix 重跑后仍被同一批引用拦下（按下葫芦浮起瓢）：
  1. 事实清单把 `path:30(Symbol)` 标成 citable，但第 30 行是字段而非类声明——
     模型按提示词「整行照抄清单」，门禁却按严格 ±2 符号窗口打回，死循环；
  2. 同一路径既在「涉及文件」表格行出现、又在正文写成 `path:32(sym)` 时，
     清单行被反过来判「缺行号」；
  3. 裸文件名同行已给完整 `证据：全路径:行号(符号)` 仍被判 no_path；
  4. 已声明「新增 <路径>」的类只在流程图里写类名被当真伪造假；
  5. 形态门禁报 symbol_not_found 时必须给出该行真实符号的可抄证据。
"""
from pathlib import Path

from forge.facts.cites import verify_cites
from forge.facts.resolve import resolve_refs
from forge.facts.verify import verify_doc_references
from forge.ledger.evidence import reset_index_cache

REL = "svc/src/main/java/com/x/order/OrderService.java"
BODY = (
    "package com.x.order;\n"                       # 1
    "\n"                                           # 2
    "public class OrderService {\n"                # 3
    "    private String id;\n"                     # 4
    "\n"                                           # 5
    "\n"                                           # 6
    "\n"                                           # 7
    "\n"                                           # 8
    "\n"                                           # 9
    "    private String orderNo;\n"                # 10
    "    public void create(String no) {\n"        # 11
    "        return;\n"                            # 12
    "    }\n"                                      # 13
    "}\n"                                          # 14
)
EVID_OK = f"证据：{REL}:3(OrderService)"


def _binding(tmp_path: Path):
    root = tmp_path / "repo"
    fp = root / REL
    fp.parent.mkdir(parents=True, exist_ok=True)
    fp.write_text(BODY, encoding="utf-8")
    reset_index_cache()
    return root, [{"id": "codebase:order", "name": "订单系统", "local_path": str(root)}]


def test_resolved_fact_is_same_criterion_as_gate(tmp_path):
    """清单产出的 citable 证据必须能过门禁（不再出现「抄清单就被打回」）。"""
    _root, binds = _binding(tmp_path)
    cands = [
        # 类名配在字段行上：应改成该行真实字段符号 orderNo，保住第 4 行
        {"token": f"{REL}:10", "path": REL, "line": 10, "symbol": "OrderService", "seg": True},
        # 类名配在语句行上：该行无声明符号，应回落到真实类声明第 3 行
        {"token": f"{REL}:12", "path": REL, "line": 12, "symbol": "OrderService", "seg": True},
    ]
    facts = resolve_refs(cands, binds)
    got = {(f["line"], f["symbol"]) for f in facts}
    assert (10, "orderNo") in got, facts
    assert (3, "OrderService") in got, facts
    for f in facts:
        doc = f"见 `{f['path']}:{f['line']}({f['symbol']})`。"
        assert verify_cites(doc, binds)["issues"] == [], (f, verify_cites(doc, binds))


def test_symbol_not_found_suggests_real_symbol_and_fixed_doc_passes(tmp_path):
    _root, binds = _binding(tmp_path)
    bad = f"见 `{REL}:10(OrderService)`。"
    res = verify_cites(bad, binds)
    assert [i["kind"] for i in res["issues"]] == ["symbol_not_found"]
    sug = res["issues"][0]["suggest"]
    assert sug == f"证据：{REL}:10(orderNo)", res["issues"]
    # 把建议里的证据串贴回正文 → 同一门禁必须放行
    fixed = f"字段见 `{REL}:10(orderNo)`。"
    assert verify_cites(fixed, binds)["issues"] == []


def test_table_row_path_not_turned_into_no_line_when_inline_citation_exists(tmp_path):
    """「涉及文件」表格行里的裸路径不是引用；正文里带行号的同一路径才判。"""
    _root, binds = _binding(tmp_path)
    doc = (
        f"| `{REL}` | 订单服务 |\n"
        "| --- | --- |\n"
        f"入口见 `{REL}:3(OrderService)`。\n"
    )
    assert verify_cites(doc, binds)["issues"] == []


def test_bare_filename_mention_covered_by_adjacent_evidence(tmp_path):
    _root, binds = _binding(tmp_path)
    ok = f"证据：OrderService.java（另见 {REL}:3(OrderService)）"
    assert verify_cites(ok, binds)["issues"] == []
    # 对照：同行没有完整路径证据的裸文件名仍要拦（不能把门禁放宽成不判）
    bad = "证据：OrderService.java"
    assert [i["kind"] for i in verify_cites(bad, binds)["issues"]] == ["no_path"]


def test_declared_new_class_name_mention_is_exempt(tmp_path):
    _root, binds = _binding(tmp_path)
    facts = [{"id": "F-1", "system": "", "path": REL, "line": 3, "symbol": "OrderService",
              "tier": "citable", "state": "verified"}]
    doc = (
        "新增 `svc/src/main/java/com/x/order/OrderPageVO.java`。\n\n"
        "```mermaid\nflowchart LR\n  A-->OrderPageVO\n  A-->GhostVO\n```\n"
    )
    res = verify_doc_references(doc, binds, facts, granularity="symbol", min_facts=1)
    names = [x["token"] for x in res["fabricated"]]
    assert "OrderPageVO" not in names, res["fabricated"]
    assert "GhostVO" in names, res["fabricated"]


def test_code_ref_feedback_carries_paste_ready_suggestion():
    """409 落库的反馈必须带「应为 证据：…」，否则重跑模型仍只能猜行号/符号。"""
    from forge.api.confirm import _self_gate_feedback
    from forge.stage_config import DOC_REFERENCE_KEY
    from forge.stage_orchestrator import StageOrchestrator

    fb = _self_gate_feedback({DOC_REFERENCE_KEY: {
        "refs": [{"token": "ICrudService", "reason": "类名 ICrudService 在绑定的代码库中不存在"}],
        "cites": [{"token": f"{REL}:10", "reason": "该行附近没有引用里写的类 / 方法（行号对不上这段代码）",
                   "suggest": f"证据：{REL}:10(orderNo)", "detail": "行 10 附近无引用符号（OrderService）"}],
    }})
    assert fb and "应为 证据：" in fb["issues"][-1]
    block = StageOrchestrator._build_gate_feedback_block(None, fb, "上一轮产出")
    assert "代码引用修复对照" in block
    assert "整串替换" in block
    assert f"证据：{REL}:10(orderNo)" in block
