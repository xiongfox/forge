"""能力缺口对照表 → 清单来源（P2-a）+ 省略号路径的解析口径。

research 的《能力缺口对照表》是全文里唯一**显式**做「需求功能点 ↔ 现有实现」对齐的地方，
但它此前只被通用正则顺带扫到：缩写写法（`.../PayAuditHandler.java`）在解析层必然落空，
于是「真存在的文件」在物化侧丢料、在判定侧被记成臆造。两侧都是系统的锅，不是模型的锅。

断言分三组：
- ① 表行解析：状态归类、路径取列、缺口行不产引用候选；
- ② 省略号解析：唯一命中才放行，同名多命中/查无此名仍判不存在（不放宽造假口径）；
- ③ 服务层：`src="gap"` 进清单、`max_facts` 截断时优先保留、对照表快照落库。
"""

import asyncio
import json

import pytest

from forge.facts.common import SRC_GAP, extract_gap_rows, extract_refs
from forge.facts.resolve import resolve_refs
from forge.facts.service import CodeFactsService
from forge.facts.store import empty_state
from forge.facts.verify import verify_doc_references
from forge.ledger.evidence import _ellipsis_parts, _resolve_file, reset_index_cache
from conftest import CB_ORDER, CB_PAY

ORDER = "svc/src/main/java/com/x/order/OrderService.java"
AUDIT = "svc/src/main/java/com/x/pay/PayAuditHandler.java"
# 与 AUDIT 同名、但在另一个模块下：用来验证「省略号 + 同名多命中」不替作者挑路径
DUP = "svc-b/src/main/java/com/x/pay/PayAuditHandler.java"
GHOST = "svc/src/main/java/com/x/ghost/GhostService.java"

_BODY = ("package com.x.order;\n\npublic class {cls} {{\n"
         "    public String {meth}(String no) {{ return no; }}\n}}\n")


def _write_repo(root, extra=None):
    """每个目标文件的声明符号都落在**第 4 行**，让行号断言可判。"""
    files = {ORDER: ("OrderService", "create"), AUDIT: ("PayAuditHandler", "record")}
    files.update(extra or {})
    for rel, (cls, meth) in files.items():
        fp = root / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(_BODY.format(cls=cls, meth=meth), encoding="utf-8")
    return root


# ---------------------------------------------------------------------------
# ① 表行解析
# ---------------------------------------------------------------------------

def test_gap_table_rows_are_parsed_with_status_and_path():
    text = (
        "# 调研报告\n\n## 二、能力缺口对照表\n\n"
        "| 需求功能点 | 现有实现 | 状态 | 来源路径 |\n"
        "| --- | --- | --- | --- |\n"
        f"| 订单创建 | OrderService | 直接复用 | {ORDER}:4(create) |\n"
        f"| 支付留痕 | PayAuditHandler | 需改造 | {AUDIT}:4(record) |\n"
        "| 风控拦截 | 无 | 缺口 | — |\n"
    )
    rows = extract_gap_rows(text)
    assert [r["status"] for r in rows] == ["reuse", "rework", "gap"], rows
    assert rows[0]["feature"] == "订单创建", rows[0]
    assert rows[0]["cand"]["path"] == ORDER and rows[0]["cand"]["line"] == 4, rows[0]
    # 缺口行：状态已写明「没有既有实现」→ 不给引用候选
    assert rows[2]["cand"] is None, rows[2]


def test_gap_rows_only_read_inside_the_table():
    """表外正文的引用归 `extract_refs` 管，别在表解析里重复计数。"""
    text = ("## 二、能力缺口对照表\n\n"
            "| 功能点 | 状态 |\n| --- | --- |\n| 订单创建 | 复用 |\n\n"
            "## 三、结论\n\n"
            f"- 证据：{ORDER}:4(create)\n")
    rows = extract_gap_rows(text)
    assert [r["feature"] for r in rows] == ["订单创建"], rows
    assert not any(r["cand"] for r in rows), rows


def test_gap_row_falls_back_to_class_name_when_no_path():
    text = ("## 能力缺口对照表\n\n| 功能点 | 现有实现 | 状态 |\n"
            "| --- | --- | --- |\n| 支付留痕 | PayAuditHandler | 需改造 |\n")
    rows = extract_gap_rows(text)
    assert len(rows) == 1 and rows[0]["status"] == "rework", rows
    cand = rows[0]["cand"]
    assert cand and not cand.get("path") and cand.get("symbol") == "PayAuditHandler", cand


def test_bare_filename_in_a_cell_is_not_emitted_as_a_path():
    """表内只写 `OrderService.java`：走类名口径，路径口径会把它判成「路径不存在」。"""
    got = extract_refs("参见 OrderService.java 的实现", limit=3)
    bare = [g for g in got if g["token"].strip("`") == "OrderService.java"]
    assert bare and all(not g["path"] for g in bare), got


# ---------------------------------------------------------------------------
# ② 省略号路径
# ---------------------------------------------------------------------------

def test_ellipsis_marker_detected_before_normalize():
    """`_normalize` 的 `lstrip("./")` 会削掉 `.../`，所以省略号必须在它之前判。"""
    assert _ellipsis_parts("a/b/.../x.java") == ["a", "b", "x.java"]
    assert _ellipsis_parts("a/b/x.java") is None


def test_ellipsis_path_resolves_only_when_basename_unique(tmp_path):
    root = _write_repo(tmp_path / "repo")
    assert _resolve_file(".../PayAuditHandler.java", [root]) == root / AUDIT
    assert _resolve_file("svc/.../Ghost.java", [root]) is None      # 仓库里没这个文件名

    (root / DUP).parent.mkdir(parents=True, exist_ok=True)
    (root / DUP).write_text("package y;\n", encoding="utf-8")
    reset_index_cache()          # 仓库索引按 root 缓存，加了文件必须让测试自己失效
    assert _resolve_file(".../PayAuditHandler.java", [root]) is None  # 同名多命中：不挑一个


def test_normal_paths_keep_the_strict_rule(tmp_path):
    """不带省略号时口径不变：真文件名 + 假目录 仍判不存在（不能整体放宽）。"""
    root = _write_repo(tmp_path / "repo")
    assert _resolve_file("svc/fake/dir/PayAuditHandler.java", [root]) is None


def test_ellipsis_reference_is_not_judged_fabricated(tmp_path):
    """判定侧同一口径：缩写写法核到就算已核到，不再产生「臆造」假阳性。"""
    root = _write_repo(tmp_path / "repo")
    bindings = [{"id": CB_ORDER, "name": "订单系统", "local_path": str(root),
                 "git_url": "git@example.com:o.git", "branch": "main"}]
    doc = ("# 设计\n\n"
           f"- 证据：{ORDER}:4(create)\n"
           "- 证据：.../PayAuditHandler.java:4(record)\n"
           f"- 证据：{GHOST}:9(ghost)\n")
    res = verify_doc_references(doc, bindings, [], granularity="symbol",
                                codebase_id=CB_ORDER, min_facts=0)
    assert [i["token"] for i in res["fabricated"]] == [f"{GHOST}:9"], res["fabricated"]
    assert res["counts"]["fresh_true"] == 2, res["counts"]


# ---------------------------------------------------------------------------
# ③ 服务层物化
# ---------------------------------------------------------------------------

class _State:
    """假状态仓：`_persist` 写回同一份 dict，增量刷新才看得见上一轮的快照。"""

    def __init__(self, docs):
        self.docs = dict(docs)
        self.saved = None

    async def get_state(self, rid, sid, cb=None):
        return self.docs.get((sid, cb), {})

    async def _persist(self, rid, sid, st, cb=None):
        self.docs[(sid, cb)] = st
        self.saved = st


class _Cfg(dict):
    def facts_enabled(self):
        return True

    def facts_int(self, key, default, minimum=0):
        return int(self.get(key, default))

    def facts_policy_value(self, key, default=None):
        return self.get(key, default)

    def facts_mode(self, stage_id, stage=None):
        return self.get("mode", "consume")

    def facts_granularity(self, stage_id, stage=None):
        return self.get("gran", "symbol")

    def facts_source_stages(self):
        return ["research"]


def _doc():
    return ("# 调研报告\n\n## 二、能力缺口对照表\n\n"
            "| 需求功能点 | 现有实现 | 状态 | 来源路径 |\n| --- | --- | --- | --- |\n"
            f"| 订单创建 | OrderService | 直接复用 | {ORDER}:4(create) |\n"
            f"| 支付留痕 | PayAuditHandler | 需改造 | .../PayAuditHandler.java:4(record) |\n"
            "| 风控拦截 | 无 | 缺口 | — |\n"
            f"| 对账 | GhostService | 直接复用 | {GHOST}:9 |\n")


def _service(tmp_path, doc, max_facts=120):
    state = _State({("research", CB_ORDER): {"draft_content": doc}})
    bindings = [{"id": CB_ORDER, "name": "订单系统", "short_name": "订单",
                 "local_path": str(_write_repo(tmp_path)), "git_url": "g", "branch": "main"}]
    svc = CodeFactsService(state=state, config=_Cfg(max_facts=max_facts),
                           bindings=lambda rid: bindings, ledger_entries=lambda rid: [])
    return state, svc


def test_gap_rows_materialize_with_gap_src(tmp_path):
    state, svc = _service(tmp_path, _doc())
    out = asyncio.run(svc.derive("req"))
    assert out["skipped"] == "", out
    facts = state.saved["facts"]
    assert {f["path"] for f in facts} == {ORDER, AUDIT}, facts
    audit = next(f for f in facts if f["path"] == AUDIT and SRC_GAP in f["src"])
    assert audit["tier"] == "citable" and audit["line"] == 4, audit
    assert audit["symbol"] == "record", audit
    # 臆造路径（对账行）与「缺口」行都不进清单，但都留在快照里供追溯
    assert GHOST not in json.dumps([f["path"] for f in facts], ensure_ascii=False)
    assert [r["resolved"] for r in state.saved["gaps"]] == [True, True, False, False], \
        state.saved["gaps"]
    assert [r["status"] for r in state.saved["gaps"]] == ["reuse", "rework", "gap", "reuse"]


def test_gap_facts_survive_truncation(tmp_path):
    """`max_facts` 截断时先留对照表来源：正文里的随手引用可以让位，对齐关系不行。"""
    doc = _doc() + ("\n## 三、结论\n\n"
                    + "".join(f"- 证据：{ORDER}:{n}(create)\n" for n in (3, 4, 5)))
    state, svc = _service(tmp_path, doc, max_facts=2)
    asyncio.run(svc.derive("req"))
    assert state.saved["derive_error"].startswith("truncated"), state.saved["derive_error"]
    assert all(SRC_GAP in f["src"] for f in state.saved["facts"]), state.saved["facts"]


def test_scoped_refresh_keeps_other_systems_gap_snapshot(tmp_path):
    """增量刷新只换本次参与系统的快照行——A 系统重跑不该抹掉 B 系统的对齐关系。"""
    state, svc = _service(tmp_path, _doc())
    asyncio.run(svc.derive("req"))
    other = {"feature": "退款", "status": "reuse", "system": CB_PAY,
             "path": "x/Refund.java", "symbol": "", "resolved": False}
    state.saved["gaps"].append(other)
    asyncio.run(svc.derive("req", force=True, scope=[CB_ORDER]))
    feats = {r["feature"]: r["system"] for r in state.saved["gaps"]}
    assert feats.get("退款") == CB_PAY, feats
    assert "订单创建" in feats, feats


def test_gap_status_row_produces_no_fact(tmp_path):
    """缺口行即便写了「参考借鉴」路径也不升成可引用条目：落点该由 plan/design 自己论证。"""
    doc = ("## 能力缺口对照表\n\n| 功能点 | 现有实现 | 状态 | 来源路径 |\n"
           "| --- | --- | --- | --- |\n"
           f"| 风控拦截 | 见 OrderService | 缺口 | {ORDER}:4(create) |\n")
    state, svc = _service(tmp_path, doc)
    asyncio.run(svc.derive("req"))
    assert [r["status"] for r in state.saved["gaps"]] == ["gap"], state.saved["gaps"]
    # 缺口行不进 gap 通道；正文里那句「见 OrderService」仍按通用引用口径照常核验
    assert all(SRC_GAP not in f["src"] for f in state.saved["facts"]), state.saved["facts"]


def test_empty_state_carries_gaps_key():
    assert empty_state()["gaps"] == []


def test_resolve_refs_keeps_the_ellipsis_candidate(tmp_path):
    """回归：候选路径曾被 `_normalize` 先削成裸文件名，物化侧因此整体丢料。"""
    bindings = [{"id": CB_ORDER, "name": "订单系统", "local_path": str(_write_repo(tmp_path)),
                 "git_url": "g", "branch": "main"}]
    cands = [{"token": ".../PayAuditHandler.java:4", "path": ".../PayAuditHandler.java",
              "line": 4, "end": None, "symbol": "record", "seg": True}]
    got = resolve_refs(cands, bindings, src=SRC_GAP)
    assert [f["path"] for f in got] == [AUDIT], got
    assert got[0]["src"] == SRC_GAP, got[0]


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
