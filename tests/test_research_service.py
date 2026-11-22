"""ResearchService 独立测试（Mixin 解耦第三步的试点验收）。

这个文件本身就是试点要证明的事：**研究阶段逻辑不需要编排器就能测**。
以前要验证 research 阶段的档位判据，得先造一个能跑 `StageOrchestrator.__init__` 的实例
（牵连 LLMClient / ForgeDB / sdlc.yaml）；现在给两个桩即可覆盖全部分支。
（2026-11-22：`_realized_verdict` 死方法已删，本文件只测仍在生产路径的
`realized_detection` / `realized_implementation` / `_direction_conflict` / `_core_roles_present`。）
"""

import pytest

from forge.research_service import (
    CORE_ORCHESTRATION_ROLES,
    ResearchService,
    _core_roles_present,
    _direction_conflict,
)

CORE = CORE_ORCHESTRATION_ROLES


class FakeDB:
    def __init__(self, binds=(), raises=False, requirement_text=""):
        self._binds = list(binds)
        self._raises = raises
        self._requirement_text = requirement_text
        self.calls = []

    async def list_codebase_bindings(self, requirement_id):
        self.calls.append(requirement_id)
        if self._raises:
            raise RuntimeError("db down")
        return list(self._binds)

    async def get_requirement(self, requirement_id):
        return {"name": "", "content": self._requirement_text}


def _walker(mapping, seen=None):
    """mapping: {仓库目录名: [(rel, role, ext), ...]}"""
    def walk(path, tokens):
        if seen is not None:
            seen.append((path.name, tuple(tokens)))
        return [], mapping.get(path.name, []), []
    return walk


def _bind(tmp_path, name, branch="feat/x", cb_id=None):
    d = tmp_path / name
    d.mkdir(exist_ok=True)
    return {"id": cb_id or f"cb:{name}", "name": name, "branch": branch,
            "local_path": str(d)}


# ---------------------------------------------------------------------------
# 装配
# ---------------------------------------------------------------------------

def test_service_needs_nothing_but_two_stubs():
    """构造只要求两个依赖；不碰编排器、不碰 LLM、不碰配置文件。"""
    svc = ResearchService(db=FakeDB(), walk_feature=lambda p, t: ([], [], []))
    assert svc is not None


@pytest.mark.asyncio
async def test_no_db_degrades_to_empty_result():
    """db 为 None（拿不到存储）→ 当「无绑定」处理，不抛。"""
    svc = ResearchService(db=None, walk_feature=lambda p, t: ([], [], []))
    lines, roles, hit = await svc.realized_detection("req:1")
    assert hit is False
    assert roles == set()
    assert lines[0].startswith("# 代码库已存在的实现")


@pytest.mark.asyncio
async def test_db_error_degrades_to_empty_result():
    """存储报错与「没有绑定」等价：都没法下结论，但不能让 research 阶段挂掉。"""
    svc = ResearchService(db=FakeDB(raises=True), walk_feature=lambda p, t: ([], [], []))
    _, _, hit = await svc.realized_detection("req:1")
    assert hit is False


# ---------------------------------------------------------------------------
# 扫描与分槽
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_hit_builds_lines_and_roles(tmp_path):
    db = FakeDB([_bind(tmp_path, "orders")])
    seen = []
    svc = ResearchService(db=db, walk_feature=_walker(
        {"orders": [("src/SyncJob.java", CORE[0], ".java")]}, seen))
    lines, roles, hit = await svc.realized_detection("req:1")
    assert hit is True
    assert roles == {CORE[0]}
    assert any("SyncJob" in ln for ln in lines)
    assert seen and seen[0][0] == "orders"


@pytest.mark.asyncio
async def test_codebase_filter_only_scans_selected_system(tmp_path):
    db = FakeDB([_bind(tmp_path, "a"), _bind(tmp_path, "b")])
    svc = ResearchService(db=db, walk_feature=_walker({
        "a": [("A.java", CORE[0], ".java")],
        "b": [("B.java", CORE[1], ".java")],
    }))
    _, roles, hit = await svc.realized_detection("req:1", codebase_id="cb:b")
    assert hit is True
    assert roles == {CORE[1]}, "只该看到选中系统的角色"


@pytest.mark.asyncio
async def test_missing_directory_is_skipped(tmp_path):
    """绑定路径不在本机（is_dir 为假）→ 跳过，不报错。"""
    db = FakeDB([{"id": "cb:x", "name": "gone", "branch": "b",
                  "local_path": str(tmp_path / "not-there")}])
    svc = ResearchService(db=db, walk_feature=_walker({}))
    _, _, hit = await svc.realized_detection("req:1")
    assert hit is False


@pytest.mark.asyncio
async def test_feature_tokens_drop_stopwords_and_repo_root(tmp_path):
    """特征词取绑定名 / 分支名拆词，剔除停用词、长度 <3、与仓库根名相同的片段。"""
    db = FakeDB([_bind(tmp_path, "jy-base-oms", branch="feat/card-pay")])
    seen = []
    svc = ResearchService(db=db, walk_feature=_walker({}, seen))
    await svc.realized_detection("req:1")
    _, tokens = seen[0]
    assert "card" in tokens and "pay" in tokens
    assert "jy" not in tokens, "长度 <3 的片段不进特征词"
    assert "oms" not in tokens and "base" not in tokens, "仓库根名里的通用片段要剔掉"


# ---------------------------------------------------------------------------
# 档位判定
# ---------------------------------------------------------------------------

def test_core_roles_require_all_three():
    assert _core_roles_present(set(CORE)) is True
    for i in range(len(CORE)):
        partial = set(CORE) - {CORE[i]}
        assert _core_roles_present(partial) is False, f"缺 {CORE[i]} 时不得判已实现"


# ---------------------------------------------------------------------------
# 提示词注入
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_implementation_empty_without_hit(tmp_path):
    db = FakeDB([_bind(tmp_path, "orders")])
    svc = ResearchService(db=db, walk_feature=_walker({}))
    assert await svc.realized_implementation("req:1") == ""


@pytest.mark.asyncio
async def test_implementation_without_core_has_no_lock_banner(tmp_path):
    db = FakeDB([_bind(tmp_path, "orders")])
    svc = ResearchService(db=db, walk_feature=_walker(
        {"orders": [("X.java", "业务服务", ".java")]}))
    out = await svc.realized_implementation("req:1")
    assert "已存在的实现" in out
    assert "系统强制可行性结论" not in out, "未覆盖主体链路时不得锁定档位"


@pytest.mark.asyncio
async def test_implementation_with_core_injects_fact_not_command(tmp_path):
    """覆盖主体链路时：注入「代码事实提示」，而非命令式「系统强制结论」（M1 改造）。"""
    db = FakeDB([_bind(tmp_path, "orders")])
    svc = ResearchService(db=db, walk_feature=_walker(
        {"orders": [(f"{i}.java", r, ".java") for i, r in enumerate(CORE)]}))
    out = await svc.realized_implementation("req:1")
    assert "代码事实提示" in out
    assert "已实现（主体已实现）" in out, "事实提示仍须点明该档位的语义等价门禁"
    assert "系统强制可行性结论" not in out, "不得再注入命令式强制结论"
    assert "系统不做强制" in out


@pytest.mark.asyncio
async def test_outbound_requirement_unlocks_inbound_chain(tmp_path):
    """真实事故回归：出站履约需求命中入站同步链路时，系统不得强制锁定「已实现」。

    事故表现：系统逐字注入「必须锁定为已实现（主体已实现）」，模型即使写出
    「完整入站链路」也只能照抄该档位，重启重跑结果不变。
    """
    db = FakeDB(
        [_bind(tmp_path, "orders")],
        requirement_text="雅斯生活小程序订单三方履约改造：引入外部渠道作为生产履约通道，推送配送单",
    )
    svc = ResearchService(db=db, walk_feature=_walker(
        {"orders": [(f"{i}.java", r, ".java") for i, r in enumerate(CORE)]}))
    out = await svc.realized_implementation("req:1")
    assert "系统强制可行性结论" not in out, "不得逐字注入强制结论"
    assert "链路方向一致性告警" in out
    assert "同名异业务隔离" in out
    assert "已存在的实现" in out, "真实类名清单仍须保留，防止臆造别名"


@pytest.mark.asyncio
async def test_inbound_requirement_still_gets_fact_hint(tmp_path):
    """入站同步需求仍注入代码事实提示：方向门禁不得误伤原本正确的场景。"""
    db = FakeDB(
        [_bind(tmp_path, "orders")],
        requirement_text="对接外部渠道订单同步，定时拉取渠道订单并落库",
    )
    svc = ResearchService(db=db, walk_feature=_walker(
        {"orders": [(f"{i}.java", r, ".java") for i, r in enumerate(CORE)]}))
    out = await svc.realized_implementation("req:1")
    assert "代码事实提示" in out


def test_direction_conflict_requires_both_signals():
    """出站意图 + 入站链路角色同时成立才解锁，缺一不可。"""
    assert _direction_conflict("出站履约推送配送单", set(CORE)) is True
    assert _direction_conflict("渠道订单同步拉取落库", set(CORE)) is False
    assert _direction_conflict("出站履约推送配送单", {"数据转换器"}) is False
    assert _direction_conflict("", set(CORE)) is False


# ---------------------------------------------------------------------------
# 纯文本处理
# ---------------------------------------------------------------------------
# 说明（2026-11-21 最小 loop 改造）：
# `verdict_realized`（判断草稿档位是否正确）与 `prepend_verdict_banner`（正则强制改写）
# 两个「确定性错误掩盖随机性错误」的事后补丁已随 M1 删除。档位判据现由 R2 断言级自查
# （`runners_doc._run_assertion_self_check` / `_assertion_has_judgment`）承接，其测试见
# `tests/test_research_assertion_loop.py`。


# ---------------------------------------------------------------------------
# 本地路径判空（2026-11-18 修的真实缺陷）
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_blank_local_path_never_scans_process_cwd():
    """未填本地路径的绑定不能退化成「扫当前目录」。

    缺陷形态：`Path(cb.get("local_path") or "")` 里 `Path("")` 就是 `.`，
    `is_dir()` 恒真 —— 于是把 **forge 自己的 Python 源码**当该系统的实现扫进
    「已存在实现」摘要，还可能让 `any_hit` 凭无关文件命中。
    """
    seen = []
    svc = ResearchService(
        db=FakeDB([{"id": "cb:x", "name": "支付系统", "branch": "b", "local_path": ""}]),
        walk_feature=_walker({}, seen))
    lines, roles, hit = await svc.realized_detection("req:1")
    assert seen == [], f"不该扫任何目录，实际扫了 {seen}"
    assert hit is False
    assert not any(".py" in ln or "forge/" in ln for ln in lines), \
        f"上下文里混进了进程自身的文件：{lines}"


@pytest.mark.asyncio
async def test_whitespace_local_path_treated_as_unset():
    seen = []
    svc = ResearchService(
        db=FakeDB([{"id": "cb:x", "name": "支付系统", "branch": "b", "local_path": "   "}]),
        walk_feature=_walker({}, seen))
    _lines, _roles, hit = await svc.realized_detection("req:1")
    assert seen == []
    assert hit is False
