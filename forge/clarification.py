"""forge · intake 澄清轮（规则模板版，零成本可预测）。

## 为什么存在

批判式审核的根因 B「信息赤字」：需求正文实测 7~160 字符（标题即全部信息），产出却是
万字文档，需求信息在 prompt 里占比 <1%。模型只能在「几乎无事实」的条件下臆造。

本模块用**确定性规则模板**生成澄清题，把「验收点 / 边界 / 数据来源 / 上下游 / 约束」这
五个最容易缺失的维度问出来。澄清结果**独立存 `clarification` 字段，绝不写回 `content`**：
写回会污染 `content_hash`、版本链与下一次提示词（见项目硬约束 §13/§18）。

规则模板而非 LLM 生成的取舍（对应改造方案决策点 2）：
- 零成本、可预测、可单测（不依赖模型，判定逻辑是纯函数）；
- 代价是问题较泛，对「标题型需求」够用（它们本来就没有足够信息喂 LLM 生成精准问题）；
- LLM 生成留二期（需要真实的 content 体量才有信息量）。

## 触发条件

`should_clarify(content)`：剥离 Markdown 标记后正文 < CLARIFY_MIN_CHARS（200）字符时触发。
这是「标题型需求」的确定性信号——正文不足以支撑万字产出。

## 澄清结果注入

`clarification_block(record)`：把已答的澄清拼接成 Markdown 块，由
`content_service.requirement_content()` 在唯一注入点追加到需求正文之后。
只注入**已答**的题；未答的题不注入（不拿空问题污染 prompt）。
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

# 正文（剥离 Markdown 标记后）低于此字符数 → 判定为「标题型需求」，触发澄清
CLARIFY_MIN_CHARS = 200

# 澄清题数量上限
CLARIFY_MAX_QUESTIONS = 5

# 澄清结果存储字段名（需求实体上的独立字段，与 content 严格分离）
CLARIFY_FIELD = "clarification"


# ---------------------------------------------------------------------------
# 规则模板：五个维度各一组候选题。按信号词命中挑选，无命中则用兜底题。
# ---------------------------------------------------------------------------

# 每个维度：{信号词集合, 命中时的题目, 兜底题目}
_DIMENSIONS: List[Dict[str, Any]] = [
    {
        "key": "acceptance",
        "label": "验收标准",
        "signals": ["验收", "通过", "达标", "完成", "上线", "验收标准", "结果", "效果"],
        "question": "这个需求「做完且合格」的具体验收标准是什么？（可量化最好，如指标、阈值、可观察行为）",
        "fallback": "你期望的验收标准是什么？做到什么程度算「完成」？",
    },
    {
        "key": "scope",
        "label": "边界范围",
        "signals": ["范围", "边界", "包含", "排除", "不做", "仅", "只", "不要"],
        "question": "本次的边界在哪里？哪些是明确「不在范围内、不用做」的？",
        "fallback": "这次改动要覆盖到哪些范围？有没有明确不用管的边缘场景？",
    },
    {
        "key": "data_source",
        "label": "数据来源",
        "signals": ["数据", "来源", "取数", "字段", "表", "接口", "api", "数据库", "上游"],
        "question": "关键数据从哪里来？涉及哪些表 / 字段 / 上游接口（能给出名称或地址最好）？",
        "fallback": "实现依赖的数据或上游系统是什么？有没有已经存在、可以直接复用的来源？",
    },
    {
        "key": "upstream_downstream",
        "label": "上下游系统",
        "signals": ["系统", "服务", "平台", "模块", "调用", "下游", "对接", "联调", "网关"],
        "question": "这个需求会对接哪些上下游系统 / 模块？各自的分工和调用关系是什么？",
        "fallback": "这个改动和哪些上下游系统 / 模块有交互？分别由谁负责？",
    },
    {
        "key": "constraint",
        "label": "约束与限制",
        "signals": ["约束", "限制", "性能", "并发", "耗时", "超时", "时延", "兼容", "安全", "规范"],
        "question": "有哪些硬性约束或限制（性能 / 并发 / 耗时 / 兼容 / 安全规范等）？",
        "fallback": "有没有必须遵守的约束（性能、兼容、规范、时间等）？",
    },
]


def _strip_markdown(text: str) -> str:
    """剥离常见 Markdown 标记，估算「真实信息量」的字符数。

    只剥离语法标记，不改变可读性——目的是让 `should_clarify` 的阈值判断
    不受「标题写得很长但都是 # / ** / 列表符」这类格式膨胀影响。
    """
    t = text or ""
    # 标题 / 加粗 / 斜体 / 行内代码 / 链接文本 / 图片
    t = re.sub(r"^#{1,6}\s*", "", t, flags=re.MULTILINE)
    t = re.sub(r"\*\*(.+?)\*\*", r"\1", t)
    t = re.sub(r"__(.+?)__", r"\1", t)
    t = re.sub(r"\*(.+?)\*", r"\1", t)
    t = re.sub(r"`(.+?)`", r"\1", t)
    t = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", t)
    t = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", t)
    t = re.sub(r"^\s*[-*+]\s+", "", t, flags=re.MULTILINE)
    t = re.sub(r"^\s*\d+[.)]\s+", "", t, flags=re.MULTILINE)
    return t.strip()


def should_clarify(content: str) -> bool:
    """正文信息量是否不足以支撑产出 → 是否触发澄清。

    确定性信号：剥离 Markdown 后 < CLARIFY_MIN_CHARS。不做语义判断（那需要模型）。
    """
    return len(_strip_markdown(content)) < CLARIFY_MIN_CHARS


def generate_clarifications(title: str, content: str) -> List[Dict[str, str]]:
    """生成澄清题（≤ CLARIFY_MAX_QUESTIONS）。

    规则：
    - 正文（剥离 Markdown）+ 标题作为信号文本，逐维度匹配信号词；
    - 命中的维度用「针对性题」，未命中的维度用「兜底题」；
    - 按维度固定顺序排列，命中题排在前（更有针对性）；
    - 截断到 CLARIFY_MAX_QUESTIONS。

    返回 [{key, label, question}, ...]，纯函数、可单测。
    """
    signal_text = f"{title}\n{content}"
    lowered = signal_text.lower()
    hit: List[Dict[str, str]] = []
    miss: List[Dict[str, str]] = []
    for dim in _DIMENSIONS:
        matched = any(s.lower() in lowered for s in dim["signals"])
        item = {"key": dim["key"], "label": dim["label"],
                "question": dim["question"] if matched else dim["fallback"]}
        (hit if matched else miss).append(item)
    picked = hit + miss
    return picked[:CLARIFY_MAX_QUESTIONS]


def init_clarification(title: str, content: str) -> Optional[Dict[str, Any]]:
    """创建需求时初始化澄清字段：触发则生成题并置 pending，未触发返回 None。"""
    if not should_clarify(content):
        return None
    questions = generate_clarifications(title, content)
    if not questions:
        return None
    return {
        "questions": questions,
        "answers": {},
        "status": "pending",  # pending | answered | skipped
    }


def clarification_block(record: Optional[Dict[str, Any]]) -> str:
    """把已答澄清拼接成 Markdown 块，供注入需求上下文。

    只注入「已答」的题（answers 非空）；全空或无澄清字段 → 返回空串。
    未答的题绝不注入（不拿空问题污染 prompt）。
    """
    if not record:
        return ""
    clar = record.get(CLARIFY_FIELD)
    if not isinstance(clar, dict):
        return ""
    questions = clar.get("questions") or []
    answers = clar.get("answers") or {}
    if not answers:
        return ""
    lines: List[str] = []
    for q in questions:
        key = q.get("key", "")
        if key in answers and str(answers[key]).strip():
            lines.append(f"- **{q.get('label', key)}**：{answers[key]}")
    if not lines:
        return ""
    return "## 需求澄清（创建时补充，已确认）\n" + "\n".join(lines) + "\n"


__all__ = [
    "CLARIFY_MIN_CHARS",
    "CLARIFY_MAX_QUESTIONS",
    "CLARIFY_FIELD",
    "should_clarify",
    "generate_clarifications",
    "init_clarification",
    "clarification_block",
]
