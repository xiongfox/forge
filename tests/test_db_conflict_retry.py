"""`store/db_core.py` 的事务冲突重试：并发写回不得丢产出。

背景（2026-12-03 实机事故）：阶段级并行落地后，两个系统同时写回 research 产出，
SurrealDB 对后提交的事务回
`Failed to commit transaction due to a read or write conflict. This transaction
can be retried`。彼时 `_exec` 只认连接层错误，冲突直接上抛 → 控制面 500，
而 `_attach_revision` 已经把版本链写了 —— 结果是「有 revision、没 stage_state」，
售后系统那份 research 在界面上彻底消失，需求级 pending 也就只剩订单系统那半份
（「本次调研未包含售后服务系统代码」）。

这里守住三条：冲突要重试、重试有上限、非冲突异常一次都不多试。
"""

import pytest

from forge.store.db_core import ForgeDBCore

CONFLICT = ("The query was not executed due to a failed transaction. "
            "Failed to commit transaction due to a read or write conflict. "
            "This transaction can be retried")


class _Stub:
    """按脚本回放的连接桩：脚本项是异常就抛，否则当作查询结果返回。"""

    def __init__(self, script):
        self.script = list(script)
        self.calls = 0

    async def query(self, query, params=None):
        self.calls += 1
        item = self.script.pop(0) if self.script else {"result": ["ok"]}
        if isinstance(item, Exception):
            raise item
        return item


def _db(script):
    db = ForgeDBCore()
    stub = _Stub(script)

    async def _client():
        return stub

    db._get_client = _client
    return db, stub


async def _call(db, **kw):
    kw.setdefault("conflict_backoff", 0)
    return await db._exec(lambda c: c.query("UPSERT $rid CONTENT $data"), **kw)


async def test_conflict_is_retried_and_succeeds():
    """一次冲突 + 一次成功 = 成功返回，且只重试一次。"""
    db, stub = _db([RuntimeError(CONFLICT), {"result": ["ok"]}])
    assert await _call(db) == {"result": ["ok"]}
    assert stub.calls == 2


async def test_conflict_gives_up_after_budget():
    """连续冲突超过配额就上抛（不能让调用方无限等）。"""
    db, stub = _db([RuntimeError(CONFLICT)] * 10)
    with pytest.raises(RuntimeError):
        await _call(db, conflict_retries=3)
    assert stub.calls == 4  # 1 次首发 + 3 次重试


async def test_non_conflict_error_is_not_retried():
    """业务错误不是冲突：一次都不多试（否则会把真错误掩盖成超时）。"""
    db, stub = _db([ValueError("未知的写分区：['foo']")])
    with pytest.raises(ValueError):
        await _call(db)
    assert stub.calls == 1


async def test_connection_error_still_retries_once():
    """连接层重试保持历史语义：一次，不占用冲突配额。"""
    class _Conn(ConnectionError):
        pass

    db, stub = _db([_Conn("connection closed"), {"result": ["ok"]}])
    assert await _call(db) == {"result": ["ok"]}
    assert stub.calls == 2


async def test_conflict_and_connection_budgets_are_independent():
    """连接错误 + 冲突交替出现时，两个预算各自独立，不会互相吃掉重试机会。"""
    class _Conn(ConnectionError):
        pass

    db, stub = _db([_Conn("connection closed"), RuntimeError(CONFLICT), {"result": ["ok"]}])
    assert await _call(db, conflict_retries=3) == {"result": ["ok"]}
    assert stub.calls == 3
