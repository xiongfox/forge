"""LiteLLM 代理运行时配置同步 + 上游网关探测服务。

两块职责（都是无状态服务，不 import 编排层）：

1. ``sync_runtime_config()``：把 providers.yaml 重新投影到代理加载的
   ``.tmp/litellm_config.generated.yaml``。代理以 ``--reload`` 启动并监听该文件，
   文件一变即自动加载新 model_list —— 从而实现「改 LLM 配置无需手动重启代理」。
   投影逻辑复用 ``litellm_config_builder.write_runtime_config``（唯一事实来源），
   此处只负责确定输出路径、触发写入、返回结果，不复制路由生成规则。

2. ``probe_provider()``：对某个供应商的**上游网关**做轻量探测，供看板
   「LLM 配置」页手工判断上游是否就绪。探测目标 = 该供应商 ``provider_url``
   （真实上游地址），带其 api_key 打最小的 ``/v1/chat/completions``
   （``max_tokens=1``，用该供应商 default_model）——这才能同时验证「地址通 /
   鉴权有效 / 模型可推理」，比 /v1/models 可靠（不少自建网关未实现后者，会误报 404）。
   请求极小（约 1 token），把 HTTP 状态 / 延迟 / 归一化错误原因回报给前端，
   **任何情况下都不回显密钥**。

设计约束：
- 单一事实来源：路由/密钥仍只来自 providers.yaml，本模块不另存配置。
- 密钥治理：探测用 key 仅作为内存里的 Authorization 头发给配置里指定的上游，
  不落日志、不进返回值。
- 异步链路禁直调同步阻塞 IO：投影涉及写文件、探测涉及网络，均为 ``async``，
  同步部分用 ``asyncio.to_thread`` 包裹。
"""
from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any, Dict, Optional

import httpx

from .litellm_config_builder import write_runtime_config

# 与 run_litellm.py 里 runtime_cfg 的路径保持唯一（模块级常量，避免两处硬编码漂移）
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
RUNTIME_CONFIG_PATH = _PROJECT_ROOT / ".tmp" / "litellm_config.generated.yaml"

# 探测超时（秒）：只读 /v1/models，正常情况下毫秒级；给 8s 上限避免界面久等。
PROBE_TIMEOUT_SECONDS = 8.0


def _sync_runtime_config_sync(providers_path: Optional[Path] = None,
                              providers_view: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """同步版：重新投影生成配置。供 async 包装与测试直接调用。

    `providers_view` 是服务层 `provider_service.config_view()` 的无密钥视图，为正常
    投影源；不传时读种子 yaml，仅为启动兜底（独立进程 / 尚未落库时）。
    """
    res = write_runtime_config(
        RUNTIME_CONFIG_PATH,
        providers_path=providers_path,
        providers_view=providers_view,
        allow_client_side=False,  # 与 run_litellm.py 启动参数一致（F2 关闭请求级动态路由）
    )
    return {
        "path": str(RUNTIME_CONFIG_PATH),
        "routes": len(res.get("model_list", [])),
        "warnings": res.get("_warnings", []),
    }


async def sync_runtime_config(providers_path: Optional[Path] = None,
                              providers_view: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """改库后调用：重新生成代理加载的运行时配置。

    代理以 --reload 监听该文件，写入后会自动加载新路由；此函数只保证文件
    已是最新投影，不主动重启代理（重启由代理自身 watchdog 完成）。
    同步的写文件走 `asyncio.to_thread`，不阻塞事件循环（硬约束：异步链路禁直调同步 IO）。
    """
    return await asyncio.to_thread(_sync_runtime_config_sync, providers_path, providers_view)


def _classify_probe(status: Optional[int], text: str, err: Optional[str]) -> Dict[str, str]:
    """把探测结果归一化成 (reason, hint)，供前端稳定展示，不回显原文里的密钥。"""
    low = (text or "").lower()
    if err:
        elow = err.lower()
        if "timeout" in elow or "timed out" in elow:
            return {"reason": "timeout", "hint": "上游网关在探测超时内未响应，检查地址与网络连通性。"}
        return {"reason": "unreachable", "hint": "无法连接上游网关，检查 provider_url 是否正确、网关是否在运行。"}
    if status == 200:
        return {"reason": "ok", "hint": "上游网关就绪（地址、鉴权、模型推理均正常）。"}
    if "no_db_connection" in low or "no connected db" in low:
        # 本次真实故障的特征：上游 LiteLLM 鉴权层不认这把 key（换 key 未生效 / 密钥错误）。
        return {"reason": "no_db_connection",
                "hint": "上游网关返回 no_db_connection：通常是密钥无效或未生效，确认 LLM 配置里的 api_key 与上游一致并已保存。"}
    if status in (401, 403):
        return {"reason": "auth_error", "hint": "上游网关拒绝鉴权（401/403），检查 api_key 是否正确。"}
    if status == 404:
        return {"reason": "model_not_found",
                "hint": "上游返回 404：默认模型名可能不对，检查该供应商的 default_model 是否为上游真实模型名。"}
    if status is not None and status >= 500:
        return {"reason": "upstream_error", "hint": f"上游网关返回 {status}，服务可能异常，稍后重试或查看上游日志。"}
    return {"reason": "http_error", "hint": f"上游网关返回 HTTP {status}。"}


async def probe_provider(provider: Dict[str, Any]) -> Dict[str, Any]:
    """探测单个供应商的上游网关是否就绪。

    ``provider`` 为 LLMClient.get_provider() 返回的归一化 dict（含 provider_url /
    api_key / label）。返回统一结构：
      { ok, reason, hint, status, latency_ms, target }
    target 为脱敏后的上游根地址（不含密钥、不含查询串）。
    """
    label = provider.get("label") or provider.get("name") or "unknown"
    upstream = (provider.get("provider_url") or "").rstrip("/")
    result: Dict[str, Any] = {
        "ok": False, "reason": "no_target", "hint": "", "status": None,
        "latency_ms": None, "target": upstream or "", "label": str(label),
    }
    if not upstream:
        result["hint"] = "该供应商未配置 provider_url（真实上游地址），无法探测上游网关。"
        return result

    key = provider.get("api_key") or ""
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    model = provider.get("default_model") or "chat"
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": 1,
        "stream": False,
    }
    # provider_url 在不同供应商里可能是 "<host>" / "<host>/v1"，统一补齐到
    # "<...>/v1/chat/completions"，避免拼出 /v1/v1/chat/completions 误报 404。
    # 注意 "/v1" 是 3 个字符，切片用 -3（用 -4 会把 ":4000" 的末位也切掉）。
    base = upstream[:-3] if upstream.endswith("/v1") else upstream
    chat_url = base + "/v1/chat/completions"

    started = time.perf_counter()
    status: Optional[int] = None
    text = ""
    err: Optional[str] = None
    try:
        # 带 key 打最小 chat 请求：同时暴露地址不通 / 鉴权失败 / 模型不存在 /
        # 上游网关 DB 异常（no_db_connection）。比 /v1/models 可靠（自建网关常不实现后者）。
        async with httpx.AsyncClient(timeout=PROBE_TIMEOUT_SECONDS, trust_env=False) as client:
            resp = await client.post(chat_url, headers=headers, json=payload)
            status = resp.status_code
            text = resp.text[:500]  # 截断，避免大响应体；不会回显给前端原文
    except Exception as e:  # noqa: BLE001 - 探测需吞掉所有网络异常并归类
        err = str(e)
    finally:
        result["latency_ms"] = int((time.perf_counter() - started) * 1000)

    classified = _classify_probe(status, text, err)
    result["status"] = status
    result["reason"] = classified["reason"]
    result["hint"] = classified["hint"]
    result["ok"] = classified["reason"] == "ok"
    return result
