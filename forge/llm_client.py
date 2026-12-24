"""
forge · 多供应商 LLM 调用器（OpenAI 兼容，httpx，免装 openai 库）

单网关 + 别名路由模型（所有访问统一经 LiteLLM 代理）：
  forge 不逐供应商配置「代理地址」——代理地址是全局固定网关，默认即本地 LiteLLM 代理
  http://127.0.0.1:4000/v1（代理开放模式运行，不做自身授权，无 master_key）。
  路由事实只有一份：config/providers.yaml（供应商 + 模型 + 真实后端 + 密钥），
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
  `config/agents.yaml` 是角色 system_prompt 的**首启种子**（不是运行时事实源）；
  运行时事实源是 SurrealDB 的 `roles` 表，由 `role_service.load_registry()` 读出后
  经 `apply_roles()` 整体替换 `self.config`（执行节点则用快照里的那份）。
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
from typing import Any, Optional, AsyncIterator, Dict, List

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


# 随执行快照下发给节点的供应商**元数据**字段（方案 §5.3 起步策略：只下发元数据）。
# 白名单是刻意的，不是 `dict - {"api_key"}`：模型清单 / 别名映射决定「跑哪个模型」，
# 属于配置；密钥与网关寻址属于部署，一旦混进白名单就会顺着快照漏出去或被误覆盖。
PROVIDER_METADATA_FIELDS = (
    "label", "category", "type", "litellm_provider",
    "provider_url", "default_model", "small_fast_model",
    "model_aliases", "models",
    "max_tokens", "timeout", "context_limit", "max_output_tokens",
    # 是否关闭模型思考（ollama qwen3 思考模式单轮可拖到十几分钟，工具循环需关闭）。
    # 属于「跑哪个模型 / 怎么跑」的元数据，随快照下发到执行节点。
    "think",
)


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


def normalize_provider(name, p: dict, default_proxy_url: str = None) -> dict:
    """把「一条供应商记录」整形成运行时结构（模块级共用实现）。

    `LLMClient.__init__` 从种子 yaml 读记录、`provider_service.load_registry()` 从库读
    记录，两条装载路径必须得到**完全一样**的结构，否则「首启种子」与「落库之后」
    的路由行为会在重启时静默漂移。故把归一化收口到这里，两边都调它。

    `p` 里的 `api_key` 可以是明文或 `${VAR}` 引用（`provider_url` 同理），由
    `expand_env` 在服务端内存里插值（明文原样保留）。返回结构含插值后的真实 key 与派生的 base_url / proxy_url /
    route——**只活在服务端内存**，不进快照、不进日志（白名单见 `PROVIDER_METADATA_FIELDS`）。
    """
    proxy_base = default_proxy_url or DEFAULT_PROXY_URL
    has_proxy_key = "proxy_url" in p
    explicit_proxy = p.get("proxy_url")
    legacy_base = p.get("base_url")
    if has_proxy_key and explicit_proxy:
        proxy_url = _expand_env(explicit_proxy)
    elif legacy_base:
        proxy_url = _expand_env(legacy_base)
    else:
        proxy_url = proxy_base
    provider_url = _expand_env(p.get("provider_url", ""))
    base_url = proxy_url
    route = "proxy"
    return {
        "label": p.get("label", name),
        "category": p.get("category", "lan"),
        "type": p.get("type", "openai"),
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
        "max_tokens": p.get("max_tokens"),
        "timeout": p.get("timeout"),
        "context_limit": p.get("context_limit"),
        "max_output_tokens": p.get("max_output_tokens"),
        "think": p.get("think"),
    }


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


def estimate_messages_tokens(messages: List[dict]) -> int:
    """粗估一段对话消息的 token 体量（与流式路径预检同口径：CJK≈1、ASCII≈0.25）。

    自研构建的工具循环每轮都会把工具输出追加回历史，调用前用它做上下文预算裁剪判断。
    """
    est = 0.0
    for msg in messages or []:
        content = (msg or {}).get("content")
        if isinstance(content, str):
            for ch in content:
                est += 1 if ord(ch) > 0x2E80 else 0.25
        for tc in (msg or {}).get("tool_calls") or []:
            args = ((tc or {}).get("function") or {}).get("arguments")
            if isinstance(args, str):
                for ch in args:
                    est += 1 if ord(ch) > 0x2E80 else 0.25
    return int(est) + 4 * len(messages or [])


class LLMClient:
    """多供应商、OpenAI 兼容的流式 LLM 调用器（基于 httpx）。"""

    def __init__(self, config_path: str = None, providers_path: str = None,
                 provider: str = None, model: str = None,
                 base_url: str = None, api_key: str = None):
        # ---- 角色注册表：构造时先用种子文件起步（DB 就绪后由 apply_roles 整体替换）----
        # 保留文件起步是刻意的：DB 不可达 / 尚未播种时，doc 阶段仍有真人格可用，
        # 不会因为「一次初始化失败」退化成全系统空人格裸跑。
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
        """兼容入口：归一化逻辑已收口到模块级 `normalize_provider`（两条装载路径共用）。"""
        return normalize_provider(name, p)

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
        # 网关鉴权：开放模式（默认）下 FORGE_PROXY_API_KEY 未设置 → 空串 → 不发 Authorization，
        # 与历史行为完全一致；严格模式下节点从服务端网关签发虚拟密钥注入该变量，
        # 每次现读（轮换无需重启节点）。直连供应商仍用其自身上游密钥。
        proxy_auth = os.environ.get("FORGE_PROXY_API_KEY", "").strip()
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

    def provider_metadata(self) -> Dict[str, Any]:
        """本进程当前生效的供应商**元数据**（随执行快照下发，不含密钥）。

        只给「决定请求打到哪个模型」的那几样：别名映射、模型清单、真实后端地址、
        协议前缀、预算参数。刻意不含 `api_key`（密钥不上行也不下发，各节点用自己的
        `.env`），也不含 `base_url` / `proxy_url` / `route`——那三个是「本机怎么找到
        网关」的部署级寻址，下发过去只会让远端节点把自己的 localhost 当网关
        （与 `executors.yaml` 的 CLI 路径同类，留在节点本地）。
        """
        return {
            "default_provider": self.default_provider,
            "providers": {
                name: {f: p.get(f) for f in PROVIDER_METADATA_FIELDS}
                for name, p in self.providers.items()
            },
        }

    def apply_provider_metadata(self, meta: Dict[str, Any]) -> int:
        """用服务端下发的元数据覆盖「别名 / 模型清单 / 路由」，密钥留本机。

        为什么执行节点必须服从这一份：`model_aliases` 决定 `chat` 到底落到哪个模型。
        两边各读各的 `providers.yaml` 时，界面上写「chat」、节点实际跑另一个模型，
        没有任何报错——这是方案 §2.2-② 那条静默分叉的另一半（角色已在 M4 关掉）。
        """
        incoming = (meta or {}).get("providers") or {}
        if not incoming:
            return 0
        for name, m in incoming.items():
            local = self.providers.get(name)
            if local is None:
                # 本机注册表里没有这家：按元数据建条目、密钥留空（audit 会告警缺 key）。
                # 不静默跳过——跳过等于「服务端说用 A，节点找不到就悄悄换成别的」。
                local = self.providers[name] = self._normalize_provider(name, {})
                logger.warning(
                    "服务端下发了本机未配置的供应商 %s（密钥需在本机 .env 补齐）", name)
            for field in PROVIDER_METADATA_FIELDS:
                if field in (m or {}):
                    local[field] = m[field]
        default = (meta or {}).get("default_provider")
        if default and default in self.providers and default != self.default_provider:
            logger.info("默认供应商以服务端下发为准: %s → %s",
                        self.default_provider, default)
            self.default_provider = default
        # 密钥是本机的，覆盖后可能缺——探测一次让缺失变成可见告警，而不是等 401
        audit_provider_credentials(self.providers)
        logger.info("供应商元数据已装载: %d 家（密钥仍用本机配置）", len(incoming))
        return len(incoming)

    def apply_roles(self, roles: Dict[str, dict]) -> int:
        """用一份角色注册表**整体替换**内存里的人。

        M4 之后角色的事实源是 `roles` 表（执行节点则来自快照），`agents.yaml` 只是
        首启种子。因此这里不再「重新读文件」——否则把库里的改动覆盖回文件里的旧值，
        编辑器里刚保存的人格会被一次运行悄悄回退。

        结构仍是 agents.yaml 的顶层形状（role → {label, system_prompt, allowed_tools}），
        所以 `_system_prompt()` 与 `allowed_tools` 取用点一行都不用改。
        """
        self.config = dict(roles or {})
        logger.info("角色注册表已装载: 角色数=%d", len(self.config))
        return len(self.config)

    def apply_providers(self, providers: Dict[str, dict],
                        default_provider: str = None) -> int:
        """用服务端装载的注册表**整体替换**内存里的供应商（与 `apply_roles` 同款）。

        第九轮起 `providers` 表是服务端事实源，`providers.yaml` 只是首启种子。
        构造函数仍同步读种子文件起步（DB 不可达时整机仍有供应商可用）；DB 就绪后
        由 `server.py` lifespan 调本方法整体替换。不再保留「重载文件」的入口——
        那会把库里的改动覆盖回种子文件里的旧值。

        `providers` 里的值应当是 `provider_service.load_registry()` 的产物（已插值的
        运行时结构）。空字典按「未下发」处理：沿用当前注册表并告警，避免整机无供应商。
        """
        if not providers:
            logger.warning("供应商注册表为空，apply_providers 跳过（沿用当前内存注册表）")
            return 0
        incoming = dict(providers)
        # 整体替换：先校验默认供应商存在，避免出现「default 指向不存在条目」的幽灵配置
        dp = default_provider or self.default_provider
        if dp not in incoming:
            dp = next(iter(incoming))
        self.providers = incoming
        self.default_provider = os.environ.get("FORGE_LLM_PROVIDER") or dp
        audit_provider_credentials(self.providers)
        logger.info("供应商注册表已装载: %d 家（默认=%s）", len(self.providers), self.default_provider)
        return len(self.providers)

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
        # 网关鉴权：严格模式由 FORGE_PROXY_API_KEY 提供服务端签发的虚拟密钥；
        # 默认开放模式下该变量为空 → 不发 Authorization 头，行为不变。
        proxy_auth = os.environ.get("FORGE_PROXY_API_KEY", "").strip()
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
            # 代理路由统一走服务端网关：开放模式下 proxy_auth 为空（免鉴权，历史行为）；
            # 严格模式下用 FORGE_PROXY_API_KEY（服务端签发的虚拟密钥），本机不再配上游 key。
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

    # ============ 非流式对话（支持工具调用 / function calling）============
    async def chat_with_tools(self, messages: List[dict], provider: str = None,
                              model: str = None, tools: List[dict] = None,
                              tool_choice: str = "auto", temperature: float = 0.3,
                              max_tokens: int = None) -> Dict[str, Any]:
        """单轮非流式对话（OpenAI 兼容 /chat/completions，支持 function calling）。

        自研构建（self 模式）的工具循环用它在「读文件 / 改文件 / 跑命令」之间多轮往返：
        `messages` 由调用方维护（system + user + assistant(tool_calls) + tool 结果），
        本方法只负责发一次请求并归一化响应。**不抛异常**：失败统一用
        `{"ok": False, "error": ..., "fatal_reason": ...}` 表达，由调用方转成阶段错误事件。

        路由规则与 `run_agent_stream` 保持一致（代理别名路由 / 直连动态路由、鉴权头、
        max_tokens 超限减半重试、上下文上限预检），保证同一供应商 + 模型在两种调用方式下
        行为一致。
        """
        import httpx

        try:
            p = self.get_provider(provider)
        except KeyError as e:
            return {"ok": False, "error": f"\n❌ {e}\n", "fatal_reason": "upstream_error"}
        m = model or p.get("default_model")
        if not m:
            return {"ok": False, "fatal_reason": "upstream_error",
                    "error": "\n❌ 供应商未配置默认模型。\n"}
        if temperature is None:
            temperature = 0.3
        aliases = p.get("model_aliases") or {}
        provider_url = (p.get("provider_url") or "").rstrip("/")
        is_proxy_routed = bool(provider_url)
        provider_prefix = p.get("litellm_provider") or "openai"
        base_url = (p.get("base_url") or "").rstrip("/")
        if not base_url:
            return {"ok": False, "fatal_reason": "upstream_error",
                    "error": "\n❌ 供应商未配置地址（代理地址 / 供应商地址均缺失），无法发起请求。\n"}
        proxy_auth = os.environ.get("FORGE_PROXY_API_KEY", "").strip()
        upstream_api_key = p.get("api_key") or ""
        if is_proxy_routed:
            req_model = f"{provider}/{m}"
        else:
            req_model = f"{provider_prefix}/{aliases.get(m, m)}"
        url = base_url + "/chat/completions"
        headers = {"Content-Type": "application/json"}
        if is_proxy_routed:
            if proxy_auth:
                headers["Authorization"] = f"Bearer {proxy_auth}"
        elif upstream_api_key:
            headers["Authorization"] = f"Bearer {upstream_api_key}"
        base_max = int(max_tokens or p.get("max_tokens") or 16384)
        read_timeout = float(p.get("timeout") or 180.0)
        label = p.get("label", provider)

        # 上下文上限预检：工具循环的消息体量随轮次增长，超限时上游会截断或长时间挂起。
        ctx_limit = p.get("context_limit")
        if ctx_limit:
            est = estimate_messages_tokens(messages)
            if tools:
                est += len(json.dumps(tools, ensure_ascii=False)) // 4 + 200
            if est > int(ctx_limit):
                return {"ok": False, "fatal_reason": "ctx_exceeded",
                        "error": (f"\n❌ 自研构建对话体量超限：估算 ≈ {est:,} tokens，"
                                  f"超过 {label}（{m}）的上下文上限 {int(ctx_limit):,}。\n"
                                  "   请换用更大窗口的模型，或精简技术方案 / 代码库素材后重跑。\n")}

        token_candidates = []
        mt = base_max
        while mt >= 1024:
            token_candidates.append(mt)
            mt //= 2
        if not token_candidates or token_candidates[-1] != 1024:
            token_candidates.append(1024)

        try:
            # trust_env=False 与流式路径一致：忽略 HTTP(S)_PROXY，直连目标网关。
            async with httpx.AsyncClient(timeout=read_timeout, trust_env=False) as client:
                for attempt_i, mt in enumerate(token_candidates):
                    payload = {
                        "model": req_model,
                        "messages": messages,
                        "max_tokens": mt,
                        "temperature": temperature,
                        "stream": False,
                    }
                    if tools:
                        payload["tools"] = tools
                        payload["tool_choice"] = tool_choice or "auto"
                    # 供应商级「是否思考」开关（providers.yaml → providers 表的 think 字段）。
                    # qwen3 等思考型模型开思考时，工具循环单轮可拖 10+ 分钟且流上无任何事件，
                    # 前端表现为「卡死」（2026-12-21 实测 13.5 分钟无响应）；关闭思考后
                    # 实测单轮 10-15s 且 tool_calls 正常。仅在显式配置（非 None）时下发，
                    # 未配置的供应商请求体保持原样。流式文档阶段不读该字段（思考利于质量）。
                    if p.get("think") is not None:
                        payload["think"] = bool(p["think"])
                    # 动态路由字段：仅直连 / 外部场景下发（与流式路径同口径）
                    if not is_proxy_routed and base_url and base_url != DEFAULT_PROXY_URL:
                        payload["api_base"] = base_url
                        payload["api_key"] = upstream_api_key or "sk-none"
                    resp = await client.post(url, headers=headers, json=payload)
                    if resp.status_code != 200:
                        text = resp.text or ""
                        tl = text.lower()
                        if resp.status_code == 400 and (
                                "max_token" in tl or "too large" in tl
                                or "exceed" in tl or "maximum" in tl):
                            if attempt_i < len(token_candidates) - 1:
                                continue
                            return {"ok": False, "fatal_reason": "upstream_error",
                                    "error": (f"\n❌ LLM 网关 {label} 返回 400"
                                              f"（已达最小 max_tokens 仍被拒）: {text[:300]}\n")}
                        if resp.status_code in (400, 404, 422) and (
                                "tool" in tl or "function" in tl or "unsupported" in tl):
                            return {"ok": False, "fatal_reason": "upstream_error",
                                    "error": (f"\n❌ 当前模型 / 网关不支持工具调用（function calling），"
                                              f"自研构建无法修改代码库。\n"
                                              f"   模型：{req_model}（{label}）；原始响应：{text[:260]}\n"
                                              "   处理：换成支持工具调用的模型，或把本阶段执行模式切到「执行器」。\n")}
                        if resp.status_code >= 500 and (
                                "connection error" in tl or "gaierror" in tl
                                or "nodename nor servname" in tl
                                or "name or service not known" in tl):
                            return {"ok": False, "fatal_reason": "upstream_error",
                                    "error": (f"\n❌ LLM 代理 {label} 已连通但上游模型服务不可达"
                                              f"（{resp.status_code} / Connection error）：{text[:200]}\n")}
                        return {"ok": False, "fatal_reason": "upstream_error",
                                "error": f"\n❌ LLM 网关 {label} 返回 {resp.status_code}: {text[:300]}\n"}
                    try:
                        obj = resp.json()
                    except Exception:
                        return {"ok": False, "fatal_reason": "upstream_error",
                                "error": (f"\n❌ LLM 网关 {label} 返回非 JSON 响应："
                                          f"{(resp.text or '')[:200]}\n")}
                    choices = obj.get("choices") or []
                    choice = choices[0] if choices else {}
                    msg = choice.get("message") or {}
                    content = msg.get("content")
                    if isinstance(content, list):
                        content = "".join(
                            (part.get("text") or "") if isinstance(part, dict) else str(part)
                            for part in content)
                    content = content or ""
                    # 原生思考字段（OpenAI / DeepSeek-R1 / Ollama 兼容层的 reasoning）
                    reasoning = msg.get("reasoning_content") or msg.get("reasoning") or ""
                    tcs = []
                    for i, tc in enumerate(msg.get("tool_calls") or []):
                        fn = (tc or {}).get("function") or {}
                        args = fn.get("arguments")
                        if isinstance(args, (dict, list)):
                            args = json.dumps(args, ensure_ascii=False)
                        elif args is None:
                            args = "{}"
                        tcs.append({
                            "id": (tc or {}).get("id") or f"call_{i}",
                            "name": fn.get("name") or "",
                            "arguments": str(args),
                        })
                    usage = None
                    if isinstance(obj.get("usage"), dict):
                        usage = _normalize_openai_usage(obj["usage"])
                        if not usage["total_tokens"]:
                            usage["total_tokens"] = (usage["prompt_tokens"]
                                                     + usage["completion_tokens"])
                    # 截断地基校验：预检的估算可能漏网（估算口径与上游分词器有偏差），
                    # 但 ollama / LiteLLM 返回的 prompt_tokens 是真实值——达到窗口上限
                    # 即说明输入已被上游截断（ollama 是静默截断：不报错、直接丢前文），
                    # 此时输出不可信，必须显式失败而不是把截断产物当正常结果。
                    if ctx_limit and usage and (usage.get("prompt_tokens") or 0) >= int(ctx_limit):
                        return {"ok": False, "fatal_reason": "ctx_exceeded",
                                "error": (f"\n❌ 实际请求体量（{usage.get('prompt_tokens'):,} tokens）"
                                          f"已达 {label}（{m}）的上下文上限 {int(ctx_limit):,}，"
                                          "上游已截断输入，本次输出不可信，已拦截。\n"
                                          "   请换用更大窗口的模型，或精简技术方案 / 代码库素材后重跑。\n")}
                    return {
                        "ok": True,
                        "content": str(content),
                        "reasoning": str(reasoning or ""),
                        "tool_calls": tcs,
                        "finish_reason": choice.get("finish_reason"),
                        "usage": usage,
                        "model": req_model,
                    }
        except Exception as e:  # noqa: BLE001 —— 与流式路径同口径：失败转事件不抛出
            tl = str(e).lower()
            if isinstance(e, httpx.ReadTimeout) or "readtimeout" in tl or "timed out" in tl:
                err_reason = "timeout"
                hint = (f"\n❌ LLM 服务（{label}）在 {read_timeout:.0f}s 内未响应"
                        "（自研构建工具调用超时）。\n"
                        "   可在 providers.yaml 调大该供应商 timeout，或换用更快 / 更大的模型。\n")
            else:
                err_reason = "upstream_error"
                hint = f"\n❌ LLM 调用异常（自研构建工具调用）：{e}\n"
            logger.error("自研构建 LLM 调用失败 (provider=%s): %s", provider, e, exc_info=True)
            return {"ok": False, "fatal_reason": err_reason, "error": hint}
        return {"ok": False, "fatal_reason": "upstream_error",
                "error": "自研构建 LLM 调用未返回结果（内部异常路径）"}
