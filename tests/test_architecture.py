"""架构约束：分层方向、兼容层退场、编排 MRO 稳定性。

这些断言不验证业务行为，只守护「结构不退化」。它们把原本依靠记忆和口头约定的
架构规则变成可执行的红线：

1. `forge.store` 是存储层，不得反向依赖业务 / 编排层（历史问题：曾 `from ..stage_pending
   import StagePendingMixin` 并用函数内 import + try/except 掩盖成环）。
2. 内部代码不得再经由 `stage_ledger` / `stage_pending` / `stage_runners` 三个兼容 shim 导入；
   shim 仅留给外部脚本与历史测试，并计划 2026-12-31 后移除。
3. `forge.pending_text` 必须保持无状态、只依赖常量模块；一旦引入业务依赖，
   `store → pending_text` 会重新成环。
4. `StageOrchestrator` 的 MRO 顺序决定多继承下的方法覆盖，是隐式契约。
   变更顺序会静默改变行为，必须显式同步本测试。
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

FORGE_ROOT = Path(__file__).resolve().parents[1] / "forge"
FORGE_PARENT = FORGE_ROOT.parent

# 存储层禁止依赖的上层包 / 模块（前缀匹配，`forge.pending` 不会误伤 `forge.pending_text`）
STORE_FORBIDDEN = (
    "forge.api",
    "forge.ledger",
    "forge.runners",
    "forge.pending",
    "forge.review",
    "forge.server",
    "forge.stage_orchestrator",
    "forge.stage_gate",
    "forge.stage_reflection",
    "forge.stage_pipeline",
    "forge.stage_review",
    "forge.stage_content",
    "forge.stage_prompts",
    "forge.stage_repo",
    "forge.stage_research",
    "forge.stage_sections",
    "forge.stage_run_manager",
    "forge.stage_ledger",
    "forge.stage_runners",
    "forge.stage_pending",
    "forge.facts",
)

SHIM_MODULES = {
    "forge.stage_ledger",
    "forge.stage_pending",
    "forge.stage_runners",
}
SHIM_FILES = {"stage_ledger.py", "stage_pending.py", "stage_runners.py"}

EXPECTED_MRO = [
    "StageOrchestrator",
    "StageConfigMixin",
    "StageGateMixin",
    "StagePromptsMixin",
    "StageContentMixin",
    "StageRepoMixin",
    "StageResearchMixin",
    "StagePendingMixin",
    "PendingExtractMixin",
    "PendingStripMixin",
    "PendingSeparateMixin",
    "PendingConfirmMixin",
    "StageReviewMixin",
    "StageRunnersMixin",
    "RunnersRenderMixin",
    "RunnersDocMixin",
    "RunnersWorkspaceMixin",
    "RunnersVerifyMixin",
    "RunnersShellMixin",
    "StageReflectionMixin",
    # 2026-12-05 stage_reflection.py 三段拆分：子 Mixin 紧随其后，方法名互不重叠，不改变任何方法解析结果。
    "ReflectionRunMixin",
    "ReflectionVerdictMixin",
    "ReflectionPromptsMixin",
    "StageLedgerMixin",
    "LedgerStateMixin",
    # 代码事实清单：紧贴台账之后（它复用台账的绑定与条目，但有自己的 `self.ctx` 锁槽）。
    "CodeFactsMixin",
    "StagePipelineMixin",
    # 状态容器基类：凡是用 `self.ctx` 的 Mixin 都继承它，因此它必然排在
    # 这些类之后。2026-11-18 引入时 StagePipelineMixin 从「最末」前移到
    # LedgerStateMixin 之后——已逐个核对它相对 LedgerSync/Mutation/Confirm/
    # Gate/Repair 的公开方法名，无同名覆盖，顺序变化不改变任何方法解析结果。
    "StageContextMixin",
    "LedgerSyncMixin",
    "LedgerMutationMixin",
    "LedgerConfirmMixin",
    "LedgerGateMixin",
    "LedgerRepairMixin",
]


def _within(module: str, prefix: str) -> bool:
    return module == prefix or module.startswith(prefix + ".")


def _iter_modules():
    for path in sorted(FORGE_ROOT.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        yield path


def _module_name(path: Path) -> str:
    rel = path.relative_to(FORGE_PARENT).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _imported_modules(path: Path):
    """返回 [(行号, 绝对模块名)]，含函数内延迟导入（那正是要消灭的形态）。"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    pkg_parts = _module_name(path).split(".")[:-1]
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.level:
                keep = len(pkg_parts) - (node.level - 1)
                base = ".".join(pkg_parts[:keep])
                module = f"{base}.{node.module}" if node.module else base
            else:
                module = node.module or ""
            if module:
                found.append((node.lineno, module))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                found.append((node.lineno, alias.name))
    return found


def test_store_does_not_import_business_layers():
    violations = []
    for path in sorted((FORGE_ROOT / "store").rglob("*.py")):
        for lineno, module in _imported_modules(path):
            if any(_within(module, bad) for bad in STORE_FORBIDDEN):
                rel = path.relative_to(FORGE_PARENT)
                violations.append(f"{rel}:{lineno} -> {module}")
    assert not violations, (
        "存储层反向依赖了业务 / 编排层。请把被依赖的纯函数下沉到基础模块"
        "（参考 forge/pending_text.py），而不是在 store 里 import 业务 Mixin：\n"
        + "\n".join(violations)
    )


def test_internal_code_does_not_import_compat_shims():
    violations = []
    for path in _iter_modules():
        if path.name in SHIM_FILES and path.parent == FORGE_ROOT:
            continue
        for lineno, module in _imported_modules(path):
            if module in SHIM_MODULES:
                rel = path.relative_to(FORGE_PARENT)
                violations.append(f"{rel}:{lineno} -> {module}")
    assert not violations, (
        "内部代码仍在经由兼容 shim 导入。请改用新路径："
        "ledger→forge.ledger、pending→forge.pending、runners→forge.runners：\n"
        + "\n".join(violations)
    )


def test_pending_text_stays_pure():
    violations = []
    for lineno, module in _imported_modules(FORGE_ROOT / "pending_text.py"):
        if module.startswith("forge.") and not _within(module, "forge.stage_constants"):
            violations.append(f"pending_text.py:{lineno} -> {module}")
    assert not violations, (
        "forge.pending_text 必须是无状态纯函数模块，只允许依赖 forge.stage_constants。"
        "引入其它内部依赖会让 store → pending_text 重新成环：\n" + "\n".join(violations)
    )


def test_orchestrator_mro_is_explicit_contract():
    from forge.stage_orchestrator import StageOrchestrator

    actual = [cls.__name__ for cls in StageOrchestrator.__mro__ if cls.__name__ != "object"]
    assert actual == EXPECTED_MRO, (
        "StageOrchestrator 的 MRO 顺序是多继承方法覆盖的隐式契约。\n"
        "改顺序会静默改变同名方法的优先级；如确需调整，请同步更新本测试的 EXPECTED_MRO，"
        "并在提交说明里写清覆盖变化。\n"
        f"差异（对称差集）：{sorted(set(actual) ^ set(EXPECTED_MRO))}"
    )


# 曾经散落在各 Mixin 里的运行态 / 缓存属性名（现已收口到 StageContext）。
# 留成清单是为了让「回退」在测试里立刻暴露，而不是等并发跑出脏数据才发现。
LEGACY_STATE_ATTRS = {
    "_build_changes_by_cb",
    "_build_check_by_cb",
    "_test_check_by_cb",
    "_last_build_result",
    "_all_custom_stages",
    "_prompt_health_cache",
    "_ledger_locks",
}


def test_mixin_state_is_centralized_in_stage_context():
    """运行态 / 配置缓存必须落在 `self.ctx` 上，不得回退成 Mixin 里的 `self._xxx`。

    这些属性此前散落在 stage_orchestrator / runners_shell / stage_prompts /
    stage_pipeline / ledger 五个模块里，靠 `getattr(self, k, {})` 懒初始化：
    并发 run 会互相覆盖槽位，生命周期靠注释维护（「记得每轮 pop 一下」）。
    现在统一由 stage_context.StageContext 声明，本测试守住不回退。
    """
    violations = []
    for path in _iter_modules():
        if path.name == "stage_context.py":
            continue  # 该模块的文档字符串需要引用旧名做历史说明
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if (isinstance(node, ast.Attribute) and node.attr in LEGACY_STATE_ATTRS
                    and isinstance(node.value, ast.Name) and node.value.id == "self"):
                rel = path.relative_to(FORGE_PARENT)
                violations.append(f"{rel}:{node.lineno} -> self.{node.attr}")
    assert not violations, (
        "运行态又散落回 Mixin 了。请把它加进 forge/stage_context.RunState"
        "（一次 run 内的状态）或 ConfigCache（跨 run 复用的缓存），"
        "再经 self.ctx 读写：\n" + "\n".join(violations)
    )


def test_stage_context_declares_fields_explicitly():
    """状态容器的字段必须显式声明（dataclass），不能是裸 dict / setattr 动态挂。"""
    import dataclasses

    from forge.stage_context import ConfigCache, RunState

    for cls in (RunState, ConfigCache):
        assert dataclasses.is_dataclass(cls), (
            f"{cls.__name__} 必须是 dataclass：字段要能枚举，否则「有哪些运行态」"
            "又只能靠读代码猜。"
        )

    run_fields = {f.name for f in dataclasses.fields(RunState)}
    assert {"build_changes", "build_check", "test_check", "last_build_result"} <= run_fields, (
        "RunState 缺字段。新增运行态时同步更新字段声明，别用 setattr 动态挂。"
    )
    cache_fields = {f.name for f in dataclasses.fields(ConfigCache)}
    assert {"custom_stages", "prompt_health"} <= cache_fields


# 「去 Mixin」进度表：实现已在组合式服务里，Mixin 只许转发。
# 方法集合一旦变大，说明有人在往 Mixin 里加逻辑——那会让「去 Mixin」永远做不完。
#
# 新增关注点时往这张表加一行即可（别再单写一个测试函数）。
# 顺序：先 service + 独立测试，再回 Mixin 补转发，最后同步本表。
THIN_FORWARDERS = {
    "StageResearchMixin": (
        "forge.stage_research", "forge.research_service.ResearchService",
        {
            "_research_service",
            "_realized_detection",
            "_realized_implementation",
        },
    ),
    "StageConfigMixin": (
        "forge.stage_config", "forge.config_service.ConfigService",
        {
            "_config_service",
            "_load_sdlc",
            "get_stage",
            "_stage_or_empty",
            "reflection_reviewer",
            "reflection_strict_evidence",
            "acceptance_llm",
            "ledger_enabled",
            "ledger_gate_enabled",
            "ledger_source_stage",
            "ledger_consumer_stages",
            "ledger_min_systems",
            "ledger_stale_from_stage",
            "ledger_require_research_table",
            "ledger_require_direction",
            "ledger_require_evidence",
            "ledger_mode",
            "ledger_require_confirmed",
            "facts_enabled",
            "facts_gate_enabled",
            "facts_source_stages",
            "facts_int",
            "facts_policy_value",
            "facts_mode",
            "facts_granularity",
            "code_cite_mode",
            "reflection_policy",
        },
    ),
    "StagePipelineMixin": (
        "forge.stage_pipeline", "forge.pipeline_service.PipelineService",
        {
            "_pipeline_service",
            "_read_overrides",
            "_read_custom_stages",
            "_read_all_custom_stages",
            "_custom_index",
            "known_stage_ids",
            "register_custom_stage",
            "unregister_custom_stage",
            "refresh_custom_stages",
            "effective_pipeline",
            "effective_stage",
            "effective_stage_order",
            "ledger_active_stage_count",
            "downstream_ids",
            "validate_custom_stage",
            "validate_dependency_graph",
            "pipeline_health",
        },
    ),
    "StagePromptsMixin": (
        "forge.stage_prompts", "forge.prompts_service.PromptsService",
        {
            "_prompts_service",
            "_prompt_health",
            "_warn_if_degraded",
            "_prompt_tpl",
            "_prompt_source_label",
            "_effective_llm",
            "_effective_mode",
            "_effective_reviewer",
            "_effective_acceptance",
            "_effective_skills",
            "get_stage_prompts",
            "_default_prompt",
        },
    ),
    "StageGateMixin": (
        "forge.stage_gate", "forge.gate_service.GateService",
        {
            "_gate_service",
            "check_gate",
            "allows_confirm_without_run",
            "get_upstream_pending",
            "check_reflection_gate",
            "stage_writes_code",
            "check_contract_regression",
            "evaluate_confirm_gate",
            "confirm_stage",
            "_ingest_ledger_if_source",
            "_mark_state_stale",
            "_mark_stages_stale",
            "mark_systems_stale",
            "mark_downstream_stale",
            "mark_all_stages_stale",
            "reconcile_pipeline_stale",
        },
    ),
    "StageReviewMixin": (
        "forge.stage_review", "forge.review_service.ReviewService",
        {
            "_review_service",
            "collect_review_scope",
            "review_scope_stage_items",
            "resolve_review_scope_items",
            "_apply_confirmed_scope_overrides",
            "extract_static_findings",
            "_parse_findings_json",
            "_finding_fix_prompt",
            "_capture_scope_diff",
            "run_finding_fix",
            "confirm_review_scope_item",
            "review_scope_snapshot",
            "edit_review_scope_item",
            "confirm_all_review_scope",
        },
    ),
    "RunnersRenderMixin": (
        "forge.runners.runners_render", "forge.render_service.RenderService",
        {
            "_render_service",
            "_strip_frontmatter",
            "_stage_skills_context",
            "_patch_missing_placeholders",
            "_prompt_health_notice",
            "_render",
            "_record_token_usage",
            "_render_run_chunk",
        },
    ),
    "StageContentMixin": (
        "forge.stage_content", "forge.content_service.ContentService",
        {
            "_content_service",
            "_requirement_content",
            "_repo_budget",
            "_skills_budget",
            "_codebase_str",
            "_multi_codebase_guidance",
            "_confirmed_inputs",
            "_research_views",
            "_requirement_references_block",
            "_doc_references_block",
            "_append_references",
            "_scope_boundary_block",
            "_build_exemption_block",
        },
    ),
    # 代码事实清单：整条链路（物化 / 归并 / 投影 / pin）都在服务里，Mixin 只发号解锁。
    "CodeFactsMixin": (
        "forge.facts.mixin", "forge.facts.service.CodeFactsService",
        {
            "_facts_service",
            "_facts_lock",
            "derive_code_facts",
            "get_code_facts_state",
            "get_code_facts",
            "code_facts_signature",
            "render_code_facts",
            "check_doc_references",
            "absorb_build_changes",
            "check_build_context_files",
            "pin_code_fact",
            "unpin_code_fact",
        },
    ),
}


@pytest.mark.parametrize("mixin_name", sorted(THIN_FORWARDERS))
def test_mixin_stays_a_thin_forwarder(mixin_name):
    """已迁移的 Mixin 只做转发：能力加在服务上，Mixin 不承载业务逻辑。

    顺序反了（先把逻辑写回 Mixin）会直接红，这是「去 Mixin」不会半途而废的机械保证。
    """
    import importlib
    import inspect

    module_path, service_hint, expected = THIN_FORWARDERS[mixin_name]
    cls = getattr(importlib.import_module(module_path), mixin_name)

    actual = {name for name, _ in inspect.getmembers(cls, inspect.isfunction)
              if not name.startswith("__")}
    assert actual == expected, (
        f"{mixin_name} 的方法集合变了："
        f"多出 {sorted(actual - expected)}，少了 {sorted(expected - actual)}。\n"
        f"实现请加在 {service_hint} 上（可用桩独立测试、不必构造编排器），"
        "这里只保留转发方法，并同步本测试的 THIN_FORWARDERS。"
    )


def test_thin_forwarders_do_not_keep_their_own_business_state():
    """转发层不该再持有实例状态：`self._xxx = {}` 一类写法只许留在服务里。

    用 AST 扫（不看运行时），因为实例状态往往只在某个分支里被懒初始化。
    """
    # 允许的「服务句柄」：只是组合根装配出的引用，不是业务状态。
    # 运行态 / 缓存仍必须进 stage_context；这两个名字之外一律算违规。
    service_handles = {"config", "pipeline"}
    for mixin_name, (module_path, _svc, _api) in THIN_FORWARDERS.items():
        src = (FORGE_PARENT / (module_path.replace(".", "/") + ".py")).read_text(
            encoding="utf-8")
        offenders = []
        for node in ast.walk(ast.parse(src)):
            if not isinstance(node, ast.ClassDef) or node.name != mixin_name:
                continue
            for sub in ast.walk(node):
                if not isinstance(sub, ast.Assign):
                    continue
                for tgt in sub.targets:
                    if (isinstance(tgt, ast.Attribute) and isinstance(tgt.value, ast.Name)
                            and tgt.value.id == "self"
                            and tgt.attr not in service_handles):
                        offenders.append(tgt.attr)
        assert not offenders, (
            f"{mixin_name} 仍在写实例属性 {offenders}。转发层应无状态——"
            "运行态放 `stage_context`，缓存放服务内部，别再挂回编排器单例。"
        )


def test_gate_service_callback_manifest_is_complete_and_wired():
    """门禁装配对账（fail-loud）：清单必须 ①覆盖 GateService 全部可选回调
    ②每一项都真实挂 StageOrchestrator 上。

    背景：_gate_service() 曾用 getattr(..., None) 静默装配——任何一处方法改名，
    对应门禁就无声消失（fail-open）。现在缺一项会 error 告警；而本测试保证
    「告警清单」与「真实存在的方法」永远对得上：

    - 给 GateService.__init__ 新增可选回调参数却忘了登记清单 → 红（门禁没申报）；
    - 清单登记了编排器上不存在 / 改了名的属性 → 红（装配点已断）。
    """
    import inspect
    import importlib

    from forge.stage_gate import GATE_SERVICE_CALLBACK_MANIFEST

    gate_service_cls = importlib.import_module("forge.gate_service").GateService
    orchestrator = importlib.import_module("forge.stage_orchestrator").StageOrchestrator

    # ① 清单覆盖度：__init__ 里除三个核心依赖（state/pipeline/config）外的
    #    全部参数都必须在清单里，防止新回调漏申报。
    core = {"self", "state", "pipeline", "config"}
    params = {p for p in inspect.signature(gate_service_cls.__init__).parameters
              if p not in core}
    manifest_params = {param for param, _attr in GATE_SERVICE_CALLBACK_MANIFEST}
    assert params == manifest_params, (
        f"GateService 回调清单与构造参数不一致："
        f"构造有而清单缺 {sorted(params - manifest_params)}，"
        f"清单有而构造没有 {sorted(manifest_params - params)}。\n"
        "新门禁回调请同步登记 stage_gate.GATE_SERVICE_CALLBACK_MANIFEST。"
    )

    # ② 接线真实性：清单里的属性名必须能在 StageOrchestrator 上找到且可调用。
    missing = [attr for _param, attr in GATE_SERVICE_CALLBACK_MANIFEST
               if not callable(getattr(orchestrator, attr, None))]
    assert not missing, (
        f"门禁清单登记的属性 {missing} 在 StageOrchestrator 上不存在或不可调用——"
        "getattr 装配会拿到 None，对应门禁静默失效。请改回原名或补齐方法。"
    )
