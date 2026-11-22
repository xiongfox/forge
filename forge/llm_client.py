"""
forge · 多供应商 LLM 调用器（OpenAI 兼容，httpx，免装 openai 库）

单网关 + 别名路由模型（所有访问统一经 LiteLLM 代理）：
  forge 不逐供应商配置「代理地址」——代理地址是全局固定网关，默认即本地 LiteLLM 代理
  http://127.0.0.1:4000/v1（代理开放模式运行，不做自身授权，无 master_key）。
  路由事实只有一份：config/providers.yaml（供应商 + 模型 + 真实后端 + 密钥引用），
  由 litellm_config_builder 在代理启动时自动投影成 model_list（单一事实来源，F1）。
  发起请求时，forge 按「供应商 + 模型名」拼出代理别名 "<provider>/<model>"
  （如 ollama/chat），请求体中不再携带 api_base / api_key（F5）；代理按 model_list
  查出真实后端与上游密钥并转发。上游密钥仅存在于代理侧 model_list，本地代理不做自身授权
  （无 master_key），两者解耦（F3）。直连 / 外部供应商（provider_url 为空）仍走动态路由作为兼容回落。

多供应商支持：
  providers.yaml 里每个供应商用 provider_url / api_key / default_model /
  models 描述供应信息；阶段可在 sdlc.yaml 用 provider: xxx 指定预设，运行时也可用
  FORGE_LLM_PROVIDER 环境变量切换默认预设。

角色注册表：
  config/agents.yaml 为 forge 自有的角色 system_prompt 注册表（按角色名索引），
  与 providers.yaml 完全解耦：连接信息只管连接，角色信息只管提示词。

base_url 约定：
  httpx 的 base_url 直接作为根，请求 {base_url}/chat/completions，
  所以带 /v1 的 base_url 正好匹配，不会双拼 /v1。
"""

import os
import re
import json
import logging
from pathlib import Path
from typing import Optional, AsyncIterator, Dict, List

import yaml

logger = logging.getLogger(__name__)

# ${ENV} 插值收口到单一实现（F10）：本模块与 litellm_config_builder 共用一份逻辑，
# 避免「代理侧解析出密钥、forge 侧没解析」这类只靠注释维持一致的隐性漂移。
from .env_expand import expand_env  # noqa: E402  (紧随 logger，保持常量区完整)

# 全局代理（网关）地址默认值：本地 LiteLLM 代理（OpenAI 兼容，带 /v1）。
# 所有供应商请求统一发到该地址，由其按 litellm_config.yaml 路由；供应商页不再逐条配置代理。
# 允许部署时覆盖（Docker / 独立网关）：FORGE_PROXY_URL；不设则保持原本机默认，行为不变。
DEFAULT_PROXY_URL = os.environ.get("FORGE_PROXY_URL", "http://127.0.0.1:4000/v1")

# LiteLLM 代理配置文件：所有大模型访问的统一网关路由表（model_list 把模型别名翻译到
# 真实后端 vLLM / Ollama / 云厂商；general_settings 为代理通用设置，本地代理不做自身授权（无 master_key））。看板「LLM 配置页」
# 的「LiteLLM 代理」Tab 动态读写本文件。
LITELLM_CONFIG_PATH = Path(__file__).parent.parent / "config" / "litellm_config.yaml"


def _expand_env(val):
    """兼容别名：实现已收口到 `forge/env_expand.py`（与 litellm_config_builder 共用一份）。"""
    return expand_env(val)


_LOCAL_HOSTS = {"127.0.0.1", "localhost", "0.0.0.0", "::1", ""}


def audit_provider_credentials(providers: Dict[str, dict]) -> List[str]:
    """启动自检：远程供应商解析出空密钥时告警，暴露「环境变量没注入」的配置缺口。

    为什么不是硬失败：本机 Ollama 这类免鉴权后端合法地没有密钥，本地路径也就没配
    provider_url，无法用「有没有 key」一刀切。判据取「配了 provider_url 但 host 不是
    本机 → 必然需要鉴权」。返回问题列表（同时打日志），便于测试与运维视图复用。
    """
    from urllib.parse import urlparse

    problems: List[str] = []
    for name, p in providers.items():
        url = (p.get("provider_url") or "").strip()
        if not url or p.get("api_key"):
            continue
        host = (urlparse(url).hostname or "").lower()
        if host in _LOCAL_HOSTS:
            continue
        problems.append(name)
    if problems:
        logger.warning(
            "供应商 %s 配了远程地址但密钥为空："
            "通常是部署环境未注入对应环境变量（providers.yaml 中形如 ${VAR}）。"
            "这些供应商的请求会因上游 401 失败。", ", ".join(problems)
        )
    return problems


def _normalize_openai_usage(u: dict) -> dict:
    """把 OpenAI 兼容 / LiteLLM 流末 usage 块归一化为 forge 内部 token 事件。

    基础三件套（prompt / completion / total tokens）必含；prompt cache 相关字段按两套来源
    兼容抽取，统一映射到 `cache_read_tokens` / `cache_creation_tokens` 规范键
    （与 runners/common.py 的 Claude Code 路径输出同构，供 _acc_usage / _record_token_usage
    统一累计并反推缓存命中率）：
      - LiteLLM / Anthropic 归一化顶层：`cache_read_input_tokens` / `cache_creation_input_tokens`；
      - OpenAI 原生 prompt 缓存：`prompt_tokens_details.cache_read_tokens` / `.cache_creation_tokens`。
    仅当任一缓存字段非零时才带上缓存键（与 Claude Code 路径一致：无缓存则不污染事件）。
    """
    if not isinstance(u, dict):
        return {}
    out = {
        "prompt_tokens": int(u.get("prompt_tokens") or 0),
        "completion_tokens": int(u.get("completion_tokens") or 0),
        "total_tokens": int(u.get("total_tokens") or 0),
    }
    # 两套缓存来源：先取 LiteLLM / Anthropic 顶层归一化字段，再回退 OpenAI 原生 details
    # （`or` 链：顶层为 0 / 缺失时自然回落 details；全缺失兜底 0）。
    details = u.get("prompt_tokens_details") or {}
    cache_read = int(u.get("cache_read_input_tokens")
                     or details.get("cache_read_tokens") or 0)
    cache_creation = int(u.get("cache_creation_input_tokens")
                         or details.get("cache_creation_tokens") or 0)
    if cache_read or cache_creation:
        out["cache_read_tokens"] = cache_read
        out["cache_creation_tokens"] = cache_creation
    return out


class LLMClient:
    """多供应商、OpenAI 兼容的流式 LLM 调用器（基于 httpx）。"""

    def __init__(self, config_path: str = None, providers_path: str = None,
                 provider: str = None, model: str = None,
                 base_url: str = None, api_key: str = None):
        # ---- 读角色注册表（forge 自有 config/agents.yaml，仅 system_prompt / allowed_tools）----
        self.config_path = config_path or str(
            Path(__file__).parent.parent / "config" / "agents.yaml"
        )
        with open(self.config_path, "r", encoding="utf-8") as f:
            self.config = yaml.safe_load(f) or {}

        # ---- 读供应商注册表 ----
        self.providers_path = Path(
            providers_path or (Path(__file__).parent.parent / "config" / "providers.yaml")
        )
        self.providers, self.default_provider = self._load_providers()

        # ---- 全局默认供应商优先级：构造参数 > 环境变量 > 注册表默认 ----
        self.default_provider = (
            provider
            or os.environ.get("FORGE_LLM_PROVIDER")
            or self.default_provider
        )
        # 兼容旧调用：直接传 base_url/api_key/model 时，注入一个 'override' 供应商
        if base_url or api_key or model:
            self.providers["override"] = self._normalize_provider("override", {
                "label": "构造参数覆盖",
                "type": "openai",
                "proxy_url": base_url or self.providers[self.default_provider]["base_url"],
                "provider_url": "",
                "api_key": api_key or self.providers[self.default_provider]["api_key"],
                "default_model": model or self.providers[self.default_provider]["default_model"],
                "model_aliases": {},
                "models": [],
            })
            self.default_provider = "override"
        logger.info(f"LLMClient 初始化: 默认供应商={self.default_provider} "
                    f"可用={list(self.providers)}")
        audit_provider_credentials(self.providers)

    # ============ 供应商加载 ============
    def _load_providers(self):
        providers: Dict[str, dict] = {}
        default_provider = None
        if self.providers_path.exists():
            with open(self.providers_path, "r", encoding="utf-8") as f:
                cfg = yaml.safe_load(f) or {}
            for name, p in (cfg.get("providers") or {}).items():
                providers[name] = self._normalize_provider(name, p)
            default_provider = cfg.get("default_provider")
        if not providers:
            raise FileNotFoundError(
                f"供应商注册表不存在或为空: {self.providers_path}（至少需配置一个 provider）"
            )
        if not default_provider:
            default_provider = next(iter(providers))
        return providers, default_provider

    def _normalize_provider(self, name, p: dict) -> dict:
        # 代理地址（proxy_url）：所有大模型访问统一经 LiteLLM 代理这一「全局网关」。
        # 代理地址是全局概念，由 litellm_config.yaml 维护，不在供应商页逐条配置；
        # 供应商页只配置 provider_url（真实后端地址，仅作元数据 / 供代理路由参考）、
        # api_key 与 default_model。forge 一律把请求发到全局代理 DEFAULT_PROXY_URL，
        # 由代理按 litellm_config.yaml 把模型别名路由到真实后端。
        # 向后兼容：旧 providers.yaml 显式写了 proxy_url（非空）仍按该地址走；
        #   为空 / 缺省（含遗留 base_url）→ 回落全局默认代理 DEFAULT_PROXY_URL。
        has_proxy_key = "proxy_url" in p
        explicit_proxy = p.get("proxy_url")
        legacy_base = p.get("base_url")
        if has_proxy_key and explicit_proxy:
            proxy_url = _expand_env(explicit_proxy)          # 显式指定代理（如 override 直连场景）
        elif legacy_base:
            proxy_url = _expand_env(legacy_base)             # 兼容旧配置（内部迁移，不再新增）
        else:
            proxy_url = DEFAULT_PROXY_URL                    # 全局默认代理（统一网关）
        provider_url = _expand_env(p.get("provider_url", ""))
        # 生效地址：统一走全局 LiteLLM 代理；provider_url 为真实后端地址，
        # 随请求以 api_base 形式交给代理做「请求级动态路由」（见 run_agent_stream）。
        base_url = proxy_url
        route = "proxy"
        return {
            "label": p.get("label", name),
            "category": p.get("category", "lan"),   # lan / cloud / executor，仅用于前端分组展示
            "type": p.get("type", "openai"),
            # litellm_provider：请求级动态路由时模型名的协议前缀（openai / ollama_chat / ...）。
            # 决定代理用哪种提供商协议把请求转发到 api_base；缺省 openai（OpenAI 兼容后端）。
            "litellm_provider": p.get("litellm_provider", "openai"),
            "base_url": base_url,
            "proxy_url": proxy_url,
            "provider_url": provider_url,
            "route": route,
            "api_key": _expand_env(p.get("api_key", "")),
            "default_model": p.get("default_model", ""),
            "small_fast_model": p.get("small_fast_model", ""),
            "model_aliases": p.get("model_aliases", {}) or {},
            "models": p.get("models", []) or [],
            # 可选调优字段（providers.yaml 按供应商配置；None 时走 run_agent_stream 内默认）：
            #   max_tokens     单次生成上限（默认 16384）
            #   timeout        读超时秒数（默认 180；本地大模型建议 600）
            #   context_limit  模型上下文窗口（配置后启用提示词体量预检，超限直接报错）
            #   max_output_tokens  执行器（Claude Code）请求的输出上限；自研路径用 max_tokens
            "max_tokens": p.get("max_tokens"),
            "timeout": p.get("timeout"),
            "context_limit": p.get("context_limit"),
            "max_output_tokens": p.get("max_output_tokens"),
        }

    # ============ 供应商查询（供前端/API）============
    def get_provider(self, name: Optional[str]) -> dict:
        name = name or self.default_provider
        if name not in self.providers:
            raise KeyError(f"未知供应商: {name}（可选: {list(self.providers)}）")
        return self.providers[name]

    def list_providers(self) -> dict:
        out = []
        for name, p in self.providers.items():
            out.append({
                "name": name,
                "label": p.get("label", name),
                "category": p.get("category", "lan"),   # lan / cloud / executor，仅前端分组展示
                "type": p.get("type", "openai"),
                "base_url": p.get("base_url"),
                "proxy_url": p.get("proxy_url"),
                "provider_url": p.get("provider_url"),
                "route": p.get("route"),
                "default_model": p.get("default_model"),
                "models": list(p.get("models", [])),
                "has_api_key": bool(p.get("api_key")),
                # 上下文预算：LLM 配置页要能一眼看到窗口，并在弹窗里改。
                # null = 未配置（不启用提示词体量预检）。
                "context_limit": p.get("context_limit"),
                "max_tokens": p.get("max_tokens"),
                "max_output_tokens": p.get("max_output_tokens"),
            })
        return {"default_provider": self.default_provider, "providers": out}

    async def list_models(self, name: str) -> dict:
        """返回某供应商可用模型。

        双地址模型下：
          - 经代理（route=proxy）：base_url 是 LiteLLM 代理，动态模型列表统一从
            LiteLLM 的 /v1/models 读取（单一事实来源），合并进静态 models 清单。
          - 直连供应商（route=provider，如 DeepSeek）：供应商一般没有 /models 端点，
            直接回落静态清单，避免无谓的失败请求。
        """
        p = self.get_provider(name)
        models: List[str] = list(p.get("models", []))
        # 动态发现：仅「经代理」模式有意义（LiteLLM /v1/models 返回 {"data":[...]} 别名）；
        # 直连供应商时不打 /models，直接返回静态清单。
        base = (p.get("base_url") or "").rstrip("/")
        # 本地代理开放模式运行（无自身授权，无 master_key）；proxy_auth 恒为空，
        # 请求体不发送 Authorization 头即可被代理免鉴权接受。直连供应商用自身密钥。
        proxy_auth = ""
        key = proxy_auth if p.get("route") == "proxy" else (p.get("api_key") or "")
        if p.get("route") == "proxy" and base:
            try:
                import httpx
                headers = {"Content-Type": "application/json"}
                if key:
                    headers["Authorization"] = f"Bearer {key}"
                # 探测超时从 8s 收紧到 3s：代理挂起（不拒绝连接也不响应）时，
                # 页面初始化的模型预拉最多等 3s 即回落静态清单，不影响其它数据展示
                async with httpx.AsyncClient(timeout=3.0, trust_env=False) as c:
                    r = await c.get(base + "/models", headers=headers)
                    if r.status_code == 200:
                        for m in (r.json().get("data") or []):
                            mid = m.get("id") or m.get("model_name") or ""
                            if mid and mid not in models:
                                models.append(mid)
                    else:
                        logger.warning(
                            f"LiteLLM /v1/models 返回 {r.status_code}，"
                            f"仅使用 providers.yaml 静态模型清单"
                        )
            except Exception as e:
                logger.warning(
                    f"从 LiteLLM /v1/models 读取模型列表失败（非致命），"
                    f"回退到静态清单: {e}"
                )
        return {"provider": name, "models": models}

    # ============ 供应商配置维护（看板在线编辑 provider_url / api_key / default_model）============
    _PROVIDER_KEY_RE = re.compile(r"^  ([A-Za-z0-9_]+):\s*(?:#.*)?$")

    def reload_providers(self):
        """重新读取 providers.yaml（在线编辑后热生效，无需重启服务）。"""
        self.providers, dp = self._load_providers()
        self.default_provider = os.environ.get("FORGE_LLM_PROVIDER") or dp
        logger.info(f"providers.yaml 已重载: 默认供应商={self.default_provider} 可用={list(self.providers)}")

    def reload_agents(self):
        """重新读取 agents.yaml（管理员编辑角色人格后热生效，无需重启服务）。

        与配置写入解耦：本方法只负责重载内存；写盘由 role_service 完成（保留注释）。
        """
        import yaml as _yaml
        with open(self.config_path, "r", encoding="utf-8") as f:
            self.config = _yaml.safe_load(f) or {}
        logger.info(f"agents.yaml 已重载: 角色数={len(self.config)}")
        return len(self.config)

    def update_provider(self, name: str,
                        api_key: str = None, default_model: str = None,
                        provider_url: str = None,
                        label: str = None, category: str = None,
                        models: list = None,
                        context_limit: int = None, max_tokens: int = None,
                        max_output_tokens: int = None) -> dict:
        """更新供应商配置并写回 providers.yaml。

        - provider_url / default_model：非空即替换。provider_url 为供应商真实后端地址，
          仅作元数据 / 供 litellm_config.yaml 路由参考；实际请求统一经全局 LiteLLM 代理发出。
        - api_key：传 None / 空串表示「保持不变」，非空则把明文写入 yaml
          （覆盖 ${ENV} 插值；如需改回环境变量方式，手工编辑 yaml 即可）。
        - label / category / models：非 None 即更新（与新增表单保持同一套字段语义）。
        - context_limit / max_tokens / max_output_tokens：None = 保持不变；0 = **删除该字段**
          （回到未配置状态，即不启用预检 / 用默认值）；正整数 = 写入。LLM 配置页据此让
          用户自己校准窗口，不必再手工改 yaml——窗口填错会让提示词预检误拦或放行后被截断。
          其中 max_output_tokens 是执行器后端（claude_cli）专用输出上限，供执行器路径预算预检。
        - 代理地址不在供应商页配置（全局网关，由 litellm_config.yaml 维护）；故本方法不再接收 proxy_url。
        - 采用「块内逐行替换」而非整体 yaml.dump，保留文件中原有注释。
        """
        if name not in self.providers:
            raise KeyError(f"未知供应商: {name}（可选: {list(self.providers)}）")

        lines = self.providers_path.read_text(encoding="utf-8").splitlines(keepends=True)
        start = next((i for i, ln in enumerate(lines)
                      if self._PROVIDER_KEY_RE.match(ln) and self._PROVIDER_KEY_RE.match(ln).group(1) == name), None)
        if start is None:
            raise KeyError(f"providers.yaml 中未找到供应商块: {name}")
        end = next((j for j in range(start + 1, len(lines)) if self._PROVIDER_KEY_RE.match(lines[j])), len(lines))

        # label / provider_url 含中文 / 特殊字符，写入时用双引号包裹，与 add_provider 一致
        quote_keys = {"label", "provider_url"}

        def replace_field(key: str, value: str) -> bool:
            field = re.compile(r"^(\s+)" + key + r":\s.*$")
            for k in range(start, end):
                if field.match(lines[k]):
                    indent = field.match(lines[k]).group(1)
                    raw = f"{indent}{key}: {self._yaml_scalar(value)}\n" if key in quote_keys else f"{indent}{key}: {value}\n"
                    lines[k] = raw
                    return True
            return False

        def insert_field(key: str, value: str) -> None:
            indent = "    "
            raw = f"{indent}{key}: {self._yaml_scalar(value)}\n" if key in quote_keys else f"{indent}{key}: {value}\n"
            lines.insert(start + 1, raw)
            nonlocal end
            end += 1

        def remove_field(key: str) -> None:
            """整行删除字段（含其紧邻的续行）——用于把窗口改回「未配置」。"""
            field = re.compile(r"^(\s+)" + key + r":\s.*$")
            nonlocal end
            for k in range(start, end):
                if field.match(lines[k]):
                    del lines[k]
                    end -= 1
                    return

        # 注意：provider_url 传空串表示「显式清空」。按「非 None 即写入」处理，空串也会写回
        # （与 default_model / api_key 的「留空=保持不变」语义不同）。前端仅在字段确有改动
        # 时才传值，未改动传 undefined（None）。
        updates = [v for v in (
            ("api_key", api_key), ("default_model", default_model),
            ("provider_url", provider_url), ("label", label), ("category", category),
        ) if v[1] is not None]
        for key, val in updates:
            v = val.strip()
            if not v:
                continue
            if not replace_field(key, v):
                insert_field(key, v)

        # 上下文预算：数值直接写裸整数（不能被 _yaml_scalar 加引号，否则 yaml 读成字符串）。
        # 0 表示显式清除；校验在 API 层做（这里再兜一层，防止绕过 API 直接调用）。
        # max_output_tokens 是执行器后端专用字段，与自研路径的 max_tokens 并列处理。
        for key, val in (("context_limit", context_limit), ("max_tokens", max_tokens),
                         ("max_output_tokens", max_output_tokens)):
            if val is None:
                continue
            n = int(val)
            if n < 0:
                raise ValueError(f"{key} 不能为负数: {n}")
            if n == 0:
                remove_field(key)
            elif not replace_field(key, str(n)):
                insert_field(key, str(n))

        # models 列表：非 None 即整体重写（定位 models: 块并替换其下列表项）
        if models is not None:
            new_models = [str(m).strip() for m in models if str(m).strip()]
            if not new_models:
                new_models = [(default_model or "").strip()] or [""]
            block = ["    models:\n"] + [f"      - {self._yaml_scalar(m)}\n" for m in new_models] + ["\n"]
            m_idx = next((i for i in range(start, end) if re.match(r"^\s*models\s*:\s*$", lines[i])), None)
            if m_idx is not None:
                j = m_idx + 1
                while j < end and re.match(r"^\s*-\s", lines[j]):
                    j += 1
                del lines[m_idx:j]
                lines[m_idx:m_idx] = block
            else:
                lines[end:end] = block

        self.providers_path.write_text("".join(lines), encoding="utf-8")
        self.reload_providers()
        return self.providers[name]

    # ============ 供应商新增 / 删除（看板「LLM 配置页 · 供应商」Tab）============
    @staticmethod
    def _yaml_scalar(v: str) -> str:
        """统一用双引号包裹 YAML 标量（转义 \\ 与 "），避免值里的特殊字符破坏结构。"""
        return '"' + v.replace("\\", "\\\\").replace('"', '\\"') + '"'

    def add_provider(self, name: str, spec: dict) -> dict:
        """新增供应商并写回 providers.yaml（块追加在 default_provider 行之前，保留注释）。

        spec 字段：label / category(lan|cloud) / type(默认 openai) / provider_url /
        api_key / default_model(必填) / models(list[str]，缺省取 [default_model]) /
        context_limit / max_tokens（正整数，窗口与输出上限；缺省不写入=不启用预检）。
        注意：执行器后端（claude_cli）不走本页新增；代理路由仍由 litellm_config.yaml 维护。
        """
        if not re.match(r"^[A-Za-z0-9_]+$", name):
            raise ValueError(f"供应商内部名仅支持字母/数字/下划线: {name!r}")
        if name in self.providers:
            raise ValueError(f"供应商已存在: {name}")
        label = (spec.get("label") or name).strip() or name
        category = (spec.get("category") or "lan").strip()
        if category not in ("lan", "cloud"):
            raise ValueError(f"category 仅支持 lan / cloud: {category}")
        ptype = (spec.get("type") or "openai").strip() or "openai"
        default_model = (spec.get("default_model") or "").strip()
        if not default_model:
            raise ValueError("default_model 不能为空（该供应商的默认模型名）")
        provider_url = (spec.get("provider_url") or "").strip()
        api_key = (spec.get("api_key") or "").strip()
        models = [str(m).strip() for m in (spec.get("models") or []) if str(m).strip()]
        if not models:
            models = [default_model]
        budget: Dict[str, int] = {}
        for key in ("context_limit", "max_tokens"):
            raw = spec.get(key)
            if raw in (None, ""):
                continue
            n = int(raw)
            if n <= 0:
                raise ValueError(f"{key} 必须为正整数: {raw}")
            budget[key] = n

        cat_cn = {"lan": "局域网", "cloud": "云端"}[category]
        block = [f"  # ---------------------------------------------------- {label}（{cat_cn}）\n"]
        block.append(f"  {name}:\n")
        block.append(f"    label: {self._yaml_scalar(label)}\n")
        block.append(f"    category: {category}\n")
        block.append(f"    type: {ptype}\n")
        if provider_url:
            block.append(f"    provider_url: {self._yaml_scalar(provider_url)}\n")
        if api_key:
            block.append(f"    api_key: {self._yaml_scalar(api_key)}\n")
        block.append(f"    default_model: {self._yaml_scalar(default_model)}\n")
        # 裸整数写入（不能加引号，否则 yaml.safe_load 读成字符串，预检的 int() 比较会失准）
        for key, n in budget.items():
            block.append(f"    {key}: {n}\n")
        block.append("    models:\n")
        for m in models:
            block.append(f"      - {self._yaml_scalar(m)}\n")
        block.append("\n")

        lines = self.providers_path.read_text(encoding="utf-8").splitlines(keepends=True)
        # 锚点：providers: 顶层键之内、最后一个供应商块之后
        # （注意：文件中 default_provider 可能在 providers: 之前，不能拿它当锚点）
        prov_idx = next((i for i, ln in enumerate(lines)
                         if re.match(r"^providers\s*:", ln)), None)
        if prov_idx is not None:
            key_idxs = [i for i in range(prov_idx + 1, len(lines))
                        if self._PROVIDER_KEY_RE.match(lines[i])]
            if key_idxs:
                end = next((j for j in range(key_idxs[-1] + 1, len(lines))
                            if re.match(r"^(?:  [A-Za-z0-9_]+:|[A-Za-z0-9_]+\s*:)", lines[j])),
                           len(lines))
                insert_at = end
            else:
                insert_at = prov_idx + 1
            # 插入点前若不是空行，先补一个空行分隔，保持文件可读
            if insert_at > 0 and lines[insert_at - 1].strip() != "":
                block = ["\n"] + block
            lines[insert_at:insert_at] = block
        else:
            # 极端：没有 providers: 键 → 追加到文件末尾
            if lines and lines[-1].strip() != "":
                lines.append("\n")
            lines.extend(block)
        self.providers_path.write_text("".join(lines), encoding="utf-8")
        self.reload_providers()
        return self.providers[name]

    def delete_provider(self, name: str) -> dict:
        """从 providers.yaml 删除供应商（整块移除，含块上方注释行）。

        约束：不允许删除当前默认供应商（default_provider，含 FORGE_LLM_PROVIDER 覆盖）；
        且至少保留一个供应商。删除后热生效。
        """
        if name not in self.providers:
            raise KeyError(f"未知供应商: {name}")
        env_override = os.environ.get("FORGE_LLM_PROVIDER")
        if name == self.default_provider or (env_override and name == env_override):
            raise ValueError("不能删除当前默认供应商（请先切换默认供应商后再删）")
        if len(self.providers) <= 1:
            raise ValueError("至少需要保留一个供应商，无法删除")

        lines = self.providers_path.read_text(encoding="utf-8").splitlines(keepends=True)
        start = next((i for i, ln in enumerate(lines)
                      if self._PROVIDER_KEY_RE.match(ln) and self._PROVIDER_KEY_RE.match(ln).group(1) == name), None)
        if start is None:
            raise KeyError(f"providers.yaml 中未找到供应商块: {name}")
        # 块尾边界：下一个同级供应商键（两空格缩进）或下一个顶层键（如 default_provider）
        end = next((j for j in range(start + 1, len(lines))
                    if re.match(r"^(?:  [A-Za-z0-9_]+:|[A-Za-z0-9_]+\s*:)", lines[j])), len(lines))
        # 一并移除块上方的连续注释行（如 "# ---- xxx"）与块后一个空行，保持文件干净
        head = start
        while head > 0 and lines[head - 1].lstrip().startswith("#"):
            head -= 1
        tail = end
        if tail < len(lines) and lines[tail].strip() == "":
            tail += 1
        del lines[head:tail]
        self.providers_path.write_text("".join(lines), encoding="utf-8")
        self.reload_providers()
        return {"deleted": name, "remaining": list(self.providers)}

    # ============ LiteLLM 代理配置维护（看板「LLM 配置页 · LiteLLM 代理」Tab）============
    @staticmethod
    def _split_yaml_header(text: str) -> str:
        """提取 YAML 顶部注释块：首个顶层键（行首无缩进、以 ':' 结尾，如 'model_list:'）
        出现之前的所有行。保留它即可保住文件头部的架构说明文档。"""
        lines = text.splitlines(keepends=True)
        header = []
        for ln in lines:
            if ln and not ln[0].isspace() and re.match(r"^[A-Za-z0-9_]+\s*:(\s*#.*)?$", ln):
                break
            header.append(ln)
        return "".join(header)

    def read_litellm_config(self) -> dict:
        """读取 LiteLLM 代理配置展示信息（前端「LiteLLM 代理」Tab 消费）。

        返回结构：
          - raw            文档 / 通用设置原文（litellm_config.yaml，含注释）
          - header         顶部注释块
          - model_list     模型路由条目（**现由 providers.yaml 自动生成**：从 builder 投影，
                            单一事实来源，不再手工维护 litellm_config.yaml 的 model_list，F1）
        注：
          - api_key 仅供前端**只读展示**（脱敏由前端处理：${ENV} 占位原样显示、明文密钥打码）。
          - model_list 只读；要改路由请改 providers.yaml 后重启代理（python run_litellm.py）。
        """
        if not LITELLM_CONFIG_PATH.exists():
            raise FileNotFoundError(f"LiteLLM 配置文件不存在: {LITELLM_CONFIG_PATH}")
        text = LITELLM_CONFIG_PATH.read_text(encoding="utf-8")
        # model_list 现由 providers.yaml 自动生成（单一事实来源）：直接从 builder 投影。
        flat_models = []
        try:
            from .litellm_config_builder import build_config
            # 本地代理不做自身授权（无 master_key），此处无需任何代理鉴权参数。
            cfg = build_config()
            for m in cfg.get("model_list", []):
                if not isinstance(m, dict):
                    continue
                lp = m.get("litellm_params", {}) or {}
                flat_models.append({
                    "model_name": m.get("model_name", ""),
                    "model": lp.get("model", ""),
                    "api_base": lp.get("api_base", ""),
                    "api_key": lp.get("api_key", "") or "",
                    "drop_params": bool(lp.get("drop_params", False)),
                })
        except Exception as e:
            logger.warning(f"从 providers.yaml 投影 model_list 失败，回退空列表: {e}")
        return {
            "raw": text,
            "header": self._split_yaml_header(text),
            "model_list": flat_models,
        }

    def write_litellm_config(self, payload: dict) -> dict:
        """写回 litellm_config.yaml。支持两种模式：

          - raw 模式：payload["raw"] 为完整 YAML 文本（用户在原始编辑器里手改），
            解析校验后整体写回，注释 / 格式完全由用户掌控（适合精细调整、
            改 general_settings / allow_client_side_credentials 等）。
          - 结构化模式（model_list）：**已禁用写回**——model_list 现由 providers.yaml
            自动生成（单一事实来源，F1），请改 providers.yaml 后重启代理生效；
            本分支仅返回当前生成结果供前端刷新，不落盘。

        写回后 LiteLLM 代理需重启（python run_litellm.py）才能加载新路由。
        """
        if payload.get("raw") is not None:
            raw = payload["raw"]
            try:
                yaml.safe_load(raw)
            except Exception as e:
                raise ValueError(f"YAML 解析失败: {e}")
            LITELLM_CONFIG_PATH.write_text(raw, encoding="utf-8")
            logger.info("litellm_config.yaml（raw 模式）已更新")
        else:
            # 结构化 model_list 不再由本接口维护：改 providers.yaml 后重启代理即可。
            # general_settings 的修改请走 raw 模式（general_settings 字段忽略）。
            logger.info(
                "model_list 由 providers.yaml 自动生成，结构化写回已禁用"
                "（请改 providers.yaml 后重启代理）。"
            )
        return self.read_litellm_config()

    @staticmethod
    def mask_key(key: str) -> str:
        """API Key 脱敏展示：只露首尾各 4 位。"""
        if not key:
            return ""
        if len(key) <= 8:
            return "****"
        return key[:4] + "****" + key[-4:]

    # 本地代理开放模式运行（无自身授权，无 master_key）；代理路由鉴权头已移除，
    # 不再需要 get_proxy_master_key。

    # ============ system prompt ============
    def _system_prompt(self, agent_type: str, override: str = None) -> str:
        if override:
            return override
        return self.config.get(agent_type, {}).get("system_prompt", "")

    # ============ 流式调用 ============
    async def run_agent_stream(self, agent_type: str, prompt: str,
                               provider: str = None,
                               model: str = None,
                               system_prompt_override: str = None,
                               temperature: float = 0.3) -> AsyncIterator[dict]:
        """流式产出模型结果（OpenAI 兼容 /chat/completions，SSE 解析）。

        产出为事件字典，调用方据此区分「正文」与「思考过程」：
          - {"type": "content", "text": ...}  正文（应保存为阶段产出草稿）
          - {"type": "thought", "text": ...}  思考/推理过程（仅用于控制台展示，不保存）
          - {"type": "error",   "text": ...}  网关/网络错误（仅展示，不保存）
        思考过程来源两类：① OpenAI 兼容的 reasoning_content 字段（Qwen3 / DeepSeek-R1）；
        ② 网关把 <thought>…</thought> / <think>…</think> 标签内联到正文的场景（如局域网网关）。
        """
        import httpx

        sys_p = self._system_prompt(agent_type, system_prompt_override)
        p = self.get_provider(provider)
        m = model or p.get("default_model")
        if not m:
            yield "\n❌ 供应商未配置默认模型。\n"
            return
        # temperature 未显式指定（如非 research 阶段经 stage 配置传 None）时回落默认 0.3，
        # 避免把 None 序列化进 JSON 导致网关报错。
        if temperature is None:
            temperature = 0.3
        aliases = p.get("model_aliases") or {}
        provider_url = (p.get("provider_url") or "").rstrip("/")
        is_proxy_routed = bool(provider_url)
        provider_prefix = p.get("litellm_provider") or "openai"
        base_url = (p.get("base_url") or "").rstrip("/")
        if not base_url:
            yield "\n❌ 供应商未配置地址（代理地址 / 供应商地址均缺失），无法发起请求。\n"
            return
        # 本地代理开放模式运行（无自身授权，无 master_key）。
        proxy_auth = ""
        # 上游供应商密钥：仅直连 / 动态路由场景使用；代理路由场景密钥在代理侧 model_list，不下发（F5）。
        upstream_api_key = p.get("api_key") or ""

        messages = []
        if sys_p:
            messages.append({"role": "system", "content": sys_p})
        messages.append({"role": "user", "content": prompt})

        # ---- 路由方式（F1 / F3 / F5）----
        # provider_url 存在 ⇒ 该供应商有真实后端，走「代理别名路由」：模型名用
        #   "<provider>/<model>"（如 ollama/chat），代理按 model_list 查表转发；
        #   上游 api_base / api_key 由代理侧持有，请求体绝不包含这些字段（密钥不落地到请求）。
        #   别名不在此处预解析：代理的 model_list 已登记逻辑名（ollama/chat）→ 真实模型，
        #   若 forge 侧先解析成 ollama/qwen3:14b 反而会拼出代理未注册的名字导致 400。
        # provider_url 为空 ⇒ 直连 / 动态路由（override 供应商、外部 base_url）：无代理可解析别名，
        #   必须在 forge 侧解析成真实模型名再随请求下发（保留向后兼容）。
        if is_proxy_routed:
            req_model = f"{provider}/{m}"        # 别名路由（自研 self 路径）：发送逻辑名，代理解析别名
        else:
            m_resolved = aliases.get(m, m)
            req_model = f"{provider_prefix}/{m_resolved}"

        url = base_url + "/chat/completions"
        # 鉴权头：
        #  - 代理路由（provider_url 存在）：代理开放模式免鉴权（无 master_key，与上游密钥解耦 F3）；
        #  - 直连 / 动态路由：用上游供应商密钥。
        # 空串会拼成 "Bearer "（尾部空格），httpx 会直接抛 "Illegal header value" 崩溃，
        # 故仅在密钥非空时发送；免鉴权本地服务（如 Ollama）不发送该头即可正常请求。
        headers = {"Content-Type": "application/json"}
        if is_proxy_routed:
            # 本地代理开放模式运行（无自身授权，无 master_key），请求免本地鉴权即可被接受，
            # 不发送 Authorization 头。proxy_auth 恒为空。
            if proxy_auth:
                headers["Authorization"] = f"Bearer {proxy_auth}"
            else:
                logger.debug("本地代理开放模式（无 master_key），请求免鉴权。")
        else:
            if upstream_api_key:
                headers["Authorization"] = f"Bearer {upstream_api_key}"
            else:
                logger.warning(
                    f"供应商 {p.get('label', provider)} 未配置 api_key，"
                    f"不发送 Authorization 头（仅适用于免鉴权本地服务；"
                    f"云厂商将返回 401，请配置对应 *_API_KEY 环境变量）"
                )
        # max_tokens：默认 16384，避免长文档（调研 / 规划 / 设计报告）被截断；
        # 可经 providers.yaml 的 <provider>.max_tokens 覆盖（按模型实际上下文上限调整）。
        base_max = int(p.get("max_tokens") or 16384)
        # 读超时：默认 180s；本地大模型（14B+）冷加载与超长提示词预填充远超此值，
        # 可经 providers.yaml 的 <provider>.timeout 覆盖（ollama 建议 600）。
        read_timeout = float(p.get("timeout") or 180.0)
        # 提示词体量预检：本地模型上下文窗口有限（如 Ollama qwen3:14b 为 32768），
        # 超长提示词会被服务端静默截断（keep 头尾、丢中间），且预填充极慢——
        # 首 token 可能数分钟，必然触发读超时，用户干等半天只等到一个超时错误。
        # 这里按「CJK/全角≈1 token、ASCII≈4 字符/token」粗估（留了余量），
        # 超过 <provider>.context_limit 直接失败并给出可操作建议。
        # 未配置 context_limit 的供应商（云厂商窗口大）不启用该预检。
        ctx_limit = p.get("context_limit")
        if ctx_limit:
            est = 0
            for msg in messages:
                for ch in msg.get("content") or "":
                    est += 1 if ord(ch) > 0x2E80 else 0.25
            est = int(est) + 4 * len(messages)   # 每条消息的结构开销
            if est > int(ctx_limit):
                yield {"type": "error", "fatal": True, "reason": "ctx_exceeded", "text": (
                    f"\n❌ 提示词体量超限，已阻止运行（避免截断后跑偏 + 长时间挂起）。\n"
                    f"   估算提示词 ≈ {est:,} tokens，超过 {p.get('label', provider)}"
                    f"（{m}）的上下文上限 {int(ctx_limit):,}。\n"
                    f"   可选处理：\n"
                    f"   ① 换用大上下文的云 / 网关模型跑本阶段（如 ollama 的 chat、"
                    f"deepseek 的 deepseek-chat、qwen 的 qwen-plus）；\n"
                    f"   ② 精简需求原文（当前 {est:,} tokens 里绝大部分是需求正文）后再用本地模型跑；\n"
                    f"   ③ 如确需强行运行（服务端会截断提示词、产出质量无保证），"
                    f"在 providers.yaml 的 {provider} 块调大 context_limit。\n")}
                return
        # 部分模型对 max_tokens 有硬上限，超过会返回 400；这里准备「减半」候选序列，
        # 遇到 token 超限类 400 时自动降到更小值重试（下限 2048），避免阶段因参数直接失败。
        token_candidates = []
        mt = base_max
        while mt >= 2048:
            token_candidates.append(mt)
            mt //= 2
        if not token_candidates or token_candidates[-1] != 2048:
            token_candidates.append(2048)
        try:
            # trust_env=False: 忽略 HTTP_PROXY/HTTPS_PROXY，避免沙箱代理把请求转发到
            # 局域网网关后被拒（403），也避免云厂商请求被无意义代理。直连目标地址。
            #
            # thought 剥离：部分网关（如本机局域网网关）会把 <thought>…</thought>
            # 思考标签外泄到正文，且流式分片会把标签拆到多个 chunk 里，
            # 所以用「缓冲 + 跨分片状态机」剥除：不足以判定为标签的尾部残段
            # 会暂存到下一分片一起判定，保证标签完整匹配后才放行正文。
            # 思考过程路由：把 reasoning_content / <thought> 标签内容路由到 thought 通道，
            # 正文路由到 content 通道。思考过程仅用于控制台展示，不进入最终保存的产出文档。
            THOUGHT_OPEN = ("<thought>", "<think>")
            THOUGHT_CLOSE = ("</thought>", "</think>")

            def _find_any(s: str, tags):
                """在 s 中找最早出现的标签（open/close 均可），返回 (index, tag)。"""
                best = None
                for t in tags:
                    i = s.find(t)
                    if i != -1 and (best is None or i < best[0]):
                        best = (i, t)
                return best

            def _partial_suffix_len(s: str, tags) -> int:
                """s 的后缀中，能构成任一标签前缀的最大长度（跨分片等待完整标签）。"""
                for t in tags:
                    for k in range(min(len(s), len(t) - 1), 0, -1):
                        if s.endswith(t[:k]):
                            return k
                return 0

            for attempt_i, mt in enumerate(token_candidates):
                payload = {
                    "model": req_model,
                    "messages": messages,
                    "max_tokens": mt,
                    "temperature": temperature,
                    "stream": True,
                    # 让 OpenAI 兼容协议在流末尾返回 usage（prompt / completion / total tokens），
                    # 用于看板展示各阶段累计 token 消耗。不支持该参数的供应商会忽略它，不影响正文。
                    "stream_options": {"include_usage": True},
                }
                # 动态路由字段：仅直连 / 外部场景下发（F5）。代理路由场景不发 api_base / api_key，
                # 上游地址与密钥由代理侧 model_list 持有，请求体保持干净、密钥不落地。
                if not is_proxy_routed and base_url and base_url != DEFAULT_PROXY_URL:
                    payload["api_base"] = base_url
                    payload["api_key"] = upstream_api_key or "sk-none"
                async with httpx.AsyncClient(timeout=read_timeout, trust_env=False) as client:
                    async with client.stream("POST", url, headers=headers, json=payload) as resp:
                        if resp.status_code != 200:
                            body = await resp.aread()
                            text = body.decode("utf-8", "replace")
                            # token 超限类错误（max_tokens exceeds model limit / too large）→ 减半重试
                            tl = text.lower()
                            if resp.status_code == 400 and (
                                "max_token" in tl or "too large" in tl
                                or "exceed" in tl or "maximum" in tl
                            ):
                                if attempt_i < len(token_candidates) - 1:
                                    yield {"type": "error", "text": (
                                        f"\n⚠️ max_tokens={mt} 被模型拒绝（token 超限），"
                                        f"自动降到 {token_candidates[attempt_i + 1]} 重试…\n")}
                                    continue
                                yield {"type": "error", "fatal": True, "reason": "upstream_error", "text": (
                                    f"\n❌ LLM 网关 {p.get('label', provider)} 返回 "
                                    f"{resp.status_code}（已达最小 max_tokens 仍被拒）: {text[:300]}\n")}
                                return
                            # LiteLLM 代理把「上游不可达」映射成 500 + 一大段 JSON/堆栈，
                            # 界面上只看到 Connection error，看不出真正根因。翻译成可操作提示。
                            if resp.status_code >= 500 and (
                                "connection error" in tl or "gaierror" in tl
                                or "nodename nor servname" in tl
                                or "name or service not known" in tl
                            ):
                                yield {"type": "error", "fatal": True, "reason": "upstream_error", "text": (
                                    f"\n❌ LLM 代理 {p.get('label', provider)} 已连通，但上游模型服务不可达"
                                    f"（{resp.status_code} / Connection error）。\n"
                                    "   常见原因：providers.yaml 的上游地址仍是开源占位符 "
                                    "<UPSTREAM_GATEWAY_HOST>，或网关已下线 / 主机名无法解析。\n"
                                    "   解决：在 config/providers.yaml 把对应供应商（如 ollama / deepseek）的 provider_url 改成真实地址"
                                    "（开源基线用 .env 的上游网关地址注入），然后重启 LiteLLM 代理。\n"
                                    f"   原始响应：{text[:200]}\n")}
                                return
                            yield {"type": "error", "fatal": True, "reason": "upstream_error", "text": (
                                f"\n❌ LLM 网关 {p.get('label', provider)} 返回 "
                                f"{resp.status_code}: {text[:300]}\n")}
                            return
                        finish_reason = None
                        buf = ""
                        in_thought = False
                        usage = None      # 末块 usage（prompt/completion/total tokens）
                        async for line in resp.aiter_lines():
                            if not line or not line.startswith("data:"):
                                continue
                            data = line[5:].strip()
                            if data == "[DONE]":
                                break
                            try:
                                obj = json.loads(data)
                            except json.JSONDecodeError:
                                continue
                            # usage 统计：OpenAI 兼容协议把 usage 放在流末尾的独立块里，
                            # 该块 choices 通常为空 —— 所以必须在「跳过空 choices」之前解析。
                            u = obj.get("usage")
                            if isinstance(u, dict):
                                usage = _normalize_openai_usage(u)
                            choices = obj.get("choices") or []
                            if not choices:
                                # 某些供应商在 finish 时返回空 choices（如 usage 包），跳过
                                continue
                            delta = choices[0].get("delta") or {}
                            # 末块常带 finish_reason（length = 触达 max_tokens 被截断）
                            fr = delta.get("finish_reason")
                            if fr:
                                finish_reason = fr
                            # 原生推理字段：OpenAI / DeepSeek-R1 走标准 reasoning_content；
                            # Ollama 的 OpenAI 兼容层把思考放在 reasoning（字段名不同），这里两个都读，
                            # 否则 Ollama + Qwen3 的 thinking 过程不会被捕获/展示到控制台。
                            rc = delta.get("reasoning_content") or delta.get("reasoning")
                            if rc:
                                yield {"type": "thought", "text": rc}
                            txt = delta.get("content")
                            if not txt:
                                continue
                            buf += txt
                            # ---- 处理缓冲：拆分 thought 与 content 两个通道 ----
                            while True:
                                if in_thought:
                                    hit = _find_any(buf, THOUGHT_CLOSE)
                                    if hit is None:
                                        keep = _partial_suffix_len(buf, THOUGHT_CLOSE)
                                        ready = buf[:-keep] if keep else buf
                                        if ready:
                                            yield {"type": "thought", "text": ready}
                                        buf = buf[-keep:] if keep else ""
                                        break
                                    i, tag = hit
                                    yield {"type": "thought", "text": buf[:i]}
                                    buf = buf[i + len(tag):]
                                    in_thought = False
                                else:
                                    hit = _find_any(buf, THOUGHT_OPEN)
                                    if hit is None:
                                        keep = _partial_suffix_len(buf, THOUGHT_OPEN)
                                        emit = buf[:-keep] if keep else buf
                                        if emit:
                                            yield {"type": "content", "text": emit}
                                        buf = buf[-keep:] if keep else ""
                                        break
                                    i, tag = hit
                                    if i > 0:
                                        yield {"type": "content", "text": buf[:i]}
                                    buf = buf[i + len(tag):]
                                    in_thought = True
                        # 流结束：思考块未闭合则丢弃残余；否则放行残余正文
                        if buf and not in_thought:
                            yield {"type": "content", "text": buf}
                        # 长度截断提示：模型触达 max_tokens，产出可能被截断，提醒用户提高上限。
                        # 用 error 类型：仅在控制台展示，不计入草稿（run_stage 只累积 content）。
                        if finish_reason == "length":
                            # P0-6：正文已 yield（不完整但可用），标 degraded_reason=truncated
                            # 让 orchestrator 把会话标为 degraded 而非 done；不用 fatal（不丢产出）。
                            yield {"type": "error", "degraded_reason": "truncated", "text": (
                                f"\n⚠️ 产出被模型截断（finish_reason=length，已达 max_tokens={mt}）。"
                                "文档可能不完整——可在 providers.yaml 为该供应商调大 max_tokens 后重跑。\n")}
                        # 上报本次调用的 token 消耗（usage 类型：仅在控制台 / 统计侧消费，不计入草稿）
                        if usage:
                            if not usage["total_tokens"]:
                                usage["total_tokens"] = usage["prompt_tokens"] + usage["completion_tokens"]
                            yield {"type": "usage", **usage}
                        break  # 成功消费，退出重试循环
        except Exception as e:
            # 区分「连不上」与「连上但不响应」，给出可操作的排查提示，
            # 避免用户看到一眼懵的 httpx 异常（尤其 Ollama 没起 / 冷加载卡死场景）。
            # P0-1 / M1-1：同时确定失败 reason，供 orchestrator 记终态（10 值 failure_reason）。
            tl = str(e).lower()
            err_reason = "upstream_error"  # 缺省归类；下面按异常类型细化
            if isinstance(e, httpx.ConnectError) or "all connection attempts failed" in tl \
                    or "connection refused" in tl or "name or service not known" in tl:
                if p.get("route") == "provider":
                    hint = (f"\n❌ 无法连接供应商地址（直连）{p.get('label', provider)}（{base_url}）。\n"
                            f"   请确认：① 该供应商地址正确且可访问（如 https://api.deepseek.com/v1）；"
                            f"② 网络可直连该地址（不在仅允许代理的内网）；"
                            f"③ api_key 已配置为该供应商自己的密钥。\n")
                else:
                    hint = (f"\n❌ 无法连接 LLM 服务（{p.get('label', provider)}，{base_url}）。\n"
                            f"   请确认：① LiteLLM 代理已启动"
                            f"（`python run_litellm.py` 或 `litellm --config config/litellm_config.yaml --port 4000`）；"
                            f"② 4000 端口可访问（`curl http://127.0.0.1:4000/health`）；"
                            f"③ 若走本地 Ollama 后端，确认 Ollama 已启动（11434 端口）。\n")
            elif isinstance(e, httpx.ReadTimeout) or "readtimeout" in tl:
                err_reason = "timeout"
                if p.get("route") == "provider":
                    hint = (f"\n❌ 供应商地址（直连）{p.get('label', provider)} 在 {base_url} 超时未响应"
                            f"（>{read_timeout:.0f}s 未收到任何数据）。\n"
                            f"   多为网络到供应商较慢 / 供应商限流 / 提示词过长（预填充慢）："
                            f"超长需求建议换大上下文模型，或在 providers.yaml 的 {provider} 块调大 timeout。\n")
                else:
                    hint = (f"\n❌ LLM 服务（{p.get('label', provider)}）在 {base_url} 超时未响应"
                            f"（>{read_timeout:.0f}s 未收到任何数据）。\n"
                            f"   多为后端模型冷加载 / 显存不足 / 提示词过长（预填充慢）："
                            f"本地 Ollama 14B 请确认模型已拉取且在跑；超长需求建议换大上下文模型，"
                            f"或在 providers.yaml 的 {provider} 块调大 timeout。\n")
            else:
                hint = f"\n❌ LLM 调用异常: {e}\n"
            logger.error(f"OpenAI 流式调用失败 (provider={provider}): {e}", exc_info=True)
            yield {"type": "error", "fatal": True, "reason": err_reason, "text": hint}


# 向后兼容旧导入名
OpenAILLMClient = LLMClient
