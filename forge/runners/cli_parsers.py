"""stream-json 事件归一化（多 CLI 兼容）。

Claude Code 的 `--output-format stream-json` 事件形状被不少 CLI 抄了，但**没有一个是
逐字兼容的**：CodeBuddy 用 `type:"message"` + `content[].output_text`，
另有 `function_call` / `function_call_result`；
Trae 的 `--json` 是自有 JSONL。因此不能沿用单一形状的解析器。

本模块把「已知形状」统一折成 forge 内部事件（与 `_parse_claude_stream_event` 同构）：
    str  → 进草稿正文
    dict → thought / notice / usage 等过程事件

设计取舍：宁多认形状、不猜语义。任何**无法识别**的行不抛错、不当作正文（避免把 CLI 的
诊断输出、工具结果 JSON 灌进产出文档），而是交由调用方转 notice 提示——正文宁缺勿脏。
"""

import json
import logging
import re

from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# 文本类 block / 事件的 type 取值（各家叫法不一，统一认）
_TEXT_BLOCK_TYPES = frozenset({
    "text", "output_text", "input_text", "content", "message_text",
})
_THINKING_BLOCK_TYPES = frozenset({
    "thinking", "reasoning", "reasoning_content", "thought",
})
_TOOL_BLOCK_TYPES = frozenset({
    "tool_use", "tool_call", "function_call", "function",
})
_RESULT_EVENT_TYPES = frozenset({"result", "final", "done", "complete", "completed"})

# CLI 把文档写文件被权限拦下时，只回一句「已提交写入、等待权限确认」的元说明。
# 这段说明不是报告正文，绝不能存成草稿；判据刻意收窄：短文本 + 权限确认措辞 + 无标题结构。
_PERMISSION_DENIAL_MARKERS = (
    "awaiting permission confirmation",
    "write was submitted",
    "请授予文件写入权限",
    "授予文件写入权限确认",
)
_REPORT_HEADING_RE = re.compile(r"(^|\n)#{1,3}\s", re.MULTILINE)


def is_tool_permission_denial(text: Any) -> bool:
    """CLI 的最终文本是不是「写文件被拒」的元说明（而非文档正文）。

    只在三者同时成立时判真：短文本、含权限确认措辞、没有 Markdown 标题。
    正常报告里讨论「权限」不会命中——它长且有章节标题。
    """
    if not isinstance(text, str) or not text or len(text) > 2000:
        return False
    lower = text.lower()
    if not any(m.lower() in lower for m in _PERMISSION_DENIAL_MARKERS):
        return False
    return not _REPORT_HEADING_RE.search(text)


def _block_text(blk: Dict[str, Any]) -> str:
    """从内容块里取文本，兼容 text / content / value 等字段名。"""
    for k in ("text", "content", "value", "output"):
        v = blk.get(k)
        if isinstance(v, str) and v:
            return v
    return ""


def _thinking_text(p: Dict[str, Any]) -> str:
    """从思考事件/块里取文本，兼容各家字段名。

    - dsh `--json` 顶层：`{"type":"thinking","text":"..."}`（reasoning block 的 text）
    - Claude 顶层：`{"type":"thinking","thinking":"..."}`
    - OpenAI 系：`reasoning_content` / `reasoning`
    - 嵌套 thinking block：`thinking` / `text`
    """
    for k in ("text", "thinking", "reasoning_content", "reasoning", "content"):
        v = p.get(k)
        if isinstance(v, str) and v:
            return v
    return ""


def _usage_event(p: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """提取 token 用量，兼容 Anthropic（input/output_tokens）与 OpenAI（prompt/completion_tokens）。"""
    usage = p.get("usage") or (p.get("message") or {}).get("usage")
    if not isinstance(usage, dict):
        return None
    prompt_tokens = int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0)
    completion_tokens = int(usage.get("output_tokens") or usage.get("completion_tokens") or 0)
    if not prompt_tokens and not completion_tokens:
        return None
    ev: Dict[str, Any] = {
        "type": "usage",
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": int(usage.get("total_tokens") or (prompt_tokens + completion_tokens)),
    }
    cache_read = int(usage.get("cache_read_input_tokens") or 0)
    cache_creation = int(usage.get("cache_creation_input_tokens") or 0)
    if cache_read or cache_creation:
        ev["cache_read_tokens"] = cache_read
        ev["cache_creation_tokens"] = cache_creation
    cost = p.get("total_cost_usd", p.get("cost_usd"))
    if cost is not None:
        try:
            ev["cost_usd"] = float(cost)
        except (TypeError, ValueError):
            pass
    return ev


def _content_blocks(p: Dict[str, Any]) -> List[Dict[str, Any]]:
    """收集一行事件里所有内容块：message.content / content / output[].content。"""
    blocks: List[Dict[str, Any]] = []

    def _extend(raw) -> None:
        if isinstance(raw, list):
            blocks.extend(b for b in raw if isinstance(b, dict))
        elif isinstance(raw, str) and raw.strip():
            # content 直接是字符串（部分 CLI 的简化形状）
            blocks.append({"type": "text", "text": raw})

    _extend((p.get("message") or {}).get("content"))
    _extend(p.get("content"))
    for item in (p.get("output") or []):
        if isinstance(item, dict):
            _extend(item.get("content"))
            if item.get("type") in _TEXT_BLOCK_TYPES:
                blocks.append(item)
    return blocks


def parse_stream_event(p: Dict[str, Any], doc_mode: bool) -> List[Any]:
    """把一行 JSON 事件归一化为 forge 内部事件列表。

    doc_mode=True（文档类阶段）：中间轮文本只作过程展示（thought），正文由调用方取
        「最终 result 文本」；无 result 事件时用中间文本兜底拼接。
    doc_mode=False（构建类阶段）：文本一律进正文（构建过程本身是交付物的一部分）。
    """
    events: List[Any] = []
    if not isinstance(p, dict):
        return events

    et = str(p.get("type") or "").strip()

    # ---- 1. 最终结果事件 ----
    if et in _RESULT_EVENT_TYPES or (isinstance(p.get("result"), str) and p.get("result")):
        text = p.get("result")
        if not isinstance(text, str):
            text = _block_text(p)
        if text:
            if doc_mode:
                # 文档类：正文只取最终结果纯文本，不加「执行完成」前缀（避免污染文档）
                events.append(text)
            else:
                events.append(f"\n\n---\n## ✅ 执行完成\n\n{text}\n")
        uv = _usage_event(p)
        if uv:
            events.append(uv)
        return events

    # ---- 1.4 Codex JSONL item 事件（traecli --json；codex-rs 系）----
    # traecli 是 codex-rs fork，`--json` 输出标准 Codex JSONL：
    #   {"type":"item.completed","item":{"type":"reasoning","text":"..."}}      → 思考
    #   {"type":"item.completed","item":{"type":"agent_message","text":"..."}}  → 最终正文
    #   {"type":"turn.completed","usage":{...}}                                 → token 用量
    # 正文/思考都在 item 里而非顶层，_content_blocks 取不到，故单独识别。
    if et in ("item.completed", "item.started", "item.updated"):
        item = p.get("item")
        if isinstance(item, dict):
            itype = str(item.get("type") or "").strip()
            if itype == "reasoning":
                th = _thinking_text(item)
                if th:
                    events.append({"type": "thought", "text": th, "src": "thinking"})
            elif itype == "agent_message" and et == "item.completed":
                text = _thinking_text(item)  # item.text 是最终答复
                if text:
                    events.append(text if doc_mode else f"\n\n---\n## ✅ 执行完成\n\n{text}\n")
            # command_execution / file_change / mcp_tool_call 等只作过程，不进正文
        return events
    if et in ("turn.completed", "turn.failed"):
        uv = _usage_event(p)
        if uv:
            events.append(uv)
        return events

    # ---- 1.5 顶层思考事件（dsh --json / 部分 CLI 的 reasoning）----
    # dsh 的 `--json` 把推理投影成顶层 {"type":"thinking","text":...}（见其
    # json-stream 实现：assistant/message 里 type=reasoning 的 block 投影而来），
    # 而不是嵌在 message.content 里——_content_blocks 取不到，曾导致思考过程全部丢失。
    # src=thinking 让调用方区分「模型推理」与「assistant_text 兜底正文」：doc_mode 下
    # 只有后者会被累加成草稿，thinking 永远只作过程展示，不污染产出。
    if et in _THINKING_BLOCK_TYPES:
        th = _thinking_text(p)
        if th:
            events.append({"type": "thought", "text": th, "src": "thinking"})
        return events

    # ---- 2. 消息 / 内容块事件 ----
    blocks = _content_blocks(p)
    role = str(p.get("role") or (p.get("message") or {}).get("role") or "")

    for blk in blocks:
        btype = str(blk.get("type") or "").strip()
        if btype in _THINKING_BLOCK_TYPES:
            th = _thinking_text(blk)
            if th:
                events.append({"type": "thought", "text": th, "src": "thinking"})
            continue
        if btype in _TOOL_BLOCK_TYPES:
            name = blk.get("name") or (blk.get("function") or {}).get("name") or "tool"
            if doc_mode:
                events.append({"type": "notice", "text": f"🔧 工具调用: {name}"})
            else:
                events.append(f"\n> 🔧 **工具调用**: {name}\n")
            continue
        if btype in _TEXT_BLOCK_TYPES:
            text = _block_text(blk)
            if not text:
                continue
            # 用户输入回显（部分 CLI 会把 prompt 作为 input_text 回吐）不算产出
            if role in ("user", "human") or btype == "input_text":
                continue
            if doc_mode:
                events.append({"type": "thought", "text": text, "src": "assistant_text"})
            else:
                events.append(text)

    # 部分 CLI 用顶层 delta 表示流式增量
    delta = p.get("delta")
    if isinstance(delta, str) and delta and et in ("content_block_delta", "delta", ""):
        if doc_mode:
            events.append({"type": "thought", "text": delta, "src": "assistant_text"})
        else:
            events.append(delta)

    # token 用量与正文同在一行事件里很常见（OpenAI 风格 message 带 usage），
    # 不能因为「已有正文」就丢弃——否则多执行器路径的 token 统计恒为 0。
    uv = _usage_event(p)
    if uv:
        events.append(uv)
    return events


def extract_final_text(path: str) -> str:
    """读取「最后一条消息」落盘文件（Trae `--output-last-message`）。

    文件可能不存在（CLI 未产出 / 参数不生效），返回空串由调用方决定如何提示。
    """
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return (f.read() or "").strip("\n")
    except FileNotFoundError:
        return ""
    except Exception as e:  # pragma: no cover - 读取失败不应打断整个阶段
        logger.warning(f"读取执行器最终消息文件失败（{path}）: {e}")
        return ""


def try_parse_json_line(line: str) -> Optional[Dict[str, Any]]:
    """解析一行 JSON；非 JSON（CLI 人读日志混流）返回 None。"""
    s = (line or "").strip()
    if not s or not (s.startswith("{") or s.startswith("[")):
        return None
    try:
        obj = json.loads(s)
    except (json.JSONDecodeError, ValueError):
        return None
    if isinstance(obj, list):
        # Trae 的 JSONL 事件是数组形式的（["type":"tool", ...] 这类非标准结构解析不出来，
        # 但标准数组能解析）；取第一个 dict 元素，其余忽略。
        return obj[0] if obj and isinstance(obj[0], dict) else None
    return obj if isinstance(obj, dict) else None
