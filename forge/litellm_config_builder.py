"""从 providers.yaml 单一事实来源生成 LiteLLM 代理配置（model_list + general_settings）。

核心目标（对应架构审查 F1 / F3 / F5 / F6 / F10）：
  - 路由事实只有一份（providers.yaml）。代理的 model_list 不再手工维护，由本模块
    在代理启动时自动投影生成，消除「自研路径(请求级动态路由) vs 执行器路径(静态别名)」
    两套规则漂移（F1）。
  - 上游密钥只在 model_list 的 litellm_params.api_key 里（服务端、按模型路由），
    不再随请求体下发（F5）；本地代理 master_key 与上游密钥解耦（F3）。
  - 云厂商（category=cloud）若未配置密钥则跳过其路由条目，避免永不生效的占位配置（F6）。
  - 统一 ${ENV} 插值（仅本处 + llm_client._expand_env 两套逻辑一致，F10）。

别名方案（同时服务两条路径）：
  - 自研(self) 路径：请求模型名 = "<provider>/<model>"（如 lan_gateway/chat），由 forge
    侧路由时使用；代理按此别名查 model_list → 转发上游。
  - 执行器(shell, claude) 路径：Claude Code 向 /v1/messages 发的模型名是「裸别名」
    （如 chat / qwen2.5-72b-instruct），故 claude_cli 供应商的模型条目用裸别名登记；
    其真实后端通过「全局模型→后端索引」解析（见 _build_backend_registry）。
"""

import os
import re
from pathlib import Path
from typing import Dict, List, Optional

import yaml

# providers.yaml 相对本文件 (forge/) 的路径
DEFAULT_PROVIDERS_PATH = Path(__file__).parent.parent / "config" / "providers.yaml"

# 代理可执行文件（run_litellm.py）注入的环境变量名：代理本地 master_key（仅管本地鉴权）。
PROXY_MASTER_KEY_ENV = "FORGE_PROXY_MASTER_KEY"


def _expand_env(val: str) -> str:
    """支持 ${VAR} 与 ${VAR:-默认值} 插值，与 llm_client._expand_env 行为一致（F10）。"""
    if not isinstance(val, str):
        return val

    def repl(m: "re.Match") -> str:
        expr = m.group(1)
        if ":-" in expr:
            var, default = expr.split(":-", 1)
            return os.environ.get(var, default)
        return os.environ.get(expr, "")

    return re.sub(r"\$\{([^}]+)\}", repl, val)


def _load_providers(providers_path: Path) -> Dict[str, dict]:
    """读取并归一化 providers.yaml（与 llm_client._normalize_provider 字段对齐）。"""
    if not providers_path.exists():
        raise FileNotFoundError(f"供应商注册表不存在: {providers_path}")
    with open(providers_path, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    providers: Dict[str, dict] = {}
    for name, p in (cfg.get("providers") or {}).items():
        providers[name] = _normalize(name, p)
    if not providers:
        raise FileNotFoundError(f"供应商注册表为空: {providers_path}")
    return providers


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
    }


def _build_backend_registry(providers: Dict[str, dict]) -> Dict[str, dict]:
    """全局「模型名 → 真实后端」索引。

    只收录「有 provider_url（真实后端地址）」的供应商（lan_gateway / ollama 等）。
    每条：{litellm_provider, real_model, api_base, api_key}。
    执行器(claude_cli)供应商的模型在 providers.yaml 里是裸别名，路由时据此反查真实后端。
    """
    reg: Dict[str, dict] = {}
    for p in providers.values():
        if not p.get("provider_url"):
            continue
        for m in p.get("models", []):
            real = (p.get("model_aliases") or {}).get(m, m)
            reg[m] = {
                "litellm_provider": p["litellm_provider"],
                "real_model": real,
                "api_base": p["provider_url"],
                "api_key": p.get("upstream_api_key", ""),
            }
    return reg


def _alias(provider: str, model: str) -> str:
    """自研路径用的 namespaced 别名：<provider>/<model>。"""
    return f"{provider}/{model}"


def build_model_list(providers: Dict[str, dict],
                     warnings: Optional[List[str]] = None) -> List[dict]:
    """从 providers 生成 model_list 条目列表。"""
    if warnings is None:
        warnings = []
    reg = _build_backend_registry(providers)
    model_list: List[dict] = []

    for name, p in providers.items():
        models = p.get("models", []) or []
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
                      "api_base": backend["api_base"], "drop_params": True}
                if backend.get("api_key"):
                    lp["api_key"] = backend["api_key"]
                model_list.append({"model_name": m, "litellm_params": lp})
        else:
            # 自研(openai)路径：namespaced 别名 <provider>/<model> → 真实后端。
            has_backend = bool(p.get("provider_url"))
            for m in models:
                real = (p.get("model_aliases") or {}).get(m, m)
                prefix = p["litellm_provider"]
                lp = {"model": f"{prefix}/{real}", "drop_params": True}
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
                    **({"api_key": lan_primary["api_key"]} if lan_primary.get("api_key") else {}),
                },
            })
    return model_list


def _first_backend(reg: Dict[str, dict]) -> Optional[dict]:
    return next(iter(reg.values()), None)


def _first_lan_chat(reg: Dict[str, dict]) -> Optional[dict]:
    for m, b in reg.items():
        if m in ("chat", "chat-nothink"):
            return b
    return None


def build_config(providers_path: Path = None,
                 master_key: str = "",
                 allow_client_side: bool = True) -> dict:
    """生成完整 LiteLLM 代理配置 dict（model_list + general_settings）。

    master_key：本地代理 master_key（仅管本地鉴权，与上游密钥解耦，F3）。
    若为空则回落到环境变量 FORGE_PROXY_MASTER_KEY / FORGE_LLM_KEY。
    allow_client_side：是否保留请求级动态路由（allow_client_side_credentials）。
    默认 True 以保持「直连/override 供应商」兼容；部署到不可信网络时置 False。
    """
    providers_path = Path(providers_path or DEFAULT_PROVIDERS_PATH)
    providers = _load_providers(providers_path)
    warnings: List[str] = []
    model_list = build_model_list(providers, warnings)

    mk = master_key or os.environ.get(PROXY_MASTER_KEY_ENV) or os.environ.get("FORGE_LLM_KEY", "")
    if not mk:
        raise RuntimeError(
            "未配置代理 master_key：请设置 FORGE_PROXY_MASTER_KEY 或 FORGE_LLM_KEY 环境变量。"
        )

    general_settings = {
        # 本地代理 master_key：仅管本地鉴权，与上游密钥（model_list 内）解耦（F3）。
        "master_key": mk,
        "dangerously_permit_weak_or_unset_master_key": True,
        "allow_requests_on_base_url": True,
        # 请求级动态路由：保留以兼容直连/override 供应商；不可信网络请置 False。
        "allow_client_side_credentials": allow_client_side,
    }
    return {
        "model_list": model_list,
        "general_settings": general_settings,
        "_warnings": warnings,
    }


def write_runtime_config(out_path: Path, providers_path: Path = None,
                        master_key: str = "", allow_client_side: bool = True) -> dict:
    """生成运行时配置并落盘（.tmp 下，已被 .gitignore 排除）。返回生成结果（含 warnings）。"""
    # 调用方（run_litellm.py）可能传入 str 路径；统一收敛为 Path，
    # 否则下方 out_path.parent.mkdir() 会抛 'str' object has no attribute 'parent'。
    out_path = Path(out_path)
    cfg = build_config(providers_path, master_key=master_key, allow_client_side=allow_client_side)
    header = (
        "# 本文件由 litellm_config_builder 自动生成（源：config/providers.yaml）。\n"
        "# 不要手工编辑 —— 改供应商/模型请改 providers.yaml 后重启代理。\n"
        "# 路由事实单一来源：providers.yaml。\n"
    )
    body = {k: v for k, v in cfg.items() if not k.startswith("_")}
    text = header + yaml.safe_dump(body, sort_keys=False, allow_unicode=True, default_flow_style=False)
    out_path.parent.mkdir(parents=True, exist_ok=True)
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
