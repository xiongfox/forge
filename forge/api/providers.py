"""forge · providers API 路由（从 server.py 拆分，端点契约不变）"""
import os
import json
import re
import yaml
import asyncio
import uuid
import time
import hashlib
import logging
from pathlib import Path
from typing import Optional, List, Dict, Any
from datetime import datetime

from fastapi import (
    APIRouter, HTTPException, Query, UploadFile, File, Request, Response,
    Header, Depends, BackgroundTasks,
)
from fastapi.responses import StreamingResponse, FileResponse, JSONResponse
from pydantic import BaseModel, Field

from .state import orchestrator, state, db, run_manager
from .deps import (
    _require_requirement_access, _require_admin, _public_user, _norm_collaborators,
    _session_cache_get, _session_cache_set, _session_cache_invalidate,
)
from .. import auth as auth_mod
from ..stage_config import (
    LEDGER_RESEARCH_FORMAT_KEY, LEDGER_STAGE_ID, REFLECTION_GATE_KEY,
    RESEARCH_SECTIONS_KEY, ITERATION_KEY, REFLECTION_HISTORY_KEY, REFLECTION_STALE_KEY,
    REFLECTION_STALLED_KEY, FIX_MODE_KEY, CONFIRM_EXEMPTIONS_KEY, SECTION_FILL_KEY,
)
from ..code_review import REVIEW_STAGE_ID
from ..ledger import ledger_auto_ingest_allowed
from ..stage_orchestrator import UpstreamPendingError
from ..stage_store import StageStateStore, ForgeDB, record_id_to_str, _sys_suffix
from ..llm_client import LLMClient, DEFAULT_PROXY_URL
from ..proxy_runtime_service import sync_runtime_config, probe_provider
from .. import provider_service

logger = logging.getLogger(__name__)

router = APIRouter(tags=["providers"])

@router.get("/api/providers")
async def api_providers():
    """列出全部可用供应商与当前默认供应商（前端模型切换下拉用）。"""
    return orchestrator.llm.list_providers()




@router.get("/api/providers/{name}/models")
async def api_provider_models(name: str):
    """返回某供应商可用模型。ollama 会动态拉取本地已装模型。"""
    try:
        return await orchestrator.llm.list_models(name)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.post("/api/providers/{name}/probe")
async def api_provider_probe(name: str, request: Request = None):
    """手工探测某供应商的上游网关是否就绪（LLM 配置页「探测网关」按钮用）。

    只读探测：带该供应商 api_key 打其 provider_url 的 /v1/models，回报状态 / 延迟 /
    归一化原因。**不回显密钥**，不产生 token 费用，不触发推理。供用户判断上游网关
    是否可达、鉴权是否有效、是否返回 no_db_connection（密钥未生效的典型症状）。
    """
    _require_admin(request)
    try:
        p = orchestrator.llm.get_provider(name)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return await probe_provider(p)




@router.get("/api/providers/{name}")
async def api_provider_detail(name: str):
    """供应商配置详情（api_key 脱敏，供看板「维护地址和密钥」用）。"""
    try:
        p = orchestrator.llm.get_provider(name)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return {
        "name": name,
        "label": p.get("label"),
        "category": p.get("category"),
        "type": p.get("type"),
        "base_url": p.get("base_url"),        # 实际生效地址（provider_url 或 proxy_url）
        "proxy_url": p.get("proxy_url"),      # 代理地址（默认本地 LiteLLM 代理）
        "provider_url": p.get("provider_url"),
        "route": p.get("route"),
        "api_key_masked": LLMClient.mask_key(p.get("api_key") or ""),
        "default_model": p.get("default_model"),
        "models": list(p.get("models", [])),
        # 上下文预算：LLM 配置页编辑窗口大小 / 输出上限用；None = 未配置
        "context_limit": p.get("context_limit"),
        "max_tokens": p.get("max_tokens"),
        "max_output_tokens": p.get("max_output_tokens"),
    }




class ProviderUpdateReq(BaseModel):
    api_key: Optional[str] = None        # 空 / 缺省 = 保持现有密钥不变
    default_model: Optional[str] = None
    provider_url: Optional[str] = None   # 供应商真实地址（元数据 / 仅供代理路由参考）；空串 = 清空
    label: Optional[str] = None          # 展示名；非 None 即更新
    category: Optional[str] = None       # lan / cloud；非 None 即更新
    models: Optional[List[str]] = None   # 模型清单；非 None 即更新（空列表回落到默认模型）
    # 上下文预算：None = 不改；0 = 删除该字段（恢复「未配置 / 不预检」）；正数 = 设置
    context_limit: Optional[int] = Field(default=None, ge=0, le=10_000_000)
    max_tokens: Optional[int] = Field(default=None, ge=0, le=10_000_000)
    # 执行器后端（claude_cli）专用输出上限；自研路径用 max_tokens。claude_litellm 块里写的是这个字段。
    max_output_tokens: Optional[int] = Field(default=None, ge=0, le=10_000_000)




@router.put("/api/providers/{name}")
async def api_provider_update(name: str, req: ProviderUpdateReq, request: Request = None):
    """更新供应商：写 `providers` 表（事实源）→ 整体热替换内存 → 重新投影代理。

    api_key 只接受空串 / `${VAR}` 引用字面量（明文一律 400），真实值由服务端 `.env`
    注入；默认开放模式下节点仍各配各的 key，严格模式走服务端网关虚拟密钥。
    """
    _require_admin(request)
    try:
        await provider_service.update_provider(
            db, name,
            api_key=req.api_key, default_model=req.default_model,
            provider_url=req.provider_url, label=req.label, category=req.category,
            models=req.models, context_limit=req.context_limit, max_tokens=req.max_tokens,
            max_output_tokens=req.max_output_tokens,
        )
        orchestrator.llm.apply_providers(
            await provider_service.load_registry(db),
            await provider_service.default_provider(db),
        )
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    p = orchestrator.llm.get_provider(name)
    # 重新投影代理运行时配置：源是服务层的无密钥视图，不是 providers.yaml。
    # 代理以 --reload 监听生成的 YAML，自动加载新 key/路由。投影失败不吞——
    # 否则用户界面会误以为「已生效」。
    try:
        sync = await sync_runtime_config(providers_view=await provider_service.config_view(db))
    except Exception as e:  # noqa: BLE001
        logger.exception("重新投影 LiteLLM 运行时配置失败")
        raise HTTPException(status_code=500, detail=f"配置已保存，但同步到 LLM 代理失败: {e}")
    return {
        "ok": True, "name": name, "base_url": p.get("base_url"),
        "proxy_url": p.get("proxy_url"), "provider_url": p.get("provider_url"),
        "route": p.get("route"), "default_model": p.get("default_model"),
        "context_limit": p.get("context_limit"), "max_tokens": p.get("max_tokens"),
        "max_output_tokens": p.get("max_output_tokens"),
        "proxy_routes": sync["routes"],
    }




class ProviderAddReq(BaseModel):
    name: str                       # 内部名（字母/数字/下划线，不可与现有重复）
    label: Optional[str] = None     # 展示名，缺省用 name
    category: Optional[str] = "lan" # lan（局域网）/ cloud（云端）
    type: Optional[str] = "openai"  # 供应商类型（执行器 claude_cli 不走本页新增）
    provider_url: Optional[str] = None  # 供应商真实地址（元数据 / 仅供代理路由参考）
    api_key: Optional[str] = None       # 供应商密钥（可空，如本地 Ollama）
    default_model: str                  # 必填：该供应商默认模型名
    models: Optional[List[str]] = None  # 预置模型清单，缺省取 [default_model]
    context_limit: Optional[int] = Field(default=None, ge=1, le=10_000_000)  # 窗口大小；不填=不启用预检
    max_tokens: Optional[int] = Field(default=None, ge=1, le=10_000_000)     # 单次输出上限




@router.post("/api/providers")
async def api_provider_add(req: ProviderAddReq, request: Request = None):
    """新增供应商：写 `providers` 表 → 整体热替换 → 重新投影代理。

    执行器后端（claude_cli）不属于新增入口的范畴；api_key 只接受 `${VAR}` 引用。
    """
    _require_admin(request)
    try:
        await provider_service.add_provider(db, req.name, {
            "label": req.label, "category": req.category, "type": req.type,
            "provider_url": req.provider_url, "api_key": req.api_key,
            "default_model": req.default_model, "models": req.models,
            "context_limit": req.context_limit, "max_tokens": req.max_tokens,
        })
        orchestrator.llm.apply_providers(
            await provider_service.load_registry(db),
            await provider_service.default_provider(db),
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except KeyError as e:
        raise HTTPException(status_code=409, detail=str(e))
    try:
        sync = await sync_runtime_config(providers_view=await provider_service.config_view(db))
    except Exception as e:  # noqa: BLE001
        logger.exception("新增供应商后重新投影 LiteLLM 运行时配置失败")
        raise HTTPException(status_code=500, detail=f"供应商已保存，但同步到 LLM 代理失败: {e}")
    return {"ok": True, "name": req.name, "proxy_routes": sync["routes"]}




@router.delete("/api/providers/{name}")
async def api_provider_delete(name: str, request: Request = None):
    """删除供应商：从 `providers` 表删除 → 整体热替换 → 重新投影代理。

    默认供应商、被 sdlc.yaml / 阶段模板 / 自定义阶段引用的供应商一律拒绝删除。
    """
    _require_admin(request)
    try:
        res = await provider_service.delete_provider(db, name)
        orchestrator.llm.apply_providers(
            await provider_service.load_registry(db),
            await provider_service.default_provider(db),
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    try:
        sync = await sync_runtime_config(providers_view=await provider_service.config_view(db))
    except Exception as e:  # noqa: BLE001
        logger.exception("删除供应商后重新投影 LiteLLM 运行时配置失败")
        raise HTTPException(status_code=500, detail=f"供应商已删除，但同步到 LLM 代理失败: {e}")
    return {"ok": True, **res, "proxy_routes": sync["routes"]}


@router.post("/api/providers/export")
async def api_providers_export(request: Request = None):
    """把注册表写回 `config/providers.yaml`（显式运维动作）。

    该文件现在是**首启种子 + 导出产物**，不再是事实源；导出内容里 api_key 只有
    `${VAR}` 引用或空串，绝无明文。写盘幂等（内容相同不刷新 mtime）。
    """
    _require_admin(request)
    try:
        return await provider_service.write_seed_file(db)
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"导出种子文件失败: {e}")


# ============ LiteLLM 代理配置（litellm_config.yaml）============
