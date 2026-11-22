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

# 执行器 CLI 的「固有上下文开销」：与阶段内容无关、只要起一次 CLI 就要付的固定部分。
# 实测基线（Claude Code 2.1.303 / 本机 2026-11-15，抓取一次真实 /v1/messages 请求体）：
#   总 64,105 字符，其中 20 个工具的 JSON schema 占 48,330、system 三块 5,769、
#   末尾注入的 environment 块 8,410 —— 折算约 17,000 tokens。
# ⚠️ 该值随 Claude Code 版本漂移（工具增删、system 措辞调整都会变），升级后应重新实测；
# 也允许经 FORGE_CLI_FIXED_OVERHEAD 覆盖，便于在不同机器上快速校准。
CLI_FIXED_OVERHEAD_TOKENS = int(os.environ.get("FORGE_CLI_FIXED_OVERHEAD", "17000"))

# 执行器 CLI 请求的输出上限（即 Anthropic 请求体的 max_tokens）。
# Claude Code 默认声明 32000：在 32768 窗口的本地模型上，这等于只给提示词留 768 tokens，
# 任务描述（在消息末尾）会被 Ollama 整段截断丢弃，模型于是只看得到 system、反问用户
# 「想让我做什么」，且该反问会被当作 result 正文落库——必须压到「窗口 - 提示词 - 固有开销」
# 的合理区间。经 CLAUDE_CODE_MAX_OUTPUT_TOKENS 注入 CLI 子进程。
DEFAULT_CLI_MAX_OUTPUT_TOKENS = int(os.environ.get("FORGE_CLI_MAX_OUTPUT", "6000"))


def estimate_tokens(text: str) -> int:
    """粗估文本的 token 数：CJK / 全角 ≈ 1 token/字，ASCII ≈ 4 字符/token。

    与 llm_client 自研路径的上下文预检同一口径（刻意留有余量，宁可高估）。
    仅用于「是否必然溢出」的拦截判断，不追求分词器级精度。
    """
    if not text:
        return 0
    n = 0.0
    for ch in text:
        n += 1 if ord(ch) > 0x2E80 else 0.25
    return int(n)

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

def _build_cli_env(cli: str, base: str, model: str, small: str, api_key: str,
                  norm_model: str = None, max_output: int = None) -> Dict[str, str]:
    """构造传给执行器 CLI 的环境变量（B2 · env 白名单 + 按执行器类型注入）。

    仅从父进程继承 CLI_ALLOWED_ENV 白名单内的基础环境（不再全量透传），再按执行器的
    `env_kind` 决定是否叠加代理变量：

    - `anthropic`（claude）：注入 ANTHROPIC_* 使 CLI 经 LiteLLM 代理路由，做到
      「所有 LLM 调用统一走 LiteLLM」。
    - `native` + 走网关（codebuddy / trae / dsh **默认**）：注入该 CLI 自己的端点变量
      （`gateway_env`，如 codebuddy 的 CODEBUDDY_BASE_URL / API_KEY / MODEL），指向 LiteLLM。
      这是「执行器兼容 forge LLM 配置」的落点：模型名、供应商目录、上下文预算全部
      回到 providers.yaml 那一套，且不碰用户全局配置（进程级隔离）。走网关是默认值，
      不必逐台机器声明；各 CLI 的注入通道见 gateway_inject。
    - `native` + 显式 `use_gateway: false`（逃生口，仅当 CLI 已登录且要用自己账号）：
      **不注入**任何代理变量；模型选择通过 --model（模型 ID）表达。

    ⚠️ 模型名双轨制（关键，Claude Code 2.x 客户端校验）：
    - ANTHROPIC_MODEL / ANTHROPIC_SMALL_FAST_MODEL 必须是对 CLI 合法的「档位名」
      （sonnet / opus / haiku / claude-* 全名）——由 norm_model 传入；否则 Claude Code
      会在发请求前以 unrecognized_model 致命拦截（即便 LiteLLM 代理本可接受该本地别名）。
    - 真正的 LiteLLM 别名（如 ollama/qwen3:14b）只放在 ANTHROPIC_DEFAULT_SONNET_MODEL
      等 *_DEFAULT_* 变量里，由 CLI 在发请求时按档位映射回该别名，再经代理路由到本地模型。
    """
    env: Dict[str, str] = {k: os.environ[k] for k in CLI_ALLOWED_ENV if k in os.environ}
    # 局部导入：本模块被 cli_executors 间接复用时不产生导入环
    from ..cli_executors import get_executor, uses_gateway
    ex = get_executor(cli)
    if not base:
        return env
    if ex.env_kind == "anthropic":
        pass                      # claude：走下面的 ANTHROPIC_* 注入
    elif uses_gateway(ex):
        # 「有能力 + 已开启网关」的 CLI：按 gateway_inject 分派，但进程级隔离原则相同——
        # 不碰用户全局配置（~/.codebuddy/models.json、traecli.toml、~/.dsh/settings），
        # 全部通过子进程环境变量 / 命令行参数临时注入。
        #
        #   env（codebuddy）：base_url / api_key / model / small 全走各自的环境变量，
        #     由 CLI 自己拼 /v1/messages 或 /v1/chat/completions。
        #   config-args（trae）/ profile-patch（dsh）：base_url 与 model 在**构建命令**时
        #     注入（-c 参数 / 临时 patch 文件，见 cli_executors.build_argv）；这里只负责
        #     把 LiteLLM 的 key 塞进子进程环境，让 argv / patch 用 env_key / apiKeyEnv 引用，
        #     避免把密钥写进命令行（ps 可见）或 patch 文件（落盘）。
        gw = ex.gateway_env
        if ex.gateway_inject in ("config-args", "profile-patch"):
            if gw.get("api_key"):
                env[gw["api_key"]] = api_key
            return env
        base_var = gw.get("base_url")
        if not base_var:
            return env
        # 与 ANTHROPIC_BASE_URL 同口径：给根地址，不要在这里做猜测性 /v1 改写。
        env[base_var] = base
        if gw.get("api_key"):
            # LiteLLM 开放模式下这个 key 仅作占位；有 master_key 时它就是真凭据
            env[gw["api_key"]] = api_key
        if gw.get("model") and model:
            env[gw["model"]] = model
        if gw.get("small_model") and small:
            env[gw["small_model"]] = small
        return env
    else:
        return env
    # Claude Code 会在 ANTHROPIC_BASE_URL 之后拼接 /v1/messages；
    # 因此 base_url 末尾【不要】带 /v1（否则变成 /v1/v1/messages 双拼 404）。
    env["ANTHROPIC_BASE_URL"] = base
    # 本地代理开放模式运行（无自身授权，无 master_key），此 ANTHROPIC_API_KEY 仅作
    # Claude Code 必需的占位值，代理不会校验它；同时给 auth_token 兼容不同版本取用习惯。
    env["ANTHROPIC_API_KEY"] = api_key
    env["ANTHROPIC_AUTH_TOKEN"] = api_key
    # 主模型用 CLI 合法档位名（norm_model），实际请求名靠下方 DEFAULT_*_MODEL 映射——
    # 否则 Claude Code 2.x 客户端会校验裸 LiteLLM 别名而 unrecognized_model 致命退出。
    env["ANTHROPIC_MODEL"] = norm_model or model
    env["ANTHROPIC_SMALL_FAST_MODEL"] = norm_model or small
    env["ANTHROPIC_DEFAULT_SONNET_MODEL"] = model
    env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] = model
    env["ANTHROPIC_DEFAULT_OPUS_MODEL"] = model
    # 输出上限：Claude Code 默认要 32000 输出 token，在 32k 窗口的本地模型上会把
    # 提示词挤到只剩几百 token（详见 DEFAULT_CLI_MAX_OUTPUT_TOKENS 的说明）。
    # 这里显式压到可配置值，把窗口让给真正需要送达的任务描述。
    env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] = str(
        max_output or DEFAULT_CLI_MAX_OUTPUT_TOKENS)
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
    # P0-1 / M1-1：Claude Code 的 result 事件带 is_error / subtype，此前完全没读——
    # 「exit 0 但 is_error=true」（如 subtype=error_max_turns）会被当成正常产出，正文甚至是
    # 中间轮叙述，阶段显示「完成」。这里把 is_error 显式转成 error 事件，让 orchestrator
    # 的 run_error 能被设置；错误文本不进草稿正文（它不是产出），但仍透传前端让用户看到原因。
    if p.get("is_error") is True:
        subtype = p.get("subtype") or "unknown"
        reason = f"执行器报告失败（subtype={subtype}）：{(rt or '')[:300]}"
        # fatal=True 让 orchestrator 的 _track_error 判为致命；reason 用结构化值
        # （subtype 归一到 10 值之一，error_max_turns 等归 upstream_error），展示文案放 error/text。
        fatal_reason = "nonzero_exit" if "exceed" in subtype or "max_turns" in subtype else "upstream_error"
        events.append({"type": "error", "fatal": True, "reason": fatal_reason,
                       "error": reason, "text": reason, "subtype": subtype})
    elif rt:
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
