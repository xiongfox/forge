"""LiteLLM 代理启动包装器。

背景：本机沙箱的 Security Center 会拦截临时文件的 unlink，导致 Python 的
tempfile._get_default_tempdir() 把「删不掉」判定为「目录不可用」，
litellm 直接启动即报 "No usable temporary directory found"。

解法：在 import litellm 之前预设 tempfile.tempdir（gettempdir() 命中已设值时
不做创建+删除探测），并同步 TMPDIR 供子进程使用。

密钥治理（F3 解耦）：本地代理 master_key 从 FORGE_PROXY_MASTER_KEY（缺省回落
FORGE_LLM_KEY）读取；上游网关密钥一律从 providers.yaml 的 upstream_api_key /
api_key（${FORGE_LLM_KEY} 等）解析，仅落在生成的 model_list.litellm_params.api_key
（服务端、按模型路由），与 master_key 解耦。**任何文件都不写密钥字面量**——运行时
配置由 litellm_config_builder 从 providers.yaml 投影生成到 .tmp/（已被 .gitignore 排除）。
"""
import os
import sys
import tempfile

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
# master_key 解耦（F3）。此处仅做「缺密钥」软提示——不影响代理启动（本地 Ollama 无需密钥）。
if not (os.environ.get("FORGE_LLM_KEY") or os.environ.get("FORGE_PROXY_MASTER_KEY")):
    sys.stderr.write(
        "[run_litellm][warn] 未设置 FORGE_LLM_KEY：依赖上游网关密钥的供应商"
        "（lan_gateway 等）将因上游鉴权失败返回 401。请确认 .env 已配置 FORGE_LLM_KEY。\n"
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
    # 本地代理 master_key：与上游网关密钥解耦（F3）。优先 FORGE_PROXY_MASTER_KEY，
    # 缺省回落 FORGE_LLM_KEY（向后兼容当前「同一密钥」用法）。
    # 注意：上游密钥不再由本脚本注入，而是落在生成的 model_list.litellm_params.api_key
    # 里（从 providers.yaml 的 upstream_api_key / api_key 解析），由代理服务端按模型路由。
    MASTER_KEY = os.environ.get("FORGE_PROXY_MASTER_KEY") or os.environ.get("FORGE_LLM_KEY") or ""
    if not MASTER_KEY:
        sys.stderr.write(
            "[run_litellm] 未设置代理 master_key（FORGE_PROXY_MASTER_KEY 或 FORGE_LLM_KEY）。\n"
            "  解决：在 forge 根目录 .env 中配置其中一个环境变量（start.sh 会自动加载），\n"
            "  或 export 后重试。\n"
        )
        sys.exit(1)
    # 旧环境变量兼容：LITELLM_MASTER_KEY 沿用本地 master_key（仅管本地鉴权）。
    os.environ["LITELLM_MASTER_KEY"] = MASTER_KEY
    os.environ["LAN_GATEWAY_API_KEY"] = (
        os.environ.get("FORGE_LLM_KEY") or MASTER_KEY
    )

    # 生成运行时配置（model_list 自动投影 + general_settings），写 .tmp 后交给代理。
    # 解析 --port / -p（缺省 4000）；忽略历史遗留的 --config（model_list 不再手工维护）。
    extra = sys.argv[1:]
    runtime_cfg = os.path.join(TMP, "litellm_config.generated.yaml")
    try:
        # allow_client_side_credentials=False（F2 整改）：关闭请求级动态路由，从根本消除
        # 「代理被当开放转发器」的 SSRF / 密钥转发面。所有路由已全量生成到 model_list，
        # 关闭不影响任何既有路由；如需临时恢复直连 / override 供应商再置 True。
        res = write_runtime_config(runtime_cfg, master_key=MASTER_KEY, allow_client_side=False)
    except Exception as e:
        sys.stderr.write(f"[run_litellm] 生成代理配置失败: {e}\n")
        sys.exit(1)
    for w in res.get("_warnings", []):
        sys.stderr.write(f"[run_litellm][warn] {w}\n")
    sys.stderr.write(
        f"[run_litellm] 已从 providers.yaml 生成 {len(res['model_list'])} 条路由，"
        f"master_key 与上游密钥已解耦。\n"
    )

    final = ["--config", runtime_cfg]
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
