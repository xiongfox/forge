"""doc 类阶段执行器「只读探索模式」测试（2026-11-24 事故回归锁）。

事故链：doc 分支曾以空 scratch + `--tools ""` 全禁用运行，却又注入代码路径白名单；
模型被禁工具后有 CLI 工具 schema 的记忆，把拟执行的探索写成伪 <Grep>/<Read> 文本
标签、停在「第一步」——空话被当 research 产出落库标 success。

修复三层（本文件锁前两层，doc 分支行为由 wiring 断言覆盖）：
1. 只读工作区：绑定代码库 symlink 进临时目录（目录名与 build slug 规则一致）；
2. readonly_tools：claude/codebuddy 声明只读集，trae/dsh 必须为 None（不猜工具名）；
3. 伪工具标签防线：产出含 <Grep> 类标记 → run 判失败，绝不落库标 success。
"""
import shutil
from pathlib import Path

import pytest

from forge.cli_executors import get_executor
from forge.runners.runners_shell import (
    RunnersShellMixin,
    _PERMISSION_PLEA_RE,
    _PSEUDO_TOOL_TAG_RE,
)
from forge.runners.runners_workspace import RunnersWorkspaceMixin


@pytest.fixture
def two_repos(tmp_path):
    """两个本地「绑定库」：一个可用（jy-after-sale），一个 local_path 失效。"""
    repo = tmp_path / "jy-after-sale"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "Demo.java").write_text("class Demo {}\n", encoding="utf-8")
    return [
        {"id": "cb1", "name": "售后服务", "local_path": str(repo)},
        {"id": "cb2", "name": "订单系统", "local_path": str(tmp_path / "nonexistent")},
    ]


def test_readonly_workspace_mounts_by_real_dirname(two_repos, tmp_path):
    """可用库按真实目录名挂载（与 build slug 规则一致，证据路径跨阶段语义相同）；
    local_path 失效的库跳过、不阻断。"""
    m = RunnersWorkspaceMixin()
    wp, mounted = m._prepare_readonly_workspace("requirements:demo", two_repos)
    try:
        assert wp and mounted == ["jy-after-sale"]
        assert Path(wp, "jy-after-sale", "src", "Demo.java").exists()
    finally:
        shutil.rmtree(wp, ignore_errors=True)


def test_readonly_workspace_falls_back_when_nothing_mountable(two_repos):
    """全部不可挂载 → (None, [])，调用方回落旧行为（scratch + 禁工具文案）。"""
    m = RunnersWorkspaceMixin()
    wp, mounted = m._prepare_readonly_workspace(
        "requirements:demo", [two_repos[1]])
    assert wp is None and mounted == []


def test_pseudo_tool_tag_detection():
    """防线正则：伪工具标签（含参数形态 / 自闭合 / 成对）命中；正文合法标签不误伤。"""
    bad = ('让我先探索关键的实现。\n\n'
           '<Grep glob="*.java" pattern="aliPayWayList" glob="*.java">\n</Grep>\n'
           '<Read pattern="AliPayCalculator">\n</Read>')
    assert _PSEUDO_TOOL_TAG_RE.search(bad)
    # 正文合法的 HTML / mermaid 标签不得误伤
    clean = ("## 代码分析\n\n流程如下 <br/> 换行演示，节点 A[\"流程(OLD)\"] --> B；"
             "引用 `OrderService.pay()` 完成。<div>示例</div>")
    assert not _PSEUDO_TOOL_TAG_RE.search(clean)


def test_doc_branch_sources_wire_readonly_mode():
    """doc 分支 wiring 源码断言：只读挂载 + 工具集 + 规则块切换 + 伪标签防线齐全。"""
    import inspect
    src = inspect.getsource(RunnersShellMixin._run_shell_stage)
    assert "_prepare_readonly_workspace" in src
    assert "allowed_tools = list(ex.readonly_tools)" in src
    assert "_SHELL_DOC_OUTPUT_RULES" in src
    assert "_PSEUDO_TOOL_TAG_RE.search" in src
    assert "_PERMISSION_PLEA_RE.search" in src
    # 旧空 scratch 仍保留为回落路径（无可挂载库时）
    assert "forge_shell_" in src


def test_readonly_permission_mode_declared():
    """claude/codebuddy 声明 bypassPermissions（实测 --permission-mode 支持），
    trae/dsh 不猜、留 None。"""
    assert get_executor("claude").readonly_permission_mode == "bypassPermissions"
    assert get_executor("codebuddy").readonly_permission_mode == "bypassPermissions"
    assert get_executor("trae").readonly_permission_mode is None
    assert get_executor("dsh").readonly_permission_mode is None


def test_permission_mode_injected_only_with_readonly_tools():
    """只读模式注入 --permission-mode bypassPermissions；无只读白名单时绝不注入
    （避免非只读场景意外放开权限）。"""
    ex = get_executor("codebuddy")
    argv = ex.build_argv("codebuddy", "PROMPT", model="",
                         allowed_tools=list(ex.readonly_tools), edit_files=False,
                         disable_tools=False,
                         permission_mode=ex.readonly_permission_mode)
    assert argv[argv.index("--permission-mode") + 1] == "bypassPermissions"
    # 白名单仍锁死只读集（bypass 只免确认，不放开写工具）
    assert argv[argv.index("--allowedTools") + 1] == "Read,Grep,Glob"
    # 未传 permission_mode 时无该参数
    argv2 = ex.build_argv("codebuddy", "PROMPT", model="")
    assert "--permission-mode" not in argv2


def test_run_shell_stream_wires_permission_mode():
    """_run_shell_stream 按用途取权限模式：只读探索用 readonly_permission_mode，
    build（edit_files=True）用 build_permission_mode（非交互 -p 下 default 会拒 Edit/Write）。"""
    import inspect
    src = inspect.getsource(RunnersShellMixin._run_shell_stream)
    assert "_readonly_mode = (allowed_tools and not edit_files) or None" in src
    assert "if edit_files:" in src
    assert "perm_mode = ex.build_permission_mode" in src
    assert "perm_mode = ex.readonly_permission_mode if _readonly_mode else None" in src
    assert "permission_mode=perm_mode" in src


def test_build_permission_mode_declared_and_injected():
    """claude/codebuddy 的 build 阶段必须带 --permission-mode bypassPermissions
    （2026-12-18：不传时 codebuddy 构建全程 Edit/Write/Bash 被拒 → 0 文件落地）；
    trae 由 build_args 的 workspace-write 限权、dsh 无此参数，均不猜。"""
    for cid in ("claude", "codebuddy"):
        ex = get_executor(cid)
        assert ex.build_permission_mode == "bypassPermissions"
        argv = ex.build_argv(ex.bins[0], "P", edit_files=True,
                             permission_mode=ex.build_permission_mode)
        assert argv[argv.index("--permission-mode") + 1] == "bypassPermissions"
    for cid in ("trae", "dsh"):
        assert get_executor(cid).build_permission_mode is None


def test_permission_plea_detection():
    """防线正则：CLI 授权求助话术（用户实测贴文形态）命中；正常调研正文不误伤。"""
    plea = ("I'm encountering permission denials on the core tools (Bash, Glob, Read) "
            "needed to explore the codebase. Please choose one of the following: "
            "Re-run with permissions bypassed: codebuddy -p -y ... or permanently "
            "allow tools in your permissions.allow list in settings.")
    assert _PERMISSION_PLEA_RE.search(plea)
    # 业务正文即便讨论「权限」设计也不得命中
    clean = ("## 权限模型\n\n系统采用 RBAC，涉及 permissions 表与角色绑定；"
             "证据：src/main/java/com/x/AuthService.java:34")
    assert not _PERMISSION_PLEA_RE.search(clean)
