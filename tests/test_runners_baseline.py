"""stage_runners 拆分前的行为基线（等价性判据）。

`StageRunnersMixin`（1618 行 / 24 方法）将按职责拆成多个内聚 mixin。机械搬移的最大风险不是
算法写错，而是「结构断裂」：

1. **跨 mixin 内部调用断链** —— 如 `_run_shell_stage`（执行器组）调用 `_build_unified_workspace`
   / `_detect_build_changes`（工作区与验证组），拆到不同模块后靠 MRO 组合，一旦顺序或命名有误
   就 AttributeError；
2. **模块级常量 / 纯函数导出遗漏** —— 拆到子包后 `from .stage_runners import X` 可能取不到；
3. **静态方法内的类名自引用失效** —— 形如 `StageRunnersMixin.helper(...)` 在子模块中不存在该类名。

本文件只锁「不依赖真实 LLM / 网络 / 外部 CLI」的确定性行为，作为拆分前后必须一致的基线。
真实子进程（claude CLI）与 LLM 调用不在单测范围，由集成环境覆盖。
"""

import asyncio
import json
import subprocess
import types
import uuid
from pathlib import Path

import pytest

from forge.stage_runners import StageRunnersMixin
from conftest import make_orchestrator


# ===========================================================================
# 1. 纯函数：frontmatter / 占位符渲染 / 控制台分块
# ===========================================================================

def test_strip_frontmatter_removes_yaml_block():
    text = "---\nname: demo\ndesc: x\n---\n# 正文\n内容"
    assert StageRunnersMixin._strip_frontmatter(text) == "# 正文\n内容"


def test_strip_frontmatter_keeps_text_without_block():
    assert StageRunnersMixin._strip_frontmatter("# 正文") == "# 正文"
    # 只有开头 --- 但缺少闭合：原样返回，不吞正文
    assert StageRunnersMixin._strip_frontmatter("---\nname: demo\n正文") == "---\nname: demo\n正文"


def test_render_substitutes_flat_and_nested_placeholders():
    out = StageRunnersMixin._render(
        "A={a} B={b.c}", a="1", b={"c": "2"})
    assert out == "A=1 B=2"


def test_render_keeps_unknown_placeholder_verbatim():
    """未知占位符必须原样保留——历史上靠这个暴露「提示词漏传上下文」。"""
    assert StageRunnersMixin._render("x={missing}") == "x={missing}"


def test_render_nested_with_missing_key_keeps_placeholder():
    assert StageRunnersMixin._render("{b.zz}", b={"c": "2"}) == "{b.zz}"


def test_render_run_chunk_silences_thought_and_usage():
    """thought / usage 不进控制台正文，只有 content / error 透传。"""
    m = StageRunnersMixin._render_run_chunk.__get__(types.SimpleNamespace())
    assert m({"type": "thought", "text": "思考"}) == ""
    assert m({"type": "usage", "total_tokens": 10}) == ""
    assert m({"type": "content", "text": "正文"}) == "正文"
    assert m({"type": "error", "text": "错误"}) == "错误"
    # 无 type 字段时按 content 处理
    assert m({"text": "裸文本"}) == "裸文本"


# ===========================================================================
# 2. 构建命令探测（零配置）
# ===========================================================================

def _repo(tmp_path: Path, *names: str) -> Path:
    d = tmp_path / f"repo_{uuid.uuid4().hex[:6]}"
    d.mkdir()
    for n in names:
        (d / n).write_text("", encoding="utf-8")
    return d


def test_detect_build_command_typescript(tmp_path):
    d = _repo(tmp_path, "tsconfig.json", "package.json")
    assert StageRunnersMixin._detect_build_command(str(d), {}) == "npx tsc --noEmit"


def test_detect_build_command_node(tmp_path):
    d = _repo(tmp_path, "package.json")
    assert StageRunnersMixin._detect_build_command(str(d), {}) == "npm run build"


def test_detect_build_command_go_rust_maven(tmp_path):
    assert StageRunnersMixin._detect_build_command(str(_repo(tmp_path, "go.mod")), {}) == "go build ./..."
    assert StageRunnersMixin._detect_build_command(str(_repo(tmp_path, "Cargo.toml")), {}) == "cargo build"
    assert StageRunnersMixin._detect_build_command(str(_repo(tmp_path, "pom.xml")), {}) == "mvn -q -DskipTests compile"


def test_detect_build_command_gradle_prefers_wrapper(tmp_path):
    d = _repo(tmp_path, "build.gradle")
    assert StageRunnersMixin._detect_build_command(str(d), {}) == "gradle build -x test"
    (d / "gradlew").write_text("#!/bin/sh\n", encoding="utf-8")
    assert StageRunnersMixin._detect_build_command(str(d), {}) == "./gradlew build -x test"


def test_detect_build_command_makefile(tmp_path):
    assert StageRunnersMixin._detect_build_command(str(_repo(tmp_path, "Makefile")), {}) == "make"


def test_detect_build_command_python_compiles_only_changed_files(tmp_path):
    """Python 项目只编译本次变更文件（最轻量，不触发依赖安装）。"""
    d = _repo(tmp_path, "requirements.txt")
    cmd = StageRunnersMixin._detect_build_command(
        str(d), {"added": ["pkg/a.py"], "modified": ["pkg/b.py"]})
    assert cmd.startswith("python -m py_compile ")
    assert "pkg/a.py" in cmd and "pkg/b.py" in cmd


def test_detect_build_command_python_ignored_without_py_changes(tmp_path):
    """有 requirements.txt 但无 .py 变更 → 不应误判为 Python 构建（继续往下探测，最终 None）。"""
    d = _repo(tmp_path, "requirements.txt")
    assert StageRunnersMixin._detect_build_command(str(d), {"added": ["README.md"]}) is None


def test_detect_build_command_none_for_unrecognized_and_missing_dir(tmp_path):
    assert StageRunnersMixin._detect_build_command(str(_repo(tmp_path, "x.txt")), {}) is None
    assert StageRunnersMixin._detect_build_command(str(tmp_path / "nope"), {}) is None


# ===========================================================================
# 3. 测试命令探测（零配置）
# ===========================================================================

def test_detect_test_command_pytest_ini_wins(tmp_path):
    d = _repo(tmp_path, "pytest.ini")
    assert StageRunnersMixin._detect_test_command(str(d)) == "python3 -m pytest -q"


def test_detect_test_command_pyproject_tool_pytest(tmp_path):
    d = tmp_path / "repo_pyproject"
    d.mkdir()
    (d / "pyproject.toml").write_text("[tool.pytest.ini_options]\n", encoding="utf-8")
    assert StageRunnersMixin._detect_test_command(str(d)) == "python3 -m pytest -q"


def test_detect_test_command_tests_dir_falls_back_to_unittest(tmp_path):
    d = _repo(tmp_path, "setup.py")
    (d / "tests").mkdir()
    assert StageRunnersMixin._detect_test_command(str(d)) == "python3 -m unittest discover -s tests -v"


def test_detect_test_command_test_file_without_dir(tmp_path):
    d = tmp_path / "repo_testfile"
    d.mkdir()
    (d / "test_x.py").write_text("", encoding="utf-8")
    assert StageRunnersMixin._detect_test_command(str(d)) == "python3 -m unittest discover -v"


def test_detect_test_command_go_rust(tmp_path):
    assert StageRunnersMixin._detect_test_command(str(_repo(tmp_path, "go.mod"))) == "go test ./..."
    assert StageRunnersMixin._detect_test_command(str(_repo(tmp_path, "Cargo.toml"))) == "cargo test"


def test_detect_test_command_node_with_test_script(tmp_path):
    d = tmp_path / "repo_node"
    d.mkdir()
    (d / "package.json").write_text(
        json.dumps({"scripts": {"test": "vitest run"}}), encoding="utf-8")
    assert StageRunnersMixin._detect_test_command(str(d)) == "npm test"


def test_detect_test_command_node_jest_config(tmp_path):
    d = tmp_path / "repo_jest"
    d.mkdir()
    (d / "package.json").write_text(json.dumps({"scripts": {}}), encoding="utf-8")
    (d / "jest.config.js").write_text("module.exports={}", encoding="utf-8")
    assert StageRunnersMixin._detect_test_command(str(d)) == "npx jest"


def test_detect_test_command_java_gradle_make(tmp_path):
    assert StageRunnersMixin._detect_test_command(str(_repo(tmp_path, "pom.xml"))) == "mvn -q test"
    d = _repo(tmp_path, "build.gradle")
    assert StageRunnersMixin._detect_test_command(str(d)) == "gradle test"
    (d / "gradlew").write_text("#!/bin/sh\n", encoding="utf-8")
    assert StageRunnersMixin._detect_test_command(str(d)) == "./gradlew test"
    m = tmp_path / "repo_make"
    m.mkdir()
    (m / "Makefile").write_text("test:\n\tpytest\n", encoding="utf-8")
    assert StageRunnersMixin._detect_test_command(str(m)) == "make test"


def test_detect_test_command_makefile_without_test_target(tmp_path):
    m = tmp_path / "repo_make2"
    m.mkdir()
    (m / "Makefile").write_text("build:\n\ttrue\n", encoding="utf-8")
    assert StageRunnersMixin._detect_test_command(str(m)) is None


def test_detect_test_command_none_and_missing_dir(tmp_path):
    assert StageRunnersMixin._detect_test_command(str(_repo(tmp_path, "x.txt"))) is None
    assert StageRunnersMixin._detect_test_command(str(tmp_path / "nope")) is None


# ===========================================================================
# 4. 执行器 CLI：模型归一化与命令构造
# ===========================================================================

def test_normalize_cli_model_downgrades_litellm_alias_for_claude():
    """claude 客户端做白名单校验，LiteLLM 别名会被 unrecognized_model 拦截 → 降级 sonnet。"""
    assert StageRunnersMixin._normalize_cli_model("claude", "chat") == "sonnet"


def test_normalize_cli_model_keeps_tier_alias_and_full_name():
    assert StageRunnersMixin._normalize_cli_model("claude", "opus") == "opus"
    assert StageRunnersMixin._normalize_cli_model("claude", "haiku") == "haiku"
    assert StageRunnersMixin._normalize_cli_model("claude", "claude-3-7-sonnet") == "claude-3-7-sonnet"


def test_normalize_cli_model_passthrough_for_non_claude():
    assert StageRunnersMixin._normalize_cli_model("other", "chat") == "chat"


def test_normalize_cli_model_rejects_empty():
    with pytest.raises(RuntimeError):
        StageRunnersMixin._normalize_cli_model("claude", "")


def test_build_cli_command_shape_and_allowed_tools():
    m = StageRunnersMixin._build_cli_command.__get__(types.SimpleNamespace(
        _normalize_cli_model=StageRunnersMixin._normalize_cli_model))
    cmd = m("claude", "PROMPT", "chat", ["Read", "Edit"])
    assert cmd[:2] == ["claude", "-p"]
    assert cmd[2] == "PROMPT"
    assert "--output-format" in cmd and "stream-json" in cmd
    assert "--verbose" in cmd
    assert cmd[cmd.index("--model") + 1] == "sonnet"   # 别名已降级
    assert cmd.count("--allowedTools") == 2


def test_build_cli_command_rejects_unknown_cli():
    m = StageRunnersMixin._build_cli_command.__get__(types.SimpleNamespace(
        _normalize_cli_model=StageRunnersMixin._normalize_cli_model))
    with pytest.raises(RuntimeError):
        m("cursor", "P", "claude-3", [])


# ===========================================================================
# 5. 提示词覆盖退化：占位符补回 + 显式告警
# ===========================================================================

def test_patch_missing_placeholders_noop_without_degradation():
    orch = make_orchestrator()
    orch.ctx.cache.prompt_health = {}
    tpl = "自定义正文 {missing_ph}"
    assert orch._patch_missing_placeholders({"id": "plan"}, "main", tpl) == tpl
    assert orch._prompt_health_notice({"id": "plan"}, "main") == ""


def test_patch_missing_placeholders_appends_missing_ones():
    orch = make_orchestrator()
    orch.ctx.cache.prompt_health = {
        ("plan", "main"): {"missing_placeholders": ["multi_codebase_guidance"],
                           "warning": "缺少多代码库指引"}
    }
    out = orch._patch_missing_placeholders({"id": "plan"}, "main", "自定义正文")
    assert out.startswith("自定义正文")
    assert "{multi_codebase_guidance}" in out
    assert "系统注入补充" in out
    # 告警文案可被前端 notice 展示
    assert "缺少多代码库指引" in orch._prompt_health_notice({"id": "plan"}, "main")


# ===========================================================================
# 6. 统一工作区：符号链接聚合 + CLAUDE.md 生成
# ===========================================================================

def test_build_unified_workspace_links_and_rewrites_paths(tmp_path):
    orch = make_orchestrator()
    repo_a = tmp_path / "alpha"
    repo_b = tmp_path / "beta"
    repo_a.mkdir()
    repo_b.mkdir()
    req = f"requirements:ws{uuid.uuid4().hex[:8]}"
    workspace = None
    try:
        dev_doc = f"请修改 {repo_a}/src 与 @{repo_b}/api"
        workspace, mapping = orch._build_unified_workspace(
            req,
            [{"name": "A", "local_path": str(repo_a)},
             {"name": "B", "local_path": str(repo_b)}],
            dev_doc,
            stage_prompt="只改支付模块",
        )
        ws = Path(workspace)
        assert mapping == {"alpha": str(repo_a), "beta": str(repo_b)}
        # 符号链接真实可用（读写透传到真实代码库）
        assert (ws / "alpha").is_symlink()
        assert (ws / "alpha").resolve() == repo_a.resolve()

        claude_md = (ws / "CLAUDE.md").read_text(encoding="utf-8")
        assert f"`./alpha/`" in claude_md and f"`{repo_a}`" in claude_md
        assert "# 阶段执行要求" in claude_md and "只改支付模块" in claude_md
        # 开发任务里的真实路径被改写成工作区相对路径
        assert f"{repo_a}/src" not in claude_md
        assert "./alpha/src" in claude_md
        assert "./beta/api" in claude_md
    finally:
        if workspace:
            orch._cleanup_workspace(workspace)
    assert not Path(workspace).exists()


def test_build_unified_workspace_skips_missing_local_path(tmp_path):
    orch = make_orchestrator()
    real = tmp_path / "real"
    real.mkdir()
    req = f"requirements:ws{uuid.uuid4().hex[:8]}"
    workspace = None
    try:
        workspace, mapping = orch._build_unified_workspace(
            req,
            [{"name": "R", "local_path": str(real)},
             {"name": "Ghost", "local_path": str(tmp_path / "not-exist")}],
            "doc")
        assert "real" in mapping and "Ghost" not in mapping.values()
        assert len(mapping) == 1
    finally:
        if workspace:
            orch._cleanup_workspace(workspace)


def test_build_unified_workspace_dedupes_duplicate_dir_names(tmp_path):
    """两个代码库目录同名（不同父路径）时 slug 必须去重，否则符号链接互相覆盖。"""
    orch = make_orchestrator()
    p1 = tmp_path / "one" / "svc"
    p2 = tmp_path / "two" / "svc"
    p1.mkdir(parents=True)
    p2.mkdir(parents=True)
    req = f"requirements:ws{uuid.uuid4().hex[:8]}"
    workspace = None
    try:
        workspace, mapping = orch._build_unified_workspace(
            req, [{"local_path": str(p1)}, {"local_path": str(p2)}], "doc")
        assert set(mapping) == {"svc", "svc_1"}
    finally:
        if workspace:
            orch._cleanup_workspace(workspace)


def test_build_shell_instruction_appends_tail_and_workspace_note():
    """shell 指令 = 已渲染阶段提示词 + 收尾要求 + 工作区说明。

    技术方案正文由 build.prompt.md 的 `{inputs.design}` 进入 stage_prompt（shell / self 同源），
    指令层不再重复拼装，也不再要求模型「先读 CLAUDE.md」。
    """
    out = StageRunnersMixin._build_shell_instruction(
        "阶段提示词正文\n# 已确认的技术方案\n改 order 服务", True)
    assert out.startswith("阶段提示词正文")
    assert "改 order 服务" in out
    assert "隔离副本" in out
    assert "请先阅读当前工作区下的 CLAUDE.md" not in out
    # 非隔离措辞
    out2 = StageRunnersMixin._build_shell_instruction("方案", False)
    assert "方案" in out2 and "直接写回真实代码库" in out2


def test_build_prompt_injects_design_via_inputs_placeholder():
    """build 默认提示词必须用 `{inputs.design}` 注入技术方案（self / shell 共用）。

    背景（2026-12-21）：build 在 self 模式下没有工作区，旧模板却只让模型
    「阅读工作区下的 CLAUDE.md」→ 模型拿不到方案，原地打转说「需要 CLAUDE.md 内容」。
    """
    from pathlib import Path
    tpl = (Path(__file__).resolve().parents[1]
           / "config" / "stage_content" / "build.prompt.md").read_text(encoding="utf-8")
    assert "{inputs.design}" in tpl
    assert "请阅读工作区下的 CLAUDE.md" not in tpl


def test_workspace_link_mapping_matches_builder(tmp_path):
    """预览映射（渲染提示词前用）必须与建工作区时的目录名映射一致。"""
    orch = make_orchestrator()
    p1 = tmp_path / "one" / "svc"
    p2 = tmp_path / "two" / "svc"
    p1.mkdir(parents=True)
    p2.mkdir(parents=True)
    cbs = [{"local_path": str(p1)}, {"local_path": str(p2)}]
    assert StageRunnersMixin._workspace_link_mapping(cbs) == {
        "svc": str(p1), "svc_1": str(p2)}
    req = f"requirements:ws{uuid.uuid4().hex[:8]}"
    workspace = None
    try:
        workspace, mapping = orch._build_unified_workspace(req, cbs, "doc")
        assert mapping == StageRunnersMixin._workspace_link_mapping(cbs)
    finally:
        if workspace:
            orch._cleanup_workspace(workspace)


def test_workspace_path_aliases_rewrites_sandbox_real_paths(tmp_path):
    """隔离副本别名表 + 路径改写：原仓库绝对路径必须改成 `./slug`（与内联方案共用）。"""
    orch = make_orchestrator()
    real = tmp_path / "order"
    sandbox = tmp_path / "sandbox" / "order"
    real.mkdir()
    sandbox.mkdir(parents=True)
    cbs = [{"name": "订单", "local_path": str(sandbox),
            "real_local_path": str(real), "sandboxed": True}]
    link_mapping = {"order": str(sandbox)}
    alias = StageRunnersMixin._workspace_path_aliases(cbs, link_mapping)
    assert alias == {str(real): "order"}
    doc = f"请修改 @{real}/src 与 {real}/api"
    mapped = StageRunnersMixin._rewrite_workspace_doc(doc, link_mapping, alias)
    assert str(real) not in mapped
    assert "@./order/src" in mapped and "./order/api" in mapped


def test_cleanup_workspace_is_non_fatal_for_missing_path():
    orch = make_orchestrator()
    orch._cleanup_workspace("/tmp/forge_workspace_does_not_exist_xyz")


# ===========================================================================
# 7. token 用量累加（含 cost 与 prompt cache 命中率）
# ===========================================================================

def test_record_token_usage_skips_zero_delta():
    orch = make_orchestrator()
    asyncio.run(orch._record_token_usage("requirements:r", "plan", {}))
    assert orch.state.records == {}


def test_record_token_usage_accumulates_across_runs():
    orch = make_orchestrator()
    orch.state.put("plan", "", "# 草稿")
    asyncio.run(orch._record_token_usage(
        "requirements:r", "plan",
        {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120}))
    asyncio.run(orch._record_token_usage(
        "requirements:r", "plan",
        {"prompt_tokens": 50, "completion_tokens": 10, "total_tokens": 60,
         "cost_usd": 0.25}))

    usage = orch.state.records[("plan", "")]["token_usage"]
    assert usage["prompt_tokens"] == 150
    assert usage["completion_tokens"] == 30
    assert usage["total_tokens"] == 180
    assert usage["cost_usd"] == pytest.approx(0.25)


def test_record_token_usage_derives_cache_hit_rate():
    orch = make_orchestrator()
    orch.state.put("plan", "", "# 草稿")
    asyncio.run(orch._record_token_usage(
        "requirements:r", "plan",
        {"prompt_tokens": 1000, "completion_tokens": 10, "total_tokens": 1010,
         "cache_read_tokens": 400, "cache_creation_tokens": 100}))
    usage = orch.state.records[("plan", "")]["token_usage"]
    assert usage["cache_read_tokens"] == 400
    assert usage["cache_creation_tokens"] == 100
    assert usage["cache_hit_rate"] == pytest.approx(0.4)


def test_record_token_usage_isolated_per_codebase():
    """C2：token 统计按 (阶段, 系统) 落库，多系统不互相累加。"""
    orch = make_orchestrator()
    asyncio.run(orch._record_token_usage(
        "requirements:r", "build", {"total_tokens": 10}, codebase_id="requirement_codebases:aa"))
    asyncio.run(orch._record_token_usage(
        "requirements:r", "build", {"total_tokens": 20}, codebase_id="requirement_codebases:bb"))
    assert orch.state.records[("build", "requirement_codebases:aa")]["token_usage"]["total_tokens"] == 10
    assert orch.state.records[("build", "requirement_codebases:bb")]["token_usage"]["total_tokens"] == 20


# ===========================================================================
# 8. 构建技能注入工作区
# ===========================================================================

def test_inject_build_skills_copies_into_dot_claude(tmp_path):
    orch = make_orchestrator()
    orch._inject_build_skills(str(tmp_path), ["ast-grep"])
    dst = tmp_path / ".claude" / "skills" / "ast-grep"
    assert dst.is_dir()
    assert (dst / "SKILL.md").is_file()


def test_inject_build_skills_skips_unknown_and_empty(tmp_path):
    orch = make_orchestrator()
    orch._inject_build_skills(str(tmp_path), [])
    assert not (tmp_path / ".claude").exists()
    orch._inject_build_skills(str(tmp_path), ["no-such-skill-xyz"])
    assert not (tmp_path / ".claude" / "skills" / "no-such-skill-xyz").exists()


# ===========================================================================
# 9. 客观验证：失败必须降级为 skipped/error，绝不外抛
# ===========================================================================

def test_build_verification_marks_skipped_when_command_undetectable(tmp_path):
    orch = make_orchestrator()
    d = tmp_path / "plain"
    d.mkdir()
    (d / "x.txt").write_text("", encoding="utf-8")
    res = orch._run_build_verification_sync(
        [{"name": "plain", "local_path": str(d)}], {"per_repo": []})
    assert res["checked"] is False
    assert res["per_repo"][0]["skipped"]


def test_build_verification_records_pass_and_fail(tmp_path, monkeypatch):
    orch = make_orchestrator()
    d = tmp_path / "ts"
    d.mkdir()
    (d / "tsconfig.json").write_text("{}", encoding="utf-8")

    # 验证命令实跑统一走 _run_verify_cmd_sync（Popen + 进程组终止），实例级替换该助手
    monkeypatch.setattr(
        orch, "_run_verify_cmd_sync", lambda cmd, cwd, timeout: (0, "out", "err", None))
    ok = orch._run_build_verification_sync([{"name": "ts", "local_path": str(d)}], {"per_repo": []})
    assert ok["checked"] is True
    assert ok["per_repo"][0]["passed"] is True
    assert ok["per_repo"][0]["command"] == "npx tsc --noEmit"

    monkeypatch.setattr(
        orch, "_run_verify_cmd_sync", lambda cmd, cwd, timeout: (2, "out", "err", None))
    bad = orch._run_build_verification_sync([{"name": "ts", "local_path": str(d)}], {"per_repo": []})
    assert bad["per_repo"][0]["passed"] is False
    assert bad["per_repo"][0]["exit_code"] == 2


def test_build_verification_degrades_timeout_and_exception(tmp_path, monkeypatch):
    orch = make_orchestrator()
    d = tmp_path / "ts2"
    d.mkdir()
    (d / "tsconfig.json").write_text("{}", encoding="utf-8")

    monkeypatch.setattr(
        orch, "_run_verify_cmd_sync", lambda cmd, cwd, timeout: (None, "", "", "timeout"))
    res = orch._run_build_verification_sync([{"name": "ts2", "local_path": str(d)}], {"per_repo": []})
    assert res["per_repo"][0]["passed"] is False
    assert "超时" in res["per_repo"][0]["error"]

    def _boom(cmd, cwd, timeout):
        raise OSError("no such binary")

    monkeypatch.setattr(orch, "_run_verify_cmd_sync", _boom)
    res = orch._run_build_verification_sync([{"name": "ts2", "local_path": str(d)}], {"per_repo": []})
    assert res["per_repo"][0]["passed"] is False
    assert "执行异常" in res["per_repo"][0]["error"]


def test_test_verification_marks_skipped_and_records_result(tmp_path, monkeypatch):
    orch = make_orchestrator()
    plain = tmp_path / "plain2"
    plain.mkdir()
    (plain / "x.txt").write_text("", encoding="utf-8")
    assert orch._run_test_verification_sync([{"local_path": str(plain)}])["checked"] is False

    py = tmp_path / "pyrepo"
    py.mkdir()
    (py / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")

    monkeypatch.setattr(
        orch, "_run_verify_cmd_sync", lambda cmd, cwd, timeout: (0, "ok", "", None))
    res = orch._run_test_verification_sync([{"name": "pyrepo", "local_path": str(py)}])
    assert res["checked"] is True
    assert res["per_repo"][0]["command"] == "python3 -m pytest -q"
    assert res["per_repo"][0]["passed"] is True


# ===========================================================================
# 10. 有效代码库筛选（构建 / 测试验证的同一口径）
# ===========================================================================

def test_list_valid_codebases_filters_missing_local_path(tmp_path):
    orch = make_orchestrator(bindings=[
        {"id": "requirement_codebases:aa", "name": "存在", "local_path": str(tmp_path)},
        {"id": "requirement_codebases:bb", "name": "不存在", "local_path": str(tmp_path / "nope")},
        {"id": "requirement_codebases:cc", "name": "空路径", "local_path": ""},
    ])
    valid = asyncio.run(orch._list_valid_codebases("requirements:r"))
    assert [v["name"] for v in valid] == ["存在"]


def test_list_valid_codebases_scoped_by_codebase_id(tmp_path):
    orch = make_orchestrator(bindings=[
        {"id": "requirement_codebases:aa", "name": "A", "local_path": str(tmp_path)},
        {"id": "requirement_codebases:bb", "name": "B", "local_path": str(tmp_path)},
    ])
    valid = asyncio.run(orch._list_valid_codebases(
        "requirements:r", codebase_id="requirement_codebases:bb"))
    assert [v["name"] for v in valid] == ["B"]


def test_list_valid_codebases_returns_empty_on_db_error():
    orch = make_orchestrator()

    async def _boom(_rid):
        raise RuntimeError("db down")

    orch.state.forge_db.list_codebase_bindings = _boom
    # 非致命：验证环节拿不到代码库就跳过
    assert asyncio.run(orch._list_valid_codebases("requirements:r")) == []


# ===========================================================================
# 11. git 变更检测（构建产出的权威来源）
# ===========================================================================

def _git(repo: Path, *args):
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t", *args],
        check=True, capture_output=True, text=True)


def test_detect_build_changes_classifies_added_modified_deleted(tmp_path):
    repo = tmp_path / "gitrepo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "keep.txt").write_text("v1", encoding="utf-8")
    (repo / "gone.txt").write_text("bye", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "init")

    (repo / "keep.txt").write_text("v2", encoding="utf-8")
    (repo / "new.txt").write_text("hi", encoding="utf-8")
    (repo / "gone.txt").unlink()

    orch = make_orchestrator()
    res = asyncio.run(orch._detect_build_changes(
        [{"name": "订单系统", "local_path": str(repo)}]))
    assert res["checked"] is True
    assert "new.txt" in res["added"]
    assert "keep.txt" in res["modified"]
    assert "gone.txt" in res["deleted"]
    assert res["per_repo"][0]["repo"] == "订单系统"


def test_detect_build_changes_prefixes_repo_name_when_multi(tmp_path):
    repos = []
    for name in ("r1", "r2"):
        d = tmp_path / name
        d.mkdir()
        _git(d, "init", "-q")
        (d / "a.txt").write_text("x", encoding="utf-8")
        _git(d, "add", ".")
        _git(d, "commit", "-q", "-m", "init")
        (d / "b.txt").write_text("y", encoding="utf-8")
        repos.append(d)

    orch = make_orchestrator()
    res = asyncio.run(orch._detect_build_changes(
        [{"name": "R1", "local_path": str(repos[0])},
         {"name": "R2", "local_path": str(repos[1])}]))
    assert set(res["added"]) == {"R1/b.txt", "R2/b.txt"}


def test_detect_build_changes_skips_non_git_dir(tmp_path):
    d = tmp_path / "notgit"
    d.mkdir()
    orch = make_orchestrator()
    res = asyncio.run(orch._detect_build_changes([{"name": "n", "local_path": str(d)}]))
    assert res["added"] == [] and res["modified"] == [] and res["deleted"] == []


# ===========================================================================
# 12. 执行器前置校验：错误必须早失败且提示可执行
# ===========================================================================

class _FakeLLM:
    """最小 LLMClient 替身：只提供执行器选后端所需的两处读取。"""

    def __init__(self, providers, default="openai_backend"):
        self._providers = providers
        self.config = {"dev_engineer": {"allowed_tools": []}}
        self.default = default

    def get_provider(self, name):
        if name not in self._providers:
            raise KeyError(name)
        return self._providers[name]

    def list_providers(self):
        return {"default_provider": self.default,
                "providers": [{"name": n, **p} for n, p in self._providers.items()]}


def test_run_shell_stage_requires_claude_cli_backend(monkeypatch):
    """无可用的 claude_cli 后端时必须早失败，并指向前端配置项。"""
    orch = make_orchestrator()
    orch.llm = _FakeLLM({"openai_backend": {"type": "openai", "models": ["m"]}})

    async def _effective_llm(stage, rid=None, param_provider=None, param_model=None):
        return ("openai_backend", None)

    orch._effective_llm = _effective_llm

    async def _drain():
        return [c async for c in orch._run_shell_stage(
            {"id": "build", "kind": "claude_code"}, "requirements:r")]

    with pytest.raises(RuntimeError) as ei:
        asyncio.run(_drain())
    assert "claude_cli" in str(ei.value)
    assert "claude_litellm" in str(ei.value)


def test_run_shell_stream_rejects_empty_prompt():
    orch = make_orchestrator()
    provider = {"type": "claude_cli", "base_url": "http://127.0.0.1:4000",
                "default_model": "chat", "api_key": "k"}

    async def _drain():
        return [c async for c in orch._run_shell_stream(
            "claude", ".", "   ", [], provider, None)]

    with pytest.raises(RuntimeError) as ei:
        asyncio.run(_drain())
    assert "prompt 为空" in str(ei.value)


def test_run_shell_stream_requires_base_url_and_model():
    orch = make_orchestrator()

    async def _run(provider):
        return [c async for c in orch._run_shell_stream(
            "claude", ".", "PROMPT", [], provider, None)]

    with pytest.raises(RuntimeError) as ei:
        asyncio.run(_run({"type": "claude_cli", "default_model": "chat"}))
    assert "代理地址" in str(ei.value)

    with pytest.raises(RuntimeError) as ei:
        asyncio.run(_run({"type": "claude_cli", "base_url": "http://x"}))
    assert "default_model" in str(ei.value)


def test_build_unified_workspace_rewrites_real_paths_to_sandbox(tmp_path):
    """构建隔离：文档里的**原始绝对路径**必须改写到副本目录。

    否则执行器照设计文档往 `/real/repo/...` 写文件，就绕过 worktree 直接改了原件——
    隔离形同虚设，而且没有任何报错（改完看起来一切正常）。
    """
    orch = make_orchestrator()
    real = tmp_path / "order"
    sandbox = tmp_path / "sandbox" / "order"
    real.mkdir()
    sandbox.mkdir(parents=True)
    req = f"requirements:ws{uuid.uuid4().hex[:8]}"
    workspace = None
    try:
        dev_doc = f"请修改 {real}/src/main 下的逻辑"
        workspace, mapping = orch._build_unified_workspace(
            req,
            [{"name": "订单系统", "local_path": str(sandbox), "real_local_path": str(real),
              "sandboxed": True}],
            dev_doc)
        ws = Path(workspace)
        assert mapping == {"order": str(sandbox)}
        assert (ws / "order").resolve() == sandbox.resolve()
        claude_md = (ws / "CLAUDE.md").read_text(encoding="utf-8")
        assert str(real) not in claude_md, "原始路径不得出现在提示词里（等于给执行器指了绕过副本的路）"
        assert "./order/src/main" in claude_md
        assert "隔离副本" in claude_md
    finally:
        if workspace:
            orch._cleanup_workspace(workspace)


# ===========================================================================
# 11. 验证命令超时必须杀整组进程（历史教训：npm/make 派生的孙进程挂死占住 worker）
# ===========================================================================

def test_verify_timeout_kills_whole_process_group(tmp_path, monkeypatch):
    """真实子进程回归：孙进程持有 stdout 管道，若超时只杀直接子进程，
    communicate 会一直挂到孙进程退出。整组被杀后应立即返回。"""
    import time as _t
    from forge.runners import common as _common

    monkeypatch.setattr(_common, "BUILD_VERIFY_TIMEOUT", 2)
    orch = make_orchestrator()
    d = tmp_path / "slow"
    d.mkdir()
    # make 以子进程跑 recipe（sleep 30），同属一个进程组；整组被杀 → 立即返回
    (d / "Makefile").write_text("all:\n\tsleep 30\n", encoding="utf-8")

    t0 = _t.monotonic()
    res = orch._run_build_verification_sync(
        [{"name": "slow", "local_path": str(d)}], {"per_repo": []})
    elapsed = _t.monotonic() - t0

    entry = res["per_repo"][0]
    assert entry["passed"] is False
    assert "超时" in entry["error"]
    assert elapsed < 15, (
        f"超时后应杀整组立即返回，实际耗时 {elapsed:.1f}s —— "
        "疑似孙进程未被清理（communicate 挂到孙进程退出）"
    )


# ===========================================================================
# 13. 构建变更检测的鲁棒性（2026-12-13 审查复盘修复：P1-2 / P1-3 / P2-4 / P2-6 / P3-7）
# ===========================================================================

def _real_git_repo(tmp_path, name="order"):
    """带初始提交的真实 git 仓库（_detect_build_changes 需要可读 HEAD）。"""
    import subprocess
    d = tmp_path / name
    d.mkdir()
    subprocess.run(["git", "init", "-q", str(d)], check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for args in (["config", "user.email", "t@example.com"], ["config", "user.name", "t"]):
        subprocess.run(["git", "-C", str(d), *args], check=True, capture_output=True)
    (d / "base.txt").write_text("v\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(d), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(d), "commit", "-qm", "init"], check=True, capture_output=True)
    return d


def test_detect_build_changes_unicode_space_paths_and_artifacts(tmp_path):
    """中文 / 空格路径不被转义成八进制串；未跟踪产物不进变更清单。

    git 默认 core.quotepath=true 会输出 `"src/\\347\\224\\250..."`，此前 `line[3:]`
    直接切出乱码（变更清单 / 事实清单 / py_compile 三处连锁失真）。
    """
    d = _real_git_repo(tmp_path)
    (d / "src").mkdir()
    (d / "src" / "用户服务.py").write_text("y", encoding="utf-8")
    (d / "src" / "with space.py").write_text("z", encoding="utf-8")
    (d / "node_modules" / "pkg").mkdir(parents=True)
    (d / "node_modules" / "pkg" / "a.js").write_text("w", encoding="utf-8")

    orch = make_orchestrator()
    res = asyncio.run(orch._detect_build_changes([{"name": "订单", "local_path": str(d)}]))
    assert res["checked"] is True
    assert set(res["added"]) == {"src/用户服务.py", "src/with space.py"}
    assert not any("node_modules" in p for p in res["added"]), "构建产物不算新增代码"
    assert set(res["per_repo"][0]["added"]) == {"src/用户服务.py", "src/with space.py"}


def test_detect_build_changes_non_git_reports_unchecked(tmp_path):
    """所有绑定都非 git 时 checked 必须为 False：零变更门禁只拦「验过且无变更」，
    不能把「没验过」当「验过且无变更」拦死确认（否则重跑同样结果，形成死锁）。
    """
    d = tmp_path / "plain"
    d.mkdir()
    orch = make_orchestrator()
    res = asyncio.run(orch._detect_build_changes([{"name": "n", "local_path": str(d)}]))
    assert res["checked"] is False
    assert res["per_repo"] == []


def test_detect_build_command_python_subdir_only(tmp_path):
    """.py 全在子目录（顶层无标记文件）也要生成 py_compile 命令：有 .py 变更本身就是
    足够信号，此前要求顶层标记会把这类项目静默漏验。
    """
    d = tmp_path / "pysub"
    (d / "src").mkdir(parents=True)
    (d / "src" / "m.py").write_text("x = 1\n", encoding="utf-8")
    cmd = StageRunnersMixin._detect_build_command(str(d), {"added": ["src/m.py"], "modified": []})
    assert cmd and cmd.startswith("python -m py_compile") and "src/m.py" in cmd


def test_verify_marks_inconclusive_when_node_modules_missing(tmp_path, monkeypatch):
    """副本缺 node_modules 时命令跑不起来：结果必须是「验不了」（inconclusive，
    passed=None），不是「未通过」——红线 6 不编数。"""
    d = tmp_path / "nodedep"
    d.mkdir()
    (d / "package.json").write_text('{"name": "x", "scripts": {"build": "tsc"}}', encoding="utf-8")
    # 探测器会选 npm run build；把实跑替换为确定失败的桩（不依赖 npm 环境）
    def fake_sync(cmd, cwd, timeout):
        return 1, "", "error TS2307: Cannot find module", None
    monkeypatch.setattr(StageRunnersMixin, "_run_verify_cmd_sync",
                        staticmethod(lambda cmd, cwd, timeout: fake_sync(cmd, cwd, timeout)))
    orch = make_orchestrator()
    res = orch._run_build_verification_sync(
        [{"name": "n", "local_path": str(d)}],
        {"per_repo": [{"repo": "n", "added": [], "modified": ["a.ts"], "deleted": []}]})
    item = res["per_repo"][0]
    assert item["inconclusive"] is True and item["passed"] is None
    assert "node_modules" in (item["error"] or "")


# ===========================================================================
# 14. 构建验证环境缺命令（mvn 未安装）与 build 执行器权限（2026-12-18 事故）
# ===========================================================================

def test_detect_build_and_test_commands_prefer_maven_wrapper(tmp_path):
    """仓库带 ./mvnw 时必须优先用包装器（本机未装 mvn 也能验）；无包装器保持原命令。"""
    d = tmp_path / "mvnwrap"
    d.mkdir()
    (d / "pom.xml").write_text("<project/>", encoding="utf-8")
    assert StageRunnersMixin._detect_build_command(str(d), {}) == "mvn -q -DskipTests compile"
    assert StageRunnersMixin._detect_test_command(str(d)) == "mvn -q test"
    (d / "mvnw").write_text("#!/bin/sh\n", encoding="utf-8")
    assert StageRunnersMixin._detect_build_command(str(d), {}) == "./mvnw -q -DskipTests compile"
    assert StageRunnersMixin._detect_test_command(str(d)) == "./mvnw -q test"


def test_verify_missing_command_is_inconclusive_not_failure(tmp_path, monkeypatch):
    """本机缺 mvn（/bin/sh 退出码 127 command not found）是「验不了」，不是「未通过」：
    passed=None + inconclusive=True，错误文案点明缺工具（红线 6 不编数）。"""
    d = tmp_path / "mvnrepo"
    d.mkdir()
    (d / "pom.xml").write_text("<project/>", encoding="utf-8")
    monkeypatch.setattr(
        StageRunnersMixin, "_run_verify_cmd_sync",
        staticmethod(lambda cmd, cwd, timeout: (
            127, "", "/bin/sh: mvn: command not found\n", None)))
    orch = make_orchestrator()
    res = orch._run_build_verification_sync(
        [{"name": "m", "local_path": str(d)}], {"per_repo": []})
    item = res["per_repo"][0]
    assert item["command"] == "mvn -q -DskipTests compile"
    assert item["passed"] is None and item["inconclusive"] is True
    assert "验不了" in item["error"] and "不代表未通过" in item["error"]

    # 测试验证同口径
    (d / "pom.xml").unlink()
    (d / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    tres = orch._run_test_verification_sync([{"name": "m", "local_path": str(d)}])
    titem = tres["per_repo"][0]
    assert titem["passed"] is None and titem["inconclusive"] is True


def test_reflection_objective_verifications_skip_inconclusive():
    """inconclusive（验不了）不进反思客观证据——否则评审员会把它当「未通过」强制判
    met=false（与前端 StageCard 过滤口径一致，红线 6）。"""
    import types as _types
    from forge.stage_context import StageContext
    from forge.stage_orchestrator import StageOrchestrator

    ctx = StageContext()
    o = _types.SimpleNamespace(ctx=ctx)
    ctx.run.build_check[""] = {"checked": True, "per_repo": [
        {"repo": "m", "passed": None, "inconclusive": True,
         "command": "mvn -q -DskipTests compile", "error": "本机环境中找不到命令"},
        {"repo": "n", "passed": False, "command": "npm run build", "error": "boom"},
    ]}
    m = StageOrchestrator._objective_verifications_for_reflection.__get__(o)
    outs = m()
    assert len(outs) == 1
    assert outs[0]["label"] == "本地构建/编译（n）"
    assert outs[0]["passed"] is False


def test_dev_engineer_role_grants_bash_for_build():
    """dev_engineer 的种子工具集必须含裸 Bash：否则 build 阶段模型连编译/查看目录
    都被允许清单挡回（2026-12-18 实测仅 Bash(git diff/status:*) 时 0 文件落地）。"""
    import yaml
    root = Path(__file__).resolve().parents[1]
    data = yaml.safe_load((root / "config" / "agents.yaml").read_text(encoding="utf-8"))
    tools = list((data.get("dev_engineer") or {}).get("allowed_tools") or [])
    assert "Bash" in tools
    assert {"Read", "Write", "Edit", "Bash"} <= set(tools)
