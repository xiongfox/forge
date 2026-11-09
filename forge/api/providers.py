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
from pydantic import BaseModel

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
from ..stage_ledger import ledger_auto_ingest_allowed
from ..stage_orchestrator import UpstreamPendingError
from ..stage_store import StageStateStore, ForgeDB, record_id_to_str, _sys_suffix
from ..llm_client import LLMClient, DEFAULT_PROXY_URL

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
    }




class ProviderUpdateReq(BaseModel):
    api_key: Optional[str] = None        # 空 / 缺省 = 保持现有密钥不变
    default_model: Optional[str] = None
    provider_url: Optional[str] = None   # 供应商真实地址（元数据 / 仅供代理路由参考）；空串 = 清空
    label: Optional[str] = None          # 展示名；非 None 即更新
    category: Optional[str] = None       # lan / cloud；非 None 即更新
    models: Optional[List[str]] = None   # 模型清单；非 None 即更新（空列表回落到默认模型）




@router.put("/api/providers/{name}")
async def api_provider_update(name: str, req: ProviderUpdateReq, request: Request = None):
    """更新供应商密钥 / 默认模型 / 供应商地址 / 展示名 / 类型 / 模型清单，写回 providers.yaml 并热生效。

    代理地址不在供应商页配置（全局网关，默认 http://127.0.0.1:4000/v1，由 litellm_config.yaml
    维护）；实际请求统一发到该代理，由代理按 litellm_config.yaml 路由。
    """
    _require_admin(request)
    try:
        p = orchestrator.llm.update_provider(
            name, api_key=req.api_key, default_model=req.default_model,
            provider_url=req.provider_url, label=req.label, category=req.category,
            models=req.models,
        )
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return {
        "ok": True, "name": name, "base_url": p.get("base_url"),
        "proxy_url": p.get("proxy_url"), "provider_url": p.get("provider_url"),
        "route": p.get("route"), "default_model": p.get("default_model"),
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




@router.post("/api/providers")
async def api_provider_add(req: ProviderAddReq, request: Request = None):
    """新增供应商，写回 providers.yaml 并热生效。

    执行器后端（claude_cli）不属于供应商，不走本接口；代理路由仍由 litellm_config.yaml 维护。
    """
    _require_admin(request)
    try:
        orchestrator.llm.add_provider(req.name, {
            "label": req.label, "category": req.category, "type": req.type,
            "provider_url": req.provider_url, "api_key": req.api_key,
            "default_model": req.default_model, "models": req.models,
        })
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except KeyError as e:
        raise HTTPException(status_code=409, detail=str(e))
    return {"ok": True, "name": req.name}




@router.delete("/api/providers/{name}")
async def api_provider_delete(name: str, request: Request = None):
    """删除供应商（不允许删当前默认供应商，至少保留一个），写回 providers.yaml 并热生效。"""
    _require_admin(request)
    try:
        res = orchestrator.llm.delete_provider(name)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return {"ok": True, **res}


# ============ LiteLLM 代理配置（litellm_config.yaml）============
