"""待确认章节解析所用的正则常量。"""

import logging
import re

__all__ = [
    "_META_PREAMBLE_RE",
    "_NARRATION_CONTAINS_RE",
    "_NARRATION_START_RE",
    "_SELF_ANSWERED_VERIFY_RE",
    "_SELF_ANSWERED_ENTITY_RE",
    "_TOOL_TAG_RE",
    "_INNER_TAG_RE",
    "_TOOL_TAG_NAMES",
]

# ---------------------------------------------------------------- 工具调用标记
#
# 背景（2026-11-20）：执行器（codebuddy CLI）在文档阶段会先「建任务再写文档」——
# 模型把 `<taskCreate>…</taskCreate>` 这类工具调用当正文吐出来，工具又被
# `--tools ""` 禁掉了，于是这一整块成了最终文本。`strip_narration` 只认「自述旁白」，
# 认不出工具标记，结果 135 字符的工具块被当作草稿落库、会话报 success，
# 用户看到的是「只有思考过程、没有任何产出」。
#
# 清洗判据刻意保守（宁可不删不可误删真实代码片段）：
#   1. 显式工具名清单（_TOOL_TAG_NAMES）——命中即删；
#   2. 通用兜底：标签首字母大写（CamelCase）+ 块内还有嵌套标签 + 块内没有任何
#      Markdown 结构行（标题 / 表格 / 列表 / 代码围栏）——满足才删。
# 小写标签（`<dependency>`、`<bean>`、`<resultMap>` 这类真实 XML 片段）不命中，
# 代码围栏内一律不动。
_TOOL_TAG_RE = re.compile(r"<([A-Za-z][A-Za-z0-9_]{2,40})>(.*?)</\1\s*>", re.DOTALL)
_INNER_TAG_RE = re.compile(r"<[A-Za-z][A-Za-z0-9_]{0,40}\s*/?>")

_TOOL_TAG_NAMES = frozenset({
    # 任务 / 待办类（各家 CLI 的 agent 提示词都会教模型用它们「先规划」）
    "taskcreate", "taskupdate", "tasklist", "taskget", "taskoutput", "taskstop",
    "todowrite", "todoread", "todo",
    # 文件 / 命令 / 检索类
    "read", "write", "edit", "multiedit", "bash", "shell", "glob", "grep",
    "webfetch", "websearch", "toolsearch", "deferexecutetool", "askuserquestion",
    # 子代理 / 计划
    "agent", "task", "exitplanmode", "workflow",
})

_META_PREAMBLE_RE = re.compile(
    r"^(?:"
    r"i'?ll\b|i\s+will\b|i'?m\s+going\s+to\b|let\s+me\b|"
    r"based\s+on\b.{0,160}\bprovided\b|"
    r"now\s+i\s+(?:have|will|can|am)\b|"
    r"i\s+have\s+(?:all\s+)?(?:the\s+)?findings\b|"
    r"once\s+(?:the\s+)?findings\s+(?:are\s+)?available\b|"
    r"(?:the\s+)?agent\s+is\s+running\b|"
    r"running\s+in\s+background\b|"
    r"waiting\s+for\s+(?:completion|the\s+results?|results|the\s+output|findings)\b|"
    r"proceed\s+with\s+(?:the|my|this|our)\s+(?:feasibility\s+)?(?:report|analysis|document|draft)\b|"
    r"here(?:'s| is)\s+(?:the|my|our|an?)\s+(?:feasibility\s+)?(?:report|analysis|document|draft|summary)\b|"
    r"below\s+is\s+(?:the|my|our)\s+(?:feasibility\s+)?(?:report|analysis|document|draft)\b|"
    r"我将|我会|让我|我先|下面我|我先来|"
    r"基于.{0,80}(?:提供|所给|给定|所提供)"
    r")",
    re.IGNORECASE,
)

_NARRATION_CONTAINS_RE = re.compile(
    r"running\s+in\s+background|"
    r"waiting\s+for\s+completion\s+results|"
    r"all\s+(?:the\s+)?findings\s+(?:are\s+)?available|"
    r"\bagent\s+is\s+running\b",
    re.IGNORECASE,
)

_NARRATION_START_RE = re.compile(
    r"^(?:\s*)(?:"
    r"now\s+i\s+(?:have|will|can|am)\b|"
    r"i\s+have\s+(?:all\s+)?(?:the\s+)?findings\b|"
    r"i'?ll\s+(?:proceed|write|now\s+write|draft)\b|"
    r"i\s+will\s+(?:proceed|write|now\s+write|draft)\b|"
    r"let\s+me\s+(?:write|proceed|create|draft|now\s+write)\b|"
    r"proceed\s+with\s+(?:the|my|this|our)\s+(?:feasibility\s+)?(?:report|analysis|document|draft)\b|"
    r"here(?:'s| is)\s+(?:the|my|our|an?)\s+(?:feasibility\s+)?(?:report|analysis|document|draft|summary)\b|"
    r"below\s+is\s+(?:the|my|our)\s+(?:feasibility\s+)?(?:report|analysis|document|draft)\b"
    r")",
    re.IGNORECASE,
)

_SELF_ANSWERED_VERIFY_RE = re.compile(
    r"是否已|是否正确|是否注册|是否已存在|是否生效|是否已配置|是否上线|是否已完成|"
    r"是否映射|是否正确映射|是否已正确|是否对接完成",
    re.IGNORECASE,
)

_SELF_ANSWERED_ENTITY_RE = re.compile(r"[A-Za-z]*[A-Z][A-Za-z0-9_]{2,}")
