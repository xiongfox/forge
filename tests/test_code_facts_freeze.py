"""代码事实清单的物化 / 冻结 / 失效（P0 主链路）。

锁住四条不变量（它们决定清单能不能当「可引用白名单」用）：

1. **只有核得到的才进清单**：来源产出里的引用逐条过仓库核验，编造的路径根本不出现
   （而不是进清单再标假——白名单里必须全真）。
2. **幂等**：原料、绑定集、策略三者没变 → 第二次 derive 直接返回现状，编号不漂移。
3. **按系统隔离**：A 系统重新调研不会把 B 系统的事实判失效（`scope` 增量刷新）。
4. **失效不删号**：核不到的条目降级为 `gone` 但保留 `F-n`，已写进正文的引用永不串到
   别的文件；人工 pin 的条目优先于系统推断，不会被判失效。

判据本身（三态引用判定、门禁）在 P1，本文件不测。
"""

from pathlib import Path

import pytest

from forge.ledger.evidence import reset_index_cache
from forge.facts.common import TIER_CITABLE, TIER_EXISTS
from forge.facts.store import live_facts
from forge.stage_orchestrator import StageOrchestrator
from conftest import (
    BINDINGS,
    CB_ORDER,
    CB_PAY,
    RESEARCH_ORDER,
    REQ,
    SECTION_CONTRACT_TAIL,
    make_orchestrator,
)

# 绑定库里的真实文件（前缀 order-/pay- 与 conftest 的仓库归属规则一致）
ORDER_IFACE = "order-fact/src/main/java/com/x/order/client/OrderPayClient.java"
ORDER_LISTENER = "order-fact/src/main/java/com/x/order/mq/OrderPaidListener.java"
PAY_IFACE = "pay-fact/src/main/java/com/x/pay/api/PayDeductApi.java"
GHOST = "order-fact/src/main/java/com/x/order/client/NotExistAnyWhereClient.java"


def _write(root: str, rel: str, body: str) -> None:
    fp = Path(root) / rel
    fp.parent.mkdir(parents=True, exist_ok=True)
    fp.write_text(body, encoding="utf-8")


def _seed_repos() -> None:
    """把「被引用的类」真实建到两个绑定库里（行号固定，便于断言抄写形态）。"""
    _write(BINDINGS[0]["local_path"], ORDER_IFACE,
           "package com.x.order.client;\n"
           "\n"
           "public interface OrderPayClient {\n"
           "    Response deduct(String orderNo);\n"
           "}\n")
    _write(BINDINGS[0]["local_path"], ORDER_LISTENER,
           "package com.x.order.mq;\n"
           "\n"
           "public class OrderPaidListener {\n"
           "    public void onMessage(String body) { }\n"
           "}\n")
    _write(BINDINGS[1]["local_path"], PAY_IFACE,
           "package com.x.pay.api;\n"
           "\n"
           "public interface PayDeductApi {\n"
           "    Response deduct(String orderNo);\n"
           "}\n")
    reset_index_cache()


def _research_order(extra: str = "") -> str:
    return (
        "# 需求调研报告\n\n"
        "## 二、跨代码库数据交互梳理\n\n"
        f"扣款：证据：{ORDER_IFACE}:3(OrderPayClient)；{GHOST}:7(GhostClient)\n"
        f"消息：证据：{ORDER_LISTENER}:3(OrderPaidListener)\n{extra}"
    )


def _research_pay() -> str:
    return ("# 需求调研报告\n\n"
            f"扣款入口：证据：{PAY_IFACE}:3(PayDeductApi)\n")


@pytest.fixture
def facts_orch(orch):
    _seed_repos()
    orch.state.put("research", CB_ORDER, _research_order(), status="confirmed")
    orch.state.put("research", CB_PAY, _research_pay(), status="confirmed")
    return orch


# ---------------- 1. 只收已核验的引用 ----------------

async def test_derive_drops_fabricated_paths(facts_orch):
    orch = facts_orch
    res = await orch.derive_code_facts(REQ)
    assert res["skipped"] == ""
    facts = await orch.get_code_facts(REQ)
    paths = {f["path"] for f in facts}
    assert ORDER_IFACE in paths and ORDER_LISTENER in paths and PAY_IFACE in paths
    # 编造的路径**不进清单**（而不是进来再标假）
    assert not any("Ghost" in p for p in paths), paths
    # 路径是仓库内相对路径：注入提示词后模型抄出去必须能直接 open
    for f in facts:
        assert not f["path"].startswith("/")
    # 引用到的都核到了行号 + 符号 → ① 层可直接引用
    citable = [f for f in facts if f["tier"] == TIER_CITABLE]
    assert len(citable) == 3
    one = next(f for f in citable if f["path"] == ORDER_IFACE)
    assert one["line"] == 3 and one["symbol"] == "OrderPayClient"
    assert "interface OrderPayClient" in one["snippet"]


async def test_derive_survives_unreadable_repo(facts_orch, tmp_path):
    """仓库读不到（本地路径失效）时退化成「这条不进清单」，不抛异常、不打挂阶段运行。"""
    _seed_repos()
    broken = make_orchestrator(bindings=[
        dict(BINDINGS[0], local_path=str(tmp_path / "no-such-checkout")),
        dict(BINDINGS[1]),
    ])
    broken.state.put("research", CB_ORDER, _research_order(), status="confirmed")
    broken.state.put("research", CB_PAY, _research_pay(), status="confirmed")
    res = await broken.derive_code_facts(REQ)
    assert isinstance(res, dict) and not res.get("error")
    facts = await broken.get_code_facts(REQ)
    # 坏库那条一律不进清单（核不到 = 不采信），且**不连累**另一个系统：
    # 清单缺失只是少一份白名单，阶段照跑、下游只是没有可抄的行号。
    assert {f["system"] for f in facts} == {CB_PAY}
    assert not any(f["path"].startswith("order-fact/") for f in facts)


# ---------------- 2. 幂等 ----------------

async def test_derive_is_idempotent_and_keeps_ids(facts_orch):
    orch = facts_orch
    first = await orch.derive_code_facts(REQ)
    ids = [(f["id"], f["path"], f["line"]) for f in await orch.get_code_facts(REQ)]
    assert first["skipped"] == "" and ids

    again = await orch.derive_code_facts(REQ)
    assert again["skipped"] == "fresh", "原料未变不该重扫仓库"
    assert [(f["id"], f["path"], f["line"]) for f in await orch.get_code_facts(REQ)] == ids

    # 重复确认（内容一模一样）同样不该让编号漂移
    orch.state.put("research", CB_ORDER, _research_order(), status="confirmed")
    third = await orch.derive_code_facts(REQ)
    assert third["skipped"] == "fresh"


async def test_signature_changes_with_content_and_policy(facts_orch):
    orch = facts_orch
    base = await orch.code_facts_signature(REQ)
    orch.state.put("research", CB_ORDER, _research_order("新增：另有一条引用\n"),
                   status="confirmed")
    assert await orch.code_facts_signature(REQ) != base

    orch.state.put("research", CB_ORDER, _research_order(), status="confirmed")
    assert await orch.code_facts_signature(REQ) == base, "回到原正文签名须复原（无状态残留）"

    cfg = dict(orch.facts_config)
    cfg["granularity"] = "concept"
    orch.facts_config = cfg
    try:
        assert await orch.code_facts_signature(REQ) != base, "策略变了必须重算"
    finally:
        orch.facts_config = dict(orch.facts_config, granularity="symbol")


# ---------------- 3. 按系统隔离 ----------------

async def test_scope_refresh_does_not_vanish_other_system(facts_orch):
    orch = facts_orch
    await orch.derive_code_facts(REQ)
    pay_before = {f["id"] for f in await orch.get_code_facts(REQ, codebase_id=CB_PAY)}

    # A 系统重跑：把一条引用换成另一条（A 侧的旧引用应当 gone）
    orch.state.put("research", CB_ORDER,
                   f"只留一个：证据：{ORDER_LISTENER}:3(OrderPaidListener)\n",
                   status="confirmed")
    res = await orch.derive_code_facts(REQ, scope=[CB_ORDER])
    assert res["skipped"] == ""
    assert pay_before == {f["id"] for f in await orch.get_code_facts(REQ, codebase_id=CB_PAY)}, \
        "B 系统的事实不该被 A 系统的重算标失效"
    assert ORDER_IFACE not in {f["path"] for f in await orch.get_code_facts(REQ,
                                                                          codebase_id=CB_ORDER)}


# ---------------- 4. 失效不删号 + 人工 pin ----------------

async def test_vanished_fact_keeps_its_id(facts_orch):
    orch = facts_orch
    await orch.derive_code_facts(REQ)
    gone_target = next(f for f in await orch.get_code_facts(REQ) if f["path"] == PAY_IFACE)

    new_path = "pay-fact/src/main/java/com/x/pay/api/PayNewApi.java"
    _write(BINDINGS[1]["local_path"], new_path,
           "package com.x.pay.api;\n\npublic interface PayNewApi {\n}\n")
    # 旧接口不再被引用、换成新接口：旧条目应 gone，新条目拿新号
    orch.state.put("research", CB_PAY, f"改走新接口：证据：{new_path}:3(PayNewApi)\n",
                   status="confirmed")
    reset_index_cache()
    await orch.derive_code_facts(REQ, force=True)

    st = await orch.get_code_facts_state(REQ)
    all_ids = {f["id"] for f in st["facts"]}
    assert gone_target["id"] in all_ids, "ID 必须留着，否则正文里的 [F-x] 会串位"
    live = live_facts(st["facts"])
    assert gone_target["id"] not in {f["id"] for f in live}
    assert PAY_IFACE not in {f["path"] for f in live}
    # 新条目拿新号，绝不复用失效条目的号
    fresh = next(f for f in live if f["path"] == new_path)
    assert fresh["id"] != gone_target["id"]
    assert int(fresh["id"].split("-")[1]) > int(gone_target["id"].split("-")[1])
    # 失效条目不再进投影
    assert PAY_IFACE not in await orch.render_code_facts(
        REQ, codebase_id=CB_PAY, stage_id="design")


async def test_pin_overrides_system_verdict(facts_orch):
    orch = facts_orch
    await orch.derive_code_facts(REQ)
    target = next(f for f in await orch.get_code_facts(REQ) if f["path"] == PAY_IFACE)

    assert (await orch.pin_code_fact(REQ, target["id"], note="人工确认在 feature 分支")
            )["ok"] is True
    # 只许 pin 已存在的条目：pin 一条不存在的事实等于往白名单塞私货
    unknown = await orch.pin_code_fact(REQ, "F-9999")
    assert unknown["ok"] is False and unknown["reason"] == "unknown_fact"

    # 来源里把它抹掉：pinned 的仍留在清单里且不判失效
    orch.state.put("research", CB_PAY, "本次没引用任何代码。\n", status="confirmed")
    await orch.derive_code_facts(REQ, force=True)
    live = await orch.get_code_facts(REQ, codebase_id=CB_PAY)
    kept = next(f for f in live if f["id"] == target["id"])
    assert kept["pinned"] is True and kept["state"] == "verified"
    assert kept["pin_note"] == "人工确认在 feature 分支"
    assert PAY_IFACE in await orch.render_code_facts(
        REQ, codebase_id=CB_PAY, stage_id="design")

    # 摘除 pin 后回到系统口径：下一轮核不到就 gone
    assert (await orch.unpin_code_fact(REQ, target["id"]))["ok"] is True
    await orch.derive_code_facts(REQ, force=True)
    assert target["id"] not in {f["id"] for f in await orch.get_code_facts(
        REQ, codebase_id=CB_PAY)}


# ---------------- 5. 存在性层级与上限 ----------------

async def test_ref_without_line_still_gets_real_decl_line(facts_orch):
    """正文只写路径不写行号时，系统自己把类声明行算出来 → 仍属 ① 可引用。

    这不是「替模型估行号」：声明行是从仓库里读出来的真实锚点，与 `verify_evidence`
    同一条核验路径；模型抄它和自己估一个是两回事。
    """
    orch = facts_orch
    orch.state.put("research", CB_PAY, f"入口在 {PAY_IFACE}，行号未记。\n",
                   status="confirmed")
    await orch.derive_code_facts(REQ, scope=[CB_PAY], force=True)
    hit = [f for f in await orch.get_code_facts(REQ, codebase_id=CB_PAY)
           if f["path"] == PAY_IFACE]
    assert hit and all(f["tier"] == TIER_CITABLE for f in hit)
    assert hit[0]["line"] == 3


async def test_file_without_symbol_anchor_is_exists_tier(facts_orch):
    """文件真实但钉不出符号锚点（配置 / 资源文件）→ ② 仅证明存在，不给行号。"""
    orch = facts_orch
    xml = "order-fact/src/main/resources/mapper/OrderPayMapper.xml"
    _write(BINDINGS[0]["local_path"], xml, '<?xml version="1.0"?>\n<mapper/>\n')
    reset_index_cache()
    orch.state.put("research", CB_ORDER, f"改造点：证据：{xml}\n", status="confirmed")
    await orch.derive_code_facts(REQ, scope=[CB_ORDER], force=True)
    hit = [f for f in await orch.get_code_facts(REQ, codebase_id=CB_ORDER)
           if f["path"] == xml]
    assert hit and all(f["tier"] == TIER_EXISTS for f in hit)
    proj = await orch.render_code_facts(REQ, codebase_id=CB_ORDER, stage_id="design")
    assert "仅证明文件存在" in proj
    assert f"证据：{xml}:" not in proj, "② 层条目不得渲染成带行号的可引用形态"


async def test_max_facts_truncation_is_recorded(facts_orch):
    orch = facts_orch
    orch.facts_config = dict(orch.facts_config, max_facts=2)
    res = await orch.derive_code_facts(REQ, force=True)
    assert res["skipped"] == ""
    st = await orch.get_code_facts_state(REQ)
    assert len(live_facts(st["facts"])) <= 2
    assert str(st.get("derive_error") or "").startswith("truncated:")


async def test_disabled_policy_short_circuits(facts_orch):
    orch = facts_orch
    orch.facts_config = dict(orch.facts_config, enabled=False)
    assert await orch.derive_code_facts(REQ) == {"enabled": False, "skipped": "disabled"}
    assert await orch.get_code_facts(REQ) == []


# ---------------- 6. 确认时刷新（编排链路） ----------------

async def test_confirm_source_stage_refreshes_facts(orch):
    """来源阶段（research）确认 → 清单自动物化；非来源阶段的确认不触发重算。"""
    _seed_repos()
    orch.state.put("research", CB_ORDER, RESEARCH_ORDER + SECTION_CONTRACT_TAIL,
                   status="draft")
    await orch.confirm_stage(REQ, "research", codebase_id=CB_ORDER)
    assert await orch.get_code_facts(REQ, codebase_id=CB_ORDER), \
        "确认后清单必须已物化，否则下游 design 拿不到可引用白名单"

    before = await orch.get_code_facts_state(REQ)
    svc = orch._gate_service()
    await svc._refresh_facts_if_source(REQ, "plan", CB_ORDER)
    assert await orch.get_code_facts_state(REQ) == before, \
        "plan 不是清单来源阶段，确认它不该触发重算"


async def test_facts_refresh_never_breaks_confirmation(facts_orch, monkeypatch):
    """清单刷新失败不能把阶段确认打挂（辅助信息出故障不阻断主流程）。"""
    def _boom(*a, **kw):
        raise RuntimeError("仓库扫描炸了")

    monkeypatch.setattr(facts_orch, "derive_code_facts", _boom)
    await facts_orch._gate_service()._refresh_facts_if_source(REQ, "research", CB_ORDER)
