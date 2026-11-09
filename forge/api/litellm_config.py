"""forge · litellm_config API 路由（从 server.py 拆分，端点契约不变）"""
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

router = APIRouter(tags=["litellm_config"])

class LiteLLMConfigUpdateReq(BaseModel):
    raw: Optional[str] = None                 # 原始 YAML 模式：整段文本写回（优先）
    model_list: Optional[list] = None         # 结构化模式：展平后的模型路由条目
    general_settings: Optional[dict] = None   # 结构化模式：通用设置字典




@router.get("/api/litellm-config")
async def api_litellm_config():
    """读取 LiteLLM 代理配置（litellm_config.yaml）：模型路由表 model_list + 通用设置。"""
    try:
        return orchestrator.llm.read_litellm_config()
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))




@router.put("/api/litellm-config")
async def api_litellm_config_update(req: LiteLLMConfigUpdateReq, request: Request = None):
    """更新 litellm_config.yaml（高级 API；看板页面已不提供保存入口）。

    路由改为「请求级动态」后无需人工维护 model_list；本接口保留给脚本 / 排障场景：
      - raw 模式：整段原始 YAML 写回（注释/格式调用方掌控）
      - 结构化模式：model_list / general_settings（密钥按 model_name 从磁盘保留）
    保存后 LiteLLM 代理需重启（python run_litellm.py）才能加载新路由。
    """
    _require_admin(request)
    try:
        payload = req.model_dump(exclude_unset=True)
        if not payload:
            raise HTTPException(status_code=400, detail="空请求：未提供任何字段")
        return orchestrator.llm.write_litellm_config(payload)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))




@router.get("/api/litellm-status")
async def api_litellm_status():
    """LiteLLM 代理运行状态（供看板「LLM 供应商」Tab 只读展示）。

    返回：代理地址、在线与否（探测 /health/liveliness，免鉴权）、代理当前可用模型数
    （/v1/models，用默认供应商密钥=代理 master key）、静态别名路由数
    （litellm_config.yaml 的 model_list，仅服务执行器路径 / 回落）。
    """
    import urllib.request
    from ..llm_client import DEFAULT_PROXY_URL

    base = DEFAULT_PROXY_URL.rstrip("/")                       # .../v1
    root = base[:-3] if base.endswith("/v1") else base         # 健康检查在代理根路径，不带 /v1
    status = {
        "proxy_url": DEFAULT_PROXY_URL,
        "online": False,
        "models_count": 0,
        "static_routes": 0,
        "error": "",
    }
    # 静态别名路由数（读 yaml，不探测网络）
    try:
        cfg = orchestrator.llm.read_litellm_config()
        status["static_routes"] = len(cfg.get("model_list", []))
    except Exception as e:
        status["error"] = f"读取 litellm_config.yaml 失败: {e}"
    # 在线探测：/health/liveliness 免鉴权、稳定返回 200，作为「在线」判据
    # （不依赖任何供应商密钥，默认供应商换成云端 key 也不会误报离线）
    try:
        with urllib.request.urlopen(root + "/health/liveliness", timeout=5) as r:
            if 200 <= r.status < 300:
                status["online"] = True
    except Exception as e:
        status["online"] = False
        if not status["error"]:
            status["error"] = f"代理未响应: {e}"
    # 可用模型数：用默认供应商密钥（= 代理 master key）访问 /v1/models；
    # 若默认供应商不是网关密钥导致鉴权失败，则回退到静态路由数，不影响「在线」判定。
    if status["online"]:
        try:
            p = orchestrator.llm.get_provider(None)
            key = p.get("api_key") or ""
            req = urllib.request.Request(
                base + "/models",
                headers={"Authorization": f"Bearer {key}"} if key else {},
            )
            with urllib.request.urlopen(req, timeout=5) as r:
                data = json.load(r)
                status["models_count"] = len(data.get("data", []))
        except Exception:
            status["models_count"] = status["static_routes"]
    return status




@router.get("/api/config")
async def api_config():
    """返回当前全局配置（默认供应商等）。"""
    return {
        "default_provider": orchestrator.default_provider,
        "providers": [p["name"] for p in orchestrator.llm.list_providers()["providers"]],
    }


# ============ 用户与认证 ============
