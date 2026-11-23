"""本机执行节点自举（start.sh 调用）：登记节点 + 生成路径映射 + 落 ~/.forge/node.yaml。

为什么需要它：前端全量切到任务通道后，默认部署必须有一个节点在拉任务，否则
点「运行」只会把任务留在 pending。令牌只由登记接口返回一次，所以本脚本幂等：
已有可用配置就复用，绝不重新登记（重登会让旧配置的令牌失效）。

路径映射从控制面读绑定的 `local_path` 生成，**只写本机文件、不上行**（B4）。
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict

import httpx
import yaml


def _wait_health(client: httpx.Client, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    last = ""
    while time.monotonic() < deadline:
        try:
            r = client.get("/health", timeout=3)
            if r.status_code == 200:
                return
            last = f"HTTP {r.status_code}"
        except Exception as e:  # noqa: BLE001
            last = str(e)[:80]
        time.sleep(1)
    raise RuntimeError(f"后端在 {timeout:.0f}s 内未就绪（最后状态：{last}）")


def _login(client: httpx.Client, user: str, password: str) -> str:
    r = client.post("/api/auth/login", json={"username": user, "password": password}, timeout=10)
    if r.status_code != 200:
        raise RuntimeError(f"管理员登录失败 HTTP {r.status_code}（请检查 FORGE_ADMIN_USER/FORGE_ADMIN_PASSWORD）")
    token = str(r.json().get("token") or "")
    if not token:
        raise RuntimeError("登录响应里没有 token")
    return token


def _load_existing(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {}
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"节点配置解析失败 {path}：{e}")


def _node_alive(client: httpx.Client, headers: Dict[str, str], node_id: str) -> bool:
    """已有节点是否仍有效（令牌可能被吊销）。"""
    try:
        r = client.get("/api/agent/nodes", headers=headers, timeout=10)
        if r.status_code != 200:
            return False
        return any(str(n.get("node_id") or "") == node_id
                   for n in (r.json().get("nodes") or []))
    except Exception:  # noqa: BLE001
        return False


def _register(client: httpx.Client, headers: Dict[str, str], label: str) -> Dict[str, str]:
    r = client.post("/api/agent/nodes", headers=headers,
                    json={"label": label}, timeout=15)
    if r.status_code != 200:
        raise RuntimeError(f"登记节点失败 HTTP {r.status_code}：{r.text[:200]}")
    d = r.json()
    node_id, token = str(d.get("node_id") or ""), str(d.get("node_token") or "")
    if not node_id or not token:
        raise RuntimeError("登记响应缺少 node_id / node_token")
    return {"node_id": node_id, "token": token}


def _collect_repos(client: httpx.Client, headers: Dict[str, str]) -> Dict[str, str]:
    """把所有需求的代码库绑定整理成节点路径映射（完整 id 与裸 id 都写）。"""
    r = client.get("/api/requirements", headers=headers, timeout=15)
    if r.status_code != 200:
        raise RuntimeError(f"读取需求列表失败 HTTP {r.status_code}")
    data = r.json()
    reqs = data.get("requirements") or (data if isinstance(data, list) else [])
    repos: Dict[str, str] = {}
    for req in reqs:
        rid = req.get("id") or req.get("requirement_id")
        if not rid:
            continue
        try:
            cb = client.get(f"/api/requirements/{rid}/codebases", headers=headers, timeout=10)
            if cb.status_code != 200:
                continue
            for binding in (cb.json().get("codebases") or []):
                path = str(binding.get("local_path") or "").strip()
                bid = str(binding.get("id") or "").strip()
                if not path or not bid:
                    continue  # 路径为空的绑定不能映射：Path("") 会把源码当需求上下文
                repos[bid] = path
                bare = bid.split(":", 1)[-1]
                if bare:
                    repos[bare] = path
                if binding.get("name"):
                    repos[str(binding["name"])] = path
        except Exception as e:  # noqa: BLE001
            print(f"  ⚠ 读取需求 {rid} 的代码库绑定失败：{str(e)[:100]}", file=sys.stderr)
    return repos


def main() -> int:
    ap = argparse.ArgumentParser(description="登记并配置本机 forge-agent 执行节点")
    ap.add_argument("--server", default=os.environ.get("FORGE_SERVER", "http://127.0.0.1:8011"))
    ap.add_argument("--config", default=os.environ.get("FORGE_NODE_CONFIG"))
    ap.add_argument("--label", default=os.environ.get("FORGE_NODE_LABEL", "本机节点"))
    ap.add_argument("--wait", type=int, default=60)
    args = ap.parse_args()

    path = Path(args.config or (Path.home() / ".forge" / "node.yaml"))
    existing = _load_existing(path)
    with httpx.Client(base_url=args.server.rstrip("/"), trust_env=False) as client:
        _wait_health(client, args.wait)
        user = os.environ.get("FORGE_ADMIN_USER", "admin")
        password = os.environ.get("FORGE_ADMIN_PASSWORD", "admin123")
        token = _login(client, user, password)
        headers = {"Authorization": f"Bearer {token}"}

        node_id = str(existing.get("node_id") or "")
        node_token = str(existing.get("token") or "")
        if not (node_id and node_token and _node_alive(client, headers, node_id)):
            fresh = _register(client, headers, args.label)
            node_id, node_token = fresh["node_id"], fresh["token"]
            print(f"  ✅ 已登记执行节点 {node_id}（令牌只显示一次，已写入 {path}）")
        else:
            print(f"  ♻  复用已有执行节点 {node_id}")

        repos = _collect_repos(client, headers)

    cfg = {
        "node_id": node_id,
        "server": args.server.rstrip("/"),
        "token": node_token,
        "repos": repos,
        "poll_wait": int(existing.get("poll_wait") or 20),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False), encoding="utf-8")
    try:
        path.chmod(0o600)   # 令牌落盘必须只有本人可读
    except OSError:
        pass
    print(f"  ✅ 节点配置已写入 {path}（映射代码库 {len(repos) // max(1, 2)} 个）")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as e:  # noqa: BLE001
        print(f"❌ 节点自举失败：{e}", file=sys.stderr)
        raise SystemExit(1)
