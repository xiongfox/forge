"""CodeFactsMixin：代码事实清单在编排器上的入口（薄转发，实现全在 `service.py`）。

依赖（state / config / 绑定 / 台账条目 / 写锁）在装配时注入，与 `_gate_service()` 同一
形态：**现取不缓存**——测试会替换 `state` 与台账回调，缓存住服务会让替换失效。
"""

import asyncio
import logging
from typing import Any, Dict, List, Optional

from ..stage_context import StageContextMixin
from .service import CodeFactsService

logger = logging.getLogger(__name__)


class CodeFactsMixin(StageContextMixin):
    """需求级代码事实清单：物化 / 投影 / 人工 pin。"""

    def _facts_service(self) -> CodeFactsService:
        return CodeFactsService(
            state=getattr(self, "state", None),
            config=getattr(self, "_config_service", None) and self._config_service(),
            bindings=getattr(self, "ledger_bindings", None),
            ledger_entries=getattr(self, "get_ledger_entries", None),
            lock=self._facts_lock,
            mark_stale=getattr(self, "mark_systems_stale", None),
        )

    def _facts_lock(self, requirement_id: str) -> asyncio.Lock:
        """需求级写锁（与台账锁分开）：清单刷新与 pin 都是「读-改-写」共享产物。

        不复用 `ctx.ledger_locks`：台账入账里夹着文档重渲染与 stale 传导，锁持有时间
        长；清单刷新只碰自己的槽。共用一把锁会让「调研确认 → 入账」顺带把「投影渲染」
        排在后面，白白串行。
        """
        locks = self.ctx.facts_locks
        key = str(requirement_id)
        lock = locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            locks[key] = lock
        return lock

    # ---------------- 物化 ----------------
    async def derive_code_facts(self, requirement_id: str, force: bool = False,
                                scope: Optional[List[str]] = None) -> Dict[str, Any]:
        return await self._facts_service().derive(requirement_id, force=force, scope=scope)

    async def get_code_facts_state(self, requirement_id: str) -> Dict[str, Any]:
        return await self._facts_service().get_state(requirement_id)

    async def get_code_facts(self, requirement_id: str,
                             codebase_id: str = None) -> List[Dict[str, Any]]:
        return await self._facts_service().facts(requirement_id, codebase_id=codebase_id)

    async def code_facts_signature(self, requirement_id: str) -> str:
        return await self._facts_service().signature(requirement_id)

    # ---------------- 投影 ----------------
    async def render_code_facts(self, requirement_id: str, codebase_id: str = None,
                                stage_id: str = "",
                                stage: Dict[str, Any] = None,
                                repo_budget: int = None) -> str:
        """`{code_facts}` 占位符的实际渲染值（模式 off / 无清单 → 空串）。"""
        return await self._facts_service().projection(
            requirement_id, codebase_id=codebase_id, stage_id=stage_id,
            stage=stage, repo_budget=repo_budget)

    # ---------------- 引用判定（确认门） ----------------
    async def check_doc_references(self, requirement_id: str, stage_id: str = "",
                                   codebase_id: str = None, content: str = "",
                                   stage: Dict[str, Any] = None) -> Dict[str, Any]:
        """产出正文的代码引用三态判定（`{"checked": false}` = 不判，门禁照常放行）。"""
        return await self._facts_service().verify_doc_refs(
            requirement_id, stage_id=stage_id, codebase_id=codebase_id,
            content=content, stage=stage)

    # ---------------- 构建合入（增量同步） ----------------
    async def absorb_build_changes(self, requirement_id: str, codebase_id: str = None,
                                   changes: Dict[str, Any] = None) -> Dict[str, Any]:
        """把本次构建真实改动的文件同步进清单（新增升格、删除触发失效传导）。"""
        return await self._facts_service().absorb_build_changes(
            requirement_id, codebase_id, changes)

    # ---------------- 构建前：设计上下文清单核对 ----------------
    async def check_build_context_files(self, requirement_id: str, design_text: str = "",
                                        codebase_id: str = None, stage_id: str = "",
                                        stage: Dict[str, Any] = None) -> Dict[str, Any]:
        """返回 `{checked, gone, text}`；`text` 为空即「无话可说」，不注入任何段落。"""
        return await self._facts_service().build_context_check(
            requirement_id, design_text=design_text, codebase_id=codebase_id,
            stage_id=stage_id, stage=stage)

    # ---------------- 人工 pin ----------------
    async def pin_code_fact(self, requirement_id: str, fact_id: str,
                            note: str = "") -> Dict[str, Any]:
        return await self._facts_service().pin(requirement_id, fact_id, note=note)

    async def unpin_code_fact(self, requirement_id: str,
                              fact_id: str) -> Dict[str, Any]:
        return await self._facts_service().unpin(requirement_id, fact_id)


__all__ = ["CodeFactsMixin"]
