"""自研构建（self 模式）工作区工具：路径约束 + 读写改删搜 + 命令执行。"""

import json
from pathlib import Path

import pytest

from forge.self_build_tools import TOOL_SPECS, WorkspaceTools


def _make(tmp_path):
    repo = tmp_path / "order-core"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "App.java").write_text(
        "class App {\n    void pay() {\n        int a = 1;\n    }\n}\n", encoding="utf-8")
    (repo / ".git").mkdir()
    (repo / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "order-core").symlink_to(repo)
    return repo, ws


def _tools(tmp_path, aliases=None):
    repo, ws = _make(tmp_path)
    tools = WorkspaceTools(str(ws), {"order-core": str(repo)}, aliases=aliases)
    return repo, ws, tools


def test_list_files_expands_symlinked_repo(tmp_path):
    _repo, _ws, tools = _tools(tmp_path)
    out = tools.list_files(".")
    assert "./order-core/" in out
    assert "./order-core/src/App.java" in out
    # 跳过依赖 / 元数据目录（node_modules 不出现、.git 不展开）
    assert ".git/HEAD" not in out


def test_read_file_numbered_and_range(tmp_path):
    _repo, _ws, tools = _tools(tmp_path)
    out = tools.read_file("./order-core/src/App.java")
    assert "1\tclass App {" in out
    assert "共 5 行" in out
    out2 = tools.read_file("./order-core/src/App.java", start_line=2, end_line=3)
    assert "2\t    void pay() {" in out2
    assert "1\tclass App" not in out2


def test_single_repo_shorthand_path(tmp_path):
    _repo, _ws, tools = _tools(tmp_path)
    # 单仓库工作区容忍省略 ./slug/ 前缀
    assert "class App" in tools.read_file("src/App.java")


def test_write_replace_delete_roundtrip(tmp_path):
    repo, _ws, tools = _tools(tmp_path)
    r = tools.write_file("./order-core/src/New.java", "class New {}\n")
    assert "已新建" in r and (repo / "src" / "New.java").exists()

    r2 = tools.replace_in_file("./order-core/src/New.java", "class New {}", "class New { int x; }")
    assert "已替换" in r2
    assert (repo / "src" / "New.java").read_text(encoding="utf-8") == "class New { int x; }\n"

    r3 = tools.delete_file("./order-core/src/New.java")
    assert "已删除" in r3 and not (repo / "src" / "New.java").exists()


def test_replace_requires_unique_match(tmp_path):
    repo, _ws, tools = _tools(tmp_path)
    (repo / "dup.txt").write_text("aa\naa\n", encoding="utf-8")
    assert "未找到" in tools.replace_in_file("./order-core/dup.txt", "zz", "yy")
    assert "出现 2 次" in tools.replace_in_file("./order-core/dup.txt", "aa", "bb")
    # 失败不得改动原文件
    assert (repo / "dup.txt").read_text(encoding="utf-8") == "aa\naa\n"


def test_path_escape_is_rejected(tmp_path):
    _repo, _ws, tools = _tools(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    with pytest.raises(Exception) as ei:
        tools.read_file(str(outside))
    assert "不在允许范围" in str(ei.value)
    with pytest.raises(Exception) as ei2:
        tools.read_file("../outside.txt")
    assert "不在允许范围" in str(ei2.value)
    # 经统一入口时转成可读错误文本返回（不抛出）
    assert "不在允许范围" in tools.execute("write_file", {"path": "../escape.txt", "content": "x"})
    assert not (tmp_path / "escape.txt").exists()


def test_git_dir_is_rejected(tmp_path):
    _repo, _ws, tools = _tools(tmp_path)
    assert "禁止访问 .git" in tools.execute("read_file", {"path": "./order-core/.git/HEAD"})
    assert "禁止访问 .git" in tools.execute("write_file", {"path": "./order-core/.git/config", "content": "x"})


def test_alias_maps_real_repo_path_to_sandbox_copy(tmp_path):
    # 模拟隔离副本：workspace/order-core -> 副本；alias 把「原仓库真实路径」映射到副本
    sandbox = tmp_path / "sandbox"
    (sandbox / "src").mkdir(parents=True)
    (sandbox / "src" / "A.java").write_text("class A {}\n", encoding="utf-8")
    real = tmp_path / "real" / "order-core"
    real.mkdir(parents=True)
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "order-core").symlink_to(sandbox)
    tools = WorkspaceTools(str(ws), {"order-core": str(sandbox)},
                           aliases={str(real): str(sandbox)})
    out = tools.read_file(str(real / "src" / "A.java"))
    assert "class A {}" in out
    # 写原仓库路径也必须落在副本，而不是真的写到 real 目录
    tools.write_file(str(real / "src" / "A.java"), "class A { int x; }\n")
    assert "int x" in (sandbox / "src" / "A.java").read_text(encoding="utf-8")
    assert not (real / "src" / "A.java").exists()


def test_search_code_hits_with_line_numbers(tmp_path):
    _repo, _ws, tools = _tools(tmp_path)
    out = tools.search_code(r"int a = 1", ".")
    assert "./order-core/src/App.java:3:" in out
    assert "（未命中）" in tools.search_code(r"not_there_xyz", ".")


def test_run_command_executes_in_repo(tmp_path):
    repo, _ws, tools = _tools(tmp_path)
    out = tools.run_command("pwd")
    assert "退出码: 0" in out
    assert str(repo.resolve()) in out
    assert "退出码: 0" in tools.run_command("echo hi", cwd="./order-core")
    assert "hi" in tools.run_command("echo hi", cwd="./order-core")


def test_run_command_timeout_kills_group(tmp_path):
    _repo, _ws, tools = _tools(tmp_path)
    out = tools.run_command("sleep 30", timeout_s=1)
    assert "命令超时" in out


def test_execute_dispatches_and_never_raises(tmp_path):
    _repo, _ws, tools = _tools(tmp_path)
    assert "已新建" in tools.execute(
        "write_file", json.dumps({"path": "./order-core/x.txt", "content": "ok"}))
    assert "未知工具" in tools.execute("nope", "{}")
    assert "不是合法 JSON" in tools.execute("read_file", "{bad")
    # 越界路径：转成错误文本返回，不抛异常
    assert "不在允许范围" in tools.execute("read_file", {"path": "../../etc/passwd"})


def test_tool_specs_cover_dispatch():
    names = {(t.get("function") or {}).get("name") for t in TOOL_SPECS}
    assert names == {"list_files", "read_file", "search_code", "write_file",
                     "replace_in_file", "delete_file", "run_command"}
