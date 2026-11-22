"""文档元信息：内容指纹、变更摘要、导出投影（**纯文本，无 IO、无存储依赖**）。

## 为什么执行人 / 变更日志不拼进 AI 生成的正文

拼进正文会同时坏三件事：

1. **污染 `content_hash`**——同一份内容每次生成都带不同时间戳，无法判重；
2. **污染下一次提示词**——下游模型会看到「上一轮的生成记录」，开始模仿它；
3. **污染 diff**——版本之间真正的改动被元信息噪声淹没。

所以署名与日志**结构化存在 revision 记录上**，只在展示 / 导出时合成。
正文永远是模型（或人）写的那份内容本身。
"""

import hashlib
import json
import re
from difflib import SequenceMatcher
from typing import Any, Dict, List, Optional

# 来源闭集：谁写的这一版
SOURCE_LABELS = {
    "agent": "自动生成",
    "manual": "人工编辑",
    "fix": "修复重跑",
    "repair": "自愈补章",
    "adopt": "采用历史版本",
}

_HEADING_RE = re.compile(r"^(#{1,4})\s+(.+?)\s*$", re.MULTILINE)


def content_hash(text: Optional[str]) -> str:
    """正文指纹（sha256 前 32 位）。

    只哈希正文本身：同一份内容由不同节点、不同执行人产出时指纹一致，
    这正是「重传幂等」与「用户没真正改动」两种情形能被识别的前提。
    """
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:32]


def _sections(text: Optional[str]) -> List[str]:
    return [m.group(2).strip() for m in _HEADING_RE.finditer(text or "")]


def diff_summary(prev_text: Optional[str], cur_text: Optional[str]) -> Dict[str, Any]:
    """版本间的客观改动摘要（行数 + 增删章节）。

    刻意**不调用 LLM 写自然语言摘要**：贵、慢，而且会把「没改什么」编成「改了什么」。
    这里只给可复算的数字与标题差异，读者自己看。
    """
    prev_lines = (prev_text or "").splitlines()
    cur_lines = (cur_text or "").splitlines()
    added = removed = 0
    for tag, i1, i2, j1, j2 in SequenceMatcher(None, prev_lines, cur_lines).get_opcodes():
        if tag in ("insert", "replace"):
            added += j2 - j1
        if tag in ("delete", "replace"):
            removed += i2 - i1
    prev_sec, cur_sec = _sections(prev_text), _sections(cur_text)
    added_sec = [s for s in cur_sec if s not in prev_sec]
    removed_sec = [s for s in prev_sec if s not in cur_sec]
    return {
        "added_lines": added,
        "removed_lines": removed,
        "added_sections": added_sec[:12],
        "removed_sections": removed_sec[:12],
        # first=True 表示这是该阶段的首版（没有可比的上一版），前端据此不显示「+N 行」
        "first": not (prev_text or "").strip(),
    }


def summarize_diff(diff: Dict[str, Any]) -> str:
    """把 diff 字典压成一行中文（导出表格用）。没有改动就如实写「无变化」。"""
    if not diff:
        return ""
    if diff.get("first"):
        return "首版"
    added = int(diff.get("added_lines") or 0)
    removed = int(diff.get("removed_lines") or 0)
    parts = []
    if added or removed:
        parts.append(f"+{added}/-{removed} 行")
    if diff.get("added_sections"):
        parts.append("新增章节：" + "、".join(diff["added_sections"][:3]))
    if diff.get("removed_sections"):
        parts.append("删去章节：" + "、".join(diff["removed_sections"][:3]))
    return "；".join(parts) or "无变化"


def _yaml_scalar(value: Any) -> str:
    """JSON 字符串同时是合法 YAML 双引号标量（含冒号 / 引号也不会破格式）。"""
    if value is None or value == "":
        return '""'
    return json.dumps(str(value), ensure_ascii=False)


def front_matter(meta: Dict[str, Any]) -> str:
    """导出文档的 YAML front-matter（机器可读的署名块）。"""
    keys = (
        ("forge_requirement", meta.get("requirement_name") or meta.get("requirement_id")),
        ("forge_requirement_id", meta.get("requirement_id")),
        ("forge_stage", meta.get("stage_id")),
        ("forge_system", meta.get("codebase_id") or ""),
        ("forge_revision", meta.get("revision_no")),
        ("forge_executor", meta.get("actor_label") or meta.get("actor_user")),
        ("forge_node", meta.get("node_label") or meta.get("actor_node")),
        ("forge_source", meta.get("source")),
        ("forge_model", meta.get("model")),
        ("forge_config_version", meta.get("config_version")),
        ("forge_run_id", meta.get("execution_id")),
        ("forge_updated_at", meta.get("created_at")),
    )
    lines = ["---"]
    for k, v in keys:
        if v is None or v == "":
            continue
        lines.append(f"{k}: {_yaml_scalar(v)}")
    lines.append("---")
    return "\n".join(lines)


def _cell(text: Any) -> str:
    """表格单元转义：竖线会撕开 Markdown 表格，换行会拆行。"""
    return str(text if text is not None else "").replace("|", "\\|").replace("\n", " ")


def render_change_log(revisions: List[Dict[str, Any]]) -> str:
    """变更记录表：**唯一事实源是 revision 链**，这里只做投影。"""
    if not revisions:
        return ""
    rows = [
        "## 变更记录",
        "",
        "| 版本 | 时间 | 执行人 | 来源 | 执行节点 | 模型 | 摘要 |",
        "|---|---|---|---|---|---|---|",
    ]
    for rev in sorted(revisions, key=lambda r: int(r.get("revision_no") or 0)):
        no = int(rev.get("revision_no") or 0)
        status = str(rev.get("status") or "")
        mark = {"current": " ✅", "conflict": " ⚠️待决", "superseded": ""}.get(status, "")
        at = str(rev.get("created_at") or "").replace("T", " ")[:19]
        rows.append("| " + " | ".join([
            _cell(f"r{no}{mark}"),
            _cell(at),
            _cell(rev.get("actor_label") or rev.get("actor_user") or "—"),
            _cell(SOURCE_LABELS.get(str(rev.get("source") or ""), rev.get("source") or "")),
            _cell(rev.get("node_label") or rev.get("actor_node") or "—"),
            _cell(rev.get("model") or "—"),
            _cell(summarize_diff(rev.get("diff") or {})),
        ]) + " |")
    return "\n".join(rows)


def render_export(content: str, revisions: List[Dict[str, Any]], meta: Dict[str, Any]) -> str:
    """导出为带署名与变更记录的 Markdown。

    正文原样保留（一个字都不改），元信息全在头部 front-matter 与末尾表格里——
    这样导出的文件既能直接交付，也能被脚本按 front-matter 解析出「谁在哪个节点跑的」。
    """
    blocks = [front_matter(meta), "", (content or "").rstrip()]
    log = render_change_log(revisions)
    if log:
        blocks.extend(["", "---", "", log])
    return "\n".join(blocks).rstrip() + "\n"


def doc_meta_from_revision(rev: Optional[Dict[str, Any]], **extra) -> Dict[str, Any]:
    """revision 记录 → 展示用元信息（前端文档头 / 导出共用同一份口径）。"""
    rev = rev or {}
    meta = {
        "revision_no": rev.get("revision_no"),
        "source": rev.get("source"),
        "actor_user": rev.get("actor_user"),
        "actor_label": rev.get("actor_label"),
        "actor_node": rev.get("actor_node"),
        "node_label": rev.get("node_label"),
        "model": rev.get("model"),
        "provider": rev.get("provider"),
        "config_version": rev.get("config_version"),
        "execution_id": rev.get("execution_id"),
        "created_at": rev.get("created_at"),
    }
    meta.update({k: v for k, v in extra.items() if v is not None})
    return meta
