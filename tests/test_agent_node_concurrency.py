"""执行节点的并发度：单循环会把「并行」的两个阶段排成队。

背景：控制面放开「阶段级锁」之后，同需求的两个阶段能各建一条任务；但节点侧
`_serve` 曾是「认领一个 → await 跑完 → 再认领下一个」的单循环，第二个任务只能
等第一个结束——用户看到的仍然是串行，于是「并行没生效」。这里守住两件事：

1. `max_parallel` 路 worker 真的并发在跑（峰值并发数 == 配置值）；
2. outbox 补发只由一条后台循环负责，worker 不自带补发（否则 N 路同时重传同一批文件）。
"""

import asyncio
import contextlib

import pytest

import forge_agent.__main__ as node


class _Cfg:
    def __init__(self, max_parallel: int = 2):
        self.node_id = "node-x"
        self.server = "http://127.0.0.1:0"
        self.token = "t"
        self.repos = {}
        self.poll_wait = 0
        self.max_parallel = max_parallel

    def describe(self) -> str:
        return f"node={self.node_id} 并发 {self.max_parallel}"


async def _run_briefly(monkeypatch, cfg, peak_reached: asyncio.Event, counter: dict):
    """跑一小段 _serve 就取消，返回峰值并发。"""

    async def fake_run_one(c, wait, *, resend=True, active_tasks=None):
        if resend:
            counter["resend_true"] += 1
        counter["active"] += 1
        counter["peak"] = max(counter["peak"], counter["active"])
        if counter["peak"] >= cfg.max_parallel:
            peak_reached.set()
        await asyncio.sleep(0.05)
        counter["active"] -= 1
        return True          # 「有活」→ 不退避，立刻进下一轮

    async def idle_resend(c):
        await asyncio.Event().wait()

    monkeypatch.setattr(node, "_run_one", fake_run_one)
    monkeypatch.setattr(node, "_resend_loop", idle_resend)

    task = asyncio.create_task(node._serve(cfg, 0))
    try:
        await asyncio.wait_for(peak_reached.wait(), 2)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def test_serve_runs_max_parallel_tasks_concurrently(monkeypatch):
    counter = {"active": 0, "peak": 0, "resend_true": 0}
    await _run_briefly(monkeypatch, _Cfg(2), asyncio.Event(), counter)

    assert counter["peak"] == 2, f"峰值并发 {counter['peak']}，说明 worker 没有并行"
    # 补发由 _resend_loop 独占：worker 每轮都不该自己补发
    assert counter["resend_true"] == 0


async def test_serve_honours_max_parallel_one(monkeypatch):
    """配置成 1 时保持旧行为（单任务串行），不因为默认值变化而偷偷并发。"""
    counter = {"active": 0, "peak": 0, "resend_true": 0}
    ev = asyncio.Event()

    async def fake_run_one(c, wait, *, resend=True, active_tasks=None):
        counter["active"] += 1
        counter["peak"] = max(counter["peak"], counter["active"])
        ev.set()
        await asyncio.sleep(0.02)
        counter["active"] -= 1
        return True

    async def idle_resend(c):
        await asyncio.Event().wait()

    monkeypatch.setattr(node, "_run_one", fake_run_one)
    monkeypatch.setattr(node, "_resend_loop", idle_resend)

    task = asyncio.create_task(node._serve(_Cfg(1), 0))
    try:
        await asyncio.wait_for(ev.wait(), 2)
        await asyncio.sleep(0.1)      # 至少跨过两轮，给「并发」留出暴露机会
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    assert counter["peak"] == 1


async def test_serve_startup_heartbeat_reports_empty_active_tasks(monkeypatch):
    """节点启动即报空清单：控制面当场收敛上轮遗留任务与锁，不等租约超时。"""
    seen = []

    class _FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def heartbeat(self, capabilities, active_task_ids=None):
            seen.append(active_task_ids)
            return {"ok": True}

        def capabilities(self, repos):
            return {}

    async def idle(*a, **kw):
        await asyncio.Event().wait()

    monkeypatch.setattr(node, "AgentClient", _FakeClient)
    monkeypatch.setattr(node, "_resend_loop", idle)
    monkeypatch.setattr(node, "_worker", idle)

    task = asyncio.create_task(node._serve(_Cfg(1), 0))
    try:
        await asyncio.sleep(0.05)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    assert seen and seen[0] == []


def test_max_parallel_defaults_and_can_be_configured():
    from forge_agent.config import NodeConfig

    assert NodeConfig(node_id="n", server="s", token="t").max_parallel == 2
    cfg = NodeConfig(node_id="n", server="s", token="t", max_parallel=4)
    assert cfg.max_parallel == 4
    # 并发数由启动日志单独交代（`_serve` 打的是**钳位后**的生效值）；describe 只管身份与映射
    assert "node=n" in cfg.describe() and "并发" not in cfg.describe()


@pytest.mark.parametrize("raw,expect", [("3", 3), (None, 2)])
def test_max_parallel_from_yaml(tmp_path, monkeypatch, raw, expect):
    from forge_agent.config import NodeConfig

    body = "node_id: n\nserver: http://h\ntoken: t\n"
    if raw is not None:
        body += f"max_parallel: {raw}\n"
    f = tmp_path / "node.yaml"
    f.write_text(body, encoding="utf-8")
    monkeypatch.delenv("FORGE_NODE_ID", raising=False)
    monkeypatch.delenv("FORGE_SERVER", raising=False)
    monkeypatch.delenv("FORGE_NODE_TOKEN", raising=False)

    assert NodeConfig.load(str(f)).max_parallel == expect
