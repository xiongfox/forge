"""
forge · 评审（Review）阶段代码变更采集（拆包子包）

原 `forge/code_review.py`（626 行）按职责拆为：
  - common.py   公共常量 + git 只读基础（校验 / 分支探测 / 时间窗归一）
  - keywords.py 需求名称关键词抽取（停用词 + bigram）
  - collect.py  git 提交 / diff 采集（通用采集 + review 范围采集入口）
  - scope.py    评审范围签名 + 待确认事项构造
  - format.py   采集结果 Markdown 格式化

对外公开 API 与本包一致；`forge/code_review.py` 仅做再导出兼容层（零改动调用方）。
"""

from .common import (
    MAX_TOTAL_DIFF_CHARS,
    MAX_PER_COMMIT_CHARS,
    MAX_COMMITS,
    MAX_FILES_IN_PROMPT,
    MAX_KEYWORDS,
    _BRANCH_RE,
    _TRUNK_CANDIDATES,
    _fail,
    _git,
    _validate_repo_branch,
    _default_branch,
    _normalize_time,
    _earliest_commit_date,
)
from .keywords import (
    _STOPWORDS,
    extract_requirement_keywords,
    commit_matches,
)
from .collect import (
    _COMMIT_MARK,
    _parse_commits,
    _build_stat_and_diff,
    collect_code_changes,
    collect_review_changes,
)
from .scope import (
    REVIEW_STAGE_ID,
    _SCOPE_ITEM_KINDS,
    review_scope_signature,
    build_review_scope_items,
)
from .format import (
    format_code_changes,
    format_code_changes_multi,
)

__all__ = [
    # 常量
    "MAX_TOTAL_DIFF_CHARS",
    "MAX_PER_COMMIT_CHARS",
    "MAX_COMMITS",
    "MAX_FILES_IN_PROMPT",
    "MAX_KEYWORDS",
    "REVIEW_STAGE_ID",
    # 关键词
    "extract_requirement_keywords",
    "commit_matches",
    # 采集
    "collect_code_changes",
    "collect_review_changes",
    # 范围
    "review_scope_signature",
    "build_review_scope_items",
    # 格式化
    "format_code_changes",
    "format_code_changes_multi",
    # 内部符号（兼容层已导入方可能用到的下划线名）
    "_BRANCH_RE",
    "_TRUNK_CANDIDATES",
    "_STOPWORDS",
    "_COMMIT_MARK",
    "_fail",
    "_git",
    "_validate_repo_branch",
    "_default_branch",
    "_normalize_time",
    "_earliest_commit_date",
    "_parse_commits",
    "_build_stat_and_diff",
    "_SCOPE_ITEM_KINDS",
]
