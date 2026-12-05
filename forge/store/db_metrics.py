"""效果度量基线的持久化（一次打基线，之后每次度量都给「基线以来」的增量）。

为什么要落库而不是写本地文件：控制面与执行面可以分开部署，文件基线只对写入它的
那一台机器可见，重启/换机后对比口径会静默消失。这里只存一个小 KV（scope → 快照），
不引入新凭据、不碰执行面。
"""

import hashlib
from typing import Any, Dict, Optional

from .common import select_one


class MetricsRepoMixin:
    """metric_baselines 表的读写；record id 只取 scope 的哈希，避免注入面。"""

    @staticmethod
    def _baseline_rid(scope: Optional[str]) -> str:
        key = scope or "all"
        digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]
        return f"metric_baselines:{digest}"

    async def get_metric_baseline(self, scope: Optional[str] = None) -> Optional[Dict[str, Any]]:
        await self.ensure_schema()
        result = await self._q(
            "SELECT * FROM $rid",
            {"rid": self._rid_obj(self._baseline_rid(scope))},
        )
        return select_one(result) or None

    async def set_metric_baseline(self, scope: Optional[str],
                                  payload: Dict[str, Any]) -> Dict[str, Any]:
        """覆盖写基线（重复打基线 = 重新计时，符合「从这一刻起对比」的直觉）。"""
        await self.ensure_schema()
        data = {"scope": scope or "all", **dict(payload or {})}
        await self._q(
            "UPSERT $rid CONTENT $data",
            {"rid": self._rid_obj(self._baseline_rid(scope)), "data": data},
        )
        return data

    async def delete_metric_baseline(self, scope: Optional[str] = None) -> bool:
        await self.ensure_schema()
        await self._q(
            "DELETE $rid",
            {"rid": self._rid_obj(self._baseline_rid(scope))},
        )
        return True
