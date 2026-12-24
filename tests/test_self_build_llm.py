"""LLMClient.chat_with_tools：非流式工具调用的请求契约与响应归一化。"""

import json

import httpx
import pytest

from forge.llm_client import LLMClient, estimate_messages_tokens

LOCAL = """\
default_provider: demo
providers:
  demo:
    label: "Demo"
    category: lan
    type: openai
    provider_url: "http://127.0.0.1:9000/v1"
    api_key: ""
    default_model: chat
    timeout: 30
    models: [chat]
    model_aliases:
      chat: qwen3:14b
"""


class _Resp:
    def __init__(self, status_code, payload=None, text=None):
        self.status_code = status_code
        self._payload = payload
        self.text = text if text is not None else json.dumps(payload or {}, ensure_ascii=False)

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


class _FakeClient:
    def __init__(self, responses, captured):
        self.responses = list(responses)
        self.captured = captured

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, url, headers=None, json=None):
        self.captured.append({"url": url, "headers": headers or {}, "json": json or {}})
        return self.responses.pop(0)


def _client(tmp_path, extra=""):
    p = tmp_path / "providers.yaml"
    p.write_text(LOCAL + extra, encoding="utf-8")
    return LLMClient(providers_path=str(p))


def _patch_httpx(monkeypatch, responses, captured):
    monkeypatch.setattr(
        httpx, "AsyncClient",
        lambda *a, **kw: _FakeClient(responses, captured))


async def test_parses_tool_calls_reasoning_and_usage(tmp_path, monkeypatch):
    captured = []
    payload = {
        "choices": [{"finish_reason": "tool_calls", "message": {
            "content": "", "reasoning_content": "先写文件",
            "tool_calls": [{"id": "call_1", "type": "function", "function": {
                "name": "write_file",
                "arguments": json.dumps({"path": "./r/a.java", "content": "x"})}}],
        }}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
    }
    _patch_httpx(monkeypatch, [_Resp(200, payload)], captured)
    c = _client(tmp_path)
    tools = [{"type": "function", "function": {"name": "write_file", "parameters": {}}}]
    res = await c.chat_with_tools(
        messages=[{"role": "user", "content": "改码"}], provider="demo",
        model="chat", tools=tools)
    assert res["ok"] is True
    assert res["reasoning"] == "先写文件"
    assert res["tool_calls"] == [{
        "id": "call_1", "name": "write_file",
        "arguments": json.dumps({"path": "./r/a.java", "content": "x"})}]
    assert res["usage"]["total_tokens"] == 8
    sent = captured[0]
    assert sent["json"]["model"] == "demo/chat"          # 代理别名路由
    assert sent["json"]["stream"] is False
    assert sent["json"]["tools"] == tools
    assert sent["json"]["tool_choice"] == "auto"
    assert sent["url"].endswith("/chat/completions")


async def test_dict_arguments_are_normalized_to_json_string(tmp_path, monkeypatch):
    captured = []
    payload = {"choices": [{"message": {
        "content": None, "tool_calls": [{"function": {
            "name": "list_files", "arguments": {"path": "."}}}],
    }}]}
    _patch_httpx(monkeypatch, [_Resp(200, payload)], captured)
    c = _client(tmp_path)
    res = await c.chat_with_tools([{"role": "user", "content": "x"}], provider="demo")
    assert res["ok"] is True
    assert json.loads(res["tool_calls"][0]["arguments"]) == {"path": "."}
    assert res["content"] == ""


async def test_tools_unsupported_returns_actionable_error(tmp_path, monkeypatch):
    captured = []
    _patch_httpx(monkeypatch,
                 [_Resp(400, None, text='{"error": "model does not support tools"}')],
                 captured)
    c = _client(tmp_path)
    res = await c.chat_with_tools([{"role": "user", "content": "x"}],
                                  provider="demo", tools=[{"type": "function"}])
    assert res["ok"] is False
    assert res["fatal_reason"] == "upstream_error"
    assert "不支持工具调用" in res["error"]


async def test_context_limit_precheck_blocks_without_request(tmp_path, monkeypatch):
    captured = []
    _patch_httpx(monkeypatch, [], captured)
    c = _client(tmp_path, extra="    context_limit: 50\n")
    res = await c.chat_with_tools([{"role": "user", "content": "字" * 200}],
                                  provider="demo", tools=[{"type": "function"}])
    assert res["ok"] is False and res["fatal_reason"] == "ctx_exceeded"
    assert captured == []


async def test_truncated_response_is_rejected_by_prompt_tokens(tmp_path, monkeypatch):
    """估算漏网时靠上游真实值兜底：usage.prompt_tokens 达到 context_limit 视为被截断。"""
    captured = []
    payload = {"choices": [{"message": {"content": "看起来正常的输出"}}],
               "usage": {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110}}
    _patch_httpx(monkeypatch, [_Resp(200, payload)], captured)
    c = _client(tmp_path, extra="    context_limit: 100\n")
    res = await c.chat_with_tools([{"role": "user", "content": "短"}],
                                  provider="demo")
    assert res["ok"] is False and res["fatal_reason"] == "ctx_exceeded"
    assert "截断" in res["error"]
    # 未配置 context_limit 的供应商不做地基校验
    c2 = _client(tmp_path)
    res2 = await c2.chat_with_tools([{"role": "user", "content": "短"}], provider="demo")
    assert res2["ok"] is True


async def test_max_tokens_rejection_retries_smaller(tmp_path, monkeypatch):
    captured = []
    ok_payload = {"choices": [{"message": {"content": "ok"}}]}
    _patch_httpx(monkeypatch, [
        _Resp(400, None, text="max_tokens exceeds model maximum"),
        _Resp(200, ok_payload),
    ], captured)
    c = _client(tmp_path)
    res = await c.chat_with_tools([{"role": "user", "content": "x"}], provider="demo")
    assert res["ok"] is True and res["content"] == "ok"
    assert len(captured) == 2
    assert captured[0]["json"]["max_tokens"] > captured[1]["json"]["max_tokens"]


async def test_timeout_maps_to_fatal_timeout(tmp_path, monkeypatch):
    captured = []
    c = _client(tmp_path)

    class _TimeoutClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, *a, **kw):
            raise httpx.ReadTimeout("timed out")

    monkeypatch.setattr(httpx, "AsyncClient", _TimeoutClient)
    res = await c.chat_with_tools([{"role": "user", "content": "x"}], provider="demo")
    assert res["ok"] is False and res["fatal_reason"] == "timeout"
    assert "未响应" in res["error"]


async def test_think_false_is_forwarded_only_when_configured(tmp_path, monkeypatch):
    """providers 配置 think: false 时工具调用请求体必须带 think=false，未配置则不带。"""
    captured = []
    ok_payload = {"choices": [{"message": {"content": "ok"}}]}
    _patch_httpx(monkeypatch, [_Resp(200, ok_payload), _Resp(200, ok_payload)], captured)
    c = _client(tmp_path, extra="    think: false\n")
    await c.chat_with_tools([{"role": "user", "content": "x"}], provider="demo")
    assert captured[0]["json"]["think"] is False
    c2 = _client(tmp_path)          # 覆盖同一文件：未配置 think
    await c2.chat_with_tools([{"role": "user", "content": "x"}], provider="demo")
    assert "think" not in captured[1]["json"]


def test_estimate_messages_tokens_counts_tool_arguments():
    small = estimate_messages_tokens([{"role": "user", "content": "abc"}])
    big = estimate_messages_tokens([{"role": "user", "content": "中" * 100}])
    assert big > small
    with_tc = estimate_messages_tokens([{
        "role": "assistant", "content": "",
        "tool_calls": [{"function": {"arguments": "中" * 100}}]}])
    assert with_tc > 50
