"""Claude Code 执行器 stdout 的 stream-json 协议解析单测（第一批 D1 锁）。

覆盖：
- 五种核心事件样例的解析（assistant/text、thinking、tool_use、result+usage、坏行）
- doc_mode（文档类阶段）与 build 模式（edit_files）的差异
- A1: result 事件内 usage 的 token 映射 + total_cost_usd → cost_usd 提取
- B1: 解析失败行 → notice 事件，绝不进草稿正文
- 回归护栏：仿真 _run_shell_stream 的解析+分发，断言坏行不入草稿、usage 落库（含 cost）
"""
import json

from forge.stage_runners import (
    _parse_claude_stream_event,
    _parse_claude_result,
    _bad_line_event,
)
from forge.runners.cli_parsers import is_tool_permission_denial
from forge.stage_constants import _acc_usage


def test_permission_denial_note_is_not_a_document():
    """CLI 写文件被拒的那句英文/中文说明不能当阶段产出。"""
    assert is_tool_permission_denial(
        "The report has been written to 支付系统线上支付流程调研报告.md in the working "
        "directory. The write was submitted but is awaiting permission confirmation."
    )
    assert is_tool_permission_denial("如需查看完整 Markdown 文档内容，请授予文件写入权限确认。")


def test_real_report_discussing_permission_is_not_false_positive():
    report = "# 需求调研报告\n\n## 权限设计\n文件写入权限需要单独申请，见上文。"
    assert not is_tool_permission_denial(report)
    assert not is_tool_permission_denial("")


# ---------- 纯函数：五种样例 ----------

def test_assistant_text_doc_mode_is_thought_not_body():
    p = {"type": "assistant", "message": {"content": [{"type": "text", "text": "中间轮复述"}]}}
    evs = _parse_claude_stream_event(p, doc_mode=True)
    assert evs == [{"type": "thought", "text": "中间轮复述", "src": "assistant_text"}]


def test_assistant_text_build_mode_is_body_str():
    p = {"type": "assistant", "message": {"content": [{"type": "text", "text": "正文片段"}]}}
    evs = _parse_claude_stream_event(p, doc_mode=False)
    assert evs == ["正文片段"]


def test_thinking_event():
    p = {"type": "thinking", "thinking": "我在想"}
    evs = _parse_claude_stream_event(p, doc_mode=True)
    assert evs == [{"type": "thought", "text": "我在想", "src": "thinking"}]


def test_tool_use_doc_mode_is_notice_build_mode_is_body():
    p = {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Edit"}]}}
    doc = _parse_claude_stream_event(p, doc_mode=True)
    build = _parse_claude_stream_event(p, doc_mode=False)
    assert doc == [{"type": "notice", "text": "🔧 工具调用: Edit"}]
    assert build == ["\n> 🔧 **工具调用**: Edit\n"]


def test_result_with_usage_and_cost():
    p = {
        "type": "result",
        "result": "最终产出",
        "usage": {"input_tokens": 100, "output_tokens": 40, "total_tokens": 140},
        "total_cost_usd": 0.0123,
    }
    evs = _parse_claude_result(p, doc_mode=True)
    # doc_mode: 纯文本正文 + usage 事件
    assert evs[0] == "最终产出"
    usage_ev = evs[1]
    assert usage_ev["type"] == "usage"
    assert usage_ev["prompt_tokens"] == 100
    assert usage_ev["completion_tokens"] == 40
    assert usage_ev["total_tokens"] == 140
    assert usage_ev["cost_usd"] == 0.0123
    assert isinstance(usage_ev["cost_usd"], float)


def test_result_usage_without_cost_and_without_total():
    p = {"type": "result", "result": "x", "usage": {"input_tokens": 7, "output_tokens": 3}}
    evs = _parse_claude_result(p, doc_mode=False)
    usage_ev = evs[-1]
    assert usage_ev["prompt_tokens"] == 7
    assert usage_ev["completion_tokens"] == 3
    assert usage_ev["total_tokens"] == 10  # 回退为 input+output
    assert "cost_usd" not in usage_ev


def test_result_without_usage_emits_no_usage_event():
    p = {"type": "result", "result": "只有正文"}
    evs = _parse_claude_result(p, doc_mode=True)
    assert evs == ["只有正文"]


# ---------- P0-1 / M1-1：失败语义闭环 ----------

def test_result_is_error_is_fatal_and_not_body():
    """result 事件 is_error=true（如 error_max_turns）→ fatal error，且结果文本不进正文。

    此前完全没读 is_error，exit 0 但 is_error=true 被当正常产出、阶段谎报完成（报告 R4）。
    """
    p = {"type": "result", "result": "中途叙述文本", "is_error": True,
         "subtype": "error_max_turns"}
    evs = _parse_claude_result(p, doc_mode=True)
    # 不得有 str 正文（错误文本不是产出）
    assert not any(isinstance(e, str) for e in evs), evs
    errs = [e for e in evs if isinstance(e, dict) and e.get("type") == "error"]
    assert len(errs) == 1
    assert errs[0]["fatal"] is True
    assert errs[0]["subtype"] == "error_max_turns"
    assert "error_max_turns" in errs[0]["error"]


def test_result_is_error_false_keeps_normal_body():
    """is_error 显式为 false 时行为与旧版一致（正文照常入草稿）。"""
    p = {"type": "result", "result": "正式产出", "is_error": False}
    evs = _parse_claude_result(p, doc_mode=True)
    assert "正式产出" in evs
    assert not any(isinstance(e, dict) and e.get("fatal") for e in evs)


def test_bad_line_event_is_notice_and_truncated():
    bad = "x" * 500
    ev = _bad_line_event(bad)
    assert ev["type"] == "notice"
    assert bad[:200] in ev["text"]
    assert len(ev["text"]) < len(bad) + 50  # 截断，不带原始 500 字符全量
    # 坏行不可作为正文（str），必须是 dict 事件（不进草稿）
    assert isinstance(ev, dict)


# ---------- 回归护栏：仿真解析+分发（与 _run_shell_stream / orchestrator shell 分支一致）----------

def _simulate_shell_stream(raw_lines, doc_mode):
    """复刻 _run_shell_stream 的解析+分发（与 orchestrator shell 分支规则一致）。

    返回 (draft: str, usage_acc: dict)。用于回归护栏：
    B1 坏行不入草稿、A1 usage 落库（含 cost_usd）。
    """
    buf = []
    usage_acc = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "cost_usd": 0.0}
    for raw in raw_lines:
        line = raw.strip()
        if not line:
            continue
        try:
            p = json.loads(line)
        except json.JSONDecodeError:
            _bad_line_event(line)  # B1: notice，不进草稿
            continue
        for ev in _parse_claude_stream_event(p, doc_mode):
            if isinstance(ev, str):
                buf.append(ev)             # 正文进草稿
            elif ev.get("type") == "usage":
                _acc_usage(usage_acc, ev)  # A1: usage 落库
            # thought/notice 不进草稿
    return "".join(buf), usage_acc


def test_bad_line_never_enters_draft_b1():
    lines = [
        "this is not json and looks like a diagnostic message",
        json.dumps({"type": "result", "result": "正式产出",
                    "usage": {"input_tokens": 10, "output_tokens": 5},
                    "total_cost_usd": 0.004}),
    ]
    draft, usage = _simulate_shell_stream(lines, doc_mode=True)
    assert draft == "正式产出"
    assert "this is not json" not in draft  # B1: 坏行绝不进草稿
    assert usage["prompt_tokens"] == 10
    assert usage["completion_tokens"] == 5
    assert usage["cost_usd"] == 0.004


def test_doc_mode_result_is_only_body_bad_lines_excluded():
    lines = [
        json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "中间复述"}]}}),
        "garbage line mixed in",
        json.dumps({"type": "result", "result": "# 文档",
                    "usage": {"input_tokens": 1, "output_tokens": 2, "total_tokens": 3}}),
    ]
    draft, usage = _simulate_shell_stream(lines, doc_mode=True)
    assert draft == "# 文档"          # 仅 result 正文；中间复述是 thought 不进草稿
    assert "garbage" not in draft      # 坏行不入草稿
    assert usage["total_tokens"] == 3
