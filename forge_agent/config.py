"""节点本地配置（`~/.forge/node.yaml`）——**不入库、不上行**。

```yaml
node_id: node_a1b2c3d4e5f6
server: http://127.0.0.1:8011
token: fna_xxxxxxxx
repos:                       # 服务端「逻辑库 id」→ 本机工作区路径
  requirements:abc123: /Users/me/work/oms
  abc123: /Users/me/work/oms   # 裸 id 也认（服务端返回的绑定 id 可能带表前缀）
poll_wait: 20                 # 单次拉任务的最长等待秒数（长轮询）
max_parallel: 2               # 本节点同时执行的任务数（阶段级并行的上限）
"""

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Optional

import yaml

DEFAULT_CONFIG_PATH = Path.home() / ".forge" / "node.yaml"


class NodeConfigError(RuntimeError):
    """节点配置缺失或不完整（错误信息要能直接照着改）。"""


@dataclass
class NodeConfig:
    node_id: str
    server: str
    token: str
    repos: Dict[str, str] = field(default_factory=dict)
    poll_wait: int = 20
    # 同时执行的任务数。为什么要有并发：阶段级并行在控制面放开锁之后，瓶颈就落到
    # 节点——单循环「认领一个、await 跑完、再认领下一个」会让并行的两个阶段排队，
    # 用户看到的就是「并行没生效」。默认 2：既能吃到并行收益，又不会把本机 CPU /
    # 模型并发一下拉满（要更多就改这个值）。
    max_parallel: int = 2
    # 编排器配置路径：默认用 forge 仓库自带的 config/（节点上跑的就是这份代码）
    sdlc_config: Optional[str] = None
    agents_config: Optional[str] = None

    @classmethod
    def load(cls, path: str = None) -> "NodeConfig":
        """读配置。优先级：环境变量 > yaml 文件（便于容器 / CI 注入，不用落盘令牌）。"""
        p = Path(path or os.environ.get("FORGE_NODE_CONFIG") or DEFAULT_CONFIG_PATH)
        data: Dict = {}
        if p.exists():
            try:
                data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
            except Exception as e:
                raise NodeConfigError(f"节点配置解析失败：{p}（{e}）")
        elif path:
            # 显式指定的文件不存在 = 用户指错了，不能静默用环境变量兜底
            raise NodeConfigError(f"节点配置文件不存在：{p}")

        node_id = os.environ.get("FORGE_NODE_ID") or data.get("node_id") or ""
        server = os.environ.get("FORGE_SERVER") or data.get("server") or ""
        token = os.environ.get("FORGE_NODE_TOKEN") or data.get("token") or ""

        missing = [n for n, v in (("node_id", node_id), ("server", server),
                                  ("token", token)) if not v]
        if missing:
            raise NodeConfigError(
                f"节点配置缺少 {missing}。请在 {p} 中填写（或设置环境变量 "
                f"FORGE_NODE_ID / FORGE_SERVER / FORGE_NODE_TOKEN）。\n"
                f"node_id 与 token 由管理员在界面上登记节点时生成，令牌只显示一次。")

        repos = {str(k): str(v) for k, v in (data.get("repos") or {}).items()}
        return cls(
            node_id=str(node_id),
            server=str(server).rstrip("/"),
            token=str(token),
            repos=repos,
            poll_wait=int(data.get("poll_wait") or 20),
            max_parallel=int(data.get("max_parallel") or 2),
            sdlc_config=data.get("sdlc_config"),
            agents_config=data.get("agents_config"),
        )

    def local_path(self, binding_id: str) -> Optional[str]:
        """绑定 id → 本机路径：完整 id 与裸 id 都认。"""
        if not binding_id:
            return None
        if binding_id in self.repos:
            return self.repos[binding_id]
        bare = binding_id.split(":", 1)[-1]
        return self.repos.get(bare)

    def describe(self) -> str:
        return (f"node={self.node_id} server={self.server} "
                f"已映射代码库 {len(self.repos)} 个")
