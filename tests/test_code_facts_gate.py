"""代码引用完整性：三态判定（P1-a）→ 确认门禁（P1-c）→ 带责放行（P1-c/d）。

要守住的不是「能不能拦住」，而是**判据的边界**——这套机制唯一的失败模式是误杀：
一旦模型发现「诚实标注新增」也会被当造假，它会改成把新建文件谎称既有代码，
那比原问题更糟。所以每条断言都在刻「不判」的边界，而不是刻「判了」的数量。

分层：
- ① 纯判定（`verify_doc_references`）：直接在临时仓库上跑，不需要编排器；
- ② 门禁（`GateService._refs_gate` / `confirm_stage`）：四道「不判」闸门 + accept_refs 语义。

与 `test_gate_feedback_complete.py` 的分工：那个文件管「字段透传不失真」，本文件管判据本身。
"""

import asyncio
from pathlib import Path

import pytest

from forge.facts.common import TIER_CITABLE, extract_refs
from forge.facts.verify import (
    VERDICT_FABRICATED,
    VERDICT_LISTED,
    VERDICT_TRUE,
    mask_exempt_lines,
    verify_doc_references,
)
from forge.gate_service import SELF_GATE_KEYS, GateService, UpstreamPendingError
from forge.stage_config import (
    DOC_REFERENCE_ACK_KEY,
    DOC_REFERENCE_KEY,
    FACTS_STAGE_ID,
    RESEARCH_SECTIONS_KEY,
)
from conftest import CB_ORDER, REQ, make_orchestrator

ORDER = "svc/src/main/java/com/x/order/OrderService.java"
CLIENT = "svc/src/main/java/com/x/order/PayFeignClient.java"
# 仓库里真实存在、但**不在清单**里的文件——判 fresh_true 用它
CONTROLLER = "web/src/main/java/com/x/order/OrderController.java"

_BODIES = {
    ORDER: "package com.x.order;\n\npublic class OrderService {\n"
           "    public String create(String no) { return no; }\n}\n",
    CLIENT: "package com.x.order;\n\npublic interface PayFeignClient {\n"
            "    void deduct(String no);\n}\n",
    CONTROLLER: "package com.x.order.web;\n\npublic class OrderController {\n"
                "    public String list() { return null; }\n}\n",
}


@pytest.fixture
def repo(tmp_path):
    """一个「行号可证伪」的小仓库：create 在第 4 行、deduct 在第 4 行、list 在第 4 行。"""
    root = tmp_path / "repo"
    for rel, body in _BODIES.items():
        fp = root / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(body, encoding="utf-8")
    return root


@pytest.fixture
def bindings(repo):
    return [{"id": CB_ORDER, "name": "订单系统", "git_url": "git@example.com:o.git",
             "branch": "main", "local_path": str(repo)}]


def _fact(fid, path, line, symbol):
    return {"id": fid, "system": CB_ORDER, "path": path, "line": line,
            "symbol": symbol, "tier": TIER_CITABLE, "state": "verified",
            "snippet": "", "kind": "method"}


# 清单：只收 OrderService.create:4 与 PayFeignClient.deduct:4，OrderController 故意漏收
FACTS = [_fact("F-1", ORDER, 4, "create"), _fact("F-2", CLIENT, 4, "deduct")]


def _verify(text, bindings, facts=FACTS, **kw):
    return verify_doc_references(text, bindings, facts, **kw)


def _tokens(res):
    return [i["token"] for i in res["fabricated"]]


# ---------------------------------------------------------------------------
# ① 三态判定
# ---------------------------------------------------------------------------

def test_three_states_are_distinguished(bindings):
    """抄自清单=listed、仓库核到但清单漏收=fresh_true、两头都落空=fabricated。

    `fact_miss` 与 `fabricated` 必须分开：前者是**系统**的锅（清单该扩源），
    后者是**产出**的锅（拦下来让它改）。混成一个结论就没法分别度量。
    """
    res = _verify(
        "# 设计\n\n"
        f"- 扣款入口：证据：{CLIENT}:4(deduct)\n"
        f"- 列表接口：证据：{CONTROLLER}:4(list)\n"
        "- 幻影文件：证据：svc/src/main/java/com/x/order/RiskGateService.java:8\n",
        bindings)
    assert res["checked"] is True
    assert res["counts"][VERDICT_LISTED] == 1
    assert res["counts"][VERDICT_TRUE] == 1
    assert res["counts"][VERDICT_FABRICATED] == 1
    assert _tokens(res) == ["svc/src/main/java/com/x/order/RiskGateService.java:8"]
    assert res["fabricated"][0]["reason"] == "路径在绑定的代码库中不存在"
    # 清单漏收进 fact_miss，绝不进 fabricated
    assert res["fact_miss"][0]["path"] == CONTROLLER
    assert res["verdict"] == VERDICT_FABRICATED       # 有假引用时结论以造假优先
    # coverage = listed / (listed + fresh_true + fabricated)：清单到底起了多少作用
    assert res["coverage"] == pytest.approx(1 / 3, abs=1e-4)


def test_copied_line_outside_facts_still_needs_repo_proof(bindings):
    """路径在清单里、行号却是编的：文件存在≠行号存在，仍要当场核，核不到就判假。

    这是 P0 注入之后最可能剩下的造假形态——模型照抄了真路径，行号凭印象写。
    """
    res = _verify(f"# 设计\n\n- 证据：{ORDER}:99(create)\n", bindings)
    assert res["counts"][VERDICT_FABRICATED] == 1
    bad = res["fabricated"][0]
    assert "行号越界" in bad["reason"] or "无引用符号" in bad["reason"]
    # 判假明细带上「清单里已核过的行」，反馈才有可抄的替代（而不是只说「你错了」）
    assert bad.get("fact_lines") == [4]


def test_declared_new_lines_are_exempt(bindings):
    """自己写明「新增」的文件本就不该存在——判它假等于惩罚诚实标注。"""
    res = _verify(
        "# 设计\n\n"
        "- 新增 svc/src/main/java/com/x/order/PayRetryJob.java:12(run)\n"
        "- 新建 web/src/main/java/com/x/order/RefundController.java:3(create)\n",
        bindings)
    assert res["counts"][VERDICT_FABRICATED] == 0
    assert res["counts"]["exempt"] >= 1
    assert res["verdict"] in ("none", VERDICT_LISTED)


def test_pending_section_is_fully_masked(bindings):
    """「待确认事项 / 风险与待办」整章不判：那里的条目本就是悬而未决的说法。"""
    doc = ("# 设计\n\n## 方案\n"
           "- 幻影：svc/src/main/java/com/x/order/GhostService.java:7\n\n"
           "## 待确认事项\n- 是否复用 GhostOtherService.call()？\n\n## 结论\n以上。\n")
    masked, n = mask_exempt_lines(doc)
    assert n >= 1 and "GhostOtherService" not in masked
    res = _verify(doc, bindings)
    # 遮罩只吃掉待确认章，正文里的假引用照判
    assert _tokens(res) == ["svc/src/main/java/com/x/order/GhostService.java:7"]


def test_real_class_with_unverified_member_is_suspect_not_fabricated(bindings):
    """类核到了、成员没核到，且**没给行号**：记 suspect 不记 fabricated。

    没有行号就没有可证伪的锚点，硬判会逼模型给真类配一个假行号来「补全格式」——
    那比现状更糟。suspect 不拦确认，只出现在反馈里提醒它自己给真行号。
    """
    res = _verify(f"# 设计\n\n- 证据：{ORDER}:4(create)\n- 顺带调用 OrderService.freezeStock()\n",
                  bindings)
    assert res["counts"][VERDICT_FABRICATED] == 0
    assert res["counts"]["suspect"] >= 1
    assert any("freeze" in f"{s.get('token', '')}{s.get('symbol', '')}"
               for s in res["suspect"]), res["suspect"]


def test_missing_class_name_is_fabricated(bindings):
    """纯类名引用按文件名口径判：仓库里没有 RiskGateService 这个类就是造假。

    与 `ledger/evidence.py` 的 `fabricated_evidence` 同一判据（不另造一套存在性口径）。
    """
    res = _verify("# 设计\n\n- 风控：RiskGateService.check()\n", bindings)
    assert res["counts"][VERDICT_FABRICATED] == 1
    assert "RiskGateService" in _tokens(res)[0]
    assert "不存在" in res["fabricated"][0]["reason"]


def test_bare_class_with_fake_line_is_fabricated(bindings):
    """光类名带行号（`OrderService:99`）也要判：行号本身就是可证伪锚点。

    这条是 `_SYMBOL_LINE_RE` 分支存在的理由——设计稿最常见的写法正是「类名:行号」，
    早先它只在显式「证据：」段落里才被抽到，正文其它位置写就漏判。
    """
    res = _verify("# 设计\n\n- 幂等在 OrderService:99 里做。\n", bindings)
    assert res["counts"][VERDICT_FABRICATED] == 1
    assert res["fabricated"][0]["line"] == 99


def test_lowercase_dotted_token_is_not_a_class(bindings):
    """`order.paid` 是 MQ topic / 配置键，不是「类 order + 成员 paid」。

    判它假会把调研里正常的 topic 名全打成造假——`evidence.py` 为同一个坑写过注释，
    这里守住同一口径：类名段不是大写开头的，整条不判。
    """
    res = _verify("# 设计\n\n- 支付成功后投递 order.paid，配置 server.port=8080\n", bindings)
    assert res["counts"][VERDICT_FABRICATED] == 0
    assert res["counts"]["suspect"] == 0


def test_source_extension_is_a_file_not_a_member(bindings):
    """`PayFeignClient.java` 不能被切成「类 PayFeignClient + 成员 java」。

    曾经真实造出过假阳性：真文件带扩展名被按成员判，报「类 java 不存在」。
    """
    res = _verify(f"# 设计\n\n- 入口文件 {CLIENT}\n- 另一处 PayFeignClient.java 需扩展\n",
                  bindings)
    assert res["counts"][VERDICT_FABRICATED] == 0, _tokens(res)


def test_same_hallucination_counted_once(bindings):
    """一次臆造无论写成几种形态（路径、裸类名、`Class.member(`）只判一次。

    否则一条假引用吃掉三个 `max_flag` 名额，反馈变成刷屏，真正该改的反而被截掉。
    """
    res = _verify(
        "# 设计\n\n"
        "- 证据：svc/src/main/java/com/x/order/RiskGateService.java:8\n"
        "- RiskGateService 负责风控\n"
        "- 调用 RiskGateService.freeze()\n",
        bindings)
    assert res["counts"][VERDICT_FABRICATED] == 1


def test_concept_granularity_does_not_judge_symbols(bindings):
    """`concept` 粒度只校路径存在性：规划写概念比喻不该按符号定罪。

    粒度是**阶段属性**（由配置声明），所以这里断言的是「同一份正文、不同粒度、
    不同结论」，而不是「plan 阶段特殊」。
    """
    doc = "# 规划\n\n- 风控：RiskGateService.check()\n"
    strict = _verify(doc, bindings, granularity="symbol")
    loose = _verify(doc, bindings, granularity="concept")
    assert strict["counts"][VERDICT_FABRICATED] == 1
    assert loose["counts"][VERDICT_FABRICATED] == 0
    assert loose["counts"]["suspect"] >= 1


@pytest.mark.parametrize("text,facts,skipped", [
    ("# 设计\n\n- 证据：X.java:1\n", FACTS, "no_repo"),      # 仓库没 clone
    ("# 设计\n\n- 证据：X.java:1\n", [], "empty_facts"),      # 清单没料
])
def test_unverifiable_inputs_are_not_judged(bindings, text, facts, skipped):
    """宁可不判、不可误杀：任一前提缺失就整体不判，交回 `checked=False`。"""
    if skipped == "no_repo":
        bindings = [dict(b, local_path="") for b in bindings]
    res = _verify(text, bindings, facts)
    assert res["checked"] is False
    assert res["skipped"] == skipped
    assert res["fabricated"] == []


def test_unbound_requirement_skips_without_repo(bindings):
    """需求根本没绑代码库：整体不判（单库/无库场景同样会杜撰，但没有判据就不硬判）。"""
    res = _verify("# 设计\n\n- 证据：X.java:1\n", [], FACTS)
    assert res["checked"] is False and res["skipped"] == "no_repo"


def test_document_without_code_references_is_no_refs(bindings):
    """正文没有任何像代码引用的东西 → 判过且无结论，不是「跳过」。

    区分 `no_refs` 与 `checked=False` 是为了度量：前者说明产出本来就不引代码。
    """
    res = _verify("# 设计\n\n本方案不改动既有代码，只加配置。\n", bindings)
    assert res["checked"] is True
    assert res["skipped"] == "no_refs" and res["verdict"] == "none"


def test_max_flag_caps_detail_not_counts(bindings):
    """`max_flag` 只截展示明细，`counts` 仍是真实总量——反馈不能刷屏，判据不能失真。"""
    doc = "# 设计\n\n" + "".join(
        f"- 证据：svc/src/main/java/com/x/order/Ghost{i}.java:3\n" for i in range(4))
    res = _verify(doc, bindings, max_flag=2)
    assert res["counts"][VERDICT_FABRICATED] == 4
    assert len(res["fabricated"]) == 2
    assert res["truncated"] == 2


# ---------------------------------------------------------------------------
# ①-b 抽取口径（两条真踩过的回归线，直接钉在候选层，便于定位是判定错还是抽取错）
# ---------------------------------------------------------------------------

def test_evidence_segment_does_not_span_lines():
    """`证据：` 段只在**本行**内取路径：跨行会把上一行的符号安到下一行的路径上。

    真踩过的形态：三行证据连写、句末没有句号，`[^；;。|]+` 一路吞到文末，于是幻影路径
    那条的 symbol 变成了上一行的 `PayFeignClient.java`——同一次臆造被计成两条，`max_flag`
    名额也被白占。判定层的断言只能看出「数目不对」，这里直接钉住候选本身。
    """
    cands = extract_refs(
        "# 设计\n\n"
        f"- 甲：证据：{CLIENT}:4(deduct)\n"
        f"- 乙：证据：svc/src/main/java/com/x/order/RiskGateService.java:8\n")
    ghost = [c for c in cands if (c.get("path") or "").endswith("RiskGateService.java")]
    assert ghost, cands
    assert all(c["line"] == 8 for c in ghost), ghost
    # 关键：这条路径的符号**不能**是上一行的类名（跨行串味），只能是它自己的文件名
    assert not any("PayFeign" in c["symbol"] for c in ghost), ghost


def test_bare_filename_is_not_treated_as_a_root_path():
    """正文只写文件名（`PayFeignClient.java`）时不落成路径候选，别拿它当根路径去查。

    写成路径候选会在 `_resolve_with_root` 里查不到而判「路径不存在」——可仓库里确实有
    这个文件，这是最讲不清的误杀；退回类名后才由清单/仓库按 basename 认它。
    """
    cands = extract_refs(f"# 设计\n\n- 顺带看看 {CLIENT} 里的实现\n- 另有 PayFeignClient.java\n")
    bare = [c for c in cands if c["token"].strip("`") == "PayFeignClient.java"]
    assert bare, cands
    assert all(not c["path"] for c in bare), bare          # 全部退回类名口径
    assert all("PayFeignClient" in c["symbol"] for c in bare), bare
    # 完整路径那条照旧按路径出候选
    assert any(c["path"] == CLIENT for c in cands), cands


# ---------------------------------------------------------------------------
# ② 确认门禁
# ---------------------------------------------------------------------------

DESIGN_DOC = """# 技术方案

## 代码分析
现状切入点：见清单。

## 接口契约
| 接口 | 方法 | 请求字段 | 响应字段 | 错误码 |
| --- | --- | --- | --- | --- |
| /api/order/create | POST | no | id | 500 |

## 数据模型
order 表：id / no / status。

## 模块改动点
- {order}：扩展现有文件

## 上下文文件引用清单
- {order}

## 前端原型
### 页面清单
- 订单页（路由 /order）
""".format(order=ORDER)

BAD_LINE_DOC = DESIGN_DOC + f"\n## 补充证据\n- 风控：svc/src/main/java/com/x/order/RiskGateService.java:88\n"

_STAMP = {"sig": "a1b2c3d4e5f6", "chars": 120, "at": "2026-12-02T10:00:00"}


@pytest.fixture
def gate_orch(bindings):
    """一条能干净走完确认门的 design 产出：上游齐备，只等引用判定说话。

    单绑定系统（台账全程零感知）——本文件测的是引用门禁，不想再顺带满足台账时序。
    """
    orch = make_orchestrator(bindings=bindings[:1])
    orch.state.put("research", CB_ORDER, f"# 调研\n\n结论：可实现。证据：{ORDER}:4(create)\n",
                   status="confirmed")
    orch.state.put("plan", "", "# 规划\n\n概念级描述，不引具体行号。\n", status="confirmed")
    orch.state.put(FACTS_STAGE_ID, "", "", facts=list(FACTS), new_decls=[],
                   contract_only=[], signature="sig-1", status="materialized")
    return orch


def _seed_design(orch, content=BAD_LINE_DOC, stamp=_STAMP):
    rec = {"status": "draft"}
    if stamp is not None:
        rec["facts_stamp"] = dict(stamp)
    orch.state.put("design", "", content, **rec)


async def test_strict_stage_blocks_and_consume_stage_does_not(gate_orch):
    """同一份产出：design 声明 strict 就拦，plan 是 consume 就不拦。

    判据只认 `facts_mode(阶段)`，绝不写 `if stage_id == "design"`——阶段目录可被需求覆盖改名。
    """
    orch = gate_orch
    _seed_design(orch)
    stage = orch.get_stage("design")
    assert orch.facts_mode("design", stage=stage) == "strict"
    block = await orch._gate_service()._refs_gate(REQ, "design", stage, None)
    assert block and block["refs"][0]["path"].endswith("RiskGateService.java")
    assert block["name"] == "代码引用完整性"

    plan_stage = orch.get_stage("plan")
    assert orch.facts_mode("plan", stage=plan_stage) == "consume"
    assert await orch._gate_service()._refs_gate(REQ, "plan", plan_stage, None) is None


async def test_clean_document_produces_no_block(gate_orch):
    """引用全部来自清单时零阻塞——门禁的存在不能把正常产出也拦下来反复重跑。"""
    orch = gate_orch
    _seed_design(orch, content=DESIGN_DOC)
    assert await orch._gate_service()._refs_gate(
        REQ, "design", orch.get_stage("design"), None) is None


async def test_legacy_draft_without_stamp_is_not_judged(gate_orch):
    """存量豁免：产出写作时手里没有清单（无注入水位线）→ 一律不判。

    这是 P1 打开 `gate` 后不会打回历史需求的唯一依据，也是最容易被后续改动破坏的一条：
    一旦有人把判据改成「拿当前清单回判旧产出」，所有 P0 之前写的设计都会冒出假引用。
    """
    orch = gate_orch
    _seed_design(orch, stamp=None)
    res = await orch.check_doc_references(REQ, stage_id="design", codebase_id=None,
                                         content=BAD_LINE_DOC)
    assert res["checked"] is False and res["skipped"] == "not_injected"
    assert await orch._gate_service()._refs_gate(
        REQ, "design", orch.get_stage("design"), None) is None
    # 没有水位线就直接确认通过（其余门禁本用例已铺平）
    assert (await orch.confirm_stage(REQ, "design", by="human"))["status"] == "confirmed"


async def test_global_gate_switch_disables_judgement(gate_orch, monkeypatch):
    """总闸 `code_facts.gate=false`：strict 阶段也退化成只注入不拦（不改代码即可收口）。"""
    orch = gate_orch
    _seed_design(orch)
    monkeypatch.setattr(orch, "facts_config", dict(orch.facts_config or {}, gate=False))
    assert orch.facts_mode("design") == "strict", "阶段模式没变，只是不拦——两者独立"
    assert await orch._gate_service()._refs_gate(
        REQ, "design", orch.get_stage("design"), None) is None
    assert (await orch.confirm_stage(REQ, "design", by="human"))["status"] == "confirmed"


async def test_verdict_failure_does_not_block_confirm(gate_orch, monkeypatch):
    """判定链路本身出错（读不到仓库 / 索引崩了）→ 不拦确认：门禁不能比产出更难用。"""
    orch = gate_orch
    _seed_design(orch)

    async def _boom(*a, **kw):
        raise RuntimeError("索引挂了")

    monkeypatch.setattr(orch, "check_doc_references", _boom)
    assert await orch._gate_service()._refs_gate(
        REQ, "design", orch.get_stage("design"), None) is None
    assert (await orch.confirm_stage(REQ, "design", by="human"))["status"] == "confirmed"


async def test_confirm_blocked_then_accept_refs_leaves_ack(gate_orch):
    """带责放行：理由随 accept_refs 提交，留痕进 `code_facts_ack`（可回溯「谁背的书」）。"""
    orch = gate_orch
    _seed_design(orch)
    with pytest.raises(UpstreamPendingError) as exc:
        await orch.confirm_stage(REQ, "design", by="human")
    pending = exc.value.pending
    assert DOC_REFERENCE_KEY in pending
    assert pending[DOC_REFERENCE_KEY]["refs"][0]["line"] == 88

    res = await orch.confirm_stage(REQ, "design", by="alice", accept_refs=True,
                                   accept_refs_reason="风控类在 wms 分支，本绑定仓库未同步")
    assert res["status"] == "confirmed"
    st = await orch.state.get_state(REQ, "design", None)
    ack = st[DOC_REFERENCE_ACK_KEY]
    assert ack["by"] == "alice"
    assert ack["reason"] == "风控类在 wms 分支，本绑定仓库未同步"
    # 留痕带判定快照：事后复盘要能回答「当时系统到底判了几条假、覆盖率多少」
    assert ack["counts"][VERDICT_FABRICATED] == 1
    assert ack["coverage"] == pytest.approx(0.5, abs=1e-6)
    assert ack["refs"][0]["token"].endswith("RiskGateService.java:88")


async def test_accept_refs_only_lifts_its_own_blocker(gate_orch):
    """accept_refs 只解「代码引用」这一条：还有别的阻塞时照常 409，绝不顺带放行。

    与反思豁免 / 结论值放行同律——任何「一填理由全绿」的实现都会把门禁变成橡皮章。
    """
    orch = gate_orch
    _seed_design(orch)
    # 再造一条缺章阻塞（去掉必备章节），让 refs 不再是唯一门禁
    orch.state.put("design", "", "# 技术方案\n\n随便写点。\n",
                   status="draft", facts_stamp=dict(_STAMP))
    with pytest.raises(UpstreamPendingError) as exc:
        await orch.confirm_stage(REQ, "design", by="human", accept_refs=True,
                                 accept_refs_reason="仓库没同步")
    pending = exc.value.pending
    assert RESEARCH_SECTIONS_KEY in pending
    # 引用判定本身仍在（未被 accept_refs 顺带清掉）
    assert DOC_REFERENCE_KEY in pending or "章节" in str(pending)
    st = await orch.state.get_state(REQ, "design", None)
    assert DOC_REFERENCE_ACK_KEY not in st


async def test_refs_gate_is_idempotent_and_not_node_trusted(gate_orch):
    """服务端恒自算：同一输入两次判定结果一致，节点上报的 pending 也不能替代它。

    双轨里结论值门禁可以吃节点上报，引用判定不行——旧版节点的 sdlc.yaml 可能没有
    `code_facts` 策略，它会如实上报「无阻塞」，那等于把门禁旁路成配置问题。
    """
    orch = gate_orch
    _seed_design(orch)
    stage = orch.get_stage("design")
    svc = orch._gate_service()
    first = await svc._refs_gate(REQ, "design", stage, None)
    second = await svc._refs_gate(REQ, "design", stage, None)
    assert [r["token"] for r in first["refs"]] == [r["token"] for r in second["refs"]]

    # 节点上报「什么都没有」的 pending，也压不掉服务端现算出来的引用阻塞
    with pytest.raises(UpstreamPendingError) as exc:
        await orch.confirm_stage(REQ, "design", by="node", pending_override={})
    assert DOC_REFERENCE_KEY in exc.value.pending


# ---------------------------------------------------------------------------
# ③ 契约位：伪阶段 key / 主因优先级
# ---------------------------------------------------------------------------

def test_refs_key_is_a_self_gate_not_an_upstream_stage():
    """`code_fact_alignment` 是本阶段门禁的伪阶段 key，不能被当成上游阶段引导用户跳转。

    历史事故（2026-11-15，见 useStageActions.SELF_GATE_KEYS 注释）：伪阶段 key 漏进
    「上游待确认」引导，用户点进一个不存在的阶段。webui 那份清单与本常量同源。
    """
    assert DOC_REFERENCE_KEY in SELF_GATE_KEYS
    assert SELF_GATE_KEYS[DOC_REFERENCE_KEY] == "代码引用完整性"


def test_blocked_by_priority_places_refs_after_verdict():
    """409 主因顺序：引用完整性排在结论值之后、交互格式之前——决定徽章上显示哪条动作。

    同属「必须改产出」的两条先后只影响文案主因，不影响是否放行；真正要紧的是它必须
    **先于**所有可豁免的门（反思/台账闭环），否则用户被引导去点豁免却始终 409。
    """
    from forge.api.confirm import _BLOCKED_BY_PRIORITY
    from forge.stage_config import (
        LEDGER_RESEARCH_FORMAT_KEY, VERDICT_GATE_KEY,
    )

    keys = [k for k, _ in _BLOCKED_BY_PRIORITY]
    assert keys.index(DOC_REFERENCE_KEY) > keys.index(VERDICT_GATE_KEY)
    assert keys.index(DOC_REFERENCE_KEY) < keys.index(LEDGER_RESEARCH_FORMAT_KEY)


def test_gate_service_accepts_refs_callback():
    """没接上判定回调（裸 Mixin / 老装配）时门禁必须静默不判，而不是 TypeError。"""
    svc = GateService(state=None, pipeline=None, config=None)
    assert asyncio.run(svc._refs_gate(REQ, "design", {"id": "design"}, None)) is None


# ---------------------------------------------------------------------------
# 2026-12-13 审查复盘修复：build observe 配置 + accept_refs 留痕完整性
# ---------------------------------------------------------------------------

def test_build_stage_cite_mode_is_observe():
    """sdlc.yaml 把 build 配成 observe：引用门禁跑在确认前，沙箱副本的新文件此刻
    必然不在真实仓库，enforce 会把「如实报告新建了什么」判成造假（实测 4 场景复现）。"""
    orch = make_orchestrator()
    assert orch.config.code_cite_mode("build") == "observe"
    assert orch.config.code_cite_mode("design") == "enforce"


async def test_accept_refs_ack_includes_cites(gate_orch):
    """enforce 下形态不全（cites）同样拦确认；带责放行的留痕必须把 cites 一并记下，
    否则审计显示 0 条——事后无法回答「谁在知道有 N 条缺行号的前提下确认了」。"""
    orch = gate_orch
    # 形态不全：真实文件、句子形态（非清单行）、无行号 → no_line
    doc = DESIGN_DOC + f"\n本次沿用 `{ORDER}` 的下单入口实现扣款。\n"
    rec = {"status": "draft", "facts_stamp": dict(_STAMP)}
    orch.state.put("design", "", doc, **rec)

    stage = orch.get_stage("design")
    block = await orch._gate_service()._refs_gate(REQ, "design", stage, None)
    assert block and block["cites"], "形态不全必须进 cites（enforce）"
    assert block["cites"][0]["kind"] == "no_line"

    with pytest.raises(UpstreamPendingError):
        await orch.confirm_stage(REQ, "design", by="human")

    res = await orch.confirm_stage(REQ, "design", by="bob", accept_refs=True,
                                   accept_refs_reason="示例留痕")
    assert res["status"] == "confirmed"
    st = await orch.state.get_state(REQ, "design", None)
    ack = st[DOC_REFERENCE_ACK_KEY]
    assert ack["cites"] and ack["cites"][0]["kind"] == "no_line"
    assert ack["cite_counts"]["no_line"] >= 1
