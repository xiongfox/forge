"""
forge 启动入口

运行方式（建议使用 forge 自有虚拟环境 .venv，或任一具备
fastapi / uvicorn / surrealdb / httpx / pyyaml 的 Python 环境）：
    cd <forge 目录>
    source .venv/bin/activate
    python run_forge.py
    python run_forge.py --role=control     # 只作控制面，执行类端点返回 501

环境变量（可选）：
    FORGE_PORT      forge 后端端口（默认 8011）
    SURREALDB_URL   SurrealDB 连接地址（默认 ws://127.0.0.1:8001/rpc）
    FORGE_LLM_PROVIDER  全局默认 LLM 供应商（默认取 providers.yaml）
    FORGE_ROLE      部署角色：standalone（默认）/ control（见 forge/plane.py）
"""

import os
import sys
from pathlib import Path

# 把 forge 工程根加入 path，使 `forge.server` 可导入
ROOT = Path(__file__).parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _load_dotenv_if_absent(path: Path = ROOT / ".env") -> None:
    """兜底加载工程根 .env（仅填充尚未存在的环境变量，绝不覆盖已有值）。

    背景：providers.yaml 的 api_key / 默认供应商密钥以 ${FORGE_LLM_KEY} 等占位，
    运行时由 llm_client 经 os.environ 解析。start.sh 启动前会 source .env，但「直接
    python run_forge.py」不会——此前一次手动重启就因漏 source .env，导致 FORGE_LLM_KEY
    为空、代理鉴权失败（No connected db）。本兜底让直启也安全；显式环境变量 /
    start.sh 的 source 优先（不覆盖）。
    """
    if not path.exists():
        return
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            k, v = k.strip(), v.strip().strip('"').strip("'")
            if k and k not in os.environ:
                os.environ[k] = v


_load_dotenv_if_absent()


# 放在 sys.path 与 .env 之后就位之后导入：本文件常以「工程根直接执行」的方式运行，
# 此时 `forge` 包在插入 ROOT 之前不可导入。
from forge.plane import PLANE_ROLES, ROLE_ENV  # noqa: E402


def _parse_args(argv=None):
    """命令行参数。全部可选——不带任何参数时行为与改造前完全一致。"""
    import argparse

    parser = argparse.ArgumentParser(
        prog="forge",
        description="forge 后端服务（控制面 / 执行面同进程或仅控制面）",
    )
    parser.add_argument(
        "--role",
        choices=PLANE_ROLES,
        default=None,
        help="部署角色。standalone（默认）= 本机既作控制面也作执行面；"
        "control = 只作控制面，需要读本机代码库 / 起本机子进程的端点返回 501。"
        f"等价于设置环境变量 {ROLE_ENV}。",
    )
    parser.add_argument(
        "--port", type=int, default=None, help="监听端口（默认取 FORGE_PORT，再退 8011）"
    )
    return parser.parse_args(argv)


def main(argv=None) -> None:
    """启动 forge 后端（console script 入口，行为与 `python run_forge.py` 一致）。"""
    import uvicorn

    args = _parse_args(argv)
    if args.role:
        # 命令行覆盖 .env / 环境变量：显式指定优先。
        os.environ[ROLE_ENV] = args.role
    port = args.port or int(os.environ.get("FORGE_PORT", 8011))
    # 直接以模块方式加载，确保相对导入生效
    # 注意：单 worker 是刻意设计——run_manager 持有运行会话的内存态（环形缓冲 /
    # 子进程注册表 / 取消钩子），多 worker 会使状态分散到独立进程而失效。
    # 远期若需横向扩展，须把运行态外移到 Redis / 外部任务队列，而非简单加 workers。
    uvicorn.run("forge.server:app", host="0.0.0.0", port=port, reload=False)


if __name__ == "__main__":
    main()
