"""build 合入后的清单增量同步与失效传导（P2-b）。

此前清单只吃 research 产出：本次构建新建的文件从不在白名单里，评审 / 测试阶段一引用
它就被判臆造——判的是「系统自己刚写下的代码」。反过来，构建把某文件改没了（重构、
回滚），清单里那条 `path:line(symbol)` 还留着，下游照抄就是一行不存在的引用。

两侧都要有账：
- **新增 / 修改**：`changed_files` 里的路径进 `build_paths` 来源，重算后以 `src="build_new"`
  升格为可引用事实（并计入水位线，否则投影永远说「清单没变」）；
- **删除**：核不到的条目降级 `gone`，并只对「真的失去了可引用条目」的系统向下游标脏。

零变更必须整条链路不动：确认按钮每次都会走到这里，空改动也触发全仓重扫 + 下游标脏，
等于让用户不敢点确认。
"""

import asyncio

import pytest

from forge.facts.common import SRC_BUILD, TIER_CITABLE
from forge.facts.service import CodeFactsService
from forge.facts.store import MAX_BUILD_PATHS
from forge.ledger.evidence import reset_index_cache
from conftest import CB_ORDER, CB_PAY, REQ, seed_downstream, stale_of

ORDER = "order-core/src/main/java/com/x/order/service/OrderService.java"
AUDIT = "order-core/src/main/java/com/x/order/audit/AuditLogHandler.java"
PAY_ENTRY = "pay-core/src/main/java/com/x/pay/controller/RefundController.java"

_BODY = ("package com.x.order;\n\npublic class {cls} {{\n"
         "    public String {meth}(String no) {{ return no; }}\n}}\n")


def _repo(root, rel, cls=None, meth=None):
    fp = root / rel
    fp.parent.mkdir(parents=True, exist_ok=True)
    fp.write_text(_BODY.format(cls=cls or fp.stem, meth=meth or "handle"), encoding="utf-8")
    return fp


class _State:
    """假状态仓：`_persist` 写回同一份 dict，与台账测试同一形态。"""

    def __init__(self, docs=None):
        self.docs = dict(docs or {})
        self.saved = None
        self.writes = 0

    async def get_state(self, rid, sid, cb=None):
        return self.docs.get((sid, cb), {})

    async def _persist(self, rid, sid, st, cb=None):
        self.docs[(sid, cb)] = st
        self.saved = st
        self.writes += 1


class _Cfg(dict):
    def __init__(self, *a, enabled=True, **kw):
        super().__init__(*a, **kw)
        self._enabled = enabled

    def facts_enabled(self):
        return self._enabled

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


def _svc(tmp_path, bindings, doc="", cfg=None, mark_stale=None):
    state = _State({("research", CB_ORDER): {"draft_content": doc}} if doc else {})
    svc = CodeFactsService(state=state, config=_Cfg() if cfg is None else cfg,
                           bindings=lambda rid: bindings,
                           ledger_entries=lambda rid: [], mark_stale=mark_stale)
    return state, svc


def _single(tmp_path):
    root = tmp_path / "order-svc"
    (root / "order-core").mkdir(parents=True)
    _repo(root, ORDER)
    return root, [{"id": CB_ORDER, "name": "订单系统", "short_name": "订单",
                   "local_path": str(root), "git_url": "g", "branch": "main"}]


def _chg(added=None, modified=None, deleted=None, repo="order-svc", checked=True):
    return {"checked": checked, "added": added or [], "modified": modified or [],
            "deleted": deleted or [],
            "per_repo": [{"repo": repo, "added": added or [],
                          "modified": modified or [], "deleted": deleted or []}]}


# ---------------------------------------------------------------------------
# ① 不判即不动：三种跳过场景都得是「零写入」
# ---------------------------------------------------------------------------

def test_absorb_skips_when_feature_disabled(tmp_path):
    root, bindings = _single(tmp_path)
    state, svc = _svc(tmp_path, bindings, cfg=_Cfg(enabled=False))
    out = asyncio.run(svc.absorb_build_changes("req", CB_ORDER, _chg(added=["x/New.java"])))
    assert out == {"enabled": False, "skipped": "disabled"}, out
    assert state.writes == 0, "关闭态不该写清单槽"


def test_absorb_skips_unchecked_changes(tmp_path):
    """非 git 仓 / git 不可用时 `checked=False`：宁可不升降格，也不要把「没采到」当成「没改动」。"""
    root, bindings = _single(tmp_path)
    state, svc = _svc(tmp_path, bindings, doc=f"- 证据：{ORDER}:4(create)\n")
    out = asyncio.run(svc.absorb_build_changes("req", CB_ORDER, _chg(checked=False)))
    assert out["skipped"] == "unchecked", out
    assert state.writes == 0


def test_zero_change_run_touches_nothing(tmp_path):
    root, bindings = _single(tmp_path)
    calls = []
    state, svc = _svc(tmp_path, bindings, doc=f"- 证据：{ORDER}:4(create)\n",
                      mark_stale=lambda *a, **k: calls.append((a, k)) or 0)
    asyncio.run(svc.derive("req"))
    writes_at_start = state.writes
    out = asyncio.run(svc.absorb_build_changes("req", CB_ORDER, _chg()))
    assert out["skipped"] == "no_changes", out
    assert state.writes == writes_at_start, "零变更不该重算，更不该落库"
    assert calls == [], "零变更不该向下游标脏"


# ---------------------------------------------------------------------------
# ② 新增 / 修改：升格成可引用事实，并推动水位线
# ---------------------------------------------------------------------------

def test_new_build_file_becomes_citable_fact(tmp_path):
    """本次构建新建的文件进了磁盘就该可引用——判定器没有「这是刚写出来的」概念。"""
    root, bindings = _single(tmp_path)
    state, svc = _svc(tmp_path, bindings, doc=f"- 证据：{ORDER}:4(create)\n")
    asyncio.run(svc.derive("req"))
    _repo(root, AUDIT)                       # 模拟沙箱副本已快进合入原检出
    reset_index_cache()                      # 生产链路由 gate 在合入后统一失效索引
    out = asyncio.run(svc.absorb_build_changes("req", CB_ORDER, _chg(added=[AUDIT])))
    assert out["skipped"] == "", out
    hit = next((f for f in state.saved["facts"] if f["path"] == AUDIT), None)
    assert hit and hit["tier"] == TIER_CITABLE, state.saved["facts"]
    assert SRC_BUILD in hit["src"] and hit["system"] == CB_ORDER, hit
    assert hit["line"] == 3 and hit["symbol"] == "AuditLogHandler", hit
    assert state.saved["build_paths"][CB_ORDER] == [AUDIT], state.saved["build_paths"]
    # 快照留痕：审计时要能回答「清单是哪次构建对齐的」
    assert state.saved["build_sync"]["systems"] == [CB_ORDER]
    assert state.saved["build_sync"]["files"][CB_ORDER]["added"] == 1


def test_build_paths_move_the_signature(tmp_path):
    """来源变了就必须重算：签名不含 build_paths 时，投影会一直说「清单没变」。"""
    root, bindings = _single(tmp_path)
    _repo(root, AUDIT)
    state, svc = _svc(tmp_path, bindings, doc=f"- 证据：{ORDER}:4(create)\n")
    before = asyncio.run(svc.signature("req"))
    asyncio.run(svc.derive("req"))
    asyncio.run(svc.absorb_build_changes("req", CB_ORDER, _chg(added=[AUDIT])))
    after = asyncio.run(svc.signature("req"))
    assert before != after, (before, after)
    assert asyncio.run(svc.derive("req"))["skipped"] == "fresh", "重算后应幂等"


def test_build_paths_are_capped(tmp_path):
    """一次重构改上百个文件时清单跟着无限涨没有意义：只留最近的作为补充来源。"""
    root, bindings = _single(tmp_path)
    state, svc = _svc(tmp_path, bindings)
    many = [f"order-core/gen/C{i}.java" for i in range(MAX_BUILD_PATHS + 50)]
    out = asyncio.run(svc.absorb_build_changes("req", CB_ORDER, _chg(added=many)))
    assert out["skipped"] == "", out
    assert len(state.saved["build_paths"][CB_ORDER]) == MAX_BUILD_PATHS, \
        len(state.saved["build_paths"][CB_ORDER])


def test_deleted_paths_leave_the_build_source(tmp_path):
    root, bindings = _single(tmp_path)
    _repo(root, AUDIT)
    state, svc = _svc(tmp_path, bindings)
    asyncio.run(svc.absorb_build_changes("req", CB_ORDER, _chg(added=[AUDIT])))
    asyncio.run(svc.absorb_build_changes("req", CB_ORDER, _chg(deleted=[f"./{AUDIT}"])))
    assert state.saved["build_paths"][CB_ORDER] == [], state.saved["build_paths"]


# ---------------------------------------------------------------------------
# ③ 归属与失效传导
# ---------------------------------------------------------------------------

def test_changes_are_attributed_by_repo_not_by_name_prefix(tmp_path):
    """多库时顶层 `added` 带 `<仓库名>/` 前缀（展示用）：归属只认 `per_repo`，不剥前缀。"""
    order_root = tmp_path / "order-svc"
    pay_root = tmp_path / "pay-svc"
    (order_root / "order-core").mkdir(parents=True)
    (pay_root / "pay-core").mkdir(parents=True)
    bindings = [
        {"id": CB_ORDER, "name": "订单系统", "local_path": str(order_root),
         "git_url": "g1", "branch": "main"},
        {"id": CB_PAY, "name": "支付系统", "local_path": str(pay_root),
         "git_url": "g2", "branch": "main"},
    ]
    _repo(pay_root, PAY_ENTRY)
    reset_index_cache()
    state, svc = _svc(tmp_path, bindings)
    changes = {"checked": True, "added": [f"pay-svc/{PAY_ENTRY}"],
               "modified": [], "deleted": [],
               "per_repo": [{"repo": "pay-svc", "added": [PAY_ENTRY],
                             "modified": [], "deleted": []},
                            {"repo": "unbound-svc", "added": ["a/B.java"],
                             "modified": [], "deleted": []}]}
    out = asyncio.run(svc.absorb_build_changes("req", CB_PAY, changes))
    assert out["systems"] == [CB_PAY], out
    assert list(state.saved["build_paths"]) == [CB_PAY], state.saved["build_paths"]
    # 未绑定仓库（unbound-svc）的改动归不出系统 → 不写进任何清单
    assert "a/B.java" not in str(state.saved["build_paths"])


def test_deleted_cited_file_vanishes_and_marks_system_stale(tmp_path):
    root, bindings = _single(tmp_path)
    calls = []

    def _mark(rid, systems, source, policy=None):
        calls.append({"rid": rid, "systems": list(systems), "source": source,
                      "policy": policy})
        return 2

    state, svc = _svc(tmp_path, bindings, doc=f"- 证据：{ORDER}:4(create)\n",
                      mark_stale=_mark)
    asyncio.run(svc.derive("req"))
    live = state.saved["facts"]
    # 同一文件的两条锚点：`path:4(create)` 与按文件名词干命中的类声明行（都是 citable）
    assert [f["path"] for f in live] == [ORDER, ORDER], live
    (root / ORDER).unlink()
    reset_index_cache()
    out = asyncio.run(svc.absorb_build_changes("req", CB_ORDER, _chg(deleted=[ORDER])))
    assert out["lost_count"] == len(live) and out["stale"] == [CB_ORDER], out
    assert out["stale_marked"] == 2, out
    assert calls == [{"rid": "req", "systems": [CB_ORDER], "source": "code_facts",
                      "policy": "facts"}], calls
    gone = [f for f in state.saved["facts"] if f["state"] == "gone"]
    assert [f["path"] for f in gone] == [ORDER, ORDER], state.saved["facts"]
    assert [f["id"] for f in gone] == ["F-1", "F-2"], "ID 永不复用：正文里的 [F-1] 要还能追溯"


def test_added_file_alone_does_not_dirty_downstream(tmp_path):
    """只加文件不失效任何既有条目 → 不该惊动下游（否则每次构建都要重跑评审）。"""
    root, bindings = _single(tmp_path)
    calls = []
    state, svc = _svc(tmp_path, bindings, doc=f"- 证据：{ORDER}:4(create)\n",
                      mark_stale=lambda *a, **k: calls.append(a) or 0)
    asyncio.run(svc.derive("req"))
    _repo(root, AUDIT)
    reset_index_cache()
    out = asyncio.run(svc.absorb_build_changes("req", CB_ORDER, _chg(added=[AUDIT])))
    assert out["lost_count"] == 0 and out["stale"] == [], out
    assert calls == [], calls


# ---------------------------------------------------------------------------
# ④ 编排层：失效传导筛「清单模式」，不是台账模式
# ---------------------------------------------------------------------------

def test_facts_policy_stale_ignores_ledger_switch(orch):
    """同一个阶段：按台账筛会被跳过，按清单筛必须标脏——两套筛子混用会静默漏传。"""
    seed_downstream(orch)
    asyncio.run(orch.forge_db.save_stage_override(REQ, "plan", {"ledger_mode": "off"}))
    asyncio.run(orch.mark_systems_stale(REQ, [CB_ORDER], source="interaction",
                                        policy="ledger"))
    assert stale_of(orch, "plan", CB_ORDER) is False, "台账模式下 off 的阶段不该被标脏"
    marked = asyncio.run(orch.mark_systems_stale(REQ, [CB_ORDER], source="build",
                                                 policy="facts"))
    assert stale_of(orch, "plan", CB_ORDER) is True, marked
    assert stale_of(orch, "build", CB_ORDER) is True


def test_facts_policy_skips_stage_not_using_facts(orch):
    """编排里把某阶段设为不参与清单 → 它不读引用，标脏只是白跑一次。"""
    seed_downstream(orch)
    asyncio.run(orch.forge_db.save_stage_override(REQ, "build", {"facts_mode": "off"}))
    asyncio.run(orch.mark_systems_stale(REQ, [CB_ORDER], source="build", policy="facts"))
    assert stale_of(orch, "plan", CB_ORDER) is True
    assert stale_of(orch, "build", CB_ORDER) is False


def test_orchestrator_forwards_absorb_to_service(single_orch):
    """Mixin 只做转发：编排器入口拿到的结论与服务层一致。"""
    res = asyncio.run(single_orch.absorb_build_changes(
        "requirements:none", CB_ORDER, {"checked": True, "added": [], "modified": [],
                                         "deleted": []}))
    assert res.get("skipped") in ("no_bindings", "no_changes"), res


# ---------------------------------------------------------------------------
# ⑤ 门禁挂载点：非致命 + 只在真有变更集时唤起
# ---------------------------------------------------------------------------

def test_gate_absorb_is_not_fatal_and_skips_missing_changes():
    from forge.gate_service import GateService

    seen = []

    async def _boom(rid, cb, changes):
        seen.append((rid, cb, changes))
        raise RuntimeError("清单同步炸了")

    gs = GateService(state=None, pipeline=None, config=None,
                     absorb_facts_build=_boom)
    asyncio.run(gs._absorb_facts_build("req", CB_ORDER, {"changed_files": {"checked": True}}))
    assert seen == [("req", CB_ORDER, {"checked": True})], seen   # 抛出也被吞掉，确认不回滚

    asyncio.run(gs._absorb_facts_build("req", CB_ORDER, {}))
    asyncio.run(gs._absorb_facts_build("req", CB_ORDER, {"changed_files": "坏数据"}))
    assert len(seen) == 1, "没有可用变更集时不该唤起服务"


def test_wiring_reaches_the_orchestrator(single_orch):
    """两处注入都得在：漏一处就等于「代码写了、线上永远不跑」。"""
    gs = single_orch._gate_service()
    assert callable(gs._absorb_facts_build_fn), "GateService 没拿到清单同步入口"
    assert single_orch._facts_service()._mark_stale == single_orch.mark_systems_stale, \
        "失效传导没接到编排器"


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))


# ---------------------------------------------------------------------------
# ⑥ 失效传导的 source 语义：code_facts 不是「上游阶段变更」
# ---------------------------------------------------------------------------

def test_stale_reason_for_facts_source_is_not_upstream_wording():
    """facts 失效传导的 stale_from 必须是专用值 code_facts，前端文案讲「清单更新」，
    不许伪装成「上游（Build · 构建）已变更」——那会让用户以为阶段依赖接错了
    （2026-12-22 实测：plan 卡片被标「上游 build 已变更」，实际依赖是 plan→research）。"""
    from forge.api.stages import _stale_reason

    class _Orch:
        def get_stage(self, sid):
            return {"name": "Build · 构建"}

    msg = _stale_reason("code_facts", _Orch())
    assert "代码事实清单" in msg
    assert "上游" not in msg
    # 回归锚点：阶段 id 形态的 source 才走「上游已变更」文案
    assert "上游" in _stale_reason("build", _Orch())


# ---------------------------------------------------------------------------
# ⑦ 行号漂移不算失效：符号挪行是「续籍」，不是「新增+失效」假账
# ---------------------------------------------------------------------------

def test_merge_facts_line_drift_renews_and_keeps_id():
    """同一 system+path+symbol 挪了行号：续籍原条目（保 ID、更新行号），不发新 ID。
    2026-12-22 实测：构建合入后 4 个符号行号漂移，旧逻辑判「新增4+失效4」，
    清单签名不变、可引用数不变，却向下游标脏三个阶段。"""
    from forge.facts.store import merge_facts

    old = [{"id": "F-1", "system": "sys", "path": "a.java", "line": 105,
            "symbol": "save", "kind": "method", "tier": TIER_CITABLE}]
    new = [{"system": "sys", "path": "a.java", "line": 120,
            "symbol": "save", "kind": "method", "tier": TIER_CITABLE}]
    facts, seq, diff = merge_facts(old, new, seq=1)
    assert diff == {"added": 0, "renewed": 1, "vanished": 0, "dropped": 0}, diff
    assert len(facts) == 1 and facts[0]["id"] == "F-1", facts
    assert facts[0]["line"] == 120 and facts[0]["state"] == "verified", facts[0]


def test_merge_facts_overload_shrink_vanishes_only_the_surplus():
    """重载同名两条、本轮只核到一条：就近续籍一条，多余的那条才降级 gone。"""
    from forge.facts.store import merge_facts

    old = [{"id": "F-1", "system": "sys", "path": "a.java", "line": 105,
            "symbol": "save", "tier": TIER_CITABLE},
           {"id": "F-2", "system": "sys", "path": "a.java", "line": 187,
            "symbol": "save", "tier": TIER_CITABLE}]
    new = [{"system": "sys", "path": "a.java", "line": 120,
            "symbol": "save", "tier": TIER_CITABLE}]
    facts, seq, diff = merge_facts(old, new, seq=2)
    assert diff["renewed"] == 1 and diff["added"] == 0 and diff["vanished"] == 1, diff
    live = [f for f in facts if f["state"] != "gone"]
    assert [f["id"] for f in live] == ["F-1"] and live[0]["line"] == 120, live


def test_merge_facts_unanchored_entry_is_not_upgraded_by_citable():
    """无行号锚点的「仅存在」条目不许被可引用条目顶替（fact_key 的同级约束不因
    同一性匹配而放松）。"""
    from forge.facts.store import merge_facts

    old = [{"id": "F-1", "system": "sys", "path": "a.java", "line": None,
            "symbol": "", "tier": "exists"}]
    new = [{"system": "sys", "path": "a.java", "line": 42,
            "symbol": "Foo", "tier": TIER_CITABLE}]
    facts, seq, diff = merge_facts(old, new, seq=1)
    assert diff["added"] == 1 and diff["renewed"] == 0, diff
    by_id = {f["id"]: f for f in facts}
    assert by_id["F-1"]["tier"] == "exists", by_id["F-1"]


def test_symbol_line_drift_does_not_dirty_downstream(tmp_path):
    """服务级回归：构建合入后符号整体挪行（文件头加注释行）→ 清单按同一性续籍，
    lost_count=0、不向下游标脏。修复前：含行号的 key 比较判「新增+失效」假账，
    直接把 plan/design/build 三个阶段标脏（2026-12-22 实测）。"""
    root, bindings = _single(tmp_path)
    calls = []

    def _mark(rid, systems, source, policy=None):
        calls.append((rid, list(systems), source, policy))
        return 0

    state, svc = _svc(tmp_path, bindings, doc=f"- 证据：{ORDER}:4(create)\n",
                      mark_stale=_mark)
    asyncio.run(svc.derive("req"))
    ids_before = {f["id"]: f["line"] for f in state.saved["facts"]
                  if f["tier"] == TIER_CITABLE}
    assert ids_before, "夹具前提：derive 应产出可引用事实"

    # 模拟构建合入：文件头加两行注释，文件内符号整体 +2 行
    (root / ORDER).write_text("// 构建生成头注释\n// 第二行\n"
                              + _BODY.format(cls="OrderService", meth="create"),
                              encoding="utf-8")
    reset_index_cache()
    out = asyncio.run(svc.absorb_build_changes("req", CB_ORDER, _chg(modified=[ORDER])))
    assert out["lost_count"] == 0 and out["stale"] == [], out
    assert calls == [], f"行号漂移不许向下游标脏: {calls}"
    # 挪行的类声明条目续籍：保既有 ID、行号跟随新位置（新类声明在第 5 行），
    # 正文里的 [F-n] 不串位（就近匹配选中的是离新位置最近的旧锚点）
    live = [f for f in state.saved["facts"]
            if f["tier"] == TIER_CITABLE and f["state"] != "gone"]
    renewed = [f for f in live if f["id"] in ids_before]
    assert any(f["symbol"] == "OrderService" and f["line"] == 5 for f in renewed), \
        (ids_before, live)
    # 同符号的另一条锚点（旧类声明行）本轮只剩一个位置可认领 → 多余锚点降级 gone，
    # 但它的同一性仍在清单里活着，所以不触发失效传导（上一条断言已锁）
    gone = [f for f in state.saved["facts"] if f["state"] == "gone"]
    assert [f["id"] for f in gone] == ["F-1"], gone
