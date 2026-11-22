"""StageContext 行为测试：并发隔离 / 作用域回收 / 兼容兜底。

这一层的价值不在「能存值」，而在**作用域边界**：
- 两个并发 run 各自看不到对方的构建 / 测试验证结果（旧实现共用编排器单例上的字典，
  只能靠 codebase 分槽规避，同 codebase 的两个需求仍会互踩）；
- 递归 run_stage（反思自动修复）内外层互不污染，退出内层后外层状态完好；
- 未绑定 run 的调用（单测 / 脚本直接调内部方法）回落到兜底实例，保持旧行为。
"""

import asyncio

import pytest

from forge.stage_context import StageContext, StageContextMixin, RunState


def test_unbound_run_falls_back_to_loose_state():
    """没 enter 过时读写落到兜底 RunState（旧代码把状态挂在实例上的行为等价）。"""
    ctx = StageContext()
    ctx.run.build_check["A"] = {"checked": True}
    # 同一个兜底实例：连续两次访问必须看到同一份数据
    assert ctx.run.build_check["A"] == {"checked": True}
    assert ctx.run is ctx.run


def test_enter_exit_restores_outer_scope():
    """嵌套 enter（递归 run_stage 的反射自动修复）是栈语义，内层退出后外层完好。"""
    ctx = StageContext()
    outer, tok_outer = ctx.enter("req-1", "A")
    try:
        outer.build_check["A"] = "outer"
        assert ctx.run is outer

        inner, tok_inner = ctx.enter("req-1", "A")
        assert ctx.run is inner
        assert ctx.run.build_check == {}, "内层必须是全新的空作用域，不能继承外层的验证结果"
        inner.build_check["A"] = "inner"
        ctx.exit(tok_inner)

        assert ctx.run is outer, "内层退出后应还原到外层 run"
        assert outer.build_check["A"] == "outer", "内层的写入不得污染外层"
    finally:
        ctx.exit(tok_outer)

    # 全部退出后回到兜底实例
    assert ctx.run is not outer


def test_exit_is_idempotent():
    """generator 提前关闭等场景可能重复 exit，不应炸。"""
    ctx = StageContext()
    _, tok = ctx.enter("r", "A")
    ctx.exit(tok)
    ctx.exit(tok)  # 第二次 reset 同一 token：ValueError 被吞掉


def test_concurrent_runs_are_isolated():
    """两个并发 run 各自写 build_check，互不可见。

    这是从实例属性迁到 contextvar 的**唯一理由**：旧实现三个字典挂在编排器单例上，
    按 codebase 分槽，同 codebase 的两个需求并发跑 build 时后写覆盖先写。
    """
    ctx = StageContext()
    barrier_written = {"n": 0}

    async def worker(tag: str) -> dict:
        rs, tok = ctx.enter("req", tag)
        try:
            rs.build_check[tag] = {"tag": tag}
            rs.build_changes[tag] = {"tag": tag}
            barrier_written["n"] += 1
            # 两个 worker 都写完后再各自读：若共享同一份 dict，就能看到对方的槽位
            while barrier_written["n"] < 2:
                await asyncio.sleep(0)
            seen = (dict(rs.build_check), dict(rs.build_changes))
        finally:
            ctx.exit(tok)
        return seen

    async def main():
        return await asyncio.gather(worker("A"), worker("B"))

    (check_a, changes_a), (check_b, changes_b) = asyncio.run(main())

    assert set(check_a) == {"A"}, f"A 的 run 看到了不属于它的槽位: {check_a}"
    assert set(check_b) == {"B"}, f"B 的 run 看到了不属于它的槽位: {check_b}"
    assert set(changes_a) == {"A"}
    assert set(changes_b) == {"B"}


def test_same_codebase_concurrent_runs_do_not_share_slot():
    """同一 codebase、两个需求并发：旧实现会互相覆盖，现在是两份独立状态。"""
    ctx = StageContext()

    async def worker(result: str):
        rs, tok = ctx.enter(f"req-{result}", "same-cb")
        try:
            rs.build_check["same-cb"] = {"from": result}
            await asyncio.sleep(0)  # 让出控制权，制造交错
            got = rs.build_check["same-cb"]["from"]
        finally:
            ctx.exit(tok)
        return got

    async def main():
        return await asyncio.gather(worker("first"), worker("second"))

    first, second = asyncio.run(main())
    assert (first, second) == ("first", "second"), (
        "同一 codebase 的两个并发 run 互相覆盖了验证结果"
    )


def test_clear_resets_everything():
    ctx = StageContext()
    rs, tok = ctx.enter("r", "A")
    rs.build_check["A"] = 1
    ctx.exit(tok)
    ctx.run.test_check["A"] = 2
    ctx.cache.custom_stages = {"x": {}}
    ctx.cache.prompt_health[("s", "main")] = {"warning": "w"}
    ctx.ledger_locks["r"] = asyncio.Lock()

    ctx.clear()

    assert ctx.run.build_check == {}
    assert ctx.run.test_check == {}
    assert ctx.cache.custom_stages is None
    assert ctx.cache.prompt_health == {}
    assert ctx.ledger_locks == {}


def test_snapshot_is_content_free():
    """观测快照只报槽位名与规模，不把验证正文 / 提示词塞进日志。"""
    ctx = StageContext()
    ctx.run.build_check["cbA"] = {"checked": True, "per_repo": [{"output_tail": "x" * 500}]}
    snap = ctx.snapshot()
    assert snap["run"]["build_check"] == ["cbA"]
    assert "x" * 500 not in str(snap)


def test_mixin_lazily_provides_ctx():
    """裸 Mixin 实例（测试里常见）也能拿到 ctx，且是同一份。"""

    class Foo(StageContextMixin):
        pass

    f = Foo()
    assert isinstance(f.ctx, StageContext)
    assert f.ctx is f.ctx


def test_run_state_clear_slot_only_touches_given_codebase():
    rs = RunState(requirement_id="r")
    rs.build_changes["A"] = {"a": 1}
    rs.build_check["A"] = {"a": 1}
    rs.test_check["A"] = {"a": 1}
    rs.build_check["B"] = {"b": 1}

    rs.clear_slot("A")

    assert rs.build_changes == {}
    assert rs.test_check == {}
    assert rs.build_check == {"B": {"b": 1}}
