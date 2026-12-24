"""forge · 通用阶段运行引擎（doc / multi_doc / shell / 构建）+ 渲染/技能/token 工具 + 工作区/CLI。

以 Mixin 形式提供，由 StageOrchestrator 多重继承组合；依赖的共享实例属性
（self.state / self.forge_db / self.llm）由主类 __init__ 设置，阶段专属上下文走其它 Mixin。
"""

from .guidance import (
    _MERMAID_GUIDANCE,
    _DOC_OUTPUT_RULES,
    _PENDING_FORMAT_GUIDE,
    _SHELL_DOC_OUTPUT_RULES,
)
from .common import (
    PROJECT_ROOT,
    BUILD_VERIFY_TIMEOUT,
    TEST_VERIFY_TIMEOUT,
    KILL_GRACE_SECONDS,
    CLI_ALLOWED_ENV,
    _EXEC_PROCS,
    _EXEC_CANCEL,
    _escalate_kill,
    _terminate_exec,
    terminate_exec,
    _phase_scratch_dir,
    _build_cli_env,
    _parse_claude_stream_event,
    _parse_claude_result,
    _bad_line_event,
    ExecutorCancelled,
    request_executor_cancel,
)
from .cli_parsers import (
    extract_final_text,
    parse_stream_event,
    try_parse_json_line,
)
from .runners_mixin import StageRunnersMixin
from .runners_verify import format_test_evidence

__all__ = [
    "BUILD_VERIFY_TIMEOUT",
    "CLI_ALLOWED_ENV",
    "ExecutorCancelled",
    "KILL_GRACE_SECONDS",
    "PROJECT_ROOT",
    "StageRunnersMixin",
    "TEST_VERIFY_TIMEOUT",
    "_DOC_OUTPUT_RULES",
    "_EXEC_CANCEL",
    "_EXEC_PROCS",
    "_MERMAID_GUIDANCE",
    "_PENDING_FORMAT_GUIDE",
    "_SHELL_DOC_OUTPUT_RULES",
    "_bad_line_event",
    "_build_cli_env",
    "_escalate_kill",
    "_terminate_exec",
    "terminate_exec",
    "_parse_claude_result",
    "_parse_claude_stream_event",
    "extract_final_text",
    "parse_stream_event",
    "try_parse_json_line",
    "_phase_scratch_dir",
    "request_executor_cancel",
    "format_test_evidence",
]
