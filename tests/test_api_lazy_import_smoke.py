"""回归门禁：``forge/api`` 内所有延迟相对导入必须能解析。

背景（A1）：按域拆分时把 ``forge/xxx.py`` 的函数内 ``from .xxx import`` 原样搬进
``forge/api/``，单点相对导入的解析目标就从 ``forge.xxx`` 变成了不存在的
``forge.api.xxx``。因为导入发生在函数体内，模块加载期不报错、服务照常启动，
只有端点被真正调用时才抛 ModuleNotFoundError（3 个端点 500 + 2 处静默降级），
且常规单测很难覆盖。

本测试用 AST 枚举 api 包内**所有函数体内**的相对 ImportFrom，按 Python 相对导入
规则算出绝对模块名并要求其存在；同时锁定 A1 涉及的 5 个符号确实定义在 forge 顶层。
新增延迟导入若写错前缀，这里会立刻失败。
"""

import ast
import importlib.util
from pathlib import Path

import pytest

API_DIR = Path(__file__).resolve().parents[1] / "forge" / "api"
API_PKG = "forge.api"


def _lazy_relative_imports():
    """产出 (文件名, 函数名, ImportFrom 节点, 解析后的绝对模块名)。"""
    for src in sorted(API_DIR.glob("*.py")):
        tree = ast.parse(src.read_text(encoding="utf-8"), filename=str(src))
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for node in ast.walk(fn):
                if not isinstance(node, ast.ImportFrom) or not node.level:
                    continue
                base = API_PKG.split(".")
                parts = base[: len(base) - (node.level - 1)]
                if node.module:
                    parts += node.module.split(".")
                yield src.name, fn.name, node, ".".join(parts)


_CASES = [
    (fname, fn_name, node.lineno, target)
    for fname, fn_name, node, target in _lazy_relative_imports()
]


@pytest.mark.parametrize("fname,fn_name,lineno,target", _CASES)
def test_lazy_relative_import_resolves(fname, fn_name, lineno, target):
    """函数内相对导入指向的模块必须真实存在。"""
    assert importlib.util.find_spec(target) is not None, (
        f"forge/api/{fname}:{lineno} ({fn_name}) 的延迟导入解析到不存在的模块 "
        f"'{target}'；若目标在 forge/ 顶层，请把 `from .x` 改为 `from ..x`。"
    )


def test_api_layer_has_no_single_dot_imports_of_top_level_modules():
    """A1 直接回归：顶层模块不允许被 api 包用单点相对导入引用。"""
    top_level = {p.stem for p in API_DIR.parent.glob("*.py")}
    offenders = []
    for fname, fn_name, node, _target in _lazy_relative_imports():
        if node.level == 1 and node.module and node.module in top_level:
            offenders.append(f"{fname}:{node.lineno} ({fn_name}) -> .{node.module}")
    assert not offenders, (
        "以下导入用了单点前缀但目标模块在 forge/ 顶层，应改为 `..`：\n"
        + "\n".join(offenders)
    )


def test_a1_symbols_are_importable():
    """A1 涉及的 5 个符号可以从 forge 顶层解析。"""
    from forge.llm_client import DEFAULT_PROXY_URL
    from forge.stage_pending import StagePendingMixin
    from forge.stage_runners import request_executor_cancel
    from forge.url_snapshot import fetch_snapshot, prefetch_missing_snapshots

    assert DEFAULT_PROXY_URL
    assert callable(request_executor_cancel)
    assert callable(fetch_snapshot)
    assert callable(prefetch_missing_snapshots)
    assert hasattr(StagePendingMixin, "separate_confirmed")
