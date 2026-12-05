"""阶段产出的媒体素材读取端点。

产出正文里写 `![描述](forge-media:<asset_id>)`，前端 `DocImage` 把前缀改写成
`/api/media/<asset_id>` 来取图。之所以单独占一个端点而不是内联 data URI：

- **正文体积**：一张 200KB 的图 base64 后 270KB，一篇带十几张图的产出会变成几 MB 的
  Markdown——SSE 每 chunk 一推、每次编辑一存，都是灾难。
- **缓存**：图片按内容寻址（id = sha256 前缀），内容永不变化，可以放心长缓存。

鉴权沿用全局中间件（与其它 `/api` 一致），这里不重复判断。
"""

import logging

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse

from .state import db
from ..media_service import MEDIA_ROOT, PROJECT_ROOT, REF_PREFIX

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/api/media/{asset_id}")
async def get_media_asset(asset_id: str, request: Request):
    """按素材 id 返回图片 / 动图二进制。

    404 分两种，但对外都是 404：素材记录不存在（id 写错 / 未抓取）、记录在但文件丢了
    （磁盘被清）。前端统一走「图片不可用」兜底，不需要区分。
    """
    try:
        rec = await db.get_media(asset_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="素材 id 非法")
    if not rec:
        raise HTTPException(status_code=404, detail="素材不存在")

    rel = rec.get("storage_path") or ""
    path = PROJECT_ROOT / rel if rel else None
    if not path or not path.is_file():
        logger.warning(f"素材文件缺失（asset={asset_id}, path={rel!r}）")
        raise HTTPException(status_code=404, detail="素材文件缺失")

    return FileResponse(
        path,
        media_type=rec.get("mime") or "application/octet-stream",
        headers={
            # 内容寻址 → 同一 id 的字节永不变化，可以放长缓存
            "Cache-Control": "private, max-age=86400",
            "X-Media-Kind": rec.get("kind") or "image",
        },
    )


@router.get("/api/requirements/{requirement_id}/media")
async def list_requirement_media(
    requirement_id: str,
    request: Request,
    limit: int = Query(60, ge=1, le=200),
):
    """某需求的素材池（含来源页与原图地址，供界面标注出处）。"""
    rows = await db.list_media(requirement_id, limit=limit)
    return {
        "items": [
            {
                "asset_id": r.get("asset_id"),
                "ref": f"{REF_PREFIX}{r.get('asset_id')}",
                "url": f"/api/media/{r.get('asset_id')}",
                "kind": r.get("kind"),
                "mime": r.get("mime"),
                "width": r.get("width"),
                "height": r.get("height"),
                "bytes": r.get("bytes"),
                "title": r.get("title"),
                # 来源必须对外可见：素材来自公域，读者要能回溯到原始页面
                "source_url": r.get("source_url"),
                "page_url": r.get("page_url"),
                "query": r.get("query"),
                "stage_id": r.get("stage_id"),
                "created_at": r.get("created_at"),
                "file_ok": (PROJECT_ROOT / (r.get("storage_path") or "")).is_file()
                if r.get("storage_path") else False,
            }
            for r in rows
        ],
        "total": len(rows),
        "media_root": str(MEDIA_ROOT),
    }
