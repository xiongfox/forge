"""LiteLLM 代理启动包装器。

背景：本机沙箱的 Security Center 会拦截临时文件的 unlink，导致 Python 的
tempfile._get_default_tempdir() 把「删不掉」判定为「目录不可用」，
litellm 直接启动即报 "No usable temporary directory found"。

解法：在 import litellm 之前预设 tempfile.tempdir（gettempdir() 命中已设值时
不做创建+删除探测），并同步 TMPDIR 供子进程使用。

密钥治理（F3 解耦）：本地代理**不做自身授权（无 master_key）**，以开放模式运行；
上游网关密钥一律从 providers.yaml 的 upstream_api_key / api_key（${FORGE_LLM_KEY} 等）
解析，仅落在生成的 model_list.litellm_params.api_key（服务端、按模型路由），与本地代理鉴权解耦。
**任何文件都不写密钥字面量**——运行时配置由 litellm_config_builder 从 providers.yaml
投影生成到 .tmp/（已被 .gitignore 排除）。
"""
import os
import sys
import tempfile

import yaml

# 确保项目根目录（含 forge 包）在 sys.path 上，使下方 `from forge.litellm_config_builder
# import ...` 在任何调用方式下都能解析（start.sh 以 ${ROOT}/run_litellm.py 启动，
# 但防御性地显式插入项目根，避免从子目录运行时导入失败）。
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# 可选：清除从 .env / shell 继承的「localhost 出口代理」（如本沙箱注入的
# http://127.0.0.1:xxxx）。litellm 的 httpx 客户端会沿用 HTTP_PROXY/HTTPS_PROXY 转发外部请求；
# 若该代理只存在于特定网络命名空间（如沙箱），后台进程连上游 上游局域网网关（<UPSTREAM_GATEWAY_HOST>:4000）
# 会被路由到不存在的代理端口而 connection refused。上游网关走直连即可。
# 默认不开启，避免误伤真实企业代理；仅当显式设置 FORGE_LITELLM_CLEAR_LOCAL_PROXY=1 时，
# 才清除指向本机（127.0.0.1/localhost）的伪代理（保留非 localhost 的真实代理）。
if os.environ.get("FORGE_LITELLM_CLEAR_LOCAL_PROXY") == "1":
    for _p in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        _v = os.environ.get(_p, "")
        if _v and ("127.0.0.1" in _v or "localhost" in _v):
            os.environ.pop(_p, None)

# 上游 LAN 网关密钥：由 providers.yaml 的 upstream_api_key / api_key（${FORGE_LLM_KEY}）解析，
# 仅落在生成的 model_list.litellm_params.api_key 里（服务端、按模型路由），与本地代理
# 与本地代理鉴权解耦（F3，本地代理不做自身授权）。此处仅做「缺密钥」软提示——
# 不影响代理启动（本地 Ollama 无需密钥）。
if not os.environ.get("FORGE_LLM_KEY"):
    sys.stderr.write(
        "[run_litellm][warn] 未设置 FORGE_LLM_KEY：依赖上游网关密钥的供应商"
        "（deepseek 等）将因上游鉴权失败返回 401。请确认 .env 已配置 FORGE_LLM_KEY。\n"
    )

TMP = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".tmp")
os.makedirs(TMP, exist_ok=True)
tempfile.tempdir = TMP
os.environ["TMPDIR"] = TMP
os.environ["TEMP"] = TMP
os.environ["TMP"] = TMP

# 强制 Anthropic /v1/messages -> OpenAI /v1/chat/completions（而非 Responses API）：
# 上游 vLLM 网关不支持 Responses API（/v1/responses），否则返回 400/403。
# 必须在 import litellm 之前用环境变量固定，使全局初始化即为 True，
# 否则 run_server 重载模块会被 __init__ 默认值（读同名环境变量，缺省 False）复位。
os.environ.setdefault("LITELLM_USE_CHAT_COMPLETIONS_URL_FOR_ANTHROPIC_MESSAGES", "true")

# LiteLLM 的 DB 异常分类器（litellm/proxy/db/exception_handler.py）在无数据库配置下
# 仍会 `import prisma`——forge 全程不接数据库（内存模式），prisma 未安装。一旦上游鉴权
# 失败（如空密钥 / 密钥不匹配），分类器本应回 401，却因 `import prisma` 抛
# ModuleNotFoundError 触发二次异常，把响应变成 500 Internal Server Error，掩盖真实错误。
# 这里仅当真实 prisma 缺失时注入最小 stub 进 sys.modules，使所有 prisma.* isinstance
# 判定对「非 prisma 异常」返回 False（即「非数据库错误」分支），从而回干净的 401。
# 若日后真实安装 prisma，本分支不生效，使用真实包。
import sys as _sys  # noqa: E402
if "prisma" not in _sys.modules:
    try:
        import prisma  # noqa: F401  (真实安装时使用真实包)
    except Exception:
        import types as _types

        _prisma = _types.ModuleType("prisma")
        _prisma_errors = _types.ModuleType("prisma.errors")
        _prisma_engine = _types.ModuleType("prisma.engine")
        _prisma_engine_errors = _types.ModuleType("prisma.engine.errors")

        class _PrismaError(Exception):
            code = None

        _prisma_errors.PrismaError = _PrismaError
        for _n in (
            "DataError",
            "UniqueViolationError",
            "ForeignKeyViolationError",
            "MissingRequiredValueError",
            "RawQueryError",
            "TableNotFoundError",
            "RecordNotFoundError",
            "ClientNotConnectedError",
            "HTTPClientClosedError",
        ):
            setattr(_prisma_errors, _n, type(_n, (_PrismaError,), {}))
        _prisma_engine_errors.EngineConnectionError = type(
            "EngineConnectionError", (Exception,), {}
        )
        _prisma.errors = _prisma_errors
        _prisma.engine = _prisma_engine
        _prisma_engine.errors = _prisma_engine_errors
        _sys.modules["prisma"] = _prisma
        _sys.modules["prisma.errors"] = _prisma_errors
        _sys.modules["prisma.engine"] = _prisma_engine
        _sys.modules["prisma.engine.errors"] = _prisma_engine_errors

import litellm  # noqa: E402

# 双保险（与环境变量配合）：强制走 /v1/chat/completions 路径，并在 main.acompletion
# 入口统一把 system 消息提到最前。环境变量负责初始化值，这里再显式兜底。
litellm.use_chat_completions_url_for_anthropic_messages = True

from litellm import run_server  # noqa: E402
# 配置生成器：model_list 由 providers.yaml 单一事实来源自动投影（F1/F3/F5/F6/F10）。
from forge.litellm_config_builder import write_runtime_config  # noqa: E402

if __name__ == "__main__":
    if sys.argv[0].endswith(".exe"):
        sys.argv[0] = sys.argv[0][:-4]
    # 生成运行时配置（model_list 自动投影 + general_settings），写 .tmp 后交给代理。
    # 本地代理不做自身授权（无 master_key），无需从 LLM 配置保存处读取 master_key；
    # 上游网关密钥由 providers.yaml 解析后落在 model_list，与本地代理鉴权解耦。
    # 解析 --port / -p（缺省 4000）；忽略历史遗留的 --config（model_list 不再手工维护）。
    extra = sys.argv[1:]
    runtime_cfg = os.path.join(TMP, "litellm_config.generated.yaml")
    if os.path.exists(runtime_cfg) and os.path.getsize(runtime_cfg) > 0:
        # 后端 lifespan 已从 providers 表投影过：本独立进程直接加载该文件，**不再**
        # 从种子 providers.yaml 重新生成覆盖——否则启动一次代理就把库里的改动冲掉，
        # 正是「配置分叉且不报错」的老问题。代理以 --reload 监听同一文件，写端点
        # 改库后会重新投影，这里拿到的永远是该进程启动时最新的那一份。
        try:
            with open(runtime_cfg, "r", encoding="utf-8") as f:
                existing = yaml.safe_load(f) or {}
            res = {"model_list": existing.get("model_list") or [], "_warnings": []}
            source = "服务端投影文件"
        except Exception as e:
            sys.stderr.write(f"[run_litellm] 读取已有投影文件失败: {e}\n")
            sys.exit(1)
    else:
        # 首启兜底：后端尚未投影（独立启动代理 / 尚未落库）时，才从种子 yaml 生成一次。
        # allow_client_side_credentials=False（F2 整改）：关闭请求级动态路由，从根本消除
        # 「代理被当开放转发器」的 SSRF / 密钥转发面。
        try:
            res = write_runtime_config(runtime_cfg, allow_client_side=False)
            source = "种子 yaml（首启兜底）"
        except Exception as e:
            sys.stderr.write(f"[run_litellm] 生成代理配置失败: {e}\n")
            sys.exit(1)

    # 网关鉴权开关：FORGE_PROXY_MASTER_KEY 非空才进入严格模式。master_key 明文只经
    # 进程环境变量传给 LiteLLM（LITELLM_MASTER_KEY），不写进生成的 YAML、不写死在代码里。
    # 默认开放模式完全沿用历史行为（不设该变量，代理免鉴权）。
    master_key = os.environ.get("FORGE_PROXY_MASTER_KEY", "").strip()
    if master_key:
        os.environ["LITELLM_MASTER_KEY"] = master_key
        mode = "严格模式（master_key + 虚拟密钥，节点须配 FORGE_PROXY_API_KEY）"
    else:
        mode = "开放模式（无 master_key）"
    os.environ["LAN_GATEWAY_API_KEY"] = os.environ.get("FORGE_LLM_KEY", "")
    for w in res.get("_warnings", []):
        sys.stderr.write(f"[run_litellm][warn] {w}\n")
    sys.stderr.write(
        f"[run_litellm] 已从{source} 加载 {len(res['model_list'])} 条路由，"
        f"{mode}，上游密钥已解耦。\n"
    )

    # --reload：代理监听 runtime_cfg（本脚本刚生成的 model_list 投影）变化，文件一变
    # 即自动加载新路由/密钥——配合 API 层保存配置后的重新投影，实现「改 LLM 配置无需
    # 手动重启代理」。LiteLLM 的 dev reload 会额外监听该 --config YAML 与 .env（见
    # litellm proxy_cli.configure_dev_reload），watchfiles 已安装、响应为毫秒级。
    # 注意：--reload 是 uvicorn supervisor 模式，重启 worker 但维持端口，不会出现端口竞态。
    final = ["--config", runtime_cfg, "--reload"]
    _has_port = any(a in ("--port", "-p") for a in extra)
    # 用户若显式追加其它 litellm 参数（如 --port 4001）则保留
    _skip = False
    for _a in extra:
        if _skip:
            _skip = False
            continue
        if _a in ("--config", "-c"):
            _skip = True
            continue
        final.append(_a)
    if not _has_port:
        final += ["--port", "4000"]
    sys.exit(run_server(args=final, standalone_mode=False))
