"""
forge · 评审（Review）阶段代码变更采集 · 兼容层

`code_review` 已按职责拆入 `forge/review/` 子包（common / keywords / collect /
scope / format）。本文件仅做再导出，保证所有既有调用方
（`from .code_review import REVIEW_STAGE_ID` 等）零改动。新增代码请直接引用
`forge.review` 子包。
"""

from .review import *  # noqa: F401,F403  （__all__ 已声明全部公开 + 内部符号）
from .review import (  # noqa: F401  显式再导出，便于静态分析 / 编辑器跳转；勿删
    MAX_TOTAL_DIFF_CHARS,
    MAX_PER_COMMIT_CHARS,
    MAX_COMMITS,
    MAX_FILES_IN_PROMPT,
    MAX_KEYWORDS,
    REVIEW_STAGE_ID,
    extract_requirement_keywords,
    commit_matches,
    collect_code_changes,
    collect_review_changes,
    review_scope_signature,
    build_review_scope_items,
    format_code_changes,
    format_code_changes_multi,
)
