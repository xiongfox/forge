"""执行器公共设施：子进程环境白名单、终止升级、取消注册表、Claude stream-json 事件解析。

这些是模块级状态与纯函数（不依赖编排器实例），被 shell 运行器与 API 取消端点直接引用。
"""

import logging
import os
import re
import tempfile
import threading

from pathlib import Path
from typing import (
    Dict,
    Any,
    List,
)

logger = logging.getLogger(__name__)

# 仓库根目录（本文件位于 <root>/forge/runners/common.py，故 parents[2] = <root>）。
# ⚠️ 拆分子包后【不可】再用 `Path(__file__).parent.parent`：那只到 forge/，
# 会拼出 forge/config/skills 这类不存在的路径，导致技能注入静默失效。
PROJECT_ROOT = Path(__file__).resolve().parents[2]

BUILD_VERIFY_TIMEOUT = int(os.environ.get("FORGE_BUILD_VERIFY_TIMEOUT", "300"))

TEST_VERIFY_TIMEOUT = int(os.environ.get("FORGE_TEST_VERIFY_TIMEOUT", "300"))

KILL_GRACE_SECONDS = float(os.environ.get("FORGE_EXECUTOR_KILL_GRACE", "5"))

CLI_ALLOWED_ENV = (
    "PATH", "HOME", "USER", "LOGNAME", "SHELL",
    "LANG", "LC_ALL", "LC_CTYPE", "LANGUAGE",
    "TERM", "TZ", "TMPDIR", "TEMP", "TMP",
    "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_RUNTIME_DIR",
    "NODE_PATH", "NODE_EXTRA_CA_CERTS",
    "SSL_CERT_FILE", "SSL_CERT_DIR",
    # 仅保留 localhost 例外名单（不启用任何外部代理），使 CLI 直连本地 LiteLLM 代理。
    "NO_PROXY", "no_proxy",
)

_EXEC_PROCS: Dict[tuple, "asyncio.subprocess.Process"] = {}

_EXEC_CANCEL: Dict[tuple, bool] = {}

def _escalate_kill(proc) -> None:
    """取消 / 超时升级钩子：SIGTERM 未生效时发 SIGKILL 强杀（B2）。

    子进程已退出（returncode 非 None）时静默跳过；句柄失效抛 ProcessLookupError 也忽略。
    """
    try:
        if proc.returncode is None:
            proc.kill()
    except ProcessLookupError:
        pass

def _phase_scratch_dir(stage_id: str, role: str, codebase_id: str = None) -> str:
    """为执行器 multi_doc 的单个子阶段分配独立 scratch 目录（C3 · per-phase 隔离）。

    目录名带 stage / role / codebase 维度，便于事后追踪「哪一阶段·哪个子阶段」的产物；
    且每个子阶段独立目录，避免并发（或未来并行）执行时不同子阶段交叉污染工作区。
    """
    cb = codebase_id or "all"
    safe_stage = re.sub(r"[^A-Za-z0-9_.-]", "_", stage_id or "stage")
    safe_role = re.sub(r"[^A-Za-z0-9_.-]", "_", role or "phase")
    safe_cb = re.sub(r"[^A-Za-z0-9_.-]", "_", cb)
    prefix = f"forge_shell_{safe_stage}_{safe_role}_{safe_cb}_"
    return tempfile.mkdtemp(prefix=prefix)

def _build_cli_env(cli: str, base: str, model: str, small: str, api_key: str) -> Dict[str, str]:
    """构造传给执行器 CLI 的环境变量（B2 · env 白名单 + 显式注入）。

    仅从父进程继承 CLI_ALLOWED_ENV 白名单内的基础环境（不再全量透传），再叠加我们显式
    设置的 ANTHROPIC_* 等变量，使 CLI 经 LiteLLM 代理路由。返回全新 dict，不改动 os.environ。
    """
    env: Dict[str, str] = {k: os.environ[k] for k in CLI_ALLOWED_ENV if k in os.environ}
    if cli == "claude":
        # Claude Code 会在 ANTHROPIC_BASE_URL 之后拼接 /v1/messages；
        # 因此 base_url 末尾【不要】带 /v1（否则变成 /v1/v1/messages 双拼 404）。
        env["ANTHROPIC_BASE_URL"] = base
        # LiteLLM 代理要的鉴权头（值可为任意串，须与 LiteLLM master_key 一致）；
        # 同时给 api_key / auth_token 两个变量，兼容 Claude Code 不同版本的取用习惯。
        env["ANTHROPIC_API_KEY"] = api_key
        env["ANTHROPIC_AUTH_TOKEN"] = api_key
        # 强制 Claude Code 用本地模型别名（LiteLLM model_name），否则它会请求
        # claude-sonnet-4-... 等云端档位名，被 LiteLLM 拒绝。
        env["ANTHROPIC_MODEL"] = model
        env["ANTHROPIC_SMALL_FAST_MODEL"] = small
        env["ANTHROPIC_DEFAULT_SONNET_MODEL"] = model
        env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] = model
        env["ANTHROPIC_DEFAULT_OPUS_MODEL"] = model
        env["DISABLE_TELEMETRY"] = "1"
        env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
    return env

def _parse_claude_stream_event(p: dict, doc_mode: bool) -> List[Any]:
    """把一行已 json.loads 的 Claude Code stream-json 事件转成 forge 内部事件列表。

    返回列表元素为 dict（thought/notice/usage 等事件）或 str（进草稿正文）。
    doc_mode=True：文档类阶段，只把最终 result 文本作为正文，中间轮 text 转 thought 事件；
    doc_mode=False：构建类阶段，中间 text/tool_use/result 一并作为正文进草稿。
    """
    et = p.get("type", "")
    events: List[Any] = []
    if et == "assistant":
        for blk in p.get("message", {}).get("content", []):
            btype = blk.get("type")
            if btype == "text":
                if doc_mode:
                    # 文档类：中间轮 text 仅作过程展示（thought 事件，不进正文草稿），
                    # src=assistant_text 由调用方在 doc_mode 下兜底累加进 streamed_text。
                    events.append({"type": "thought", "text": blk["text"], "src": "assistant_text"})
                else:
                    events.append(blk["text"])
            elif btype == "thinking":
                events.append({"type": "thought", "text": blk.get("thinking", ""), "src": "thinking"})
            elif btype == "tool_use":
                if doc_mode:
                    events.append({"type": "notice", "text": f"🔧 工具调用: {blk.get('name')}"})
                else:
                    events.append(f"\n> 🔧 **工具调用**: {blk.get('name')}\n")
    elif et == "thinking":
        th = p.get("thinking") or ""
        if th:
            events.append({"type": "thought", "text": th, "src": "thinking"})
    elif et == "result":
        events.extend(_parse_claude_result(p, doc_mode))
    return events

def _parse_claude_result(p: dict, doc_mode: bool) -> List[Any]:
    """解析 result 事件：提取正文（doc_mode 取纯文本，build 模式带完成标记）+ token/cost 用量。

    与自研路径的 {type:"usage"} 事件同构，由 orchestrator 的 _acc_usage 统一累加落库。
    """
    events: List[Any] = []
    rt = p.get("result", "")
    if rt:
        if doc_mode:
            # 文档类：正文只取最终 result 纯文本（不带「执行完成」前缀，避免污染文档）
            events.append(rt)
        else:
            # 构建类：result 带完成标记，叠加进草稿正文
            events.append(f"\n\n---\n## ✅ 执行完成\n\n{rt}\n")
    # A1: Claude Code 在 result 事件内报告 token 用量与成本（input/output tokens + USD 成本）。
    # A2: 同时抽取 prompt cache 相关 token（cache_read / cache_creation），供反推缓存命中率。
    usage = p.get("usage")
    if isinstance(usage, dict):
        prompt_tokens = int(usage.get("input_tokens") or 0)
        completion_tokens = int(usage.get("output_tokens") or 0)
        total_tokens = int(usage.get("total_tokens") or (prompt_tokens + completion_tokens))
        ev: Dict[str, Any] = {
            "type": "usage",
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
        }
        # prompt cache：cache_read=命中缓存读入的 token，cache_creation=本次新写入缓存的 token。
        cache_read = int(usage.get("cache_read_input_tokens") or 0)
        cache_creation = int(usage.get("cache_creation_input_tokens") or 0)
        if cache_read or cache_creation:
            ev["cache_read_tokens"] = cache_read
            ev["cache_creation_tokens"] = cache_creation
        cost = p.get("total_cost_usd")
        if cost is not None:
            ev["cost_usd"] = float(cost)
        events.append(ev)
    return events

def _bad_line_event(line: str) -> dict:
    """解析失败的行（非 JSON）：作为过程提示（notice）透传前端，不进草稿正文（B1）。"""
    return {
        "type": "notice",
        "text": f"⚠️ 忽略无法解析的执行器输出行（已跳过，不计入草稿）：{line[:200]}",
    }

class ExecutorCancelled(RuntimeError):
    """执行器子进程被用户显式取消（F7）。"""

def request_executor_cancel(requirement_id: str, stage: str,
                            codebase_id: str = None) -> bool:
    """请求取消某阶段正在运行的执行器子进程（SIGTERM）。

    codebase_id：多代码库下按系统区分并行运行的执行器，只取消指定系统的那一个。
    返回 True 表示该阶段确有运行中的执行器子进程并已发终止信号；
    返回 False 表示该阶段当前没有可取消的执行器（可能已结束 / 走自研路径 / 本就在别的状态）。
    """
    key = (requirement_id, stage, codebase_id or "")
    proc = _EXEC_PROCS.get(key)
    if proc is None or proc.returncode is not None:
        return False
    _EXEC_CANCEL[key] = True
    try:
        # 先 SIGTERM 优雅退出；若 KILL_GRACE_SECONDS 后仍存活，由 _escalate_kill 升级为 SIGKILL。
        proc.terminate()
    except ProcessLookupError:
        pass
    threading.Timer(KILL_GRACE_SECONDS, _escalate_kill, args=(proc,)).start()
    return True
