"""架构红线：执行面不得直连数据库，读只走执行快照，写只走服务端节点接口。

这条边界不是实现细节，而是控制面 / 执行面分离的地基：

- 执行节点不持有任何 DB 凭据（令牌哈希与快照是它拿到的全部事实）；
- 编排链（runners / ledger / repo_state）通过注入 `RemoteForgeDB` 零改动复用；
- 若某天有人在执行面直接 `ForgeDB()`，凭据会随节点分发、跨机写会绕过服务端
  的锁 / 门禁 / 版本链 guards，且故障表现极难归因——故用静态断言提前拦住。

守护点（都是「结构」而非行为，行为由 test_agent_api / test_remote_db 覆盖）：
1. forge_agent 全目录不得出现 DB 驱动、连接配置或 ForgeDB 实例化；
2. StageOrchestrator 在执行面必须显式注入 forge_db=remote（否则走默认 ForgeDB()）；
3. remote_db.py 只能是快照适配器，不得自己长出 DB 客户端；
4. 执行面 HTTP 客户端只访问 /api/agent/node/* 这一组服务端接口。
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
AGENT_DIR = ROOT / "forge_agent"
REMOTE_DB = ROOT / "forge" / "remote_db.py"
CLIENT = AGENT_DIR / "client.py"
RUNNER = AGENT_DIR / "runner.py"

# 直连 DB 的特征：驱动包、连接配置项、客户端类、仓储实例化原语。
DB_DRIVER_MODULES = {"surrealdb", "surrealdb.errors", "forge.store.forge_db", "forge.store.db_core"}
DB_CONNECT_NAMES = {"SURREALDB_URL", "SURREAL_USER", "SURREAL_PASS", "AsyncSurreal"}
DB_FACTORIES = {"ForgeDB", "ForgeDBCore"}


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _agent_files():
    return sorted(p for p in AGENT_DIR.rglob("*.py") if "__pycache__" not in p.parts)


def test_execution_plane_has_no_db_driver_or_connection():
    """执行面全目录静态扫描：不得 import DB 驱动、读连接配置或实例化仓储。"""
    files = _agent_files()
    assert files, "执行面目录不应为空（目录变更需同步本测试）"
    violations = []
    for path in files:
        tree = _parse(path)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name in DB_DRIVER_MODULES:
                        violations.append((path, node.lineno, alias.name))
            elif isinstance(node, ast.ImportFrom):
                if (node.module or "") in DB_DRIVER_MODULES:
                    violations.append((path, node.lineno, node.module))
            elif isinstance(node, ast.Call):
                fn = node.func
                name = fn.id if isinstance(fn, ast.Name) else getattr(fn, "attr", None)
                if name in DB_FACTORIES:
                    violations.append((path, node.lineno, name))
            elif isinstance(node, ast.Name) and node.id in DB_CONNECT_NAMES:
                violations.append((path, node.lineno, node.id))
            elif isinstance(node, ast.Constant) and node.value in DB_CONNECT_NAMES:
                violations.append((path, node.lineno, node.value))
    assert not violations, "执行面出现直连 DB 特征：" + repr(
        [(str(p.relative_to(ROOT)), line, what) for p, line, what in violations]
    )


def test_orchestrator_always_gets_injected_db_on_execution_plane():
    """两处编排器构造都必须带 forge_db=remote，否则会回落到默认 ForgeDB()。"""
    tree = _parse(RUNNER)
    calls = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "StageOrchestrator"
    ]
    assert len(calls) >= 2, "编排器构造点数量变化，需重新核对注入路径"
    for call in calls:
        kw = {k.arg for k in call.keywords}
        assert "forge_db" in kw, (
            f"runner.py:{call.lineno} 的 StageOrchestrator 未注入 forge_db，"
            "会走默认 ForgeDB() 直连数据库"
        )


def test_remote_db_remains_a_snapshot_adapter():
    """快照适配器不得自己长出 DB 客户端，否则执行面会绕过服务端接口。"""
    tree = _parse(REMOTE_DB)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            assert not any(a.name in DB_DRIVER_MODULES for a in node.names), (
                f"remote_db.py:{node.lineno} 引入了 DB 驱动"
            )
        if isinstance(node, ast.ImportFrom):
            assert (node.module or "") not in DB_DRIVER_MODULES, (
                f"remote_db.py:{node.lineno} 引入了 DB 驱动"
            )
        if isinstance(node, ast.Call):
            fn = node.func
            name = fn.id if isinstance(fn, ast.Name) else getattr(fn, "attr", None)
            assert name not in DB_FACTORIES, f"remote_db.py:{node.lineno} 实例化了 {name}"


def test_agent_client_only_calls_node_endpoints():
    """执行面 HTTP 客户端只允许访问 /api/agent/node/*，写也必须经服务端接口。"""
    tree = _parse(CLIENT)
    paths = sorted({
        node.value for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value.startswith("/api/")
    })
    assert paths, "未识别到任何接口路径，测试需要更新"
    outside = [p for p in paths if not p.startswith("/api/agent/node/")]
    assert not outside, f"执行面客户端出现非节点接口：{outside}"


@pytest.mark.parametrize("endpoint", [
    "snapshot", "events", "result", "heartbeat",
])
def test_required_node_endpoints_declared(endpoint: str):
    """服务端节点接口必须在路由模块中存在（读快照、写结果通道不能被删）。"""
    api = (ROOT / "forge" / "api" / "agent.py").read_text(encoding="utf-8")
    assert endpoint in api, f"服务端缺少执行面依赖的节点能力：{endpoint}"
