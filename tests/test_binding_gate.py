"""代码可信门禁：绑定分支 ≠ 本地检出分支时，阶段运行在入口被拦截。

为什么值得单独测：这拦的是「不报错、没痕迹、结论看起来跟真的一样」的失真——
台账核验读的是工作区文件，分支不对时「接口在不在」全是拿另一份代码判的。

用例全部构造真实 git 仓库（不 mock 文件系统），因为判据本身就是读 `.git/HEAD`。
"""

import subprocess

import pytest
from conftest import make_orchestrator


def _git(repo, *args):
    subprocess.run(
        ["git", "-C", str(repo), *args], check=True,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def _make_repo(path, branch="main"):
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "-q", "-b", branch, str(path)], check=True,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    _git(path, "config", "user.email", "t@example.com")
    _git(path, "config", "user.name", "tester")
    (path / "README.md").write_text("x", encoding="utf-8")
    _git(path, "add", ".")
    _git(path, "commit", "-qm", "init")
    return path


def _binding(path, branch, cb_id="cb1", name="订单系统"):
    return {
        "id": cb_id,
        "name": name,
        "git_url": "git@example.com:o/r.git",
        "branch": branch,
        "local_path": str(path),
    }


async def _drain(orch, codebase_id=None, limit=4):
    """收集事件；越过分支门禁后可能进入真实 LLM 路径（测试替身没有 llm），
    因此只在门前几条内取值，异常一并吞掉——本用例只关心门禁是否触发。"""
    events = []
    try:
        async for ev in orch.run_stage("research", "req-1", codebase_id=codebase_id):
            events.append(ev)
            if len(events) >= limit:
                break
    except Exception:
        pass
    return events


@pytest.mark.asyncio
async def test_branch_mismatch_blocks_before_any_llm(tmp_path):
    repo = _make_repo(tmp_path / "order", "main")
    _git(repo, "checkout", "-qb", "feature-x")

    orch = make_orchestrator([_binding(repo, "main")])
    events = await _drain(orch)

    gate = [e for e in events if e.get("type") == "binding_untrusted"]
    assert gate, f"分支不一致时必须拦截，实际事件：{events}"
    ev = gate[0]
    assert "feature-x" in ev["message"] and "main" in ev["message"]
    assert ev["bindings"][0]["state"] == "branch_mismatch"
    # 拦截即结束：不应产生任何正文
    assert not any(e.get("content") for e in events)


@pytest.mark.asyncio
async def test_branch_missing_is_also_blocked(tmp_path):
    """绑定分支在本地 / origin 都不存在（分支名写错）——同样是「读的不是该读的那份」。"""
    repo = _make_repo(tmp_path / "order", "main")
    orch = make_orchestrator([_binding(repo, "typo-branch")])
    events = await _drain(orch)

    gate = [e for e in events if e.get("type") == "binding_untrusted"]
    assert gate, f"绑定分支不存在时必须拦截，实际事件：{events}"
    assert gate[0]["bindings"][0]["state"] == "branch_missing"


@pytest.mark.asyncio
async def test_ready_binding_is_not_blocked(tmp_path):
    repo = _make_repo(tmp_path / "order", "main")
    orch = make_orchestrator([_binding(repo, "main")])
    events = await _drain(orch)
    assert not any(e.get("type") == "binding_untrusted" for e in events)


@pytest.mark.asyncio
async def test_scoped_codebase_only_checks_selected_system(tmp_path):
    """指定 codebase_id 时只看该系统：另一个系统分支不对不该阻断本次运行。"""
    bad = _make_repo(tmp_path / "bad", "main")
    _git(bad, "checkout", "-qb", "other")
    good = _make_repo(tmp_path / "good", "main")

    orch = make_orchestrator([
        _binding(bad, "main", "cb1", "订单系统"),
        _binding(good, "main", "cb2", "支付系统"),
    ])
    events = await _drain(orch, codebase_id="cb2")
    assert not any(e.get("type") == "binding_untrusted" for e in events)

    # 换成选中有问题的系统 → 必须拦
    events = await _drain(orch, codebase_id="cb1")
    assert any(e.get("type") == "binding_untrusted" for e in events)
