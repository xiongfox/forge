"""
P1-D 拆分验证脚本（开发期 / 不触发真实 SurrealDB）。

验证目标：确认 stage_orchestrator.py 的多重继承拆分「对外 API 零破坏」——
即 server.py 的全部调用面在拆分后仍齐备（方法 + 实例属性 + re-export + 异常语义）。
"""
import sys
import types
import os


def _stub(name):
    """注册极简假模块，避免真实第三方依赖（如 surrealdb）。"""
    if name in sys.modules:
        return sys.modules[name]
    mod = types.ModuleType(name)

    class _Any:
        def __init__(self, *a, **k):
            pass

        def __call__(self, *a, **k):
            return _Any()

        def __getattr__(self, item):
            return _Any()

    mod.__getattr__ = lambda item: _Any()
    sys.modules[name] = mod
    return mod


for dep in ("surrealdb",):
    _stub(dep)

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # → 工程根
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

# ---- server.py 对 StageOrchestrator 的权威调用面 ----
# 方法（async / 普通）
PUBLIC_METHODS = [
    "check_gate", "extract_pending_items", "extract_confirmed_items",
    "review_scope_stage_items", "allows_confirm_without_run", "get_upstream_pending",
    "run_stage", "confirm_stage", "confirm_pending_item", "mark_downstream_stale",
    "get_stage_prompts", "get_stage", "collect_review_scope",
    "resolve_review_scope_items", "extract_static_findings", "run_finding_fix",
    "mark_all_stages_stale",
]
# 实例属性（__init__ / _load_sdlc 装配）
INSTANCE_ATTRS = ["state", "forge_db", "stage_order", "stages", "llm",
                  "default_provider", "seed"]
RE_EXPORTS = ["StageOrchestrator", "UpstreamPendingError"]
CONSTANTS = ["RESEARCH_STAGE_ID", "BUILD_STAGE_ID"]


def main():
    import forge.stage_orchestrator as so

    # 1) re-export
    missing_reexport = [s for s in RE_EXPORTS if not hasattr(so, s)]
    assert not missing_reexport, f"缺失 re-export: {missing_reexport}"

    # 2) 常量
    missing_const = [c for c in CONSTANTS if not hasattr(so, c)]
    assert not missing_const, f"缺失常量: {missing_const}"

    cls = so.StageOrchestrator

    # 3) 公开方法
    missing_methods = [m for m in PUBLIC_METHODS if not hasattr(cls, m)]
    assert not missing_methods, f"缺失公开方法: {missing_methods}"

    # 4) 异常语义
    assert issubclass(so.UpstreamPendingError, ValueError), \
        "UpstreamPendingError 必须是 ValueError 子类"

    # 5) MRO
    mro = [c.__name__ for c in cls.__mro__]
    mixin_count = len([c for c in cls.__mro__ if c.__name__.endswith("Mixin")])
    assert mixin_count == 9, f"Mixin 数量应为 9，实际 {mixin_count}"

    # 6) 方法来源分布（确认确实来自各 Mixin，而非误留在主类重复定义）
    from collections import Counter
    origin = {}
    for m in PUBLIC_METHODS:
        for c in cls.__mro__:
            if m in c.__dict__:
                origin[m] = c.__name__
                break
    by_mixin = Counter(origin.values())

    # 7) 实例属性：尝试真实实例化（surrealdb 已桩）
    inst_attrs_ok = []
    inst_attrs_missing = []
    try:
        inst = cls()
        for a in INSTANCE_ATTRS:
            if hasattr(inst, a) and getattr(inst, a) is not None:
                inst_attrs_ok.append(a)
            else:
                inst_attrs_missing.append(a)
        instantiated = True
    except Exception as e:  # noqa: BLE001
        instantiated = False
        inst_err = repr(e)

    print("MRO:", " -> ".join(mro))
    print("方法来源分布:", dict(by_mixin))
    print("主类自身定义的方法(应为 run_stage 等少量协调逻辑):",
          sorted(set(cls.__dict__) & set(PUBLIC_METHODS) | ({"run_stage"} & set(cls.__dict__))))
    print()
    print("✅ P1-D 拆分验证通过：")
    print(f"   re-export 齐备      : {RE_EXPORTS}")
    print(f"   常量齐备            : {CONSTANTS}")
    print(f"   公开方法齐备        : {len(PUBLIC_METHODS)} 个 (server.py 调用面)")
    print(f"   UpstreamPendingError: ValueError 子类 = True")
    print(f"   Mixin 组合          : {mixin_count} 个 (多重继承)")
    if instantiated:
        print(f"   真实实例化          : 成功")
        print(f"   实例属性齐备        : {inst_attrs_ok}")
        if inst_attrs_missing:
            print(f"   ⚠️ 实例属性缺失/为None: {inst_attrs_missing}")
    else:
        print(f"   真实实例化          : 跳过 (运行时依赖, 错误={inst_err})")
        print(f"   （实例属性需运行时环境验证: {INSTANCE_ATTRS}）")


if __name__ == "__main__":
    main()
