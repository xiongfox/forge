"""度量基线 API 回归：基线落库、按基线时间取增量、未打基线时不谎报效果。

这里的重点是**口径**而不是数字：GET /api/effect-metrics 必须把历史累计与
「基线以来」分开回报；打基线前后的 comparison.available 必须不同。
"""

import pytest
from fastapi import HTTPException
from starlette.requests import Request

import forge.api.metrics as mod


def _request(role="admin"):
    r = Request({
        "type": "http", "method": "POST", "path": "/", "scheme": "http",
        "headers": [], "query_string": b"", "server": ("test", 80),
        "client": ("test", 123),
    })
    r.state.user = {"id": "u1", "role": role}
    return r


class FakeStore:
    def __init__(self):
        self.stats_calls = []
        self.stats_result = {
            "intercepted": 4, "executed": 100,
            "rerun_after_intercept_ok": 1, "rerun_after_intercept_rate": 0.25,
        }

    async def stats(self, requirement_id=None, stage=None, since=None):
        self.stats_calls.append({"requirement_id": requirement_id, "since": since})
        return dict(self.stats_result)


class FakeDB:
    def __init__(self):
        self.baselines = {}
        self.list_requirements_calls = 0

    async def set_metric_baseline(self, scope, payload):
        self.baselines[scope] = {"scope": scope, **payload}
        return dict(self.baselines[scope])

    async def get_metric_baseline(self, scope):
        rec = self.baselines.get(scope)
        return dict(rec) if rec else None

    async def delete_metric_baseline(self, scope):
        self.baselines.pop(scope, None)
        return True

    async def list_requirements(self):
        self.list_requirements_calls += 1
        return []


@pytest.fixture
def env(monkeypatch):
    fake = FakeDB()
    store = FakeStore()
    monkeypatch.setattr(mod, "db", fake)
    monkeypatch.setattr(mod.run_manager, "run_store", store, raising=False)
    monkeypatch.setattr(mod, "_require_admin", lambda r: None)
    return fake, store


@pytest.mark.asyncio
async def test_set_get_delete_baseline(env):
    fake, store = env
    res = await mod.set_effect_metrics_baseline(_request(), requirement_id=None)
    assert res["success"] is True
    assert res["baseline"]["captured_at"]
    assert res["baseline"]["stats"]["intercepted"] == 4
    assert "all" in fake.baselines

    got = await mod.get_effect_metrics_baseline(_request(), requirement_id=None)
    assert got["baseline"]["captured_at"] == res["baseline"]["captured_at"]

    await mod.delete_effect_metrics_baseline(_request(), requirement_id=None)
    got = await mod.get_effect_metrics_baseline(_request(), requirement_id=None)
    assert got["baseline"] is None


@pytest.mark.asyncio
async def test_baseline_is_scoped_per_requirement(env):
    fake, _ = env
    await mod.set_effect_metrics_baseline(_request(), requirement_id="requirements:r1")
    assert "requirements:r1" in fake.baselines
    assert "all" not in fake.baselines


@pytest.mark.asyncio
async def test_non_admin_cannot_set_baseline(monkeypatch, env):
    from forge.api import deps
    monkeypatch.setattr(mod, "_require_admin", deps._require_admin)
    with pytest.raises(HTTPException) as e:
        await mod.set_effect_metrics_baseline(_request(role="member"))
    assert e.value.status_code in (401, 403)


@pytest.mark.asyncio
async def test_report_without_baseline_says_cannot_prove_effect(env):
    _, _store = env
    report = await mod.get_effect_metrics(_request(), requirement_id=None)
    assert report["comparison"]["available"] is False
    assert "基线" in report["comparison"]["reason"]


@pytest.mark.asyncio
async def test_report_with_baseline_recomputes_since_window(env):
    fake, store = env
    saved = await mod.set_effect_metrics_baseline(_request(), requirement_id=None)
    report = await mod.get_effect_metrics(_request(), requirement_id=None)
    c = report["comparison"]
    assert c["available"] is True
    assert c["baseline_at"] == saved["baseline"]["captured_at"]
    # 累计快照是打基线时的数字；基线以来的窗口用同一个 captured_at 重算
    assert c["cumulative_now"]["gate_intercept"]["numerator"] == 4
    assert c["since_baseline"]["gate_hit"]["numerator"] == 1
    assert any(call["since"] == saved["baseline"]["captured_at"]
               for call in store.stats_calls), store.stats_calls
