"""待确认章节解析所用的正则常量。"""

import logging
import re

__all__ = [
    "_META_PREAMBLE_RE",
    "_NARRATION_CONTAINS_RE",
    "_NARRATION_START_RE",
    "_SELF_ANSWERED_VERIFY_RE",
    "_SELF_ANSWERED_ENTITY_RE",
]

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
