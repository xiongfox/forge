"""写端点授权门禁：除显式豁免外，所有写端点必须在函数体内直接调用 `_require_admin`
或 `_require_requirement_access`，防止漏加授权回归。

背景：server.py 的全局 `auth_middleware` 已对所有 /api 请求强制登录（401），因此本门禁
不检查「是否登录」，只检查「写操作是否做了恰当的二次授权」——admin 专属配置 /
需求级协作可见性。漏加会导致任意已登录用户改全局配置或越权改他人需求。

`_require_node`（agent 通道）同样算合格守卫：它校验的是「节点令牌 → 库里的节点记录」，
比用户会话更严格（令牌哈希比对、吊销即时失效），且节点端点根本不接受用户会话。
把它排除在外会让 `/api/agent/node/*` 这类端点被迫写成「先判 admin」——那反而错，
因为执行节点不是人，也不该有管理员权限。
"""

import ast
from pathlib import Path

API_DIR = Path(__file__).resolve().parents[1] / "forge" / "api"

# 显式豁免：这些写端点按设计仅依赖全局登录中间件，无需额外 _require_*：
#  - 登录接口本身（白名单，无令牌也能访问）
#  - 登出（只需自己的有效令牌，中间件已保证登录）
#  - 创建需求（协作模型：任意已登录用户可建，与 list / summary 一致）
#  - 上传文档一步式创建需求（同上：创建时还没有协作人列表可判，靠全局登录 + 自动加入创建者）
_EXEMPT_WRITE_PATHS = {
    "/api/auth/login",
    "/api/auth/logout",
    "/api/requirements",           # POST 创建需求（GET 列表本就不在写门禁范围内）
    "/api/requirements/from-doc",  # POST 上传文档一步式创建需求
}


def _decorator_route(dec):
    """从 @router.post("/x") / @router.post("/x", ...) 提取 (路径, 方法)。"""
    if not isinstance(dec, ast.Call):
        return None, None
    func = dec.func
    if not (isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name)
            and func.value.id == "router"):
        return None, None
    meth = func.attr.lower()
    if not dec.args:
        return None, None
    path_arg = dec.args[0]
    if not isinstance(path_arg, ast.Constant) or not isinstance(path_arg.value, str):
        return None, None
    return path_arg.value, meth


def _calls_guard(func_node):
    for n in ast.walk(func_node):
        if isinstance(n, ast.Call):
            f = n.func
            name = f.attr if isinstance(f, ast.Attribute) else (f.id if isinstance(f, ast.Name) else None)
            if name in ("_require_admin", "_require_requirement_access", "_require_node"):
                return True
    return False


def _write_endpoints():
    results = []
    for src in sorted(API_DIR.glob("*.py")):
        tree = ast.parse(src.read_text(encoding="utf-8"), filename=str(src))
        for node in ast.walk(tree):
            # AsyncFunctionDef 不是 FunctionDef 的子类：只查同步函数会让绝大多数
            # 路由（都是 async def）被静默漏检。实测全量 async 写端点均合规，补上
            # 这层后门禁才真正覆盖所有 POST/PUT/DELETE/PATCH。
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            route_path = None
            methods = set()
            for dec in node.decorator_list:
                p, m = _decorator_route(dec)
                if p:
                    route_path = p
                    if m:
                        methods.add(m)
            if not route_path or not methods:
                continue
            if methods.isdisjoint({"post", "put", "delete", "patch"}):
                continue
            results.append((src.name, route_path, node.name, _calls_guard(node)))
    return results


def test_all_write_endpoints_are_guarded():
    violations = []
    for fname, path, fn, guarded in _write_endpoints():
        if path in _EXEMPT_WRITE_PATHS:
            continue
        if not guarded:
            violations.append(f"{fname}:{fn} ({path})")
    assert not violations, (
        "以下写端点缺少 _require_admin / _require_requirement_access 守卫：\n"
        + "\n".join(sorted(violations))
    )
