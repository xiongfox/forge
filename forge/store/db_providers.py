"""供应商注册表（`providers`）与配套设置（`provider_settings`）。

## 为什么要入库

`config/providers.yaml` 曾是路由事实源，但它是**磁盘文件**：服务端进程改的是自己那份，
执行节点读的是它那份——配置分叉且**不报错**。§18 已把「别名 / 模型清单 / 预算参数」
做成随快照下发的元数据，节点不再读本机的模型字段；本轮把服务端侧的事实源也搬进库，
`providers.yaml` 降为「首启种子 + 导出产物」（与 `agents.yaml` / `roles` 同款）。

## api_key 存储策略

`api_key` 可以原样存明文（LLM 配置页直接粘贴即可生效），也兼容 `${VAR}` 引用
（由 `forge/env_expand.py` 在服务端运行时插值，适合部署侧 secret 注入）。
读取接口只回脱敏值；明文与引用都不做落库拦截（2026-12-22 起放宽），唯一校验是
不能包含换行符（避免 YAML 导出 / 单行展示被破坏）。

## 为什么 default_provider 单独一张表

它是「裸别名（chat 等）归哪一家」的全局开关，不属于任何单个供应商记录。
塞进某条 provider 记录会让它随那条记录被改 / 被删，故单独存
`provider_settings:default_provider`。
"""

import re
from typing import Any, Dict, List, Optional

from .common import parse_records, select_one

# 可变字段闭集：写入口只接受这些键，避免把 id / 服务端派生的 base_url / route 写坏。
# base_url / proxy_url / route 是「本机怎么找到网关」的部署级派生物，刻意不入库
# （§18 也不下发）：由 llm_client.normalize_provider 在服务端内存里算出。
PROVIDER_FIELDS = (
    "name", "label", "category", "type", "litellm_provider",
    "provider_url", "default_model", "small_fast_model",
    "model_aliases", "models",
    "max_tokens", "timeout", "context_limit", "max_output_tokens",
    "proxy_num_retries", "think", "api_key",
    "created_at", "updated_at", "updated_by",
)

# 供应商内部名会拼进 record id：字母数字下划线，≤64 字符（与 llm_client.add_provider 一致）。
_PROVIDER_NAME_RE = re.compile(r"^[A-Za-z0-9_]{1,64}$")

# api_key：原样存明文或 `${VAR}` 引用；只拦换行符（防破坏单行导出 / 展示）。


class ProvidersRepoMixin:
    """供应商注册表与配套设置的持久化。"""

    @staticmethod
    def provider_rid(name) -> str:
        s = str(name or "").strip()
        if not _PROVIDER_NAME_RE.match(s):
            raise ValueError(
                f"非法的供应商名: {name!r}（仅允许字母/数字/下划线，≤64 字符）")
        return f"providers:{s}"

    @staticmethod
    def setting_rid(key) -> str:
        s = str(key or "").strip()
        if not re.match(r"^[a-z][a-z0-9_]{0,63}$", s):
            raise ValueError(f"非法的设置键: {key!r}")
        return f"provider_settings:{s}"

    async def list_providers(self) -> List[dict]:
        """全部供应商（按 name 排序，保证管理端列表与导出稳定）。"""
        res = await self._q("SELECT * FROM providers ORDER BY name ASC")
        return parse_records(res)

    async def get_provider(self, name) -> Optional[dict]:
        res = await self._q("SELECT * FROM $rid",
                            {"rid": self._rid_obj(self.provider_rid(name))})
        return select_one(res)

    async def save_provider(self, name, data: Dict[str, Any]) -> dict:
        """整体覆盖写一个供应商。

        UPSERT 一句话完成新建与更新（避免「先查再决定 CREATE/UPDATE」之间的竞态）。
        字段走闭集白名单；`api_key` 允许明文或 `${VAR}` 引用，仅拒绝换行符。
        """
        rid = self.provider_rid(name)
        patch = {k: v for k, v in (data or {}).items() if k in PROVIDER_FIELDS}
        key = patch.get("api_key", "")
        if key is not None and ("\n" in str(key) or "\r" in str(key)):
            raise ValueError("api_key 不能包含换行符")
        if "api_key" in patch and patch["api_key"] is None:
            patch["api_key"] = ""
        patch["name"] = rid.split(":", 1)[1]
        await self._q("UPSERT $rid CONTENT $data",
                      {"rid": self._rid_obj(rid), "data": patch})
        return {**patch, "id": rid}

    async def delete_provider(self, name) -> bool:
        """删除供应商。引用拦截在 `provider_service.delete_provider`，不在这里。"""
        rid = self.provider_rid(name)
        if not await self.get_provider(name):
            return False
        await self._q("DELETE $rid", {"rid": self._rid_obj(rid)})
        return True

    async def count_providers(self) -> int:
        """供应商数量（判断「是否需要从种子文件播种」）。

        不依赖 count() 聚合语法：全表就个位数，取回来数长度更省事。
        """
        return len(await self.list_providers())

    async def get_provider_setting(self, key) -> Optional[str]:
        res = await self._q("SELECT * FROM $rid",
                            {"rid": self._rid_obj(self.setting_rid(key))})
        row = select_one(res)
        return row.get("value") if row else None

    async def set_provider_setting(self, key, value) -> None:
        rid = self.setting_rid(key)
        await self._q("UPSERT $rid CONTENT $data", {
            "rid": self._rid_obj(rid),
            "data": {"key": str(key), "value": value},
        })
