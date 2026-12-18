"""构建变更一致性门禁：执行器声称完成、但 git 工作区零变更 → 拦截确认。

对应改造项 M3：build 是唯一真实改码的阶段，却长期缺一道「存在性」门禁——
改了没改、改没改到，git status 是权威源。这条门禁锁住的是最贵的一类假成功：
CLI 跑完、返回成功、正文写满「已完成」，磁盘上却一行代码没变。

三条语义必须锁死：
  1. checked=true 且 added/modified/deleted 全空 → 拦（零变更就是零变更，不可豁免）；
  2. checked=false（git 检测失败 / 跳过，如非 git 仓库）→ 不拦（不存在假成功信号，
     前端本就回落展示构建文档）；
  3. changed_files 缺失（None，如 confirm_without_run 外部完成路径）→ 不拦。
"""

import pytest

from forge.stage_gate import UpstreamPendingError
from forge.stage_config import BUILD_CHANGE_KEY

from conftest import CB_ORDER, REQ, make_orchestrator


def _seed_upstream_confirmed(orch):
    """铺齐 build 的上游（research/plan/design 全部 confirmed），使确认能走到变更一致性检查。"""
    orch.state.put("research", CB_ORDER, "# 调研", status="confirmed")
    orch.state.put("plan", CB_ORDER, "# 规划", status="confirmed")
    orch.state.put("design", CB_ORDER, "# 设计", status="confirmed")


def _seed_build_draft(orch, changed_files):
    """给 build 铺一条 draft + 指定 changed_files（None 表示不写该字段，模拟未检测）。"""
    extra = {} if changed_files is None else {"changed_files": changed_files}
    # build 已有章节契约（构建变更说明 / 验证结果）：seed 内容补齐两章，
    # 本文件只测「变更一致性」门禁本身，不混入章节门禁的断言。
    orch.state.put("build", CB_ORDER,
                   "# 构建完成\n\n## 构建变更说明\n\n见变更清单。\n\n## 验证结果\n\n通过。\n",
                   status="draft", **extra)


def _zero_change():
    return {"checked": True, "added": [], "modified": [], "deleted": [], "per_repo": []}


def _with_change():
    return {"checked": True, "added": ["a.java"], "modified": [], "deleted": [],
            "per_repo": [{"repo": "订单系统", "added": ["a.java"], "modified": [], "deleted": []}]}


async def test_zero_change_blocks_confirm(orch):
    _seed_upstream_confirmed(orch)
    _seed_build_draft(orch, _zero_change())
    with pytest.raises(UpstreamPendingError) as ei:
        await orch.confirm_stage(REQ, "build", codebase_id=CB_ORDER)
    block = ei.value.pending[BUILD_CHANGE_KEY]
    assert block["name"] == "构建变更一致性"
    assert block["reason"] == "zero_change"
    assert any("未检测到任何代码变更" in it["text"] for it in block["items"])


async def test_with_change_does_not_block(orch):
    _seed_upstream_confirmed(orch)
    _seed_build_draft(orch, _with_change())
    # 有变更 → 不应因变更一致性被拦。这里用「不是 BUILD_CHANGE_KEY 阻塞」来断言：
    # 变更一致性通过后，可能因其它门禁（如反思/契约回归）拦截，但绝不能是 build_change。
    try:
        await orch.confirm_stage(REQ, "build", codebase_id=CB_ORDER)
    except UpstreamPendingError as e:
        assert BUILD_CHANGE_KEY not in e.pending


async def test_missing_changed_files_does_not_block(orch):
    _seed_upstream_confirmed(orch)
    _seed_build_draft(orch, None)  # 未检测（confirm_without_run 外部完成等路径）
    try:
        await orch.confirm_stage(REQ, "build", codebase_id=CB_ORDER)
    except UpstreamPendingError as e:
        assert BUILD_CHANGE_KEY not in e.pending


async def test_unchecked_git_detection_does_not_block(orch):
    _seed_upstream_confirmed(orch)
    _seed_build_draft(orch, {"checked": False, "added": [], "modified": [],
                             "deleted": [], "per_repo": []})
    try:
        await orch.confirm_stage(REQ, "build", codebase_id=CB_ORDER)
    except UpstreamPendingError as e:
        assert BUILD_CHANGE_KEY not in e.pending


async def test_non_writes_code_stage_never_blocks(orch):
    # research 不是 writes_code 阶段：即便（异常地）带零变更 changed_files，也不该拦。
    orch.state.put("research", CB_ORDER, "# 调研", status="draft",
                   changed_files=_zero_change())
    try:
        await orch.confirm_stage(REQ, "research", codebase_id=CB_ORDER)
    except UpstreamPendingError as e:
        assert BUILD_CHANGE_KEY not in e.pending
