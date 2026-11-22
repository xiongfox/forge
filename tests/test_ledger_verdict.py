"""台账读模型：一条契约只允许有一个结论。

背景（2026-11-17 重构）：此前每条契约同时挂 7 个并行判据（admission / confidence /
missing / dangling / needs_action / blocking / provisional），彼此不知道对方；其中三个
还走「落库时写 + 读侧缺失才补算」，存量值永不重算。真实需求 `f50f55f4` 因此长期把一条
接口写成中文句子的契约标成「疑似杜撰」（库里存着 `iface_verified=False`），并让已确认
条目在未定稿期显示成「单侧待确认」。

本文件锁住四条不变量：
  1. 识别不出接口形态 → 无从核实（None），**不判**「杜撰」；
  2. 落库的旧判据字段一律被当前事实覆盖（读一次算一次）；
  3. `provisional` 只影响门禁时序，不改变条目结论；
  4. 三态互斥且可直接汇总给概览与门禁。
"""

from conftest import BINDINGS, CB_ORDER, CB_PAY, make_orchestrator

from forge.stage_ledger import (
    STATE_CONFIRMED,
    STATE_PENDING,
    STATE_PROBLEM,
    decorate_entry,
    evaluate_entry,
    summarize_verdicts,
)


def _entry(**kw):
    base = {
        "id": "C-1",
        "iface": "POST /api/stock/deduct",
        "detail": "方向：订单系统 → 支付系统；字段：orderId；证据：pay-x/A.java",
        "status": "draft",
        "version": 1,
        "caller_id": CB_ORDER,
        "callee_id": CB_PAY,
        "caller": "订单系统",
        "callee": "支付系统",
        "systems": [CB_ORDER, CB_PAY],
        "peer_id": CB_PAY,
        "peer": "支付系统",
    }
    base.update(kw)
    return base


# ---------------------------------------------------------------------------
# 1. 不猜：识别不出接口形态 ≠ 杜撰
# ---------------------------------------------------------------------------
def test_unidentifiable_iface_is_not_reported_as_fabricated():
    """接口写成一句中文时，结论必须是「待确认 + 无从核实」，不是「有问题 · 杜撰」。

    这条锁住的是判断力的边界：`iface_identity` 识别不出路径 / topic / 类.方法，
    说明**我们没能力核**，不是**它不存在**。把两者混为一谈，就会把系统的无知记成
    契约的错误。
    """
    v = evaluate_entry(
        _entry(iface="POS 提交流单 → 订单拆分支付（OrderPosYeshangCardSplitPayHandler）",
               evidence=["pay-x/A.java"]),
        BINDINGS)
    assert v["state"] == STATE_PENDING
    assert v["iface"]["verified"] is None
    assert "识别不出" in v["iface"]["note"]
    assert "杜撰" not in v["reason"]


def test_real_missing_endpoint_is_problem(tmp_path):
    """接口能识别、但代码里确实没有 → 有问题（这才是杜撰 / 抄错）。

    前提是「库可查」：仓库里索引得到端点（`/api/other` 存在）却查不到本条的
    `/not/exist/endpoint`，才构成「查了没有」。库不可查时一律 None，见上一例。
    """
    from forge.ledger.endpoints import clear_iface_cache

    order, pay = tmp_path / "order", tmp_path / "pay"
    (order / "src").mkdir(parents=True)
    (pay / "src").mkdir(parents=True)
    (pay / "src" / "OtherController.java").write_text(
        '@RestController\nclass OtherController {\n'
        '  @PostMapping("/api/other")\n  void x() {}\n}\n', encoding="utf-8")
    (order / "src" / "PayClient.java").write_text(
        '@FeignClient(name = "pay")\ninterface PayClient {\n'
        '  @PostMapping("/api/other")\n  void y();\n}\n', encoding="utf-8")
    bindings = [
        {"id": CB_ORDER, "name": "订单系统", "local_path": str(order)},
        {"id": CB_PAY, "name": "支付系统", "local_path": str(pay)},
    ]
    clear_iface_cache()
    v = evaluate_entry(_entry(iface="POST /not/exist/endpoint", evidence=[]), bindings)
    assert v["iface"]["verified"] is False
    assert v["state"] == STATE_PROBLEM
    assert "都查不到" in v["reason"]


# ---------------------------------------------------------------------------
# 2. 读侧覆盖：落库旧值不作数
# ---------------------------------------------------------------------------
def test_stale_persisted_verdict_is_recomputed_on_read():
    """库里存着 `iface_verified=False` 的旧条目，读回时必须按当前事实重算。"""
    orch = make_orchestrator()
    out = decorate_entry(
        _entry(iface="POS 提交流单 → 订单拆分支付", iface_verified=False,
               evidence=["pay-x/A.java"]),
        {CB_ORDER, CB_PAY}, BINDINGS)
    assert out["iface_verified"] is None, "旧值必须被当前事实覆盖"
    assert out["verdict"]["state"] == STATE_PENDING


# ---------------------------------------------------------------------------
# 3. provisional 不压条目结论
# ---------------------------------------------------------------------------
def test_provisional_does_not_downgrade_confirmed_entry():
    """未定稿期不得把已确认条目显示成待确认——这是上一版「徽标与事实相反」的根因。"""
    orch = make_orchestrator()
    e = _entry(status="confirmed", confirmation="人工确认：与支付系统对齐")
    assert decorate_entry(e, {CB_ORDER, CB_PAY}, BINDINGS,
                               provisional=True)["verdict"]["state"] == STATE_CONFIRMED
    assert decorate_entry(e, {CB_ORDER, CB_PAY}, BINDINGS,
                               provisional=False)["verdict"]["state"] == STATE_CONFIRMED


# ---------------------------------------------------------------------------
# 4. 三态互斥 + 可汇总
# ---------------------------------------------------------------------------
def test_states_exhaustive_and_summarizable():
    entries = [
        _entry(id="C-1", status="confirmed", confirmation="人工确认"),
        _entry(id="C-2"),
        _entry(id="C-3", status="conflict"),
    ]
    decorated = [decorate_entry(e, {CB_ORDER, CB_PAY}, BINDINGS)
                 for e in entries]
    states = [d["state"] for d in decorated]
    assert states == [STATE_CONFIRMED, STATE_PENDING, STATE_PROBLEM]
    counts = summarize_verdicts(decorated)
    assert counts == {STATE_CONFIRMED: 1, STATE_PENDING: 1, STATE_PROBLEM: 1}
    # 三态与门禁口径必须一致：只有 confirmed 不拦
    assert [d["blocking"] for d in decorated] == [False, True, True]


def test_conflict_beats_every_other_reason():
    """争议优先级最高：哪怕接口也查不到，也要先说「两侧说法不一致」。"""
    v = evaluate_entry(_entry(status="conflict", iface="POST /not/exist"), BINDINGS)
    assert v["state"] == STATE_PROBLEM
    assert "不一致" in v["reason"]


# ---------------------------------------------------------------------------
# 5. 「哪一侧是外部」按方向真实那一侧判断
# ---------------------------------------------------------------------------
def test_external_side_follows_direction_not_callee():
    """反向契约（外部 → 本系统）里，外部在 caller 侧；不能一律说「被调方是外部」。

    真实数据里 C-4 是「POS端 → 订单系统」，旧文案却写成「对端「订单系统」是外部系统」——
    把本系统的名字盖到了外部那一侧上，读起来像「订单系统查不到代码」。
    """
    v = evaluate_entry(_entry(
        caller_id="ext:8233a0", caller="POS端",
        callee_id=CB_ORDER, callee="订单系统",
        systems=["ext:8233a0", CB_ORDER], peer_id="ext:8233a0", peer="POS端",
        evidence=["order-core/src/main/java/com/x/order/Svc.java"],
    ), BINDINGS)
    assert v["state"] == STATE_PENDING
    assert "POS端" in v["reason"]
    assert "订单系统" not in v["reason"]


def test_generic_peer_name_is_not_treated_as_external_system():
    """「方向：订单系统 → 对端」里的「对端」不是系统名，动作是补名字而不是确认外部口径。"""
    v = evaluate_entry(_entry(
        callee_id="ext:fa30c1", callee="对端",
        systems=[CB_ORDER, "ext:fa30c1"], peer_id="ext:fa30c1", peer="对端",
        evidence=["order-core/src/main/java/com/x/order/Svc.java"],
    ), BINDINGS)
    assert v["state"] == STATE_PENDING
    assert "不是具体系统名" in v["reason"]
    assert "写明对端" in v["action"]


# ---------------------------------------------------------------------------
# 6. 代码核验的前提：本地检出的不是绑定分支时，「查不到」不能算契约的错
# ---------------------------------------------------------------------------
def _git(path, *args):
    import subprocess
    subprocess.run(["git", "-C", str(path), *args], check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _branch_repo(root, branch, iface_path="/api/stock/deduct"):
    (root / "src").mkdir(parents=True)
    (root / "src" / "StockController.java").write_text(
        '@RestController\nclass StockController {\n'
        f'  @PostMapping("{iface_path}")\n  void deduct() {{}}\n}}\n', encoding="utf-8")
    (root / "src" / "StockClient.java").write_text(
        '@FeignClient(name = "pay")\ninterface StockClient {\n'
        f'  @PostMapping("{iface_path}")\n  void deduct();\n}}\n', encoding="utf-8")
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "init")
    _git(root, "checkout", "-q", "-b", branch)
    # 绑定分支必须真实存在（只是没检出）：否则落进 branch_missing，测的就不是「切错了」这条
    if branch != "yeshang":
        _git(root, "branch", "yeshang", "main")
    return root


def test_missing_iface_on_mismatched_branch_is_pending_not_problem(tmp_path):
    """工作区停在 feat-x、绑定写 main 时，「查不到」只能算「没核到」，不能判契约写错。

    真实案例：绑定 `yas-master_yeshang`，工作区在 `yas-master_jpy`（两分支互差 10 / 29 个
    提交）。旧口径会照常给「有问题：接口在绑定代码库中都查不到」，等于拿另一条分支的代码
    给人定罪，而界面上没有任何提示。
    """
    from forge.ledger.endpoints import clear_iface_cache
    from forge.repo_state import local_state

    order = _branch_repo(tmp_path / "order", "jpy")
    pay = _branch_repo(tmp_path / "pay", "dev", iface_path="/api/other")
    bindings = [
        {"id": CB_ORDER, "name": "订单系统", "local_path": str(order), "branch": "yeshang"},
        {"id": CB_PAY, "name": "支付系统", "local_path": str(pay), "branch": "yeshang"},
    ]
    assert local_state(str(order), "yeshang")["state"] == "branch_mismatch"
    clear_iface_cache()
    v = evaluate_entry(_entry(iface="POST /not/exist/endpoint", evidence=[]), bindings)
    assert v["state"] == STATE_PENDING, "核验读错分支时不得判「有问题」"
    assert "不是这份代码" in v["reason"] or "≠ 绑定" in v["reason"]
    assert "切到绑定分支" in v["action"]
    assert v["stale_bindings"], "要把「哪条库读错了分支」带出去给界面提示"


def test_missing_iface_with_aligned_branches_is_still_problem(tmp_path):
    """分支对齐时该判还得判：契约真的写错了，不能被上一例的宽容规则放过。"""
    from forge.ledger.endpoints import clear_iface_cache

    order = _branch_repo(tmp_path / "order", "yeshang")
    pay = _branch_repo(tmp_path / "pay", "yeshang")
    bindings = [
        {"id": CB_ORDER, "name": "订单系统", "local_path": str(order), "branch": "yeshang"},
        {"id": CB_PAY, "name": "支付系统", "local_path": str(pay), "branch": "yeshang"},
    ]
    clear_iface_cache()
    v = evaluate_entry(_entry(iface="POST /not/exist/endpoint", evidence=[]), bindings)
    assert v["state"] == STATE_PROBLEM
    assert not v["stale_bindings"]
