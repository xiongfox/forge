"""`ContentService` 独立测试：不用编排器、不连 DB / LLM。

这是「去 Mixin」第二个试点的验收物。此前 `StageContentMixin` 的每个方法都要
`class _Runner(StageContentMixin, StageRepoMixin)` 拼一个假实例才能调，纯渲染逻辑
（跨系统指引 ~100 行文案）只能靠字符串子串间接断言。现在：

- 取数依赖全是构造参数，桩可精确控制（含「读了几次需求记录」这种计数）；
- 两条长提示词是 staticmethod，直接对着字符串校验，断言能写得更具体；
- 分支覆盖不再依赖真实仓库目录。
"""

import asyncio

from forge.content_service import ContentService


# ----------------------- 桩 -----------------------

class _DB:
    def __init__(self, binds=None, requirements=None):
        self._binds = binds or []
        self._reqs = requirements or {}
        self.get_requirement_calls = 0

    async def list_codebase_bindings(self, _rid):
        return self._binds

    async def get_requirement(self, rid):
        self.get_requirement_calls += 1
        return self._reqs.get(rid)


class _BrokenDB:
    async def list_codebase_bindings(self, _rid):
        raise RuntimeError("db down")

    async def get_requirement(self, _rid):
        raise RuntimeError("db down")


class _State:
    def __init__(self, db, confirmed=None, states=None):
        self.forge_db = db
        self._confirmed = confirmed or {}
        self._states = states or {}

    async def get_confirmed_input(self, rid, up, cb=None):
        return self._confirmed.get((rid, up, cb))

    async def get_state(self, rid, up, cb=None):
        return self._states.get((rid, up, cb))


class _LLM:
    def __init__(self, providers):
        self._p = providers

    def get_provider(self, name):
        if name not in self._p:
            raise KeyError(name)
        return self._p[name]


def _svc(**kw):
    kw.setdefault("requirement_tokens", lambda text: ["pay"] if text else [])
    kw.setdefault("repo_summary", lambda p, **k: f"（{p.name} 摘要）")
    return ContentService(**kw)


def _bind(bid, name, local_path="", branch="b_main", git_url="git@x"):
    return {"id": bid, "name": name, "local_path": local_path,
            "branch": branch, "git_url": git_url}


# ----------------------- 需求内容 -----------------------

def test_requirement_content_wraps_name_and_body():
    svc = _svc(db=_DB(requirements={"req:1": {"name": "冶商", "content": "正文"}}))
    out = asyncio.run(svc.requirement_content("req:1"))
    assert out == "## 需求: 冶商\n\n正文"


def test_requirement_content_reports_missing_instead_of_raising():
    svc = _svc(db=_DB())
    assert "未找到需求 req:9" in asyncio.run(svc.requirement_content("req:9"))


def test_requirement_content_survives_db_error():
    """DB 抛错时按「未找到」处理——research 阶段不能因为读不到需求就整段挂掉。"""
    svc = _svc(db=_BrokenDB())
    assert "未找到需求" in asyncio.run(svc.requirement_content("req:1"))


# ----------------------- 预算 -----------------------

class _Budget:
    """记录入参的 repo_context_budget 桩（真实实现在 stage_repo，属另一层）。"""

    def __init__(self, ret=1000):
        self.ret = ret
        self.calls = []

    def __call__(self, context_limit, output_tokens=0, fixed_overhead_tokens=0):
        self.calls.append((context_limit, output_tokens, fixed_overhead_tokens))
        return self.ret


def test_repo_budget_passes_cli_overhead_into_budget_kernel():
    b = _Budget()
    llm = _LLM({"cli": {"context_limit": 32768, "max_output_tokens": 6000},
                "self": {"context_limit": 32768, "max_tokens": 9000}})
    svc = _svc(llm=llm, repo_context_budget=b)
    svc.repo_budget("cli", cli=True)
    svc.repo_budget("self", cli=False)
    (cli_limit, cli_out, cli_over), (self_limit, self_out, self_over) = b.calls
    assert cli_limit == self_limit == 32768
    assert cli_out == 6000 and cli_over > 0      # CLI 要扣 tools schema 等固有开销
    assert self_out == 9000 and self_over == 0   # 自研路径不扣


def test_budget_uses_per_executor_overhead_when_given():
    """执行器描述符的 overhead 必须透传到两个预算内核，不传才回落全局默认。

    dsh 无工具 schema（6k），沿用 Claude 的 17k 会把技能/仓库素材压到下限——
    这正是「同一模型、dsh 产出质量差」的可修原因之一。
    """
    b = _Budget()
    llm = _LLM({"cli": {"context_limit": 32768, "max_output_tokens": 6000}})
    svc = _svc(llm=llm, repo_context_budget=b)

    svc.repo_budget("cli", cli=True, cli_overhead=6000)
    assert b.calls[-1][2] == 6000

    svc.repo_budget("cli", cli=True)  # 未指定 → 仍走全局默认
    from forge.runners.common import CLI_FIXED_OVERHEAD_TOKENS
    assert b.calls[-1][2] == CLI_FIXED_OVERHEAD_TOKENS


def test_skills_budget_uses_per_executor_overhead():
    """同样的提示词，dsh 的小 overhead 应留下比 Claude 默认更多的技能预算。"""
    llm = _LLM({"cli": {"context_limit": 24000, "max_output_tokens": 6000}})
    svc = _svc(llm=llm)
    prompt = "x" * 2000
    small = svc.skills_budget(prompt, "cli", cli=True, cli_overhead=6000)
    large = svc.skills_budget(prompt, "cli", cli=True, cli_overhead=17000)
    assert small is not None and large is not None
    assert small > large


def test_repo_budget_none_for_unknown_provider_or_no_llm():
    assert _svc(llm=_LLM({})).repo_budget("missing") is None
    assert _svc(llm=None).repo_budget("any") is None


def test_repo_budget_none_when_provider_has_no_context_limit():
    b = _Budget()
    svc = _svc(llm=_LLM({"cloud": {"context_limit": None}}), repo_context_budget=b)
    assert svc.repo_budget("cloud") == b.ret     # 内核自己决定 None（此处桩返回 1000）


def test_skills_budget_returns_zero_when_window_exhausted():
    """窗口被提示词占满时返回 0（而非 None）：0 = 「整份省略」，None = 「不限制」，语义不同。"""
    llm = _LLM({"thin": {"context_limit": 20000, "max_tokens": 18000}})
    svc = _svc(llm=llm)
    assert svc.skills_budget("x" * 5000, "thin") == 0


def test_skills_budget_none_without_context_limit():
    svc = _svc(llm=_LLM({"cloud": {"context_limit": None}}))
    assert svc.skills_budget("x" * 5000, "cloud") is None


# ----------------------- 范围声明块（纯函数） -----------------------

def test_scope_block_empty_when_nothing_skipped():
    assert ContentService.scope_boundary_block([_bind("a", "支付")], []) == ""


def test_scope_block_empty_when_no_included_system():
    """filter_ids 指向不存在的绑定 → 不生成没有主体的范围声明。"""
    assert ContentService.scope_boundary_block([], [_bind("b", "订单")]) == ""


def test_scope_block_states_three_prohibitions():
    out = ContentService.scope_boundary_block([_bind("a", "支付系统")], [_bind("b", "订单系统")])
    assert "支付系统" in out and "订单系统" in out
    assert "不得写入" in out
    assert "不得表述为" in out
    assert "不得据此把整体可行性结论降级" in out
    assert "待对端调研确认" in out
    assert "疑似 / 可能 / 推测" in out  # hedge 前缀不是编造引用豁免牌


def test_scope_block_forbids_scope_note_as_pending_item():
    """范围声明本身不能变成待确认项。

    否则按系统推进时每份产出都会挂一条「本次调研未包含某系统代码」，需求级聚合后长期
    存在——用户看到的是「明明绑定了该系统的代码，系统却说没调研」（2026-12-03 实测）。
    允许写的是「需<对端系统>提供<具体资料>」，主语落在资料上。
    """
    out = ContentService.scope_boundary_block([_bind("a", "订单系统")], [_bind("b", "售后服务")])
    assert "不要把「本次未调研 / 未注入某系统代码」本身写成一条待确认事项" in out
    assert "需<对端系统>提供<接口文档 / 字段字典 / 超时阈值>" in out


# ----------------------- 两条长指引（纯函数，可直接断文案） -----------------------



def test_scoped_guidance_requires_parseable_table_header():
    """表头三列是台账解析的硬前提：写成别的表头系统入账为 0。"""
    out = ContentService.scoped_guidance_text("支付系统", "「订单系统」", 2)
    assert "`接口/事件` | `对端系统` | `契约要点`" in out
    assert "数据流 | 方向 | 影响" in out          # 明示禁止的写法
    assert "方向：调用方 → 被调方" in out
    assert "不要把「本系统做了这次调研」当成调用方" in out


def test_scoped_guidance_names_the_system_count_and_others():
    out = ContentService.scoped_guidance_text("支付系统", "「订单系统」", 3)
    assert "共绑定 3 个系统" in out
    assert "本次只调研「支付系统」" in out
    assert "「订单系统」的代码本次完全没有注入" in out
    assert "未验证" in out


def test_full_guidance_orders_business_flow_before_code_facts():
    """完整版的核心排序主张：先业务流程、后子系统代码事实；跨库交互是最高优先级。"""
    out = ContentService.full_guidance_text("「支付系统」、「订单系统」", 2)
    assert "已检测到本需求绑定了 2 个代码库" in out
    assert "先业务流程、后子系统代码事实" in out
    assert "跨代码库的数据交互是本次调研的最高优先级" in out
    assert "`接口/事件` | `对端系统` | `契约要点`" in out
    assert "散文式描述会导致入账失败" in out


# ----------------------- 指引的取数分派 -----------------------

def test_guidance_empty_for_single_system_requirement():
    svc = _svc(state=_State(_DB([_bind("a", "支付")])))
    assert asyncio.run(svc.multi_codebase_guidance("req:1")) == ""


def test_guidance_scoped_when_one_system_selected():
    binds = [_bind("a", "支付系统"), _bind("b", "订单系统")]
    svc = _svc(state=_State(_DB(binds)))
    out = asyncio.run(svc.multi_codebase_guidance("req:1", filter_ids=["a"]))
    assert "本次调研聚焦单一系统" in out
    assert "订单系统" in out


def test_guidance_full_when_no_filter():
    binds = [_bind("a", "支付系统"), _bind("b", "订单系统")]
    svc = _svc(state=_State(_DB(binds)))
    out = asyncio.run(svc.multi_codebase_guidance("req:1"))
    assert "多代码库调研专项" in out
    assert "支付系统" in out and "订单系统" in out


def test_guidance_falls_back_to_all_when_filter_matches_nothing():
    """选中了一个已被解绑的系统：退回全量指引，而不是给出空范围。"""
    binds = [_bind("a", "支付系统"), _bind("b", "订单系统")]
    svc = _svc(state=_State(_DB(binds)))
    out = asyncio.run(svc.multi_codebase_guidance("req:1", filter_ids=["gone"]))
    assert "多代码库调研专项" in out


# ----------------------- 代码库上下文 -----------------------

def test_codebase_str_degrades_when_no_binding():
    svc = _svc(state=_State(_DB([])))
    out = asyncio.run(svc.codebase_str("req:1", "需求"))
    assert "未绑定代码库" in out


def test_codebase_str_notes_missing_local_dir():
    svc = _svc(state=_State(_DB([_bind("a", "支付系统")])))
    out = asyncio.run(svc.codebase_str("req:1", "需求"))
    assert "未检测到本地代码目录" in out


def test_codebase_str_survives_db_error():
    svc = _svc(state=_State(_BrokenDB()))
    out = asyncio.run(svc.codebase_str("req:1", "需求"))
    assert "未绑定代码库" in out


# ----------------------- 豁免传导 -----------------------

def test_exemption_block_empty_without_content():
    assert ContentService.build_exemption_block("plan", "规划", {}) == ""


def test_exemption_block_lists_unmet_and_reason():
    out = ContentService.build_exemption_block("plan", "规划", {
        "unmet_snapshot": [{"criterion": "缺并发评估", "comment": "已知"}],
        "reason": "时间紧",
    })
    assert "上游 规划（plan）" in out
    assert "缺并发评估（已知）" in out
    assert "豁免理由：时间紧" in out
    assert "不要视其为已闭环项" in out


def test_confirmed_inputs_strips_pending_and_appends_exemption():
    state = _State(_DB(), confirmed={("req:1", "plan", "cb1"): "正文\n## 待确认事项\n- [ ] x"},
                   states={("req:1", "plan", "cb1"): {
                       "confirm_exemptions": {"unmet_snapshot": [{"criterion": "c"}]}}})
    svc = _svc(state=state, stages={"plan": {"name": "规划"}},
               strip_pending=lambda t: t.split("## 待确认事项")[0])
    out = asyncio.run(svc.confirmed_inputs(
        "req:1", {"input_doc_types": ["plan"]}, codebase_id="cb1"))
    assert out["plan"].startswith("正文")
    assert "待确认事项" not in out["plan"]        # 已剥离，避免下游重复确认
    assert "带责确认风险" in out["plan"]          # 豁免块追加在后


def test_confirmed_inputs_only_reads_same_codebase():
    """多系统下 A 系统的产出不得喂给 B 系统。"""
    state = _State(_DB(), confirmed={("req:1", "plan", "cbA"): "A 的规划"})
    svc = _svc(state=state, strip_pending=lambda t: t)
    out = asyncio.run(svc.confirmed_inputs(
        "req:1", {"input_doc_types": ["plan"]}, codebase_id="cbB"))
    assert out == {}


# ----------------------- 引用注入 -----------------------

def test_append_references_reads_requirement_once():
    """两个 block 构造器共享同一条需求记录：旧实现每个阶段重复读 2 次。"""
    db = _DB(requirements={"req:1": {"name": "冶商"}})
    svc = _svc(db=db)
    out = asyncio.run(svc.append_references("PROMPT", "req:1", {"id": "plan"}))
    assert db.get_requirement_calls == 1
    assert out.startswith("PROMPT\n\n")
    assert "本阶段引用的文档" in out
    assert "《冶商》" in out


# ----------------------- 本地路径判空（2026-11-18 修的真实缺陷） -----------------------

def test_blank_local_path_never_scans_cwd():
    """未填本地路径的绑定不得拿进程当前目录当代码。

    缺陷形态：`Path("")` == `Path(".")`，`is_dir()` 恒真 —— forge 自己的源码会被当成
    该系统的「现状」注入需求上下文（还会让预算按「有 1 个目录」均摊）。
    """
    def _boom(p, **k):
        raise AssertionError(f"不该扫盘，实际扫了 {p}")

    svc = _svc(state=_State(_DB([_bind("a", "支付系统", local_path="")])),
               repo_summary=_boom)
    out = asyncio.run(svc.codebase_str("req:1", "需求"))
    assert "未检测到本地代码目录" in out


def test_whitespace_local_path_treated_as_unset():
    def _boom(p, **k):
        raise AssertionError(f"不该扫盘，实际扫了 {p}")

    svc = _svc(state=_State(_DB([_bind("a", "支付系统", local_path="   ")])),
               repo_summary=_boom)
    out = asyncio.run(svc.codebase_str("req:1", "需求"))
    assert "未检测到本地代码目录" in out
