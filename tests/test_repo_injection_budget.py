"""代码库注入预算（窗口感知）回归锁。

事故（2026-11-15）：``stage_repo._repo_summary`` 曾把 ``source_chars=40000`` 的源码 +
300 条文件路径 + README 硬编码注入，与模型窗口**没有任何联动**。research 阶段提示词
实测 129,087 字符（≈44,000 tokens），远超本地 qwen3:14b 的 32768 窗口 → Ollama 静默
截断、任务描述丢失 → 模型反问用户「你想让我做什么」，并被当成草稿落库。

本文件锁四件事：
1. 预算必须由 ``context_limit`` 反算，窗口越小注入越少（不再是与窗口无关的常量）；
2. 实际注入量必须被预算**硬约束**（缩进 / 标题等真实成本都要计入，不能只看 raw 字符）；
3. 多代码库时必须**均摊**预算（否则 N 个库就是 N 倍注入）；
4. 未配置 ``context_limit`` 的云模型仍按上限注入（不因缩放而损失调研质量）。
"""

import pytest

from forge.stage_repo import StageRepoMixin as M
from forge.stage_repo import (
    REPO_CONTEXT_MAX_CHARS, REPO_CONTEXT_MIN_CHARS,
)


# ----------------------- 预算反算 -----------------------

def test_budget_none_when_no_context_limit():
    """未配置窗口（云模型）→ 不限制，沿用历史注入量。"""
    assert M._repo_context_budget(None) is None
    assert M._repo_context_budget(0) is None
    assert M._repo_context_budget("") is None


def test_budget_shrinks_with_smaller_window():
    small = M._repo_context_budget(32768, output_tokens=9000)
    large = M._repo_context_budget(128000, output_tokens=9000)
    assert small < large
    assert small >= REPO_CONTEXT_MIN_CHARS
    assert large <= REPO_CONTEXT_MAX_CHARS


def test_budget_subtracts_executor_overhead():
    """执行器路径要额外扣掉 CLI 固有开销（tools schema ≈17k tokens），预算必然更小。"""
    self_path = M._repo_context_budget(32768, output_tokens=9000, fixed_overhead_tokens=0)
    cli_path = M._repo_context_budget(32768, output_tokens=6000, fixed_overhead_tokens=17000)
    assert cli_path < self_path
    # 窗口被吃光时退到下限，而不是注入 0（否则模型完全没有代码事实依据）
    assert cli_path >= REPO_CONTEXT_MIN_CHARS


def test_budget_clamped_to_hard_floor_and_ceiling():
    # 极小窗口 → 下限
    assert M._repo_context_budget(20000, output_tokens=19000) == REPO_CONTEXT_MIN_CHARS
    # 超大窗口 → 上限，不无限膨胀
    assert M._repo_context_budget(2_000_000, output_tokens=8000) == REPO_CONTEXT_MAX_CHARS


# ----------------------- 实际注入量受硬约束 -----------------------

@pytest.fixture()
def fake_repo(tmp_path):
    """构造一个带特征包目录、README、可控源码量的假仓库。"""
    (tmp_path / "README.md").write_text(
        "# 支付系统\n" + "说明" * 800, encoding="utf-8")
    pkg = tmp_path / "jpy"
    pkg.mkdir()
    # 前两个用「编排关键类」命名（_class_role 只认以 Job/Service/Client 等结尾的名字），
    # 用来验证「已存在实现」摘要在紧预算下仍被保留；其余仅作为特征包体量素材。
    for name in ("JpyForwardPullJob", "JpyOrderSyncService"):
        (pkg / f"{name}.java").write_text(
            "// 定时任务\n" + "public void run() { /* jpy pull */ }\n" * 120,
            encoding="utf-8")
    for i in range(38):
        (pkg / f"JpyData{i}.java").write_text(
            "// 定时任务\n" + "public void run() { /* jpy pull */ }\n" * 120,
            encoding="utf-8")
    for i in range(60):
        (tmp_path / f"common{i}.java").write_text("class C {}\n" * 50, encoding="utf-8")
    return tmp_path


def _tokens():
    return ["jpy", "支付", "订单", "pay"]


def test_budget_hard_limits_actual_output(fake_repo):
    """预算 6000 → 实际注入必须落在 6000 附近（允许 <5% 的结构性溢出）。"""
    out = M._repo_summary(fake_repo, tokens=_tokens(), budget_chars=6000)
    assert len(out) <= 6000 * 1.05, f"预算 6000 却注入了 {len(out)} 字符"


def test_smaller_budget_yields_smaller_output(fake_repo):
    big = M._repo_summary(fake_repo, tokens=_tokens(), budget_chars=20000)
    small = M._repo_summary(fake_repo, tokens=_tokens(), budget_chars=6000)
    assert len(small) < len(big)


def test_no_budget_keeps_legacy_large_injection(fake_repo):
    """不传预算（云模型）时沿用旧默认：注入量应显著大于受限场景。"""
    free = M._repo_summary(fake_repo, tokens=_tokens())
    limited = M._repo_summary(fake_repo, tokens=_tokens(), budget_chars=6000)
    assert len(free) > len(limited)


def test_feature_classes_always_injected_even_when_tight(fake_repo):
    """「已存在实现」摘要决定可行性判定正确性，预算再紧也要保留（每类仅一行）。"""
    out = M._repo_summary(fake_repo, tokens=_tokens(), budget_chars=REPO_CONTEXT_MIN_CHARS)
    assert "已存在的实现" in out
    assert "JpyForwardPullJob" in out


def test_walk_feature_respects_limit(fake_repo):
    files, _classes, sources = M._walk_feature(fake_repo, _tokens(), limit=5)
    assert len(files) == 5
    # 不传 limit 时保持历史默认 300
    files_all, _, _ = M._walk_feature(fake_repo, _tokens())
    assert len(files_all) > len(files)
    # all_sources 与 limit 无关：全仓源码路径都要收（候选集不能受特征包条数影响）
    assert len(sources) >= len(files_all)


def test_walk_feature_collects_all_sources_beyond_tree_limit(fake_repo):
    """源码候选集必须与「特征包条数」解耦——否则小预算下关键定义文件进不了候选。"""
    _files, _classes, sources = M._walk_feature(fake_repo, _tokens(), limit=3)
    # fake_repo 有 40 个 jpy/*.java + 60 个 common*.java = 100 个源文件
    assert len([s for s in sources if s.endswith(".java")]) == 100


def test_keyword_excerpt_finds_definition_in_file_middle(fake_repo):
    """枚举 / 常量定义在文件中后部时，必须靠「命中行摘录」取到，而不是只看文件头。"""
    f = fake_repo / "jpy" / "PaymentType.java"
    f.write_text(
        "package x;\n" + "// filler\n" * 300
        + '    YESHANG_CARD(56,"冶商购物卡"),\n',
        encoding="utf-8")
    # 文件头 200 字符里绝不含 YESHANG_CARD
    assert "YESHANG_CARD" not in f.read_text()[:200]
    excerpt = M._keyword_excerpt(f, ["冶商"], max_chars=2000)
    assert "YESHANG_CARD" in excerpt


def test_keyword_excerpt_keeps_method_signatures_in_far_file(tmp_path):
    """超预算抽样时不能把方法签名挤出摘录——否则模型会报「方法未实现」。"""
    body = ["package x;", "public class BigService {"]
    for i in range(400):
        body.append(f"    // 无关实现 {i}")
        if i == 50:
            body.append("    public Result queryRefund(Refund r) {")
        if i == 350:
            body.append("    public OrderRefundResult synRefund(String no, RefundBO bo) {")
    body.append("}")
    f = tmp_path / "BigService.java"
    f.write_text("\n".join(body), encoding="utf-8")

    excerpt = M._keyword_excerpt(f, ["退款", "支付"], max_chars=900)
    assert len(excerpt) <= 900
    assert "queryRefund" in excerpt
    assert "synRefund" in excerpt


# ----------------------- 运行路径 → 预算的接线 -----------------------

def test_repo_budget_reflects_runtime_path():
    """同一个窗口下，执行器路径（要扣 CLI 固有开销）拿到的预算必须小于自研路径。"""
    from forge.stage_content import StageContentMixin

    class _LLM:
        def get_provider(self, name):
            if name == "missing":
                raise KeyError(name)
            return {"context_limit": 32768, "max_tokens": 9000,
                    "max_output_tokens": 6000}

    class _Runner(StageContentMixin, M):
        llm = _LLM()

    r = _Runner()
    self_budget = r._repo_budget("ollama")
    cli_budget = r._repo_budget("claude_litellm", cli=True)
    assert self_budget is not None and cli_budget is not None
    assert cli_budget < self_budget


def test_repo_budget_none_for_unknown_provider_or_no_limit():
    from forge.stage_content import StageContentMixin

    class _LLM:
        def get_provider(self, name):
            if name == "missing":
                raise KeyError(name)
            return {"context_limit": None}

    class _Runner(StageContentMixin, M):
        llm = _LLM()

    r = _Runner()
    assert r._repo_budget("missing") is None      # 未知供应商不阻塞运行
    assert r._repo_budget("cloud_no_limit") is None


# ----------------------- 候选集解耦（2026-11-15 第二起事故）-------------------------
#
# 现象：research 修正预算后，模型建议「新增枚举值 MEISHANG_CARD（optType=20）」，
# 而真实代码里 `PaymentType.YESHANG_CARD(56,"冶商购物卡")` 早已存在——照做会造重复枚举。
# 根因：源码候选集只从**截断后的目录树**取，`PaymentType.java` 路径既不含特征词、
# 又排在 max_tree 之外，从未进入候选，模型看不到定义只能靠猜。

def test_relevant_file_outside_tree_is_still_injected(tmp_path):
    """关键定义文件不在目录树前 N 条、路径也不含特征词时，仍必须被注入。"""
    # 大量无关文件把目录树挤满（模拟 max_tree 截断）
    for i in range(80):
        d = tmp_path / f"aaa{i:02d}"
        d.mkdir()
        (d / f"Filler{i}.java").write_text("class F {}\n", encoding="utf-8")
    # 关键定义文件：深层路径、路径无特征词、内容含需求关键词
    enum_dir = tmp_path / "zzz_enum" / "src" / "main" / "java" / "com" / "x"
    enum_dir.mkdir(parents=True)
    (enum_dir / "PaymentType.java").write_text(
        "package com.x;\n" + "// filler\n" * 200
        + '    YESHANG_CARD(56,"冶商购物卡"),\n',
        encoding="utf-8")

    out = M._repo_summary(
        tmp_path, tokens=["冶商", "yeshang", "支付"],
        feature_tokens=["yeshang"], budget_chars=4000)
    assert "PaymentType" in out, "关键定义文件没进候选集（源码候选仍依赖目录树？）"
    assert "YESHANG_CARD" in out, "拿到了文件但没取到文件中部的枚举定义"


def test_generic_tokens_do_not_pollute_existing_impl_summary(tmp_path):
    """泛词（pay / service）不得把无关类算成「已存在的实现」。"""
    for name in ("ApiWikiService", "MchApiPermissionService", "RefundService"):
        d = tmp_path / "t_common" / "src" / "payment" / "service"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{name}.java").write_text("class X {}\n", encoding="utf-8")
    # 真正与需求相关的类，路径含强特征词 yeshang
    d2 = tmp_path / "t_offline" / "service" / "yeshang"
    d2.mkdir(parents=True)
    (d2 / "YeshangCardPayService.java").write_text("class Y {}\n", encoding="utf-8")

    out = M._repo_summary(
        tmp_path,
        # 需求正文派生的泛词（payment 路径里全都含有）
        tokens=["pay", "service", "payment", "冶商"],
        feature_tokens=["yeshang"],
        budget_chars=8000)
    summary = out.split("⚠️")[0]        # 只看「已存在的实现」清单段
    assert "YeshangCardPayService" in summary
    assert "ApiWikiService" not in summary
    assert "RefundService" not in summary


# ----------------------- 多代码库均摊 -----------------------

def test_codebase_budget_is_shared_across_bindings(tmp_path):
    """两个代码库绑定时，各自拿到的预算必须是「总预算 / 2」，不是各拿一份全预算。

    直接验证 _codebase_str 的行为：注入总量不应超过总预算的合理倍数。
    """
    import asyncio

    from forge.stage_content import StageContentMixin

    class _DB:
        def __init__(self, binds):
            self._b = binds

        async def list_codebase_bindings(self, _rid):
            return self._b

    class _State:
        def __init__(self, binds):
            self.forge_db = _DB(binds)

    class _Runner(StageContentMixin, M):
        def __init__(self, binds):
            self.state = _State(binds)

    dirs = []
    for i in range(2):
        d = tmp_path / f"repo{i}"
        d.mkdir()
        (d / "README.md").write_text("说明" * 2000, encoding="utf-8")
        (d / "jpy").mkdir()
        for j in range(20):
            (d / "jpy" / f"JpyJob{j}.java").write_text("// jpy\n" * 400, encoding="utf-8")
        dirs.append(d)

    binds = [
        {"id": f"cb{i}", "name": f"系统{i}", "branch": "b_jpy",
         "local_path": str(d), "git_url": "git@x"}
        for i, d in enumerate(dirs)
    ]
    runner = _Runner(binds)
    total_budget = 10000
    out = asyncio.run(runner._codebase_str(
        "requirements:x", "支付 jpy 需求", repo_budget_chars=total_budget))
    assert len(out) <= total_budget * 1.10, (
        f"两库共注入 {len(out)} 字符，超过总预算 {total_budget} 的合理范围（未均摊）")


# ------------------- 可引用文件 + 声明行号索引（2026-11-19 路径白名单，2026-12-02 加行号）------

def test_real_source_paths_whitelist_injected(fake_repo):
    """注入文本须含可引用文件段：路径真实 + 行号算好，供模型写证据时直接照抄。"""
    out = M._repo_summary(fake_repo, tokens=_tokens(), budget_chars=12000)
    assert "可引用文件 + 声明行号索引" in out
    # 段内给出仓库里真实存在的相对路径（带 .java 后缀），且附有类/方法/常量的声明行号
    assert "JpyForwardPullJob.java" in out
    cite = [l for l in out.splitlines() if "  ← " in l]
    assert cite, "可引用段必须至少给出一条带行号的条目"
    assert any(("类 " in l or "方法 " in l or "常量 " in l) for l in cite)


def test_whitelist_absent_when_no_sources(tmp_path):
    """空仓库（无源码）不应注入空的可引用段。"""
    (tmp_path / "README.md").write_text("# 空\n", encoding="utf-8")
    out = M._repo_summary(tmp_path, tokens=_tokens(), budget_chars=6000)
    assert "可引用文件 + 声明行号索引" not in out
