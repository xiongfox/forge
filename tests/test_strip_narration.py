"""strip_narration / strip_meta_preamble 测试：确保 Agent 运行状态与自述过程不进文档。"""
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from forge.stage_pending import StagePendingMixin


def test_strip_agent_background_at_top():
    doc = (
        "Agent is running in background, waiting for completion results. "
        "Will proceed with the feasibility report once findings are available.\n\n"
        "# 冶陶购物卡(磁条卡)对接 — 技术可行性调研报告\n\n"
        "## 可行性结论\n主体已实现（约 70% 覆盖）。\n"
    )
    out = StagePendingMixin.strip_narration(doc)
    assert "Agent is running in background" not in out
    assert "waiting for completion results" not in out
    assert "# 冶陶购物卡" in out
    assert "主体已实现" in out


def test_strip_now_i_have_findings():
    doc = (
        "Now I have all the findings. Let me write the complete feasibility report directly.\n\n"
        "## 可行性结论\n结论：主体已实现。\n"
    )
    out = StagePendingMixin.strip_narration(doc)
    assert "Now I have all the findings" not in out
    assert "Let me write the complete" not in out
    assert "结论：主体已实现" in out


def test_strip_narration_in_middle_of_doc():
    doc = (
        "# 调研报告\n\n"
        "## 代码分析\n订单系统已支持磁条卡核销。\n\n"
        "Now I have all the findings. Let me write the summary directly.\n\n"
        "## 结论\n可行。\n"
    )
    out = StagePendingMixin.strip_narration(doc)
    assert "Now I have all the findings" not in out
    assert "# 调研报告" in out
    assert "订单系统已支持磁条卡核销" in out
    assert "## 结论" in out


def test_do_not_strip_legit_prose():
    doc = (
        "# 调研报告\n\n"
        "## 可行性结论\n"
        "基于现有代码，订单系统已支持磁条卡核销功能。\n"
        "下面给出具体的接口清单与字段说明。\n"
    )
    out = StagePendingMixin.strip_narration(doc)
    # “下面给出具体的接口清单” 不应被删（不是报告/分析/文档/草稿开头）
    assert "下面给出具体的接口清单" in out
    assert "订单系统已支持磁条卡核销" in out


def test_do_not_strip_code_fence():
    doc = (
        "# 调研报告\n\n"
        "## 示例代码\n```python\n"
        "def running_in_background():  # 示例函数名包含关键字\n    pass\n"
        "```\n\n"
        "## 结论\n可行。\n"
    )
    out = StagePendingMixin.strip_narration(doc)
    # 代码块内即便含 “running in background” 字样也保留
    assert "running_in_background" in out
    assert "## 结论" in out


def test_strip_meta_preamble_legacy_still_works():
    doc = (
        "Let me analyze the requirement based on the materials.\n\n"
        "## 可行性结论\n可行。\n"
    )
    out = StagePendingMixin.strip_meta_preamble(doc)
    assert "Let me analyze" not in out
    assert "## 可行性结论" in out


def test_collapses_blank_lines():
    doc = (
        "Agent is running in background.\n\n\n\n"
        "# 标题\n\n内容。\n"
    )
    out = StagePendingMixin.strip_narration(doc)
    assert "Agent is running in background" not in out
    # 不应出现 3 个以上连续换行
    assert "\n\n\n" not in out
    assert "# 标题" in out


def test_empty_input():
    assert StagePendingMixin.strip_narration("") == ""
    assert StagePendingMixin.strip_narration("   \n  ") == ""
