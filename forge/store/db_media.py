"""媒体素材（`media_assets`）：公域抓取的图片 / 动图元数据。

## 为什么元数据入库、二进制落盘

产出正文用 `forge-media:<asset_id>` 引用素材，这个引用必须长期可解析——元数据要跟需求
一起走（换机器、换会话都还在），所以进库。二进制不进库有两个硬理由：

1. **查询成本**：SurrealDB 没有字段级惰性加载，`SELECT *` 会把字节一起取回来。图片挂进
   `stage_states` 之类的热表会把每次阶段查询都拖成 MB 级。
2. **版本链语义**：产出走「只 append、指针才移动」的版本链，图片是素材不是产出，不需要
   版本化，落盘即可。

二进制按内容寻址：`data/media/<sha256[:2]>/<sha256>.<ext>`。

## 为什么 asset_id 就是 sha256 前缀

同一张图常被不同图床、不同 query 重复抓到。按内容寻址让「同一张图 = 同一个 id」，天然
幂等去重，正文引用也不会因为重抓而变化。前缀取 16 位（64 bit），单需求素材量级（几十张）
下碰撞可忽略；真撞了 `save_media` 会按完整 sha256 再核一次并向调用方回报「已存在」。
"""

import logging
from typing import Any, Dict, List, Optional

from .common import norm_mid, parse_records, select_one

logger = logging.getLogger(__name__)

# 写入口可变字段闭集：asset_id 由内容哈希决定，其余字段由抓取侧填好
MEDIA_FIELDS = (
    "asset_id", "requirement_id", "stage_id", "kind", "mime",
    "width", "height", "bytes", "sha256", "storage_path",
    "title", "source_url", "page_url", "query", "created_at",
)

# 允许的素材形态：image = 静态图，animated = 动图（GIF / 动画 WebP）
MEDIA_KINDS = ("image", "animated")


class MediaRepoMixin:
    """媒体素材元数据的持久化。"""

    # ------------------------------------------------------------------
    # 读写
    # ------------------------------------------------------------------
    @staticmethod
    def media_rid(asset_id) -> str:
        """asset_id → `media_assets:<id>`（先过白名单，拒绝一切 SurrealQL 元字符）。"""
        s = str(asset_id or "").strip()
        if not s or not all(c.isalnum() or c in "-_" for c in s) or len(s) > 64:
            raise ValueError(f"非法的素材 id: {asset_id!r}（仅允许字母数字-_，≤64 字符）")
        return f"media_assets:{s}"

    async def get_media(self, asset_id) -> Optional[dict]:
        rid = self.media_rid(asset_id)
        res = await self._q("SELECT * FROM $rid",
                            {"rid": self._rid_obj(rid)})
        return select_one(res)

    async def list_media(self, requirement_id, limit: int = 100) -> List[dict]:
        """某需求的素材池（新→旧）。素材按需求共享：跨阶段复用同一批图，不重复抓。"""
        res = await self._q(
            "SELECT * FROM media_assets WHERE requirement_id = $rid "
            "ORDER BY created_at DESC LIMIT $n",
            {"rid": norm_mid(requirement_id), "n": max(1, int(limit))},
        )
        return parse_records(res)

    async def save_media(self, rec: Dict[str, Any]) -> dict:
        """写入一条素材。同 sha256 已存在时**不覆盖**（返回库里那条，附 `_existing=True`）。

        不覆盖的理由：素材一旦被正文引用，其 id / 来源 / 尺寸就是既成事实。重抓同一张图
        只可能来自另一个 query，覆盖只会让「这张图当时从哪来」变得不可考。
        """
        data = {k: v for k, v in (rec or {}).items() if k in MEDIA_FIELDS}
        asset_id = data.get("asset_id")
        rid = self.media_rid(asset_id)
        data["requirement_id"] = norm_mid(data.get("requirement_id") or "")

        existing = await self.get_media(asset_id)
        if existing and existing.get("sha256") == data.get("sha256"):
            return {**existing, "_existing": True}

        await self._q("UPSERT $rid CONTENT $data",
                      {"rid": self._rid_obj(rid), "data": data})
        return {**data, "id": rid}

    async def count_media(self, requirement_id) -> int:
        return len(await self.list_media(requirement_id, limit=1000))
