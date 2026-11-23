#!/usr/bin/env python3
"""服务端网关虚拟密钥管理（签发 / 轮换 / 列表）。

严格模式下（FORGE_PROXY_MASTER_KEY 非空），节点不再各配上游 key，而是拿一把由
服务端网关签发的**虚拟密钥**注入 `FORGE_PROXY_API_KEY`。本脚本是最小可用的签发
入口：直接调 LiteLLM 代理的 key 管理 API，不落任何密钥字面量到代码或配置里。

master_key 只从环境变量 `FORGE_PROXY_MASTER_KEY` 读取（与 run_litellm.py 同一个
开关），不会写进本脚本、日志或仓库；虚拟密钥默认只打印到 stdout，请用 `--out-file`
写到权限 600 的文件并由部署系统分发，不要贴到聊天 / issue / 日志。

用法（先 export FORGE_PROXY_MASTER_KEY=...）：
  python scripts/manage_proxy_keys.py issue --alias node-01 --models ollama/chat,vllm/chat
  python scripts/manage_proxy_keys.py rotate --old-key sk-xxx --alias node-01 --models ollama/chat
  python scripts/manage_proxy_keys.py list
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import List

import httpx

DEFAULT_BASE_URL = "http://127.0.0.1:4000"
MASTER_KEY_ENV = "FORGE_PROXY_MASTER_KEY"


def _headers() -> dict:
    master = os.environ.get(MASTER_KEY_ENV, "").strip()
    if not master:
        raise SystemExit(
            f"未设置 {MASTER_KEY_ENV}：严格模式未开启或未提供网关管理员密钥。\n"
            f"  export {MASTER_KEY_ENV}='你的 master_key' 后重试。")
    return {"Authorization": f"Bearer {master}", "Content-Type": "application/json"}


def _request(method: str, path: str, base_url: str, **kwargs):
    url = base_url.rstrip("/") + path
    try:
        with httpx.Client(timeout=10.0, trust_env=False) as client:
            resp = client.request(method, url, headers=_headers(), **kwargs)
    except httpx.HTTPError as e:
        raise SystemExit(f"网关请求失败（{url}）: {e}")
    if resp.status_code >= 400:
        raise SystemExit(f"网关返回 {resp.status_code}: {resp.text[:300]}")
    try:
        return resp.json()
    except ValueError:
        raise SystemExit(f"网关返回非 JSON: {resp.text[:300]}")


def _models(raw: str) -> List[str]:
    return [m.strip() for m in (raw or "").split(",") if m.strip()]


def issue(args) -> None:
    """签发一把新虚拟密钥。"""
    body = {
        "models": _models(args.models),
        "aliases": {args.alias: args.alias} if args.alias else {},
    }
    data = _request("POST", "/key/generate", args.base_url, json=body)
    key = str(data.get("key") or "")
    if not key:
        raise SystemExit(f"网关未返回 key: {data}")
    _emit(key, args.out_file, args.alias)


def rotate(args) -> None:
    """先吊销旧密钥，再签发一把新的（最小可用的轮换语义）。"""
    if args.old_key:
        try:
            _request("POST", "/key/delete", args.base_url,
                     json={"key": args.old_key.strip()})
        except SystemExit as e:
            # 旧 key 可能已失效 / 已被人删掉：轮换仍应继续签发新 key
            print(f"[warn] 吊销旧密钥失败（继续签发新 key）: {e}", file=sys.stderr)
    body = {
        "models": _models(args.models),
        "aliases": {args.alias: args.alias} if args.alias else {},
    }
    data = _request("POST", "/key/generate", args.base_url, json=body)
    key = str(data.get("key") or "")
    if not key:
        raise SystemExit(f"网关未返回 key: {data}")
    _emit(key, args.out_file, args.alias)


def list_keys(args) -> None:
    data = _request("GET", "/key/list", args.base_url)
    keys = data.get("keys") or []
    print(f"网关虚拟密钥 {len(keys)} 把（仅展示标识，不展示密钥明文）：")
    for item in keys:
        if isinstance(item, dict):
            print("  -", item.get("key_alias") or item.get("alias") or "(无别名)",
                  "models=", item.get("models") or [])
        else:
            print("  -", str(item)[:80])


def _emit(key: str, out_file: str = None, alias: str = None) -> None:
    if out_file:
        p = Path(out_file)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(key + "\n", encoding="utf-8")
        os.chmod(p, 0o600)
        print(f"已签发虚拟密钥（alias={alias or '-'}）写入 {p}（权限 600）。")
    else:
        # 只在 stdout 打印一次；调用方负责别把它重定向到日志
        print(key)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base-url", default=os.environ.get("FORGE_PROXY_URL", DEFAULT_BASE_URL),
                        help=f"LiteLLM 代理根地址（默认 {DEFAULT_BASE_URL}）")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_issue = sub.add_parser("issue", help="签发新虚拟密钥")
    p_issue.add_argument("--alias", default="", help="密钥别名（建议写节点标识）")
    p_issue.add_argument("--models", default="", help="允许的模型别名，逗号分隔")
    p_issue.add_argument("--out-file", default="", help="写入文件（权限 600），否则打印到 stdout")
    p_issue.set_defaults(func=issue)

    p_rotate = sub.add_parser("rotate", help="吊销旧密钥并签发新密钥")
    p_rotate.add_argument("--old-key", default="", help="待吊销的旧密钥（可留空）")
    p_rotate.add_argument("--alias", default="", help="密钥别名")
    p_rotate.add_argument("--models", default="", help="允许的模型别名，逗号分隔")
    p_rotate.add_argument("--out-file", default="", help="写入文件（权限 600）")
    p_rotate.set_defaults(func=rotate)

    p_list = sub.add_parser("list", help="列出网关虚拟密钥（不含明文）")
    p_list.set_defaults(func=list_keys)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
