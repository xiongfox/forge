"""
code_review 行为基线测试（拆分前锁定确定性逻辑）。

只覆盖「不依赖真实 git 仓库」的部分，确保拆分后行为等价：
- 关键词抽取（bigram / 停用词 / 截断 / 英文 / 空）
- commit 命中判定
- 评审范围签名（稳定排序 + 漂移检测）
- 待确认事项构造（单库 4 项 / 多库展开 / 仅 time_range 与 keywords 带 custom_hint）
- 采集结果 Markdown 格式化（截断标注 / 文件清单上限）
- 仓库/分支校验的早期返回分支（missing_config / invalid_branch，不触 git）
- 裸日期时间窗归一（since 补 00:00:00 / until 补 23:59:59 / 已带时刻原样）
"""

import pytest

from forge import code_review as cr


# ---------- 关键词抽取 ----------

def test_keywords_empty_name():
    assert cr.extract_requirement_keywords("") == []
    assert cr.extract_requirement_keywords("   ") == []


def test_keywords_bigram_for_chinese():
    # 纯中文 >=3 字按二元组滑动切分；停用词剔除；去重保序
    kws = cr.extract_requirement_keywords("订单管理模块")
    assert "订单" in kws
    assert "管理" in kws
    # 「模块」是停用词，按二元组切出后被剔除
    assert "模块" not in kws


def test_keywords_two_char_kept_without_stopword():
    kws = cr.extract_requirement_keywords("支付")
    assert "支付" in kws


def test_keywords_english_whole_word():
    kws = cr.extract_requirement_keywords("Order API v2")
    assert "order" in kws
    assert "api" in kws
    assert "v2" in kws


def test_keywords_stopword_filtered():
    kws = cr.extract_requirement_keywords("新增用户功能")
    # 「新增」「功能」是停用词
    assert "新增" not in kws
    assert "功能" not in kws


def test_keywords_truncated_to_max():
    # 超长名称不应返回超过 MAX_KEYWORDS 个关键词
    name = "订单 支付 用户 管理 报表 登录 权限 配置 消息 网关 缓存 队列 日志 监控 告警"
    kws = cr.extract_requirement_keywords(name)
    assert len(kws) <= cr.MAX_KEYWORDS


def test_commit_matches_no_keywords_means_all():
    assert cr.commit_matches("anything", []) is True


def test_commit_matches_hit_and_miss():
    assert cr.commit_matches("feat: 订单创建接口", ["订单"]) is True
    assert cr.commit_matches("fix: 登录页样式", ["订单"]) is False


# ---------- 评审范围签名 ----------

def test_scope_signature_stable_order():
    # 字典键顺序不同但取值相同 → 签名一致（签名按固定字段顺序拼接，不受 dict 键序影响）
    a = {"repo": "/r", "branch": "main", "since": "2026-01-01", "until": "2026-02-01", "keywords": ["订单", "支付"]}
    b = {"until": "2026-02-01", "since": "2026-01-01", "branch": "main", "repo": "/r", "keywords": ["订单", "支付"]}
    assert cr.review_scope_signature([a]) == cr.review_scope_signature([b])


def test_scope_signature_changes_on_drift():
    a = {"repo": "/r", "branch": "main", "since": "2026-01-01", "until": "2026-02-01", "keywords": ["订单"]}
    b = {"repo": "/r", "branch": "release/1.2", "since": "2026-01-01", "until": "2026-02-01", "keywords": ["订单"]}
    assert cr.review_scope_signature([a]) != cr.review_scope_signature([b])


# ---------- 待确认事项构造 ----------

def test_build_scope_items_single_codebase():
    collected = [{
        "repo": "/repo/a", "repo_name": "a", "branch": "main",
        "since": "2026-01-01", "until": "2026-02-01",
        "keywords": ["订单"], "total_commits": 10,
        "matched_commits": 8, "excluded_commits": 2,
    }]
    items = cr.build_review_scope_items(collected)
    # 单库：4 类 = 4 项
    assert len(items) == 4
    kinds = {it["scope_key"].split(":", 1)[1] for it in items}
    assert kinds == {"branch", "local_path", "time_range", "keywords"}
    # 单库不带库名后缀
    assert all("（" not in it["text"] for it in items)
    # 仅 time_range 与 keywords 带 custom_hint
    by_kind = {it["scope_key"].split(":", 1)[1]: it for it in items}
    assert by_kind["time_range"]["custom_hint"]
    assert by_kind["keywords"]["custom_hint"]
    assert not by_kind["branch"]["custom_hint"]
    assert not by_kind["local_path"]["custom_hint"]


def test_build_scope_items_multi_codebase_suffix():
    collected = [
        {"repo": "/r/a", "repo_name": "a", "branch": "main", "since": "s", "until": "u",
         "keywords": ["x"], "total_commits": 1, "matched_commits": 1, "excluded_commits": 0},
        {"repo": "/r/b", "repo_name": "b", "branch": "dev", "since": "s", "until": "u",
         "keywords": ["y"], "total_commits": 1, "matched_commits": 1, "excluded_commits": 0},
    ]
    items = cr.build_review_scope_items(collected)
    # 多库：每库 4 项 = 8
    assert len(items) == 8
    # 多库带库名后缀
    assert any("（a）" in it["text"] for it in items)
    assert any("（b）" in it["text"] for it in items)
    # scope_key 带库序号
    keys = {it["scope_key"] for it in items}
    assert "0:branch" in keys and "1:branch" in keys


# ---------- Markdown 格式化 ----------

def test_format_code_changes_basic():
    collected = {
        "ok": True, "repo": "/r", "branch": "main",
        "since": "2026-01-01", "until": "2026-02-01",
        "scope_mode": "name_keyword", "requirement_name": "订单", "keywords": ["订单"],
        "total_commits": 10, "matched_commits": 8, "excluded_commits": 2,
        "commit_count": 8, "file_count": 2, "insertions": 5, "deletions": 3,
        "files": ["a.py", "b.py"], "truncated": False,
        "commits": [{"hash": "abc1234def", "date": "2026-01-02", "author": "me", "subject": "feat"}],
        "diff": "line1\nline2",
    }
    text = cr.format_code_changes(collected)
    assert "评审范围" in text
    assert "/r" in text
    assert "a.py" in text
    assert "abc1234" in text
    assert "line1" in text


def test_format_code_changes_truncated_note():
    collected = {
        "ok": True, "repo": "/r", "branch": "main",
        "since": "s", "until": "u", "commit_count": 1, "file_count": 1,
        "insertions": 1, "deletions": 1, "files": ["a.py"], "truncated": True,
        "commits": [], "diff": "x",
    }
    text = cr.format_code_changes(collected)
    assert "截断" in text


def test_format_code_changes_file_cap():
    files = [f"f{i}.py" for i in range(cr.MAX_FILES_IN_PROMPT + 5)]
    collected = {
        "ok": True, "repo": "/r", "branch": "main", "since": "s", "until": "u",
        "commit_count": 1, "file_count": len(files), "insertions": 1, "deletions": 1,
        "files": files, "truncated": False, "commits": [], "diff": "x",
    }
    text = cr.format_code_changes(collected)
    assert f"另有 {5} 个文件未列出" in text


def test_format_code_changes_failed():
    text = cr.format_code_changes({"ok": False, "message": "bad repo"})
    assert "代码采集失败" in text


# ---------- 校验早期返回（不触真实 git） ----------

def test_validate_missing_config():
    r = cr._validate_repo_branch("", "main")
    assert isinstance(r, dict) and r["error"] == "missing_config"
    r2 = cr._validate_repo_branch("/some/path", "")
    assert isinstance(r2, dict) and r2["error"] == "missing_config"


def test_validate_invalid_branch():
    r = cr._validate_repo_branch("/some/path", "-rm -rf")
    assert isinstance(r, dict) and r["error"] == "invalid_branch"


# ---------- 时间窗归一 ----------

def test_normalize_time_bare_date():
    assert cr._normalize_time("2026-10-16", is_end=False) == "2026-10-16 00:00:00"
    assert cr._normalize_time("2026-10-16", is_end=True) == "2026-10-16 23:59:59"


def test_normalize_time_iso_passthrough():
    assert cr._normalize_time("2026-10-16 10:00:00", is_end=True) == "2026-10-16 10:00:00"


def test_normalize_time_empty():
    assert cr._normalize_time("", is_end=True) == ""


# ---------- 评审范围事项的可见性判据（无 build 阶段的流程不许死锁） ----------

def test_review_scope_visible_when_upstream_confirmed():
    """上游已全部确认 → 4 项范围事项该出现在看板（用户才有地方确认它们）。"""
    from forge.review.scope import review_scope_visible

    assert review_scope_visible([]) is True
    assert review_scope_visible(None) is True


def test_review_scope_hidden_while_upstream_unconfirmed():
    """上游未确认 → 不暴露范围确认入口（评审是对上游产出的代码做审查）。"""
    from forge.review.scope import review_scope_visible

    assert review_scope_visible(["build"]) is False
    assert review_scope_visible(["design", "build"]) is False
