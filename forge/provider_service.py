"""供应商注册表服务：播种 / 运行时事实源 / 引用统计 / 导出。

## 事实源搬家（§5.3 目标态）

`config/providers.yaml` 曾是服务端路由事实源，但它是磁盘文件，改完只能热载内存，
多机各读各的。现在事实源是 `providers` 表，`providers.yaml` 降级成两件事：

- **首启种子**：表为空时导入（`seed_if_empty`）。不能删文件——否则首启无供应商，
  `LLMClient._load_providers()` 直接抛错，整机无法启动；
- **导出产物**：`export_yaml()` / `write_seed_file()` 把库里现状写回文件，供新环境
  首启 / 人工审阅。`api_key` 原样导出（明文或 `${VAR}` 引用），含明文时注意文件权限
  与不要提交到版本库。

## 谁读什么（最容易写错的一处）

- `config_view(db)`：给 LiteLLM 投影与 YAML 导出用的配置视图。
  `api_key` 是库里原值（明文或 `${VAR}` 引用字面量），不含 RecordID 与派生字段；
  投影器会在写入 `.tmp/litellm_config.generated.yaml` 前插值。
- `load_registry(db)`：给 `LLMClient.apply_providers()` 的**运行时注册表**。
  由 `llm_client.normalize_provider` 插值出真实 key 与派生的 base_url / route；
  这份只在服务端内存里，不进快照、不进日志、不进返回值。
- `provider_metadata()`（在 LLMClient 上）才是下发节点的那一维：白名单过滤，
  连真实 key 也没有。三者严格分开，别互相拿。

## 删除为什么必须拦引用

删掉被阶段引用的供应商后，请求会拿一个不存在的名字去问代理，报 400/404 且离
「是谁删的」很远；删掉 `default_provider` 则裸别名（chat 等）全部失去归属。
引用有三个来源，缺一不可：`sdlc.yaml` 内置阶段、阶段模板、需求级自定义阶段。
"""

from __future__ import annotations

import logging
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

from .llm_client import DEFAULT_PROXY_URL, normalize_provider  # noqa: F401  测试依赖的再导出
from .store.db_providers import PROVIDER_FIELDS
from . import secret_store

logger = logging.getLogger(__name__)

_ROOT = Path(__file__).resolve().parent.parent
PROVIDERS_PATH = _ROOT / "config" / "providers.yaml"
SDLC_PATH = _ROOT / "config" / "sdlc.yaml"

DEFAULT_SETTING = "default_provider"

_NAME_RE = re.compile(r"^[A-Za-z0-9_]{1,64}$")

# 导出 YAML 时写出的字段（顺序即人眼可读顺序）。api_key 始终写出（空串也写），
# 便于导出产物自包含、可重新播种。
_EXPORT_FIELDS = (
    "label", "category", "type", "litellm_provider",
    "provider_url", "proxy_url", "api_key",
    "default_model", "small_fast_model",
    "context_limit", "max_tokens", "max_output_tokens", "timeout",
    "proxy_num_retries", "think",
)


# ----------------------------------------------------------------------
# 种子文件
# ----------------------------------------------------------------------
def load_seed(path: Path = None) -> Dict[str, Any]:
    """读取种子文件（`config/providers.yaml`）的原始结构。

    **不是运行时事实源**（那是 `providers` 表）；只在播种与文件格式校验里用。
    每次现读不缓存，便于测试 monkeypatch 路径。
    """
    p = Path(path or PROVIDERS_PATH)
    with open(p, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _iso(value) -> Optional[str]:
    """把 DB 读回的 datetime（或已有的字符串）统一成 ISO 字符串。"""
    if value is None:
        return None
    if isinstance(value, str):
        return value
    try:
        return value.isoformat()
    except AttributeError:
        return str(value)


def _normalize_api_key(value) -> str:
    """api_key 归一：原样保留明文或 `${VAR}` 引用，只拒绝换行符。

    2026-12-22 起放宽：明文密钥直接存库（读取侧脱敏），不再要求只能是空串或
    `${VAR}` 引用； `${VAR}` 仍由 `env_expand.py` 在运行时插值，兼容部署侧 secret。
    """
    s = str(value or "").strip()
    if "\n" in s or "\r" in s:
        raise ValueError("api_key 不能包含换行符")
    return s


def _is_auto_key_ref(name: str, ref) -> bool:
    """该引用是否由旧版本系统自动生成的 `.env` 变量（`FORGE_PROVIDER_KEY_<NAME>`）。

    仅用于清理历史遗留记录：旧版把明文转到 `.env` 并只把引用写库；现在明文直接
    存库，但已有 `${FORGE_PROVIDER_KEY_*}` 记录仍可正常解析，删除 / 改值时顺手清理。
    """
    try:
        auto = "${" + secret_store.provider_key_env_name(name) + "}"
    except ValueError:
        return False
    return str(ref or "").strip() == auto


def _opt_int(value) -> Optional[int]:
    """预算字段归一：None / 空串 → None（未配置）；其余 int()。"""
    if value is None or value == "":
        return None
    return int(value)


def _opt_bool(value) -> Optional[bool]:
    """布尔字段归一：None / 空串 → None（不指定）；true/false/1/0 转 bool。"""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    s = str(value).strip().lower()
    if s in ("true", "1", "yes", "on"):
        return True
    if s in ("false", "0", "no", "off"):
        return False
    return None


def _require_name(name) -> str:
    s = str(name or "").strip()
    if not _NAME_RE.match(s):
        raise ValueError(
            f"非法的供应商名: {name!r}（仅允许字母/数字/下划线，≤64 字符）")
    return s


def _provider_record(name: str, body: Dict[str, Any], *, actor: Optional[str] = None,
                     created_at: Optional[str] = None) -> Dict[str, Any]:
    """把任意来源（yaml 块 / 请求体）整形成一条完整的库记录。"""
    entry = body if isinstance(body, dict) else {}
    stamp = _now()
    return {
        "name": name,
        "label": str(entry.get("label") or "").strip() or name,
        "category": str(entry.get("category") or "lan").strip() or "lan",
        "type": str(entry.get("type") or "openai").strip() or "openai",
        "litellm_provider": str(entry.get("litellm_provider") or "openai").strip() or "openai",
        # 部署级寻址字段（proxy_url / base_url / route）刻意不入库：
        # 它们决定「本机怎么找到网关」，由 normalize_provider 在内存里派生。
        "provider_url": str(entry.get("provider_url") or "").strip(),
        "default_model": str(entry.get("default_model") or "").strip(),
        "small_fast_model": str(entry.get("small_fast_model") or "").strip(),
        "model_aliases": dict(entry.get("model_aliases") or {}),
        "models": [str(m).strip() for m in (entry.get("models") or []) if str(m).strip()],
        "max_tokens": _opt_int(entry.get("max_tokens")),
        "timeout": _opt_int(entry.get("timeout")),
        "context_limit": _opt_int(entry.get("context_limit")),
        "max_output_tokens": _opt_int(entry.get("max_output_tokens")),
        "proxy_num_retries": _opt_int(entry.get("proxy_num_retries")),
        # 是否允许模型思考（None = 不指定）。ollama 的 qwen3 思考模式单轮可跑十几分钟，
        # 自研构建工具循环必须关掉（见 providers.yaml ollama 段）。
        "think": _opt_bool(entry.get("think")),
        "api_key": _normalize_api_key(entry.get("api_key")),
        "created_at": created_at or stamp,
        "updated_at": stamp,
        "updated_by": actor,
    }


# ----------------------------------------------------------------------
# 播种
# ----------------------------------------------------------------------
async def seed_if_empty(db) -> int:
    """`providers` 表为空时用 `providers.yaml` 播种；非空原样跳过（返回 0）。

    只在「空表」播种，不做「文件里有、库里没有就补」的差集同步：那样会让
    「管理员删掉的供应商」在下次重启时复活，删除操作变成假的。
    """
    if await db.count_providers() > 0:
        return 0
    seed = load_seed()
    providers = seed.get("providers") or {}
    if not providers:
        logger.warning("providers.yaml 为空，供应商注册表未播种（LLMClient 将无供应商可用）")
        return 0
    n = 0
    names = []
    for name, body in providers.items():
        rid = str(name or "").strip()
        if not _NAME_RE.match(rid):
            logger.warning("跳过非法供应商名：%r（来自 providers.yaml）", name)
            continue
        await db.save_provider(rid, _provider_record(rid, body, actor="seed:providers.yaml"))
        names.append(rid)
        n += 1
    default = str(seed.get("default_provider") or "").strip()
    if default not in names:
        default = names[0] if names else ""
    if default:
        await db.set_provider_setting(DEFAULT_SETTING, default)
    logger.info("供应商注册表已从 providers.yaml 播种：%d 家（默认=%s）", n, default)
    return n


# ----------------------------------------------------------------------
# 读取（三种视图，互不混用）
# ----------------------------------------------------------------------
async def _rows(db) -> List[Dict[str, Any]]:
    rows = await db.list_providers() or []
    out = []
    for r in rows:
        # 只留闭集字段：过滤掉 RecordID（parse_records 会带 id）与其它意外字段
        out.append({k: v for k, v in r.items() if k in PROVIDER_FIELDS})
    return out


async def config_view(db) -> Dict[str, Any]:
    """配置视图：给 LiteLLM 投影与 YAML 导出用。

    `api_key` 是库里的原值（明文或 `${VAR}` 引用；没有跨层改写），
    因此这份结构交给投影器 / 导出时保持原样；真实生效值由插值在运行时得到。
    不要把本视图返回值直接回给前端（对外用 `list_providers()` / `api_key_masked`）。
    """
    rows = await _rows(db)
    default = await db.get_provider_setting(DEFAULT_SETTING)
    if not default and rows:
        default = rows[0].get("name")
    return {
        "default_provider": default or "",
        "providers": {str(r.get("name") or ""): r for r in rows if r.get("name")},
    }


async def load_registry(db) -> Dict[str, dict]:
    """运行时注册表：`{name: {label, ... api_key(已插值), base_url, proxy_url, route}}`。

    结构与 `LLMClient.providers` 完全一致，`apply_providers()` 直接整体替换，
    `get_provider()` / `run_agent_stream()` / `list_models()` 的取用点一行都不用改。
    """
    rows = await _rows(db)
    return {str(r["name"]): normalize_provider(str(r["name"]), r) for r in rows if r.get("name")}


async def default_provider(db) -> str:
    """当前默认供应商（含 `FORGE_LLM_PROVIDER` 覆盖，供删除拦截与下发使用）。"""
    import os
    return (os.environ.get("FORGE_LLM_PROVIDER")
            or await db.get_provider_setting(DEFAULT_SETTING)
            or "")


# ----------------------------------------------------------------------
# 引用统计（删除拦截）
# ----------------------------------------------------------------------
async def provider_usage(db) -> Dict[str, List[str]]:
    """供应商被谁引用（三个来源，与角色删除拦截同款）。"""
    usage: Dict[str, List[str]] = {}

    def _add(name, ref: str) -> None:
        s = str(name or "").strip()
        if s:
            usage.setdefault(s, []).append(ref)

    try:
        with open(SDLC_PATH, "r", encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}
        sdlc = cfg.get("sdlc") or {}
        stages = sdlc.get("stage_catalog") or sdlc.get("stages") or {}
        items = stages.items() if isinstance(stages, dict) else [
            (s.get("id"), s) for s in stages
        ]
        for sid, body in items:
            _add((body or {}).get("provider"), f"阶段:{sid}")
    except Exception as e:  # 读不到种子文件不应让删除接口整页 500
        logger.warning("读取 sdlc.yaml 供应商引用失败：%s", e)

    for getter, label in (
        (getattr(db, "list_stage_templates", None), "模板"),
        (getattr(db, "list_all_custom_stages", None), "自定义"),
    ):
        if getter is None:
            continue
        try:
            rows = await getter() or []
        except Exception as e:
            logger.warning("读取%s供应商引用失败：%s", label, e)
            continue
        for row in rows:
            sid = str(row.get("stage_id") or row.get("id") or "").split(":", 1)[-1]
            _add(row.get("provider"), f"{label}:{sid}")

    return usage


async def list_providers(db) -> Dict[str, Any]:
    """管理端结构化列表（无密钥）：配置字段 + 是否被引用 + 更新时间。

    注：`GET /api/providers` 仍由 `LLMClient.list_providers()` 从内存返回（前端下拉
    依赖它的结构）；本函数供「事实源审计 / 管理视图」使用，不重复改动既有端点契约。
    """
    view = await config_view(db)
    registry = await load_registry(db)
    usage = await provider_usage(db)
    out: List[Dict[str, Any]] = []
    for name in sorted(view["providers"]):
        rec = view["providers"][name]
        runtime = registry.get(name) or {}
        out.append({
            "name": name,
            "label": rec.get("label") or name,
            "category": rec.get("category") or "lan",
            "type": rec.get("type") or "openai",
            "provider_url": rec.get("provider_url") or "",
            "default_model": rec.get("default_model") or "",
            "models": list(rec.get("models") or []),
            # 只暴露「有没有 key」，不返回值本身（即便值是引用也不回显）
            "has_api_key": bool(runtime.get("api_key")),
            "context_limit": rec.get("context_limit"),
            "max_tokens": rec.get("max_tokens"),
            "max_output_tokens": rec.get("max_output_tokens"),
            "used_by_stages": usage.get(name, []),
            "updated_at": _iso(rec.get("updated_at")),
            "updated_by": rec.get("updated_by"),
        })
    return {"default_provider": view["default_provider"], "providers": out}


# ----------------------------------------------------------------------
# 写入
# ----------------------------------------------------------------------
async def update_provider(db, name: str, *, actor: Optional[str] = None,
                          api_key: str = None, default_model: str = None,
                          provider_url: str = None, label: str = None,
                          category: str = None, models: list = None,
                          context_limit: int = None, max_tokens: int = None,
                          max_output_tokens: int = None) -> dict:
    """更新一个供应商。语义与旧 `LLMClient.update_provider` 对齐：

    - `api_key`：None / 空串 = 保持不变；明文或 `${VAR}` 引用都原样保存（明文直接
      存库，读取侧脱敏；`${VAR}` 运行时插值）。旧版自动托管引用
      `${FORGE_PROVIDER_KEY_<NAME>}` 切换到其它值时，顺手清理 `.env` 里的旧行；
    - 文本字段：非空即替换；空串按「保持」处理；
    - `models`：非 None 即整体重写，空列表回落 `[default_model]`；
    - 预算三项：None = 保持；0 = 清除（写 None）；正整数 = 写入。
    """
    rid = _require_name(name)
    existing = await db.get_provider(rid)
    if not existing:
        raise KeyError(f"未知供应商: {rid}")
    patch = {k: v for k, v in existing.items() if k in PROVIDER_FIELDS}

    old_ref = existing.get("api_key") or ""
    if api_key is not None and str(api_key).strip():
        new_ref = _normalize_api_key(api_key)
        patch["api_key"] = new_ref
        # 旧版自动托管变量切换到别的值后，清理旧托管行（避免失效密钥残留 .env）
        if _is_auto_key_ref(rid, old_ref) and new_ref != old_ref:
            try:
                secret_store.remove_provider_key(rid)
            except OSError:
                logger.warning("清理旧密钥行失败：provider=%s", rid)
    for key, val in (("default_model", default_model), ("provider_url", provider_url),
                     ("label", label), ("category", category)):
        if val is not None and str(val).strip():
            patch[key] = str(val).strip()
    if models is not None:
        new_models = [str(m).strip() for m in models if str(m).strip()]
        patch["models"] = new_models or [str(patch.get("default_model") or "").strip()]
    for key, val in (("context_limit", context_limit), ("max_tokens", max_tokens),
                     ("max_output_tokens", max_output_tokens)):
        if val is None:
            continue
        n = int(val)
        if n < 0:
            raise ValueError(f"{key} 不能为负数: {n}")
        patch[key] = n or None

    patch["created_at"] = _iso(existing.get("created_at"))
    patch["updated_at"] = _now()
    patch["updated_by"] = actor
    await db.save_provider(rid, patch)
    logger.info("供应商已更新：name=%s by=%s", rid, actor)
    return {k: v for k, v in patch.items() if k in PROVIDER_FIELDS}


async def add_provider(db, name: str, spec: dict,
                       actor: Optional[str] = None) -> dict:
    """新增供应商（`api_key` 可直接明文存库，也可写 `${VAR}` 引用）。"""
    rid = _require_name(name)
    if await db.get_provider(rid):
        raise ValueError(f"供应商已存在: {rid}")
    body = dict(spec or {})
    if body.get("api_key") and str(body.get("api_key")).strip():
        body["api_key"] = _normalize_api_key(body["api_key"])
    category = str(body.get("category") or "lan").strip()
    if category not in ("lan", "cloud", "executor"):
        raise ValueError(f"category 仅支持 lan / cloud / executor: {category}")
    default_model = str(body.get("default_model") or "").strip()
    if not default_model:
        raise ValueError("default_model 不能为空（该供应商的默认模型名）")
    for key in ("context_limit", "max_tokens", "max_output_tokens"):
        raw = body.get(key)
        if raw in (None, ""):
            continue
        if int(raw) <= 0:
            raise ValueError(f"{key} 必须为正整数: {raw}")
    rec = _provider_record(rid, body, actor=actor)
    await db.save_provider(rid, rec)
    logger.info("供应商已新增：name=%s by=%s", rid, actor)
    return rec


async def delete_provider(db, name: str) -> Dict[str, Any]:
    """删除供应商；被阶段 / 模板 / 自定义阶段引用，或是默认供应商，一律拒绝。"""
    rid = _require_name(name)
    existing = await db.get_provider(rid)
    if not existing:
        raise KeyError(f"未知供应商: {rid}")
    default = await default_provider(db)
    if rid == default:
        raise ValueError("不能删除当前默认供应商（请先切换默认供应商后再删）")
    if await db.count_providers() <= 1:
        raise ValueError("至少需要保留一个供应商，无法删除")
    refs = (await provider_usage(db)).get(rid) or []
    if refs:
        raise ValueError(
            f"供应商 {rid!r} 仍被 {len(refs)} 处引用（{'、'.join(refs[:5])}"
            f"{'…' if len(refs) > 5 else ''}），请先解除引用再删除")
    await db.delete_provider(rid)
    if _is_auto_key_ref(rid, existing.get("api_key")):
        try:
            secret_store.remove_provider_key(rid)
        except OSError:
            logger.warning("清理已删供应商的密钥行失败：provider=%s", rid)
    logger.warning("供应商已删除：name=%s", rid)
    remaining = [str(r.get("name")) for r in await _rows(db)]
    return {"deleted": rid, "remaining": remaining}


# ----------------------------------------------------------------------
# 导出（providers.yaml 作为「导出产物」的那一半）
# ----------------------------------------------------------------------
def dump_yaml(view: Dict[str, Any]) -> str:
    """把无密钥视图序列化为 providers.yaml 文本（不含真实密钥、不含注释）。"""
    body: Dict[str, Any] = {"default_provider": (view or {}).get("default_provider") or ""}
    providers: Dict[str, Any] = {}
    for name in sorted((view or {}).get("providers") or {}):
        rec = view["providers"][name]
        entry: Dict[str, Any] = {}
        for field in _EXPORT_FIELDS:
            val = rec.get(field)
            if val is None:
                continue
            entry[field] = val
        # api_key 必须出现（哪怕是空串），否则导出文件会让安全测试失去校验对象
        entry.setdefault("api_key", "")
        aliases = rec.get("model_aliases") or {}
        if aliases:
            entry["model_aliases"] = aliases
        entry["models"] = rec.get("models") or []
        providers[name] = entry
    body["providers"] = providers
    header = (
        "# 由 forge 供应商注册表导出（事实源是 providers 表，本文件只用于首启种子 / 人工审阅）。\n"
        "# 直接改本文件不会生效：请到「LLM 配置」页改，再重新导出。\n"
        "# api_key 原样导出（明文密钥或 ${VAR} 引用）；含明文时请勿提交到版本库。\n"
    )
    return header + yaml.safe_dump(body, allow_unicode=True, sort_keys=False,
                                   default_flow_style=False, width=100)


async def export_yaml(db) -> Dict[str, Any]:
    """导出当前注册表为 YAML 文本（不写盘：写不写由调用方决定）。"""
    view = await config_view(db)
    return {
        "count": len(view["providers"]),
        "default_provider": view["default_provider"],
        "yaml": dump_yaml(view),
        "providers": sorted(view["providers"]),
    }


async def write_seed_file(db, path: Path = None) -> Dict[str, Any]:
    """把注册表写回种子文件（显式运维动作，不在任何写路径上隐式执行）。"""
    p = Path(path or PROVIDERS_PATH)
    exported = await export_yaml(db)
    text = exported["yaml"]
    if p.exists() and p.read_text(encoding="utf-8") == text:
        return {"path": str(p), "changed": False, "count": exported["count"]}
    p.write_text(text, encoding="utf-8")
    logger.info("供应商注册表已导出到种子文件：%s（%d 家）", p, exported["count"])
    return {"path": str(p), "changed": True, "count": exported["count"]}
