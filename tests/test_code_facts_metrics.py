"""清单维度度量（P2-d）：只用已落库的真实计数，零分母一律 null。

这三个数决定「门禁该松还是该紧」，所以口径要锁死：

  1. 分母是**被判定过的引用条数**（`listed + fresh_true + fabricated`），不是阶段数——
     一个阶段引 30 处和一个阶段提 1 句不该等权；
  2. 免责遮罩掉的（声明新增 / 待核对）与 `suspect`（类在、成员没核到）不进分母：
     把「我没查到」算成「它在编」会让指标失去意义；
  3. 数据只从清单槽 `ref_checks` 快照读，度量端点**不重跑核验**——事后重算用的是后来的
     清单，与当时拦下的那份产出无关；
  4. 零分母返回 null，不是 0；样本不足标 low_sample。
"""

import asyncio

from forge.effect_metrics import MIN_SAMPLE, assemble, facts_metrics
from forge.facts.common import now_iso
from forge.facts.service import CodeFactsService
from forge.stage_config import FACTS_STAGE_ID
from conftest import CB_ORDER

ORDER = "order-core/src/main/java/com/x/order/service/OrderService.java"
_BODY = ("package com.x.order;\n\npublic class {cls} {{\n"
         "    public String {meth}(String no) {{ return no; }}\n}}\n")


class _State:
    def __init__(self, docs=None, fail_persist=False):
        self.docs = dict(docs or {})
        self.fail_persist = fail_persist
        self.persist_calls = 0

    async def get_state(self, rid, sid, cb=None):
        # 返回副本：真实存储在序列化/反序列化之后与调用方拿到的对象再无关系，
        # 直接给原对象会让「写库失败但内存被改脏」这类问题在测试里看不见。
        return dict(self.docs.get((sid, cb), {}))

    async def _persist(self, rid, sid, st, cb=None):
        self.persist_calls += 1
        if self.fail_persist:
            raise RuntimeError("storage down")
        self.docs[(sid, cb)] = st


class _Cfg(dict):
    def __init__(self, *a, enabled=True, mode="strict", **kw):
        super().__init__(*a, **kw)
        self._enabled = enabled
        self._mode = mode

    def facts_enabled(self):
        return self._enabled

    def facts_int(self, key, default, minimum=0):
        return int(self.get(key, default))

    def facts_policy_value(self, key, default=None):
        return self.get(key, default)

    def facts_mode(self, stage_id, stage=None):
        return self._mode

    def facts_granularity(self, stage_id, stage=None):
        return "symbol"

    def facts_source_stages(self):
        return ["research"]


def _snap(stage="design", cb="", listed=0, fresh=0, fab=0, miss=0, **kw):
    out = {"stage": stage, "codebase_id": cb, "at": now_iso(), "total": listed + fresh + fab,
           "listed": listed, "fresh_true": fresh, "fabricated": fab,
           "fact_miss": miss, "suspect": 0, "exempt": 0}
    out.update(kw)
    return out


def _slot(snaps, **kw):
    rec = {"stage_id": FACTS_STAGE_ID, "codebase_id": "", "status": "materialized",
           "ref_checks": list(snaps)}
    rec.update(kw)
    return rec


# ---------------------------------------------------------------------------
# ① 指标口径
# ---------------------------------------------------------------------------

def test_zero_denominator_is_none_not_zero():
    m = facts_metrics([])
    assert set(m) == {"fact_coverage", "fact_miss_rate", "ref_integrity"}
    for one in m.values():
        assert one["denominator"] == 0 and one["sample"] == 0
        assert one["value"] is None, "0 会被读成「实测为零」，这里必须没有值"
        assert one["low_sample"] is True


def test_only_the_facts_slot_snapshots_are_read():
    """判定快照只认清单槽：真实阶段记录里同名 `ref_checks` 字段不该被算进来。"""
    stray = {"stage_id": "design", "status": "confirmed",
             "ref_checks": [_snap(listed=9)]}
    m = facts_metrics([stray, _slot([_snap(listed=1, fab=1)])])
    assert m["fact_coverage"]["denominator"] == 2, m["fact_coverage"]
    assert m["fact_coverage"]["numerator"] == 1


def test_three_counters_share_one_denominator():
    snaps = [_snap("design", "", listed=6, fresh=2, fab=2, miss=2),
             _snap("plan", "", listed=1, fresh=0, fab=0, miss=0)]
    m = facts_metrics([_slot(snaps)])
    for key in ("fact_coverage", "fact_miss_rate", "ref_integrity"):
        assert m[key]["denominator"] == 11, (key, m[key])
        assert m[key]["stage_checks"] == 2, (key, m[key])
    assert m["fact_coverage"]["value"] == round(7 / 11, 4)
    assert m["fact_miss_rate"]["value"] == round(2 / 11, 4)
    assert m["ref_integrity"]["value"] == round(9 / 11, 4)
    # 真实率 = 1 − 臆造率：两个数必须互相印证，不能各算一套
    assert m["ref_integrity"]["value"] == round(1 - 2 / 11, 4)


def test_exempt_and_suspect_stay_out_of_the_denominator():
    """免责遮罩与「类在、成员没核到」都不是造假，混进分母等于把指标做成噪声。"""
    m = facts_metrics([_slot([_snap(listed=1, fab=1, exempt=4, suspect=3)])])
    assert m["fact_coverage"]["denominator"] == 2, m["fact_coverage"]
    assert m["ref_integrity"]["exempt"] == 4
    assert m["ref_integrity"]["suspect"] == 3


def test_acknowledged_refs_are_counted_not_erased():
    """带责放行只留痕「谁接受了不合格产出」，不会把判假的引用从分母里摘掉。"""
    from forge.stage_config import DOC_REFERENCE_ACK_KEY
    slot = _slot([_snap(listed=2, fab=1)])
    acked = {"stage_id": "design", "status": "confirmed",
             DOC_REFERENCE_ACK_KEY: {"reason": "赶发布", "counts": {"fabricated": 1}}}
    m = facts_metrics([slot, acked])["ref_integrity"]
    assert m["refs_acknowledged"] == 1, m
    assert m["fabricated"] == 1 and m["denominator"] == 3, m


def test_low_sample_follows_ref_count_not_stage_count():
    """1 个阶段判了 5 条 = 样本够；5 个阶段各判 0 条 = 没有分母，不冒充结论。"""
    enough = facts_metrics([_slot([_snap(listed=MIN_SAMPLE)])])["fact_coverage"]
    assert enough["low_sample"] is False and enough["value"] == 1.0
    empty = facts_metrics([_slot([_snap(stage=f"s{i}") for i in range(MIN_SAMPLE)])])
    assert empty["fact_coverage"]["denominator"] == 0
    assert empty["fact_coverage"]["stage_checks"] == MIN_SAMPLE
    assert empty["fact_coverage"]["low_sample"] is True


def test_assemble_carries_facts_metrics_with_reading_notes():
    report = assemble(states=[_slot([_snap(listed=1, fab=1, miss=1)])],
                      run_stats={}, regression_reports=[])
    assert set(report["metrics"]) >= {"fact_coverage", "fact_miss_rate", "ref_integrity"}
    assert any("ref_checks" in n or "被判定过的引用条数" in n for n in report["notes"]), \
        report["notes"]
    # 清单槽记录本身不能被算进「已确认阶段」——它是系统派生的读侧产物，不是产出
    assert report["metrics"]["stage_first_pass"]["denominator"] == 0


# ---------------------------------------------------------------------------
# ② 判定快照的落库（度量的唯一数据源）
# ---------------------------------------------------------------------------

def _repo(tmp_path):
    root = tmp_path / "order-svc"
    fp = root / ORDER
    fp.parent.mkdir(parents=True, exist_ok=True)
    fp.write_text(_BODY.format(cls="OrderService", meth="handle"), encoding="utf-8")
    return root


def _svc(tmp_path, state=None, cfg=None, root=None):
    root = root or _repo(tmp_path)
    binds = [{"id": CB_ORDER, "name": "订单系统", "short_name": "订单",
              "local_path": str(root), "git_url": "g", "branch": "main"}]
    return CodeFactsService(state=state or _State(), config=_Cfg() if cfg is None else cfg,
                            bindings=lambda rid: binds, ledger_entries=lambda rid: [])


def _design_text():
    """一条抄清单（真）+ 一条臆造（仓库里没有这个类）。"""
    return ("# 技术方案\n\n"
            f"- 入口 {ORDER}:3(OrderService) 增加幂等校验。\n"
            "- 风控拦截在 RiskGateService.java:8，未通过则拒绝下单。\n")


def _verify(tmp_path, docs=None, cfg=None, root=None):
    # research 产出按 (stage, codebase) 存，与 source_contents 的读法同口径
    st = _State(docs={
        ("research", CB_ORDER): {"draft_content": f"- 证据：{ORDER}:3(OrderService)\n"},
        ("design", None): {"stage_id": "design", "draft_content": _design_text(),
                           "facts_stamp": {"sig": "x", "chars": 100, "at": now_iso()}},
    })
    svc = _svc(tmp_path, state=st, cfg=cfg, root=root)
    asyncio.run(svc.derive("req"))
    res = asyncio.run(svc.verify_doc_refs("req", stage_id="design", content=_design_text()))
    return st, svc, res


def test_verify_writes_one_snapshot_per_stage(tmp_path):
    st, svc, res = _verify(tmp_path)
    assert res["checked"] is True, res
    slot = st.docs.get((FACTS_STAGE_ID, None)) or {}
    snaps = slot.get("ref_checks") or []
    assert len(snaps) == 1, snaps
    one = snaps[0]
    assert (one["stage"], one["codebase_id"]) == ("design", ""), one
    assert one["fabricated"] == 1, one          # 臆造那条计入了真实分母
    assert one["listed"] >= 1, one
    assert one["sig"] == slot.get("signature"), "快照必须记下当时那份清单的指纹"


def test_snapshot_overwrites_the_same_stage(tmp_path):
    """同一阶段重判只留最新结论：累加会把一轮反复确认的需求算成多份样本。"""
    st, svc, _ = _verify(tmp_path)
    first = st.docs[(FACTS_STAGE_ID, None)]["ref_checks"][0]
    second = asyncio.run(svc.verify_doc_refs("req", stage_id="design",
                                             content=_design_text()))
    assert second["checked"] is True
    snaps = st.docs[(FACTS_STAGE_ID, None)]["ref_checks"]
    assert len(snaps) == 1, snaps
    assert snaps[0]["fabricated"] == first["fabricated"]
    assert snaps[0]["at"] >= first["at"]


def test_per_system_snapshots_do_not_collapse(tmp_path):
    """同阶段不同系统各留一条：多代码库下两条判定是两份独立产出，不能互相顶掉。"""
    st, svc, _ = _verify(tmp_path)
    st.docs[("design", CB_ORDER)] = {"stage_id": "design", "draft_content": _design_text(),
                                     "facts_stamp": {"sig": "y", "chars": 90,
                                                     "at": now_iso()}}
    asyncio.run(svc.verify_doc_refs("req", stage_id="design", codebase_id=CB_ORDER,
                                    content=_design_text()))
    snaps = st.docs[(FACTS_STAGE_ID, None)]["ref_checks"]
    assert sorted(s["codebase_id"] for s in snaps) == ["", CB_ORDER], snaps


def test_not_judged_writes_nothing(tmp_path):
    """存量豁免（没注入过清单）→ checked=False：没有判定就不该有计数，否则分母造假。"""
    st = _State(docs={("research", CB_ORDER): {"draft_content": f"- 证据：{ORDER}:3(Order)\n"}})
    svc = _svc(tmp_path, state=st)
    res = asyncio.run(svc.verify_doc_refs("req", stage_id="design", content=_design_text()))
    assert res["checked"] is False and res["skipped"] == "not_injected", res
    assert (st.docs.get((FACTS_STAGE_ID, None)) or {}).get("ref_checks") in (None, [])


def test_disabled_facts_writes_nothing(tmp_path):
    st, svc, res = _verify(tmp_path, cfg=_Cfg(enabled=False))
    assert res["checked"] is False and res["skipped"] == "disabled", res
    assert st.docs.get((FACTS_STAGE_ID, None)) is None, "关掉机制后不该留下任何清单痕迹"


def test_snapshot_write_failure_does_not_break_the_verdict(tmp_path):
    """度量留痕是附加品：存储写失败必须照样返回判定，否则门禁比产出更难用。

    清单直接预置（不跑 derive）——这条要测的是「写不进库」，不是「读不到仓库」。
    """
    fact = {"id": "F-1", "system": CB_ORDER, "path": ORDER, "line": 3,
            "symbol": "OrderService", "tier": "citable", "src": "research",
            "state": "verified", "key": f"{CB_ORDER}|{ORDER.lower()}|3|OrderService"}
    st = _State(docs={("design", None): {"stage_id": "design",
                                         "draft_content": _design_text(),
                                         "facts_stamp": {"sig": "x", "chars": 1,
                                                         "at": now_iso()}},
                      (FACTS_STAGE_ID, None): {"facts": [fact], "signature": "sig-1",
                                               "ref_checks": []}},
              fail_persist=True)
    svc = _svc(tmp_path, state=st)
    res = asyncio.run(svc.verify_doc_refs("req", stage_id="design", content=_design_text()))
    assert res["checked"] is True and res["fabricated"], res
    assert st.docs[(FACTS_STAGE_ID, None)]["ref_checks"] == []
    assert facts_metrics([dict(st.docs[(FACTS_STAGE_ID, None)],
                               stage_id=FACTS_STAGE_ID)])["fact_coverage"]["denominator"] == 0
    assert facts_metrics([dict(st.docs[(FACTS_STAGE_ID, None)],
                               stage_id=FACTS_STAGE_ID)])["fact_coverage"]["value"] is None


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
