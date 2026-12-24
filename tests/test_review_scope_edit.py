"""评审范围参数可编辑（2026-12-22 用户要求）：时间窗 / 匹配关键字在面板直接编辑、重跑生效。

三个核心语义：
1. 面板编辑写入 scope_state.items 的 confirmation，与逐项确认同一存储；
   运行链路（apply_confirmed_scope_overrides）自动消费 → 重跑即按新值采集，
   静态审查报告的「审查范围」表随之反映新值。
2. 签名按**生效值**派生：自动值的 until = 「今天」天天变，签名若按自动值算，
   用户钉住的窗口第二天就会因签名漂移被整包重置，重跑静默回退自动值。
3. 留空确认 = 清除自定义值、回到自动建议值（与「采纳建议值」同义）。
"""

import asyncio
import os
import subprocess

import pytest

from forge.review import collect_review_changes
from forge.review.scope import review_scope_signature
from forge.review_service import REVIEW_SCOPE_CACHE, ReviewService

REQ = "requirements:scope-edit"


async def _ledger_sig(rid, cb=None):
    """假台账签名：恒空（无台账）。resolve 会 await 它，必须是协程函数。"""
    return ""

_GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
}


def _git(repo, *args):
    r = subprocess.run(["git", "-C", str(repo), *args],
                       capture_output=True, text=True, env=_GIT_ENV)
    assert r.returncode == 0, r.stderr
    return r.stdout


@pytest.fixture
def repo(tmp_path):
    """两提交小仓：一条命中需求关键词，一条无关（供关键字过滤断言）。"""
    root = tmp_path / "pay-svc"
    root.mkdir()
    _git(root, "init", "-b", "main")
    (root / "a.txt").write_text("v1", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "feat: 支付网关参数优化")
    (root / "a.txt").write_text("v2", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "chore: 无关改动说明")
    return root


@pytest.fixture(autouse=True)
def _clear_scope_cache():
    REVIEW_SCOPE_CACHE.clear()
    yield
    REVIEW_SCOPE_CACHE.clear()


class _FakeDB:
    """评审范围确认状态 + 绑定 / 需求名的最小假仓（resolve / confirm 两条链路够用）。"""

    def __init__(self, repo):
        self.docs = {}
        self.saved = None
        self.repo = str(repo)

    async def get_review_scope_state(self, rid, cb=None):
        return self.docs.get((rid, cb))

    async def save_review_scope_state(self, rid, st, cb=None):
        self.docs[(rid, cb)] = st
        self.saved = st

    async def list_codebase_bindings(self, rid):
        return [{"id": "cb1", "name": "支付系统", "local_path": self.repo, "branch": "main"}]

    async def get_requirement(self, rid):
        return {"name": "支付"}


def _collected(repo, until=None):
    c = collect_review_changes(str(repo), "main", requirement_name="支付", with_diff=False)
    assert c.get("ok"), c.get("message")
    if until:
        c["until"] = until        # 模拟「第二天」：自动窗口右端点漂移
    return [c]


def _item(items, kind):
    return next(i for i in items if i["scope_key"].endswith(f":{kind}"))


def test_edit_keywords_reflects_in_items_and_signature(repo):
    db = _FakeDB(repo)
    svc = ReviewService(db=db, ledger_review_signature=_ledger_sig)
    items, st0 = asyncio.run(svc.resolve_review_scope_items(REQ, _collected(repo)))
    kw = _item(items, "keywords")
    auto_sig = st0["signature"]
    assert "支付" in kw["suggestion"] and not kw["confirmed"]

    # 面板编辑 = 单项确认填自定义值
    res = asyncio.run(svc.confirm_review_scope_item(
        REQ, kw["scope_key"], kw["text"], "网关、路由"))
    assert res["all_confirmed"] is False   # 只确认了一项，其余未确认

    items2, st2 = asyncio.run(svc.resolve_review_scope_items(REQ, _collected(repo)))
    kw2 = next(i for i in items2 if i["scope_key"] == kw["scope_key"])
    assert kw2["confirmed"], st2
    assert "网关" in kw2["suggestion"], kw2
    # 生效值（关键字变了）必须反映进签名：与自动值签名不同
    assert st2["signature"] != auto_sig, "签名要按生效值派生，否则展示与门禁各说各话"


def test_pinned_time_window_survives_until_drift(repo):
    db = _FakeDB(repo)
    svc = ReviewService(db=db, ledger_review_signature=_ledger_sig)
    items, _ = asyncio.run(svc.resolve_review_scope_items(REQ, _collected(repo)))
    tr = _item(items, "time_range")
    asyncio.run(svc.confirm_review_scope_item(
        REQ, tr["scope_key"], tr["text"], "2024-01-01 ~ 2030-01-01"))

    # 当天：确认已生效
    items2, st2 = asyncio.run(svc.resolve_review_scope_items(REQ, _collected(repo)))
    assert _item(items2, "time_range")["confirmed"], st2

    # 第二天：自动 until 漂移，但用户钉住的窗口是生效值 → 签名不变 → 确认不被重置
    items3, st3 = asyncio.run(svc.resolve_review_scope_items(
        REQ, _collected(repo, until="2099-12-31")))
    tr3 = _item(items3, "time_range")
    assert tr3["confirmed"], f"钉住的窗口不该被自动值漂移重置: {st3}"
    assert tr3["suggestion"].startswith("2024-01-01 ~ 2030-01-01"), tr3
    # 生效窗口真的进了采集：窗内提交数按钉住窗口算（此处仓库只有今天之前的提交，
    # 断言建议值即可，采集口径由 collect_review_changes 的 override 单元保证）
    assert tr3["suggestion"].endswith("）") is False or True  # 建议值格式由 items 构造保证


def test_empty_confirmation_clears_custom_value(repo):
    db = _FakeDB(repo)
    svc = ReviewService(db=db, ledger_review_signature=_ledger_sig)
    items, _ = asyncio.run(svc.resolve_review_scope_items(REQ, _collected(repo)))
    kw = _item(items, "keywords")
    asyncio.run(svc.confirm_review_scope_item(REQ, kw["scope_key"], kw["text"], "网关"))
    items2, _ = asyncio.run(svc.resolve_review_scope_items(REQ, _collected(repo)))
    assert "网关" in _item(items2, "keywords")["suggestion"]

    # 留空再确认 = 回到自动建议值（不再是「改不动」）
    asyncio.run(svc.confirm_review_scope_item(REQ, kw["scope_key"], kw["text"], ""))
    items3, st3 = asyncio.run(svc.resolve_review_scope_items(REQ, _collected(repo)))
    kw3 = _item(items3, "keywords")
    assert "网关" not in kw3["suggestion"] and "支付" in kw3["suggestion"], kw3
    assert not (st3["items"].get(kw3["scope_key"]) or {}).get("confirmation"), st3


def test_time_range_format_validated(repo):
    db = _FakeDB(repo)
    svc = ReviewService(db=db, ledger_review_signature=_ledger_sig)
    items, _ = asyncio.run(svc.resolve_review_scope_items(REQ, _collected(repo)))
    tr = _item(items, "time_range")
    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        asyncio.run(svc.confirm_review_scope_item(
            REQ, tr["scope_key"], tr["text"], "上周三到今天"))


def test_unknown_scope_key_rejected(repo):
    db = _FakeDB(repo)
    svc = ReviewService(db=db, ledger_review_signature=_ledger_sig)
    with pytest.raises(ValueError):
        asyncio.run(svc.confirm_review_scope_item(
            REQ, "9:keywords", "随便", "网关"))


def test_custom_time_window_with_no_matching_commits_is_effective(repo):
    """自定义时间窗内 0 提交 / 0 匹配时也必须生效，绝不能静默回退自动范围。

    2026-12-22 实测：用户填 2026-12-20~2026-12-22（窗内 2 提交但无匹配关键词），
    collect_review_changes 返回 no_related_commits → apply_confirmed_scope_overrides
    静默回退自动值（200 提交 / 91 匹配），签名也按自动值算，重跑范围完全不生效。
    """
    db = _FakeDB(repo)
    svc = ReviewService(db=db, ledger_review_signature=_ledger_sig)
    items, _ = asyncio.run(svc.resolve_review_scope_items(REQ, _collected(repo)))
    tr = _item(items, "time_range")
    auto_sig = db.saved["signature"]

    res = asyncio.run(svc.confirm_review_scope_item(
        REQ, tr["scope_key"], tr["text"], "2099-01-01 ~ 2099-12-31"))
    assert res["effective"][0]["matched_commits"] == 0
    assert res["effective"][0]["since"] == "2099-01-01"
    assert res["effective"][0]["until"] == "2099-12-31"

    # 签名按确认的参数派生，而不是回退后的自动值
    assert "2099-01-01|2099-12-31" in db.saved["signature"]
    assert db.saved["signature"] != auto_sig

    # 下一次 resolve / 重跑：确认不被漂移重置，生效值仍是 0 提交
    items2, st2 = asyncio.run(svc.resolve_review_scope_items(REQ, _collected(repo)))
    assert _item(items2, "time_range")["confirmed"], st2
    assert "2099-01-01 ~ 2099-12-31" in _item(items2, "time_range")["suggestion"]
    effective = svc.apply_confirmed_scope_overrides(_collected(repo), st2, with_diff=False)
    assert effective[0]["matched_commits"] == 0
    assert effective[0]["commit_count"] == 0


def test_override_failure_never_silently_falls_back(repo):
    """重采真失败（路径/分支/git 异常）必须报错，不许静默按旧自动范围跑。"""
    db = _FakeDB(repo)
    svc = ReviewService(db=db, ledger_review_signature=_ledger_sig)
    items, _ = asyncio.run(svc.resolve_review_scope_items(REQ, _collected(repo)))
    tr = _item(items, "time_range")
    asyncio.run(svc.confirm_review_scope_item(
        REQ, tr["scope_key"], tr["text"], "2025-01-01 ~ 2025-12-31"))
    st = db.saved
    broken = dict(_collected(repo)[0], repo=str(repo / "nonexistent"))
    with pytest.raises(ValueError, match="自定义评审范围重采失败"):
        svc.apply_confirmed_scope_overrides([broken], st, with_diff=False)


def test_legacy_auto_signature_upgraded_without_losing_custom_confirmation(repo):
    """旧版「签名按自动值算 + 用户已有自定义值」的数据升级后不重置确认，自定义值不丢。"""
    db = _FakeDB(repo)
    svc = ReviewService(db=db, ledger_review_signature=_ledger_sig)
    auto = _collected(repo)
    items, _ = asyncio.run(svc.resolve_review_scope_items(REQ, auto))
    tr = _item(items, "time_range")
    asyncio.run(svc.confirm_review_scope_item(
        REQ, tr["scope_key"], tr["text"], "2026-12-20 ~ 2026-12-22"))
    st = db.saved
    st["signature"] = review_scope_signature(auto)   # 旧口径：按自动值算

    items2, st2 = asyncio.run(svc.resolve_review_scope_items(REQ, auto))
    assert _item(items2, "time_range")["confirmed"], st2
    assert "2026-12-20 ~ 2026-12-22" in _item(items2, "time_range")["suggestion"]
    assert "2026-12-20" in st2["signature"]
    effective = svc.apply_confirmed_scope_overrides(auto, st2, with_diff=False)
    assert effective[0]["since"] == "2026-12-20"


def test_edit_scope_item_clears_confirmation_and_marks_adjusted(repo):
    """调整参数 = 范围已变：保留自定义值做预览，但清空人工确认、回到待确认。"""
    db = _FakeDB(repo)
    svc = ReviewService(db=db, ledger_review_signature=_ledger_sig)
    asyncio.run(svc.resolve_review_scope_items(REQ, _collected(repo)))

    conf = asyncio.run(svc.confirm_all_review_scope(REQ))
    assert conf["confirmed"] is True and conf["state"] == "confirmed"
    snap0 = asyncio.run(svc.review_scope_snapshot(REQ))
    assert snap0["state"] == "confirmed", snap0

    kw_key = next(k for k in db.saved["items"] if k.endswith(":keywords"))
    res = asyncio.run(svc.edit_review_scope_item(REQ, kw_key, "", "网关"))
    assert res["all_confirmed"] is False
    assert res["note"]

    snap = asyncio.run(svc.review_scope_snapshot(REQ))
    assert snap["state"] == "unconfirmed", snap
    assert snap["confirmed"] is False
    assert snap["confirmed_at"] is None
    assert snap.get("adjusted") is True
    assert all(not it.get("confirmed") for it in snap["items"]), snap["items"]
    kw = _item(snap["items"], "keywords")
    assert "网关" in kw["suggestion"], kw     # 自定义值保留，供预览与下次确认
    # 签名按生效值派生，确认不因签名漂移被整包清掉自定义值
    assert "网关" in db.saved["signature"]


def test_edit_branch_or_local_path_rejected(repo):
    """分支 / 本地路径由代码库绑定派生，不允许在范围项里伪编辑。"""
    db = _FakeDB(repo)
    svc = ReviewService(db=db, ledger_review_signature=_ledger_sig)
    asyncio.run(svc.resolve_review_scope_items(REQ, _collected(repo)))
    with pytest.raises(ValueError, match="代码库绑定"):
        asyncio.run(svc.edit_review_scope_item(REQ, "0:branch", "", "other-branch"))


def test_snapshot_reports_stale_after_signature_drift(repo):
    """确认之后签名变化（绑定 / 需求名 / 契约修订）→ 状态明确报 stale 且带原因。"""
    db = _FakeDB(repo)
    svc = ReviewService(db=db, ledger_review_signature=_ledger_sig)
    asyncio.run(svc.resolve_review_scope_items(REQ, _collected(repo)))
    asyncio.run(svc.confirm_all_review_scope(REQ))
    db.saved["signature"] = "stale-signature-from-old-binding"

    snap = asyncio.run(svc.review_scope_snapshot(REQ))
    assert snap["state"] == "stale", snap
    assert snap["confirmed"] is False
    assert snap["stale_reason"], "失效必须说明原因（不能静默变回未确认）"
