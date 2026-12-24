"""`{code_facts}` 投影：分层渲染、预算回填与提示词注入（P0）。

投影是**读侧派生**，所以这里既测渲染函数本身，也测「模板里确实有这个占位符、且能被
替换」——后者漏掉的话，清单物化得再好也不会进提示词（历史上 `{interaction_ledger}`
就曾在 plan 里缺席，多代码库指引静默丢失）。
"""

from pathlib import Path

import pytest

from forge.ledger.evidence import reset_index_cache
from forge.facts.common import (
    FACTS_HEADING,
    FACTS_TAIL_ANCHOR,
    TIER_CITABLE,
    TIER_EXISTS,
)
from forge.facts.render import (
    render_facts_projection,
    strip_facts_projection,
    fact_ref_ids,
)
from forge.prompts_service import SYSTEM_PLACEHOLDERS
from forge.stage_config import resolve_sdlc_config
from forge.stage_orchestrator import StageOrchestrator
from forge.stage_repo import StageRepoMixin
from conftest import BINDINGS, CB_ORDER, CB_PAY, REQ

ROOT = Path(__file__).resolve().parents[1]
_STAGES = resolve_sdlc_config(ROOT / "config" / "sdlc.yaml")["stages"]

IFACE = "order-view/src/main/java/com/x/order/web/OrderPayController.java"
DTO = "order-view/src/main/java/com/x/order/dto/OrderPayReqDto.java"
XML = "order-view/src/main/resources/mapper/OrderPayMapper.xml"


def _stage_prompts(stage: dict):
    if "prompt" in stage:
        return [stage["prompt"]]
    return [p["prompt"] for p in (stage.get("phases") or [])]


def _fact(fid, path, line, symbol, tier=TIER_CITABLE, **kw):
    f = {"id": fid, "system": CB_ORDER, "path": path, "line": line,
         "symbol": symbol, "tier": tier, "state": "verified",
         "snippet": f"public interface {symbol} {{", "kind": "class"}
    f.update(kw)
    return f


# ---------------- 1. 模板与占位符注册 ----------------

def test_facts_placeholder_registered_and_patched():
    """`{code_facts}` 必须在系统注入清单里——否则旧版自定义提示词丢了它无人知晓。"""
    assert "code_facts" in SYSTEM_PLACEHOLDERS
    assert "证据" in SYSTEM_PLACEHOLDERS["code_facts"]


def test_plan_design_build_templates_render_facts():
    """plan / design / build 的模板都要有 `{code_facts}`，且排在台账投影之后。

    排在后面是有意的：清单是「本系统代码里有什么」，台账是「跨系统约定了什么」，
    后者口径更硬，模型先读到约束再对照事实，才不会出现「按清单施工、无视契约」。
    """
    for sid in ("plan", "design", "build"):
        prompts = _stage_prompts(_STAGES[sid])
        assert any("{code_facts}" in tpl for tpl in prompts), \
            f"{sid} 模板缺 {{code_facts}}，清单物化了也进不了提示词"
        for tpl in prompts:
            if "{code_facts}" not in tpl:
                continue
            rendered = StageOrchestrator._render(
                tpl, code_facts="__FACTS__", interaction_ledger="__LEDGER__")
            assert "__FACTS__" in rendered, f"{sid}: {{code_facts}} 未被替换（残留字面量）"
            assert rendered.find("__LEDGER__") < rendered.find("__FACTS__"), \
                f"{sid}: 事实清单应排在台账投影之后"


# ---------------- 2. 分层渲染 ----------------

def test_empty_facts_renders_nothing():
    """无事实、无新增声明、无裸契约 → 空串：模板里那一节整体消失，不留空标题。"""
    assert render_facts_projection([]) == ""
    assert render_facts_projection([], new_decls=[], contract_only=[]) == ""


def test_citable_line_is_copy_ready_and_tiers_are_separated():
    out = render_facts_projection([
        _fact("F-1", IFACE, 12, "OrderPayController"),
        _fact("F-2", XML, None, "", tier=TIER_EXISTS),
    ], new_decls=["order-view/src/main/java/com/x/order/web/OrderRefundController.java"])
    # ① 层：整行「证据：path:line(symbol)」+ 该行原文，模型照着抄即可
    assert f"[F-1] 证据：{IFACE}:12(OrderPayController)" in out
    assert "public interface OrderPayController" in out
    # ② 层：只说存在，明确不许当证据
    assert "仅证明文件存在" in out
    assert f"证据：{XML}" not in out
    # ④ 层：新增目标**不给 F-id**，否则等于允许产出写「证据：新增文件:1」自证既有性
    new_seg = out[out.index("声明为新增"):]
    assert "OrderRefundController.java" in new_seg
    assert "[F-" not in new_seg
    assert out.startswith(FACTS_HEADING)
    assert FACTS_TAIL_ANCHOR in out


def test_empty_tier_headings_are_not_emitted():
    """某层没有条目时连标题都不要输出——残留标题会诱导模型编内容去填满它。"""
    out = render_facts_projection([_fact("F-1", IFACE, 12, "OrderPayController")])
    assert "可直接引用" in out
    for head in ("仅证明文件存在", "跨系统契约锚点", "声明为新增"):
        assert head not in out


def test_contract_only_annotated_as_agreement():
    """③ 层（台账已确认但代码侧钉不出实现）必须标成「约定」，不能像既有代码。"""
    out = render_facts_projection(
        [], bindings=[{"id": CB_ORDER, "name": "订单系统"},
                      {"id": CB_PAY, "name": "支付系统"}],
        contract_only=[{"id": "C-7", "iface": "POST /api/pay/deduct"}])
    assert "[C-7] POST /api/pay/deduct" in out
    assert "代码侧未核到实现" in out
    assert "不得写成既有代码证据" in out


def test_single_system_run_does_not_leak_other_system_paths():
    """按系统运行时只投本系统条目：把 A 库路径写进 B 库改造点是最典型的串位。"""
    facts = [_fact("F-1", IFACE, 12, "OrderPayController"),
             _fact("F-2", "pay-view/src/main/java/com/x/pay/PayApi.java", 3,
                   "PayApi", system=CB_PAY)]
    out = render_facts_projection(facts, codebase_id=CB_PAY)
    assert "PayApi.java" in out and IFACE not in out
    out_all = render_facts_projection(facts, bindings=[
        {"id": CB_ORDER, "name": "订单系统"}, {"id": CB_PAY, "name": "支付系统"}])
    assert "系统 订单系统：" in out_all and "系统 支付系统：" in out_all
    # 单系统时不写「系统 X：」——那行纯属噪音
    assert "系统 " not in out


# ---------------- 3. 预算 ----------------

def test_tier_one_backfills_unused_budget():
    """① 层优先吃满：②③④ 没用完的额度回头补给可引用层，挤掉的只是提示性条目。"""
    many = [_fact(f"F-{i}", f"m/src/main/java/com/x/M{i}Service.java", i + 1,
                  f"M{i}Service") for i in range(40)]
    tight = render_facts_projection(many, budget_chars=1200)
    roomy = render_facts_projection(many, budget_chars=6000)
    n_tight = tight.count("[F-")
    n_roomy = roomy.count("[F-")
    assert 0 < n_tight < n_roomy, "预算收紧应只截断条数，而不是把 ① 层整段丢掉"
    assert "上下文预算上限" in tight or "已达" in tight
    assert len(tight) < len(roomy)


def test_no_budget_keeps_all_items():
    many = [_fact(f"F-{i}", f"m/src/main/java/com/x/M{i}Service.java", i + 1,
                  f"M{i}Service") for i in range(12)]
    out = render_facts_projection(many, budget_chars=None)
    assert out.count("[F-") == 12
    assert "预算上限" not in out


def test_budgeted_citable_cap_raised_without_changing_no_budget_path():
    """P2-⑤：有预算时 ① 层条数上限/配额优先级提高，无预算路径保持旧上限（向后兼容）。

    ① 层被截断会把模型推回凭命名规律编类名；提高有预算路径上限让相关真实类尽量进清单。
    """
    many = [_fact(f"F-{i}", f"m/src/main/java/com/x/M{i}Service.java", i + 1,
                  f"M{i}Service") for i in range(120)]
    budgeted = render_facts_projection(many, budget_chars=60000)
    assert budgeted.count("[F-") > 80, "有预算时 ① 层应突破旧的 80 条上限"
    assert "上下文预算上限" in budgeted or "已达" in budgeted or budgeted.count("[F-") == 120
    # 无预算路径保持旧的 TIER_ITEM_CAP[TIER_CITABLE]=80，行为不变
    unbudgeted = render_facts_projection(many, budget_chars=None)
    assert unbudgeted.count("[F-") == 80
    # 空层连标题都不输出（硬约束）
    only_citable = render_facts_projection(many[:2], budget_chars=6000)
    for head in ("仅证明文件存在", "跨系统契约锚点", "声明为新增"):
        assert head not in only_citable


# ---------------- 4. 摘除与回指 ----------------

def test_strip_removes_whole_block():
    body = render_facts_projection([_fact("F-1", IFACE, 12, "OrderPayController")])
    doc = "# 设计方案\n\n改动点见下。\n\n" + body + "\n## 待确认事项\n\n- [ ] 无\n"
    stripped = strip_facts_projection(doc)
    assert stripped is not None
    assert body not in stripped
    assert "OrderPayController" not in stripped
    assert "## 待确认事项" in stripped, "只摘投影块，正文其它内容一律不动"


def test_strip_returns_none_when_no_block():
    """正文里没有投影块 → None（调用方据此不回写，避免误触 stale 传导）。"""
    assert strip_facts_projection("# 设计方案\n\n正常正文，没有清单。\n") is None
    assert strip_facts_projection("") is None


def test_fact_ref_ids_extraction():
    assert fact_ref_ids("证据：X.java:1 [F-3]（F-11）F-3") == ["F-3", "F-11"]
    assert fact_ref_ids("没有引用") == []


# ---------------- 5. 端到端：模式开关与注入值 ----------------

@pytest.fixture
def proj_orch(orch):
    root = Path(BINDINGS[0]["local_path"])
    for rel, body in (
        (IFACE, "package com.x.order.web;\n\npublic class OrderPayController {\n"
                "    public String pay(String no) { return no; }\n}\n"),
        (DTO, "package com.x.order.dto;\n\npublic class OrderPayReqDto {\n"
              "    private String orderNo;\n}\n"),
        (XML, '<?xml version="1.0"?>\n<mapper namespace="x"/>\n'),
    ):
        fp = root / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(body, encoding="utf-8")
    reset_index_cache()
    orch.state.put("research", CB_ORDER,
                   f"扣款入口：证据：{IFACE}:3(OrderPayController)\n"
                   f"入参：证据：{DTO}\n"
                   f"改造点：证据：{XML}\n", status="confirmed")
    orch.state.put("research", CB_PAY, "", status="confirmed")
    return orch


async def test_projection_follows_stage_mode(proj_orch):
    orch = proj_orch
    assert await orch.derive_code_facts(REQ)
    out = await orch.render_code_facts(REQ, codebase_id=CB_ORDER, stage_id="design")
    assert f"证据：{IFACE}:3(OrderPayController)" in out

    orch.facts_config = dict(orch.facts_config, stage_modes={"design": "off"})
    try:
        assert await orch.render_code_facts(
            REQ, codebase_id=CB_ORDER, stage_id="design") == "", \
            "界面关掉后提示词必须整节为空，否则「关了还在注入」"
        assert await orch.render_code_facts(
            REQ, codebase_id=CB_ORDER, stage_id="plan"), "只关 design，plan 不受影响"
    finally:
        orch.facts_config = dict(orch.facts_config, stage_modes={})

    orch.facts_config = dict(orch.facts_config, enabled=False)
    try:
        assert await orch.render_code_facts(
            REQ, codebase_id=CB_ORDER, stage_id="plan") == ""
    finally:
        orch.facts_config = dict(orch.facts_config, enabled=True)


async def test_projection_scoped_to_running_system(proj_orch):
    """单系统运行只投本系统；跨库合一运行时才按系统分组。"""
    orch = proj_orch
    await orch.derive_code_facts(REQ)
    mine = await orch.render_code_facts(REQ, codebase_id=CB_ORDER, stage_id="plan")
    assert IFACE in mine and "系统 订单系统" not in mine


async def test_repo_line_index_switch_is_effective(proj_orch, tmp_path):
    """`line_index=False` 确实摘掉那两段，且不影响目录树 / README 等其余素材。

    `{code_facts}` 有内容时 runner 就是这么传参的（wiring 见下一个用例）。
    """
    orch = proj_orch
    await orch.derive_code_facts(REQ)
    assert await orch.render_code_facts(REQ, codebase_id=CB_ORDER, stage_id="design")

    root = tmp_path / "repo"
    (root / IFACE).parent.mkdir(parents=True, exist_ok=True)
    (root / IFACE).write_text(
        "package com.x.order.web;\n\npublic class OrderPayController {\n"
        "    public String pay(String no) { return no; }\n}\n", encoding="utf-8")

    cite_head = "可引用文件 + 声明行号索引【写证据只能用这一段】"
    exists_head = "其余源码路径（只证明文件存在"
    with_index = StageRepoMixin._repo_summary(root, tokens=["支付"], budget_chars=6000)
    without = StageRepoMixin._repo_summary(root, tokens=["支付"], budget_chars=6000,
                                           line_index=False)
    assert cite_head in with_index
    assert exists_head in with_index or "OrderPayController" in with_index
    assert cite_head not in without and exists_head not in without
    # 关掉索引段不影响仓库结构本身
    assert "OrderPayController.java" in without


async def test_doc_runner_injects_facts_and_switches_line_index(proj_orch, monkeypatch):
    """运行链路：`_run_doc` 拿到的 `{code_facts}` 就是投影，且据此关闭 lino 段。"""
    orch = proj_orch
    await orch.derive_code_facts(REQ)
    seen = {}

    async def _fake_codebase(requirement_id, requirement_text=None, filter_ids=None,
                             repo_budget_chars=None, line_index=True):
        seen["line_index"] = line_index
        return "__CODEBASE__"

    monkeypatch.setattr(orch, "_codebase_str", _fake_codebase)
    captured = {}

    def _capture(tpl, **ctx):
        captured.update(ctx)
        return "渲染结果"

    monkeypatch.setattr(orch, "_render", _capture)
    class _NoopLLM:
        config: dict = {}

        async def run_agent_stream(self, *a, **kw):
            return
            yield {}     # 空流：只走完提示词组装，不产出正文

    monkeypatch.setattr(orch, "llm", _NoopLLM())
    stage = dict(orch.get_stage("plan"))
    async for _ in orch._run_doc(stage, REQ, codebase_id=CB_ORDER):
        pass
    assert "code_facts" in captured, "运行链路没把 {code_facts} 传进渲染上下文"
    assert f"证据：{IFACE}:3(OrderPayController)" in captured["code_facts"]
    assert seen["line_index"] is False, "清单已注入，仓库段就该让位（避免双份行号）"
    # 注入水位线：确认门靠它区分「拿到真清单还写假引用」与「压根没清单」
    stamp = orch.ctx.run.facts_stamp.get(CB_ORDER) or {}
    assert stamp.get("chars") == len(captured["code_facts"])
    assert len(stamp.get("sig") or "") == 12 and stamp.get("at")


async def test_stamp_only_recorded_when_projection_injected(proj_orch):
    """空投影不记水位线，且裸 Mixin（没有 `ctx`）调用不报错——水位线缺了只是不判。"""
    from forge.facts.common import stamp_facts_injection

    orch = proj_orch
    orch.facts_config = dict(orch.facts_config, enabled=False)
    try:
        stamp_facts_injection(orch, "", CB_ORDER)
        assert CB_ORDER not in orch.ctx.run.facts_stamp
    finally:
        orch.facts_config = dict(orch.facts_config, enabled=True)

    class _Bare:      # 裸 runner mixin：没有 StageContextMixin
        pass

    stamp_facts_injection(_Bare(), "证据：x.java:1(X)", CB_ORDER)   # 不得抛
