"""API 路由函数的「隐形入参」守卫。

FastAPI 里 `request: Request = None` 是**可选**注入：漏写不会报错，只会在真正处理请求时
`NameError` —— 端点于是恒 500，而单测不覆盖该端点时毫无迹象。

2026-12-01 实测两处就是坏的：
    POST /api/requirements/{rid}/review/findings/{fid}/adopt
    POST /api/requirements/{rid}/review/findings/{fid}/keep
两个函数体都写了 `await _require_requirement_access(request, requirement_id)`，
但签名里没有 `request`。前端点「采纳修复 / 保持现状」必 500。

静态判据：路由函数体里出现 `request` 这个名字（且是读引用），它就必须来自签名、
函数内赋值、或模块级定义。这条能机械拦住同一类错误，不必依赖有人恰好写了端到端测试。
"""

import ast
import pathlib

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCAN = sorted((ROOT / "forge" / "api").glob("*.py")) + [ROOT / "forge" / "server.py"]
ROUTE_METHODS = {"get", "post", "put", "delete", "patch", "head", "options"}

# 名称 → 允许的来源。目前只需要守 request；新增同类「靠约定注入」的入参时在此加一行。
INJECTED = {"request"}


def _is_route(node: ast.AST) -> bool:
    """@router.get(...) / @app.post(...) / @router.api_route(...) 都算路由。"""
    for dec in getattr(node, "decorator_list", []) or []:
        call = dec if isinstance(dec, ast.Call) else None
        fn = call.func if call else dec
        if isinstance(fn, ast.Attribute) and fn.attr in ROUTE_METHODS | {"api_route"}:
            return True
    return False


def _route_functions():
    for path in SCAN:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and _is_route(node):
                yield path.name, node


def _bound_names(fn: ast.AST) -> set:
    """函数内一切可能「定义」过名字的地方（参数 / 赋值 / 导入 / 内嵌 def / except as）。

    刻意取**超集**：宁可漏报一个真错，也不要因为作用域细节误报，让守卫被当成噪音关掉。
    """
    names = set()
    a = fn.args
    for arg in [*a.posonlyargs, *a.args, *a.kwonlyargs]:
        names.add(arg.arg)
    if a.vararg:
        names.add(a.vararg.arg)
    if a.kwarg:
        names.add(a.kwarg.arg)
    for node in ast.walk(fn):
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            names.add(node.id)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            names.add(node.name)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                names.add((alias.asname or alias.name).split(".")[0])
    return names


def _loaded_names(fn: ast.AST) -> set:
    return {
        node.id for node in ast.walk(fn)
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)
    }


@pytest.mark.parametrize("name", sorted(INJECTED))
def test_route_functions_do_not_use_unbound_injected_names(name):
    offenders = []
    for module, fn in _route_functions():
        if name in _loaded_names(fn) and name not in _bound_names(fn):
            offenders.append(f"{module}::{fn.name} (line {fn.lineno})")
    assert not offenders, (
        f"路由函数引用了未声明的 `{name}`，调用时必然 NameError（端点持续 500）：\n  "
        + "\n  ".join(offenders)
    )


def test_guard_actually_sees_the_routes():
    """守卫自身别空转：扫不到任何路由时，上面的断言会「全绿但没意义」。"""
    total = sum(1 for _ in _route_functions())
    assert total > 100, f"只扫到 {total} 个路由函数，扫描路径可能失效"
