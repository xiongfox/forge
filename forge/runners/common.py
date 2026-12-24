"""执行器公共设施：子进程环境白名单、终止升级、取消注册表、Claude stream-json 事件解析。

这些是模块级状态与纯函数（不依赖编排器实例），被 shell 运行器与 API 取消端点直接引用。
"""

import asyncio
import logging
import os
import re
import signal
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

# 隔离副本内「依赖准备命令」（代码库绑定 setup，如 npm ci）的超时：比编译验证宽松，
# 首次安装依赖可能数分钟。
BUILD_SETUP_TIMEOUT = int(os.environ.get("FORGE_BUILD_SETUP_TIMEOUT", "600"))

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
    # 仅保留 localhost 例外名单（不透传任何外部代理），使 CLI 直连本地 LiteLLM 代理。
    # 外网代理不从这里走：父进程的 HTTP(S)_PROXY 可能指向本机伪代理（如宿主 AI 工具的
    # 127.0.0.1 隧道），透传会把 pip/git 劫持到拒绝 CONNECT 的端口；需要出网代理时用
    # FORGE_EXEC_PROXY 显式配置（见 _exec_proxy_env）。
    "NO_PROXY", "no_proxy",
)

# ---------------------------------------------------------------------------
# 阶段执行的外网代理（FORGE_EXEC_PROXY）
# ---------------------------------------------------------------------------

_PROXY_PASSTHROUGH_KEYS = (
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
    "http_proxy", "https_proxy", "all_proxy",
)
# 本地服务必须直连：LiteLLM 网关（127.0.0.1:4000）、SurrealDB HTTP 面等。
_LOCAL_NO_PROXY_HOSTS = ("127.0.0.1", "localhost", "::1")


def _exec_proxy_env() -> Dict[str, str]:
    """计算阶段执行的外网代理环境变量（`FORGE_EXEC_PROXY`）。

    默认（未设置）：返回空——CLI 及其 fork 出的 pip / git / curl **直连**外网。
    本机直连可达时这就是正确姿态；同时避免父进程代理变量指向本机伪代理时把流量
    劫持到不存在的隧道（start.sh 的 FORGE_LITELLM_CLEAR_LOCAL_PROXY 注释即此坑）。

    - `FORGE_EXEC_PROXY=inherit`：透传父进程的代理变量（企业网络直连不可用时用；
      父进程没有代理变量则告警并保持直连）；
    - `FORGE_EXEC_PROXY=<url>`：显式指定代理地址，六种大小写形态全部注入；
    - 两种形态都会把 NO_PROXY / no_proxy **补齐**本地主机名单（保留父进程原有例外）：
      LiteLLM 走代理等于自断粮道，这条是硬约束。
    """
    raw = (os.environ.get("FORGE_EXEC_PROXY") or "").strip()
    if not raw:
        return {}
    out: Dict[str, str] = {}
    if raw.lower() == "inherit":
        for k in _PROXY_PASSTHROUGH_KEYS:
            v = os.environ.get(k)
            if v:
                out[k] = v
        if not out:
            logger.warning("FORGE_EXEC_PROXY=inherit 但父进程没有任何代理变量，"
                           "阶段执行将直连外网")
            return {}
    else:
        for k in _PROXY_PASSTHROUGH_KEYS:
            out[k] = raw
    # no_proxy = 本地主机名单 ∪ 父进程已有例外（保序去重）
    hosts: List[str] = []
    for h in _LOCAL_NO_PROXY_HOSTS:
        if h not in hosts:
            hosts.append(h)
    for key in ("NO_PROXY", "no_proxy"):
        for item in (os.environ.get(key) or "").split(","):
            item = item.strip().lower()
            if item and item not in hosts:
                hosts.append(item)
    out["NO_PROXY"] = ",".join(hosts)
    out["no_proxy"] = ",".join(hosts)
    return out

_EXEC_PROCS: Dict[tuple, "asyncio.subprocess.Process"] = {}

_EXEC_CANCEL: Dict[tuple, bool] = {}

# 执行器是否自成会话首进程（POSIX）。启动时传 start_new_session=True，pgid == pid，
# 于是 `killpg` 能覆盖 CLI 自己 fork 出来的工具子进程。
EXEC_SESSION_ISOLATED = hasattr(os, "killpg")

# 凭据类环境变量名（负向名单）。CLI_ALLOWED_ENV 是正向白名单，正常不该出现这些键；
# 这道过滤防的是「将来有人为了排查，临时往白名单里加了一个 *_API_KEY」——那一加就会
# 把它透传给所有执行器。凭据只允许由 `_build_cli_env` 之后的**显式注入**产生。
_CREDENTIAL_ENV_RE = re.compile(
    r"(^|_)(API_?KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIALS?|MASTER_KEY)($|_)",
    re.IGNORECASE)
_CREDENTIAL_PREFIX_RE = re.compile(
    r"^(AWS|AZURE|GCP|GOOGLE|ALIYUN|TENCENT|HUAWEI|OPENAI|ANTHROPIC|DEEPSEEK|MOONSHOT)_",
    re.IGNORECASE)


def looks_like_credential(name: str) -> bool:
    """环境变量名是否「像凭据」。宁可多拦：多拦的后果是 CLI 少一个变量，
    漏放的后果是把用户的密钥交给一个不该看见它的执行器。"""
    return bool(_CREDENTIAL_ENV_RE.search(name)
                or _CREDENTIAL_PREFIX_RE.match(name))


def _inherited_env() -> Dict[str, str]:
    """从父进程继承的基础环境：白名单 ∩ 非凭据（两层过滤，刻意的冗余）。

    只从零构造、不全量透传是既有事实；负向名单是补一道「白名单被误扩展」的兜底。
    """
    return {
        k: os.environ[k] for k in CLI_ALLOWED_ENV
        if k in os.environ and not looks_like_credential(k)
    }


def _signal_exec_group(proc, sig) -> bool:
    """向执行器**所在进程组**发信号；返回 False 表示没有组可发，调用方需回退单进程。

    为什么必须按组：CLI 执行器（claude / codebuddy / codex）不是叶子进程，它会 fork
    出 bash / git / node 去干活。SIGTERM / SIGKILL 只作用于「直接子进程」，孙进程会被
    init 收养继续跑——继续写同一个工作区、继续烧 token，下一次重跑还会和它抢文件。
    实测（`os.fork` 两层，杀中间层）：孙进程存活，且不会收到任何信号。

    只在直接子进程仍存活时发组信号：`proc.pid` 同时是 pgid，父进程一退出这个号就可能
    被内核复用给别人的进程组，那时 killpg 会误杀无关进程。父还活着就说明组归我们。
    """
    if not EXEC_SESSION_ISOLATED or proc.returncode is not None:
        return False
    pid = getattr(proc, "pid", None)
    if pid is None:          # 替身对象没有 pid（真 Process 必有）→ 交给单进程路径
        return False
    try:
        os.killpg(pid, sig)
        return True
    except ProcessLookupError:
        return False          # 组已空
    except PermissionError as e:
        logger.warning(f"向执行器进程组 {pid} 发信号失败（回退单进程）：{e}")
        return False


def _terminate_exec(proc) -> None:
    """优雅终止：先给整组 SIGTERM，组不可用才退回单进程 terminate。"""
    if _signal_exec_group(proc, signal.SIGTERM):
        return
    try:
        proc.terminate()
    except ProcessLookupError:
        pass


# 对外别名（API 取消端点按公开名引用，避免跨模块直接引私有名）。
terminate_exec = _terminate_exec


def _escalate_kill(proc) -> None:
    """取消 / 超时升级钩子：SIGTERM 未生效时发 SIGKILL 强杀（B2）。

    子进程已退出（returncode 非 None）时静默跳过——**不用 killpg 兜底**：父进程退出后
    pgid 可能已被内核复用，那时按组杀会误伤无关进程（宁可留孤儿也不制造误杀）。

    ⚠️ 顺序：先杀整组再杀单进程。反过来的话，父进程一死就再也找不到组，孙进程跑掉。
    """
    if _signal_exec_group(proc, signal.SIGKILL):
        return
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
    - `native` + 走网关（trae / dsh 默认；codebuddy 仅显式 use_gateway: true 时）：
      注入该 CLI 自己的端点变量（`gateway_env`，如 codebuddy 的 CODEBUDDY_BASE_URL /
      API_KEY / MODEL），指向 LiteLLM。这是「执行器兼容 forge LLM 配置」的落点：
      模型名、供应商目录、上下文预算全部回到 providers.yaml 那一套，且不碰用户全局配置
      （进程级隔离）。各 CLI 的注入通道见 gateway_inject。
    - `native` + 不走网关（trae / dsh 显式 `use_gateway: false`；codebuddy **默认**）：
      **不注入**任何代理变量；模型选择通过 --model（模型 ID）表达。codebuddy 默认
      native + `hy4flash-free`（其免费模型只在 CLI 自身账号/端点下可用）。

    ⚠️ 模型名双轨制（关键，Claude Code 2.x 客户端校验）：
    - ANTHROPIC_MODEL / ANTHROPIC_SMALL_FAST_MODEL 必须是对 CLI 合法的「档位名」
      （sonnet / opus / haiku / claude-* 全名）——由 norm_model 传入；否则 Claude Code
      会在发请求前以 unrecognized_model 致命拦截（即便 LiteLLM 代理本可接受该本地别名）。
    - 真正的 LiteLLM 别名（如 ollama/qwen3:14b）只放在 ANTHROPIC_DEFAULT_SONNET_MODEL
      等 *_DEFAULT_* 变量里，由 CLI 在发请求时按档位映射回该别名，再经代理路由到本地模型。
    """
    env: Dict[str, str] = _inherited_env()
    # 外网代理：默认直连；FORGE_EXEC_PROXY 配置时注入（ LiteLLM 本机直连不受影响）
    env.update(_exec_proxy_env())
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
    # 先 SIGTERM 优雅退出（整组）；若 KILL_GRACE_SECONDS 后仍存活，由 _escalate_kill 升级。
    _terminate_exec(proc)
    threading.Timer(KILL_GRACE_SECONDS, _escalate_kill, args=(proc,)).start()
    return True
