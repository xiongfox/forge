"""人格与工具：不许让人格指挥模型去调不存在的工具（P1-3）。

事故形态：`code_analyst` 人格曾写「必须使用 `search_code` / `find_files` / `get_file_outline`
/ `view_file` 等工具」，而 design 阶段是 `execution_mode: self`（自研 runner，没有工具、
没有文件系统）。模型于是要么调不通，要么更糟——编造「我已查看该文件」的结论，
产出看起来完全正常。

本组测试守四件事：
1. 校验器能抓到「谈工具 + 反引号 snake_case」的写法，且不误报字段名 / Mermaid class；
2. 装载即校验：库里有问题人格时告警一次（不刷屏），管理端列表能看到问题；
3. 内置种子文件本身是干净的（防止再写回去）；
4. 种子同步按 `updated_by` 分账：只覆盖种子所有的，人工编辑过的跳过。
"""

import logging

import pytest

from forge import role_service
from forge.role_service import (
    apply_seed,
    diff_seed,
    load_registry,
    load_roles,
    persona_tool_issues,
    validate_registry,
)
from tests.conftest import FakeRolesDB


@pytest.fixture(autouse=True)
def _clear_reported():
    role_service._REPORTED_TOOL_ISSUES.clear()
    yield
    role_service._REPORTED_TOOL_ISSUES.clear()


# ---------------------------------------------------------------- 校验器
def test_detects_fake_tool_names():
    prompt = ("**重要提示：** 你必须使用 `search_code`、`find_files` 和 `view_file` "
              "等工具进行搜索，绝不能凭空捏造。")
    assert persona_tool_issues(prompt) == ["search_code", "find_files", "view_file"]


def test_known_tools_are_not_flagged():
    prompt = "你可以使用 `grep` 与 `read` 工具核对文件，也可用 `bash` 执行只读命令。"
    assert persona_tool_issues(prompt) == []


def test_field_names_and_mermaid_classes_are_not_flagged():
    """常见误报源：字段名（camelCase）、Mermaid class（单词）、无「工具」上下文的标识符。"""
    prompt = ("- 使用真实字段名（如 `safetyDays` 而非 `safeDays`）\n"
              "- `class xxx supported` 表示已实现，`pending` 表示待开发\n"
              "- 契约表头 `接口/事件` 不要自创\n")
    assert persona_tool_issues(prompt) == []


def test_builtin_seed_personas_are_clean():
    """内置人格（agents.yaml）不得引用 forge 不提供的工具——改回去就红。"""
    assert validate_registry(load_roles()) == {}


# ---------------------------------------------------------------- 装载即校验
class _DB(FakeRolesDB):
    pass


@pytest.mark.asyncio
async def test_load_registry_warns_once_and_exposes_issue(caplog):
    db = _DB()
    db.roles = {"code_analyst": {
        "role_id": "code_analyst", "label": "代码分析师",
        "system_prompt": "你必须使用 `search_code` 工具搜索代码。",
        "allowed_tools": [], "version": 1, "builtin": True, "updated_by": "seed:agents.yaml",
    }}
    with caplog.at_level(logging.WARNING, logger="forge.role_service"):
        await load_registry(db)
        await load_registry(db)   # 第二次装载：同一问题不再刷屏
    msgs = [r for r in caplog.records if "search_code" in r.getMessage()]
    assert len(msgs) == 1
    assert "code_analyst" in msgs[0].getMessage()

    rows = await role_service.list_roles(db)
    assert rows[0]["persona_tool_issues"] == ["search_code"]


# ---------------------------------------------------------------- 种子同步
_SEED = {
    "a_role": {"label": "A", "system_prompt": "新人格 A"},
    "b_role": {"label": "B", "system_prompt": "新人格 B"},
    "c_role": {"label": "C", "system_prompt": "新人格 C"},
    "d_role": {"label": "D", "system_prompt": "新人格 D"},
}


def _row(rid, prompt, updated_by=None, version=1):
    return {"role_id": rid, "label": rid, "system_prompt": prompt,
            "allowed_tools": [], "version": version, "builtin": True,
            "updated_by": updated_by}


@pytest.mark.asyncio
async def test_diff_seed_classifies_four_actions():
    db = _DB()
    db.roles = {
        # 内容相同 → 不动
        "a_role": _row("a_role", "新人格 A", "seed:agents.yaml"),
        # 内容不同 + 种子所有 → 覆盖
        "b_role": _row("b_role", "旧人格 B", "seed:agents.yaml"),
        # 内容不同 + 人工改过 → 跳过
        "c_role": _row("c_role", "人工写的人格", "张三"),
        # d_role 库里没有 → 新增
    }
    rows = {r["role"]: r for r in await diff_seed(db, _SEED)}
    assert rows["a_role"]["action"] == "skip_same"
    assert rows["b_role"]["action"] == "update"
    assert rows["c_role"]["action"] == "skip_custom"
    assert rows["c_role"]["updated_by"] == "张三"
    assert rows["d_role"]["action"] == "create"


@pytest.mark.asyncio
async def test_apply_seed_does_not_clobber_hand_edited_persona():
    db = _DB()
    db.roles = {
        "b_role": _row("b_role", "旧人格 B", "seed:agents.yaml", version=3),
        "c_role": _row("c_role", "人工写的人格", "张三", version=7),
    }
    out = await apply_seed(db, seed=_SEED)
    assert set(out["written"]) == {"a_role", "b_role", "d_role"}
    # 人工改过的原样保留（含 version）
    assert db.roles["c_role"]["system_prompt"] == "人工写的人格"
    assert db.roles["c_role"]["version"] == 7
    # 种子所有的覆盖时 version 递增，供「这次产出用的是哪版人格」回溯
    assert db.roles["b_role"]["system_prompt"] == "新人格 B"
    assert db.roles["b_role"]["version"] == 4
    assert str(db.roles["b_role"]["updated_by"]).startswith("seed")


@pytest.mark.asyncio
async def test_apply_seed_overwrite_custom_is_explicit_only():
    db = _DB()
    db.roles = {"c_role": _row("c_role", "人工写的人格", "张三", version=7)}
    out = await apply_seed(db, overwrite_custom=True, seed=_SEED)
    assert "c_role" in out["written"]
    assert db.roles["c_role"]["system_prompt"] == "新人格 C"
    assert db.roles["c_role"]["version"] == 8
