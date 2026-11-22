"""文档元信息投影：内容指纹 / 变更摘要 / 导出格式。

这一层是纯函数，但它决定两件容易被低估的事：
- 指纹必须只哈希正文（否则「重传幂等」和「没改动」都识别不出来）；
- 导出必须**正文原样**、元信息只在头部与表格（否则导出的文档与界面看到的不一致）。
"""

from forge.doc_meta import (
    content_hash,
    diff_summary,
    doc_meta_from_revision,
    front_matter,
    render_change_log,
    render_export,
    summarize_diff,
)

DOC = "# 产品设计\n\n## 目标\n\n做一个东西。\n"


def test_content_hash_is_content_only():
    a = content_hash(DOC)
    assert a == content_hash(DOC)
    assert a != content_hash(DOC + "多一行")
    assert len(a) == 32


def test_diff_summary_first_version():
    d = diff_summary("", DOC)
    assert d["first"] is True
    assert d["added_lines"] > 0
    assert "产品设计" in d["added_sections"]


def test_diff_summary_counts_and_sections():
    prev = "# 标题\n\n## 目标\n\n旧内容\n"
    cur = "# 标题\n\n## 目标\n\n新内容\n\n## 验收\n\n- 一条\n"
    d = diff_summary(prev, cur)
    assert d["first"] is False
    assert d["added_lines"] > 0 and d["removed_lines"] > 0
    assert "验收" in d["added_sections"]


def test_summarize_diff_reads_readably():
    assert summarize_diff({"first": True}) == "首版"
    assert summarize_diff({}) == ""
    text = summarize_diff({"added_lines": 3, "removed_lines": 1,
                           "added_sections": ["验收"]})
    assert "+3/-1" in text and "验收" in text
    # 没有任何改动时如实说「无变化」，不编一句「优化了结构」
    assert summarize_diff({"added_lines": 0, "removed_lines": 0}) == "无变化"


def _rev(no, **over):
    rec = {"revision_no": no, "created_at": "2026-11-19T10:00:00",
           "actor_label": "张三", "source": "agent", "node_label": "MacBook-A",
           "model": "claude-sonnet", "status": "current",
           "diff": {"added_lines": 2, "removed_lines": 0}, "content": "正文"}
    rec.update(over)
    return rec


def test_front_matter_quotes_values():
    fm = front_matter({"requirement_id": "requirements:abc", "stage_id": "product_design",
                       "revision_no": 3, "actor_label": "张三", "model": "m",
                       "created_at": "2026-11-19T10:00:00"})
    assert fm.startswith("---") and fm.endswith("---")
    # 含冒号的值必须被引号包住，否则 YAML 解析会把 id 截断成 requirements
    assert 'forge_requirement_id: "requirements:abc"' in fm
    assert "forge_revision: \"3\"" in fm


def test_change_log_marks_current_and_escapes_pipe():
    log = render_change_log([_rev(1, status="superseded"), _rev(2, diff={"first": True})])
    assert "r1" in log and "r2" in log
    assert "✅" in log                     # 当前版本可见
    assert "| 版本 | 时间 | 执行人 |" in log

    evil = render_change_log([_rev(1, actor_label="a|b")])
    assert "a\\|b" in evil                 # 竖线不撕开表格


def test_render_export_keeps_body_intact():
    body = "# 标题\n\n| 表格 | 值 |\n|---|---|\n| a | 1 |\n"
    out = render_export(body, [_rev(1), _rev(2)], {
        "requirement_id": "requirements:abc", "stage_id": "product_design",
        "requirement_name": "调研"})
    assert out.startswith("---")
    assert body.strip() in out            # 正文一个字都没改
    assert "## 变更记录" in out
    assert out.index("## 变更记录") > out.index("| a | 1 |")   # 日志在正文之后


def test_doc_meta_from_revision_prefers_display_fields():
    meta = doc_meta_from_revision(_rev(4, actor_label="李四", node_label="机器B",
                                       execution_id="e1"), stage_id="s")
    assert meta["revision_no"] == 4
    assert meta["actor_label"] == "李四"
    assert meta["node_label"] == "机器B"
    assert meta["execution_id"] == "e1"
    assert meta["stage_id"] == "s"
