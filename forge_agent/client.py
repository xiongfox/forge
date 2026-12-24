"""与服务端通信的四条通道（只走 HTTP，不碰数据库）。

```
GET  /api/agent/node/tasks?wait=N            拉任务（拉取即认领）
GET  /api/agent/node/tasks/{id}/snapshot     取执行快照
POST /api/agent/node/tasks/{id}/events       上报事件（成批）
POST /api/agent/node/tasks/{id}/result       提交结果（原子、幂等）
POST /api/agent/node/heartbeat               心跳 + 续租
```

刻意保持极薄：没有重试风暴、没有本地缓存、没有离线队列以外的状态。
「断了会怎样」的答案统一是——事件可以不追平（过程展示），结果必须落盘重传（数据）。
"""

import logging
from typing import Any, Dict, List, Optional

import httpx

logger = logging.getLogger(__name__)


class AgentHttpError(RuntimeError):
    """服务端返回非 2xx（带状态码与 detail，便于直接照着手改）。"""

    def __init__(self, status: int, detail: str, path: str):
        self.status = status
        self.detail = detail
        super().__init__(f"{path} → HTTP {status}: {detail}")


class AgentClient:
    def __init__(self, server: str, token: str, node_id: str, timeout: float = 120.0):
        self._base = server.rstrip("/")
        self._node_id = node_id
        self._client = httpx.AsyncClient(
            base_url=self._base,
            timeout=timeout,
            headers={"X-Forge-Node-Token": token, "Accept": "application/json"},
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self.aclose()

    # ---- 通用 ----
    @staticmethod
    def _detail(resp: httpx.Response) -> str:
        try:
            data = resp.json()
            if isinstance(data, dict):
                return str(data.get("detail") or data)
        except Exception:
            pass
        return (resp.text or "")[:300]

    def _raise(self, resp: httpx.Response, path: str):
        raise AgentHttpError(resp.status_code, self._detail(resp), path)

    async def _json(self, method: str, path: str, **kw) -> Optional[Dict[str, Any]]:
        resp = await self._client.request(method, path, **kw)
        if resp.status_code == 204:
            return None
        if resp.status_code >= 300:
            self._raise(resp, path)
        try:
            return resp.json()
        except Exception:
            return None

    # ---- 四条通道 ----
    async def heartbeat(self, capabilities: Dict[str, Any],
                        active_task_ids: Optional[List[str]] = None) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"capabilities": capabilities}
        if active_task_ids is not None:
            payload["active_task_ids"] = list(active_task_ids)
        out = await self._json("POST", "/api/agent/node/heartbeat", json=payload)
        return out or {"ok": True}

    async def cancel_ack(self, task_id: str) -> None:
        """回执「本地执行已终止」：服务端心跳不再下发该任务的取消信号。"""
        await self._json("POST", f"/api/agent/node/tasks/{task_id}/cancel-ack")

    async def claim(self, wait: int = 0) -> Optional[Dict[str, Any]]:
        """认领任务；没有就返回 None（服务端 204）。

        长轮询的 timeout 必须大于服务端等待窗口，否则连接会在服务端返回前被本地掐断，
        表现为「空转 + 偶发 ConnectTimeout」。
        """
        resp = await self._client.get("/api/agent/node/tasks", params={"wait": int(wait)},
                                      timeout=float(int(wait) + 30))
        if resp.status_code == 204:
            return None
        if resp.status_code >= 300:
            self._raise(resp, "/api/agent/node/tasks")
        return resp.json()

    async def snapshot(self, task_id: str) -> Dict[str, Any]:
        out = await self._json("GET", f"/api/agent/node/tasks/{task_id}/snapshot")
        if not out:
            raise AgentHttpError(500, "空快照", "snapshot")
        return out

    async def events(self, task_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        out = await self._json("POST", f"/api/agent/node/tasks/{task_id}/events", json=payload)
        return out or {}

    async def result(self, task_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        out = await self._json("POST", f"/api/agent/node/tasks/{task_id}/result", json=payload)
        return out or {}

    # ---- 节点自述能力（只用于界面提示，不参与门禁）----
    def capabilities(self, repos: Dict[str, str], extra: Dict[str, Any] = None) -> Dict[str, Any]:
        """探测本机可用的 CLI 执行器（与执行时 `is_installed()` 同源）。

        不能只扫 PATH 裸名：codebuddy / dsh 常装在 nvm 等非 PATH 位置，靠
        `config/executors.yaml` 的 `overrides.<id>.bin` 或 `FORGE_CLI_<ID>_BIN`
        指定才能用。裸名探测会把可用执行器误报成「未安装」，控制面按节点展示时
        就会得到一份错的能力清单。
        """
        try:
            from forge.cli_executors import EXECUTORS
            clis = [eid for eid, ex in EXECUTORS.items() if ex.is_installed()]
        except Exception as exc:
            # 节点独立部署、拿不到 forge 包时退回裸名探测：能力提示降级即可，
            # 不能让心跳因此失败。
            logger.warning("加载执行器注册表失败，capabilities 回落到 PATH 探测: %s", exc)
            import shutil
            clis = [name for name in ("claude", "codebuddy", "trae", "dsh")
                    if shutil.which(name)]
        return {
            "node_id": self._node_id,
            "cli": clis,
            "repo_ids": sorted(repos.keys()),
            **(extra or {}),
        }
