"""代理运行时配置同步 + 上游网关探测服务测试。

覆盖：
- 探测错误分类（no_db_connection / 鉴权 / 404 / 5xx / 网络）——本次真实故障正是
  no_db_connection（密钥未生效），分类必须稳定且给可操作提示；
- URL 拼接（provider_url 带 / 不带 /v1 都不能拼出 /v1/v1 或截断端口）；
- 探测结果绝不回显密钥；
- 运行时配置投影幂等（内容相同不刷新 mtime，否则 --reload 代理会无限重载）。
"""
import asyncio
import time
from pathlib import Path

import pytest

from forge import proxy_runtime_service as svc


class _FakeResp:
    def __init__(self, status, text=""):
        self.status_code = status
        self.text = text


class _FakeAsyncClient:
    """替换 httpx.AsyncClient，捕获实际请求 URL/headers/body 并返回预设响应。"""

    last = {}

    def __init__(self, *a, **kw):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, url, headers=None, json=None):
        type(self).last = {"url": url, "headers": dict(headers or {}), "json": json}
        return self._resp

    _resp = _FakeResp(200, "{}")


def _provider(**over):
    base = {
        "name": "vllm", "label": "vllm", "provider_url": "http://gateway.internal.example:4000/v1",
        "api_key": "sk-SECRET-SHOULD-NEVER-APPEAR", "default_model": "chat",
    }
    base.update(over)
    return base


# ---------- 错误分类 ----------
@pytest.mark.parametrize("status,text,reason", [
    (200, "{}", "ok"),
    (400, '{"error":{"type":"no_db_connection","message":"No connected db."}}', "no_db_connection"),
    (401, "{}", "auth_error"),
    (403, "{}", "auth_error"),
    (404, '{"detail":"Not Found"}', "model_not_found"),
    (500, "{}", "upstream_error"),
    (503, "{}", "upstream_error"),
    (418, "{}", "http_error"),
])
def test_classify_probe_status(status, text, reason):
    assert svc._classify_probe(status, text, None)["reason"] == reason


def test_classify_probe_network_errors():
    assert svc._classify_probe(None, "", "connect timeout exceeded")["reason"] == "timeout"
    assert svc._classify_probe(None, "", "All connection attempts failed")["reason"] == "unreachable"


def test_classify_probe_ok_hint_mentions_all_three_checks():
    hint = svc._classify_probe(200, "{}", None)["hint"]
    for word in ("地址", "鉴权", "模型"):
        assert word in hint


# ---------- URL 拼接 ----------
def test_probe_url_with_v1_suffix(monkeypatch):
    fake = type("C", (_FakeAsyncClient,), {"_resp": _FakeResp(200, "{}")})
    monkeypatch.setattr(svc.httpx, "AsyncClient", fake)
    r = asyncio.run(svc.probe_provider(_provider()))
    assert r["ok"] is True
    assert fake.last["url"] == "http://gateway.internal.example:4000/v1/chat/completions", fake.last
    # 端口不能被误切（曾因 [:-4] 把 ":4000" 切成 ":400"）
    assert ":4000/v1/chat/completions" in fake.last["url"]


def test_probe_url_without_v1_suffix(monkeypatch):
    fake = type("C", (_FakeAsyncClient,), {"_resp": _FakeResp(200, "{}")})
    monkeypatch.setattr(svc.httpx, "AsyncClient", fake)
    r = asyncio.run(svc.probe_provider(_provider(provider_url="http://gateway.internal.example:4000")))
    assert r["ok"] is True
    assert fake.last["url"] == "http://gateway.internal.example:4000/v1/chat/completions"


def test_probe_sends_bearer_and_minimal_payload(monkeypatch):
    fake = type("C", (_FakeAsyncClient,), {"_resp": _FakeResp(200, "{}")})
    monkeypatch.setattr(svc.httpx, "AsyncClient", fake)
    asyncio.run(svc.probe_provider(_provider()))
    assert fake.last["headers"]["Authorization"] == "Bearer sk-SECRET-SHOULD-NEVER-APPEAR"
    assert fake.last["json"]["max_tokens"] == 1
    assert fake.last["json"]["model"] == "chat"
    assert fake.last["json"]["stream"] is False


def test_probe_result_never_leaks_key(monkeypatch):
    fake = type("C", (_FakeAsyncClient,), {
        "_resp": _FakeResp(400, '{"error":"no_db_connection"}')})
    monkeypatch.setattr(svc.httpx, "AsyncClient", fake)
    r = asyncio.run(svc.probe_provider(_provider()))
    assert r["reason"] == "no_db_connection"
    assert "sk-SECRET" not in str(r)
    assert r["target"] == "http://gateway.internal.example:4000/v1"


def test_probe_no_target():
    r = asyncio.run(svc.probe_provider(_provider(provider_url="")))
    assert r["reason"] == "no_target" and r["ok"] is False
    assert r["target"] == ""


def test_probe_network_failure_classified(monkeypatch):
    class Boom(_FakeAsyncClient):
        async def post(self, *a, **kw):
            raise RuntimeError("All connection attempts failed")
    monkeypatch.setattr(svc.httpx, "AsyncClient", Boom)
    r = asyncio.run(svc.probe_provider(_provider()))
    assert r["reason"] == "unreachable" and r["status"] is None
    assert r["latency_ms"] is not None


# ---------- 投影幂等 ----------
def test_sync_runtime_config_is_idempotent(tmp_path, monkeypatch):
    """内容未变不刷新 mtime——否则 --reload 的 worker 重启会触发无限重载。"""
    monkeypatch.setattr(svc, "RUNTIME_CONFIG_PATH", tmp_path / "generated.yaml")
    monkeypatch.setenv("FORGE_LLM_KEY", "unit-test-key")
    r1 = asyncio.run(svc.sync_runtime_config())
    m1 = (tmp_path / "generated.yaml").stat().st_mtime_ns
    time.sleep(0.02)
    asyncio.run(svc.sync_runtime_config())
    m2 = (tmp_path / "generated.yaml").stat().st_mtime_ns
    assert m1 == m2
    assert r1["routes"] > 0
