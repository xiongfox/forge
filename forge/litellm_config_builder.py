"""从 providers.yaml 单一事实来源生成 LiteLLM 代理配置（model_list + general_settings）。

核心目标（对应架构审查 F1 / F3 / F5 / F6 / F10）：
  - 路由事实只有一份（providers.yaml）。代理的 model_list 不再手工维护，由本模块
    在代理启动时自动投影生成，消除「自研路径(请求级动态路由) vs 执行器路径(静态别名)」
    两套规则漂移（F1）。
  - 上游密钥只在 model_list 的 litellm_params.api_key 里（服务端、按模型路由），
    不再随请求体下发（F5）；本地代理不做自身授权（无 master_key），与上游密钥解耦（F3）。
  - 云厂商（category=cloud）若未配置密钥则跳过其路由条目，避免永不生效的占位配置（F6）。
  - 统一 ${ENV} 插值收口到 env_expand.expand_env（本模块与 llm_client 共用一份，F10）。

别名方案（同时服务两条路径）：
  - 自研(self) 路径：请求模型名 = "<provider>/<model>"（如 ollama/chat），由 forge
    侧路由时使用；代理按此别名查 model_list → 转发上游。
  - 执行器(shell, claude) 路径：Claude Code 向 /v1/messages 发的模型名是「裸别名」
    （如 chat / sonnet），故 claude_cli 供应商的模型条目用裸别名登记；
    其真实后端通过「全局模型→后端索引」解析（见 _build_backend_registry）。
"""

import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

from .env_expand import expand_env

# providers.yaml 相对本文件 (forge/) 的路径
DEFAULT_PROVIDERS_PATH = Path(__file__).parent.parent / "config" / "providers.yaml"

# 代理侧重试默认值（P1-0 / M0-1）：litellm 1.106.0 未设 litellm.num_retries 时回落到
# openai.DEFAULT_MAX_RETRIES=2 —— 每次 forge 请求会打 3 次上游。对本地/长文档后端而言，
# 超时重试会把僵尸请求翻倍（Ollama NUM_PARALLEL=1 下直接堵死队列），且失败 token 不记账。
# 因此默认 0：所有派生路由（自研 namespaced / 执行器裸名 / 档位回退）都拿到 num_retries=0；
# provider 可在 providers.yaml 显式配 proxy_num_retries 覆盖（仅当需要恢复重试时）。
# 注意：litellm 尊重 per-deployment 的 num_retries=0（router.py:5096 优先取 kwargs/部署值，
# :5781 对 0 显式 opt-out），故写在 model_list 的 litellm_params 是有效回路。
DEFAULT_PROXY_NUM_RETRIES = 0

# LLM 代理配置文件：本机 LLM 配置的「保存处」（看板「LLM 配置页」/ api/litellm-config
# 直接读写此文件）。通用设置（如 dangerously_permit_weak_or_unset_master_key）统一从此处读取，
# 不再经独立环境变量特判（F3 收口）；本地代理不做自身授权（无 master_key）。
LITELLM_CONFIG_PATH = Path(__file__).parent.parent / "config" / "litellm_config.yaml"


def _expand_env(val: str) -> str:
    """兼容别名：实现已收口到 `forge/env_expand.py`（F10，与 llm_client 共用一份）。"""
    return expand_env(val)


def _load_providers(providers_path: Path):
    """读取并归一化 providers.yaml（与 llm_client._normalize_provider 字段对齐）。

    返回 (providers, default_provider)：default_provider 决定同名模型/别名被多家供应商声明时
    谁的声明优先（见 _build_backend_registry）。
    """
    if not providers_path.exists():
        raise FileNotFoundError(f"供应商注册表不存在: {providers_path}")
    with open(providers_path, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    providers: Dict[str, dict] = {}
    for name, p in (cfg.get("providers") or {}).items():
        providers[name] = _normalize(name, p)
    if not providers:
        raise FileNotFoundError(f"供应商注册表为空: {providers_path}")
    return providers, (cfg.get("default_provider") or None)


def _normalize(name: str, p: dict) -> dict:
    provider_url = _expand_env(p.get("provider_url", ""))
    return {
        "name": name,
        "label": p.get("label", name),
        "category": p.get("category", "lan"),
        "type": p.get("type", "openai"),
        "litellm_provider": p.get("litellm_provider", "openai"),
        "proxy_url": _expand_env(p.get("proxy_url", "")),
        "provider_url": provider_url,
        # api_key：forge 侧用来给本地代理做鉴权的密钥（= 代理 master_key，F3 解耦后可能不同）
        "api_key": _expand_env(p.get("api_key", "")),
        # upstream_api_key：上游真实后端鉴权密钥（仅落在 model_list 服务端，F5）。
        # 缺省回落到 api_key（向后兼容当前「同一 FORGE_LLM_KEY」的用法）。
        "upstream_api_key": _expand_env(p.get("upstream_api_key") or p.get("api_key", "")),
        "default_model": p.get("default_model", ""),
        "small_fast_model": p.get("small_fast_model", ""),
        "model_aliases": p.get("model_aliases", {}) or {},
        "models": p.get("models", []) or [],
        # 调用参数透传（生成 model_list 时写入 litellm_params）：
        # timeout → request_timeout（缺省时代理用 600s 硬超时，本地大模型反思会超）；
        # proxy_num_retries → num_retries（本地模型超时后僵尸请求堵死 Ollama 队列，须 0）。
        "timeout": p.get("timeout"),
        # 缺省落 0（而非 None）：确保未显式配置的供应商也拿到 num_retries=0，
        # 避免 litellm 默认重试 2 次（每次请求 3 次上游）。显式配置值仍优先。
        "proxy_num_retries": (p.get("proxy_num_retries")
                              if p.get("proxy_num_retries") is not None
                              else DEFAULT_PROXY_NUM_RETRIES),
    }


def _provider_model_names(p: dict) -> List[str]:
    """该供应商对外可路由的逻辑模型名：显式 models 在前，model_aliases 的别名追加在后（去重保序）。

    model_aliases 是「本供应商能路由哪些别名 → 真实模型」的声明，别名本身也是可调用名：
    自研路径要发 <provider>/<别名>，执行器路径的裸别名（chat 等）也要靠它反查真实后端。
    只把别名当成 models 的下标（旧行为）会让别名在两条路径上双双不可见——表现为
    `ollama/chat` 路由缺失、裸别名 chat 被抢到别的供应商（如不可达的 vllm）上。
    """
    names = list(p.get("models") or [])
    for a in (p.get("model_aliases") or {}):
        if a not in names:
            names.append(a)
    return names


def _build_backend_registry(providers: Dict[str, dict],
                            default_provider: Optional[str] = None) -> Dict[str, dict]:
    """全局「模型名 → 真实后端」索引。

    只收录「有 provider_url（真实后端地址）」的供应商（ollama / deepseek 等）。
    每条：{litellm_provider, real_model, api_base, api_key}。
    执行器(claude_cli)供应商的模型在 providers.yaml 里是裸别名，路由时据此反查真实后端。

    同名模型被多家供应商声明时（如 chat 同时属于 ollama 的别名与 vllm 的模型），
    以 default_provider 的声明优先，其余按文件顺序先到先得：默认供应商才是「本机该走哪」的
    事实来源；namespaced 路由（vllm/chat）不受影响，仍可直接指定别家。
    """
    reg: Dict[str, dict] = {}
    ordered = sorted(
        providers.values(),
        key=lambda p: 0 if default_provider and p.get("name") == default_provider else 1,
    )
    for p in ordered:
        if not p.get("provider_url"):
            continue
        for m in _provider_model_names(p):
            if m in reg:
                continue
            real = (p.get("model_aliases") or {}).get(m, m)
            reg[m] = {
                "litellm_provider": p["litellm_provider"],
                "real_model": real,
                "api_base": p["provider_url"],
                "api_key": p.get("upstream_api_key", ""),
                # 调用参数（request_timeout / num_retries）：执行器裸名路由经此透传，
                # 与自研分支的 lp_tuning 同源（都来自 providers.yaml 供应商块）。
                "call_tuning": {
                    **({"request_timeout": p["timeout"]} if p.get("timeout") else {}),
                    **({"num_retries": p["proxy_num_retries"]}
                       if p.get("proxy_num_retries") is not None else {}),
                },
            }
    return reg


def _alias(provider: str, model: str) -> str:
    """自研路径用的 namespaced 别名：<provider>/<model>。"""
    return f"{provider}/{model}"


def build_model_list(providers: Dict[str, dict],
                     warnings: Optional[List[str]] = None,
                     default_provider: Optional[str] = None) -> List[dict]:
    """从 providers 生成 model_list 条目列表。"""
    if warnings is None:
        warnings = []
    reg = _build_backend_registry(providers, default_provider)
    model_list: List[dict] = []

    for name, p in providers.items():
        # 显式 models + model_aliases 声明的别名：两者都是可调用名。
        models = _provider_model_names(p)
        if p["type"] == "claude_cli":
            # 执行器路径：模型名是裸别名（Claude Code 直接发），逐个解析真实后端。
            primary = p.get("default_model") or (models[0] if models else "")
            for m in models:
                backend = reg.get(m)
                if backend is None:
                    # 解析不到：回落到该供应商默认模型对应的后端（通常即上游 chat）。
                    if primary:
                        b2 = reg.get(primary) or _first_backend(reg)
                        if b2:
                            backend = {**b2, "real_model": b2["real_model"]}
                if backend is None:
                    warnings.append(
                        f"claude_cli 供应商 {name} 的模型 `{m}` 未在其它供应商的模型清单中找到真实后端，已跳过路由。"
                    )
                    continue
                lp = {"model": f"{backend['litellm_provider']}/{backend['real_model']}",
                      "api_base": backend["api_base"], "drop_params": True,
                      **(backend.get("call_tuning") or {})}
                if backend.get("api_key"):
                    lp["api_key"] = backend["api_key"]
                model_list.append({"model_name": m, "litellm_params": lp})
        else:
            # 自研(openai)路径：namespaced 别名 <provider>/<model> → 真实后端。
            has_backend = bool(p.get("provider_url"))
            # 供应商级调用参数透传：timeout → LiteLLM request_timeout（不透传时代理用
            # 默认 600s 硬超时——本地大模型反思含思考输出实测会超）；proxy_num_retries
            # → num_retries（本地模型超时后 Ollama 仍会把僵尸请求跑完堵死队列，必须 0）。
            lp_tuning: dict = {}
            if p.get("timeout"):
                lp_tuning["request_timeout"] = p["timeout"]
            if p.get("proxy_num_retries") is not None:
                lp_tuning["num_retries"] = p["proxy_num_retries"]
            for m in models:
                real = (p.get("model_aliases") or {}).get(m, m)
                prefix = p["litellm_provider"]
                lp = {"model": f"{prefix}/{real}", "drop_params": True, **lp_tuning}
                if has_backend:
                    lp["api_base"] = p["provider_url"]
                # 上游密钥：云厂商空密钥 → 跳过（F6），不再登记永不生效的占位路由。
                ukey = p.get("upstream_api_key", "")
                if p.get("category") == "cloud" and not ukey:
                    warnings.append(
                        f"供应商 {name} 的云模型 `{m}` 未配置密钥（upstream_api_key/api_key 为空），已跳过路由。"
                    )
                    continue
                if ukey:
                    lp["api_key"] = ukey
                model_list.append({"model_name": _alias(name, m), "litellm_params": lp})

    # claude CLI 档位回退别名：sonnet/opus/haiku → 上游 chat（保证 claude 档位名也能路由）。
    lan_primary = _first_lan_chat(reg)
    if lan_primary:
        for tier in ("sonnet", "opus", "haiku"):
            model_list.append({
                "model_name": tier,
                "litellm_params": {
                    "model": f"{lan_primary['litellm_provider']}/{lan_primary['real_model']}",
                    "api_base": lan_primary["api_base"],
                    "drop_params": True,
                    **(lan_primary.get("call_tuning") or {}),
                    **({"api_key": lan_primary["api_key"]} if lan_primary.get("api_key") else {}),
                },
            })
    return model_list


# 开源脱敏 / 未配置时残留的占位地址特征：<UPSTREAM_GATEWAY_HOST>、xxxxx 等。
_PLACEHOLDER_API_BASE_RE = re.compile(r"<[^>]+>|^\s*x{3,}\s*$", re.IGNORECASE)


def validate_api_bases(model_list: List[dict],
                       warnings: Optional[List[str]] = None) -> List[str]:
    """检查生成的每条路由是否指向可用上游地址，占位地址给出可操作告警。

    开源脱敏会把真实网关地址替换成 <UPSTREAM_GATEWAY_HOST> 之类占位符。若不拦截，
    代理照常登记路由，直到执行器真正调用时才抛 DNS 500 —— 自研路径与 Claude CLI
    路径共用这张 model_list，于是两条执行器同时失败且报错里看不出根因。
    """
    if warnings is None:
        warnings = []
    grouped: Dict[str, List[str]] = {}
    for item in model_list:
        base = str((item.get("litellm_params") or {}).get("api_base") or "")
        if not base or _PLACEHOLDER_API_BASE_RE.search(base):
            grouped.setdefault(base or "(未配置)", []).append(str(item.get("model_name", "?")))
    for base, names in grouped.items():
        preview = "、".join(names[:5]) + (f" 等 {len(names)} 条" if len(names) > 5 else "")
        warnings.append(
            f"上游地址 {base!r} 仍是占位符或未配置，受影响路由：{preview}。"
            "请在 config/providers.yaml 填真实上游地址（开源基线用 .env 的 "
            "FORGE_LAN_GATEWAY_URL 注入）或在「供应商维护」中修改并保存（代理会自动重载）；"
            "否则落到该地址的路由都会返回 500 Connection error。"
        )
    return warnings


def _first_backend(reg: Dict[str, dict]) -> Optional[dict]:
    return next(iter(reg.values()), None)


def _first_lan_chat(reg: Dict[str, dict]) -> Optional[dict]:
    for m, b in reg.items():
        if m in ("chat", "chat-nothink"):
            return b
    return None


def build_config(providers_path: Path = None,
                 allow_client_side: bool = True,
                 providers_view: Dict[str, Any] = None) -> dict:
    """生成完整 LiteLLM 代理配置 dict（model_list + general_settings）。

    `providers_view`：第九轮起正常的投影源——服务层 `provider_service.config_view()`
    提供的**无密钥配置视图**（api_key 仍是 `${VAR}` 引用字面量，由本模块在服务端
    内存里插值后写入 model_list）。不传时回退读 `providers.yaml`，仅为首启前 /
    独立启动 `run_litellm.py` 的兜底，不再是运行时事实源。

    网关鉴权由显式开关 `FORGE_PROXY_MASTER_KEY` 决定（默认不设 = 开放模式，行为与
    历史完全一致；非空 = 严格模式，master_key 由 run_litellm.py 注入
    LITELLM_MASTER_KEY，同时关闭请求级动态路由与 base_url 直达，防止绕过鉴权）。
    master_key 明文**不写进本配置**（只经进程环境变量传给代理）。
    """
    if providers_view is not None:
        raw = providers_view or {}
        providers = {name: _normalize(name, p)
                     for name, p in (raw.get("providers") or {}).items()}
        if not providers:
            raise FileNotFoundError("服务层提供的无密钥配置视图为空（providers 为空）")
        default_provider = raw.get("default_provider") or None
    else:
        providers_path = Path(providers_path or DEFAULT_PROVIDERS_PATH)
        providers, default_provider = _load_providers(providers_path)
    warnings: List[str] = []
    model_list = build_model_list(providers, warnings, default_provider)
    validate_api_bases(model_list, warnings)

    strict = bool(os.environ.get("FORGE_PROXY_MASTER_KEY", "").strip())
    if strict:
        # 严格模式：代理要求 master_key / 虚拟密钥；请求级动态路由与 base_url 直达
        # 都是「绕过 /v1 别名表」的口子，必须一起关掉，否则鉴权形同虚设。
        general_settings = {
            "allow_requests_on_base_url": False,
            "allow_client_side_credentials": False,
        }
    else:
        # 开放模式（默认）：与历史完全一致。本机 / 内网可信边界内免鉴权直连。
        general_settings = {
            "dangerously_permit_weak_or_unset_master_key": True,
            "allow_requests_on_base_url": True,
            "allow_client_side_credentials": allow_client_side,
        }
    return {
        "model_list": model_list,
        "general_settings": general_settings,
        "_warnings": warnings,
    }


def write_runtime_config(out_path: Path, providers_path: Path = None,
                        allow_client_side: bool = True,
                        providers_view: Dict[str, Any] = None) -> dict:
    """生成运行时配置并落盘（.tmp 下，已被 .gitignore 排除）。返回生成结果（含 warnings）。

    投影源优先取服务层的无密钥视图；未传时才读种子 yaml（首启 / 独立启动兜底）。
    网关 master_key 明文不写入文件，只经进程环境变量传给代理。
    """
    # 调用方（run_litellm.py）可能传入 str 路径；统一收敛为 Path，
    # 否则下方 out_path.parent.mkdir() 会抛 'str' object has no attribute 'parent'。
    out_path = Path(out_path)
    cfg = build_config(providers_path, allow_client_side=allow_client_side,
                       providers_view=providers_view)
    header = (
        "# 本文件由 litellm_config_builder 自动生成（源：服务端 providers 表；"
        "config/providers.yaml 仅作首启种子）。\n"
        "# 不要手工编辑 —— 改供应商/模型请到「LLM 配置」页（代理监听本文件自动重载）。\n"
        "# 路由事实单一来源：providers 表。网关 master_key 只经环境变量注入，不落本文件。\n"
    )
    body = {k: v for k, v in cfg.items() if not k.startswith("_")}
    text = header + yaml.safe_dump(body, sort_keys=False, allow_unicode=True, default_flow_style=False)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    # 幂等：内容未变则不落盘。代理以 --reload 监听本文件，uvicorn 的 spawn worker
    # 重启时会重新执行 run_litellm.py → 再次调用本函数；若无条件 write_text，mtime
    # 每次都被刷新，watchdog 会再次触发 reload，形成无限重载循环。内容相同即跳过，
    # 只有 providers.yaml 真正变化（API 保存配置后）才写盘、才触发一次 reload。
    if out_path.exists() and out_path.read_text(encoding="utf-8") == text:
        return cfg
    out_path.write_text(text, encoding="utf-8")
    os.chmod(out_path, 0o600)
    return cfg


if __name__ == "__main__":
    import sys
    out = Path(__file__).parent.parent / ".tmp" / "litellm_config.generated.yaml"
    res = write_runtime_config(out)
    for w in res.get("_warnings", []):
        print(f"[warn] {w}")
    print(f"已生成 {out}：model_list 共 {len(res['model_list'])} 条路由。")
