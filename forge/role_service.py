"""角色注册表服务：播种 / 运行时事实源 / 引用统计 / 导出。

## 事实源搬家（M4）

`config/agents.yaml` 曾经是角色人格的唯一事实源，但它是**磁盘文件**：服务端进程改的
是自己那份，执行节点读的是它那份——配置分叉且**不报错**（方案 §2.2-②）。现在事实源
是 `roles` 表，`agents.yaml` 降级成两件事：

- **首启种子**：表为空时导入（`seed_if_empty`）。不能删文件——否则首启无角色，
  doc 阶段拿到空人格静默裸跑；
- **导出产物**：`export_yaml()` 把库里现状写回文件，供新环境首启 / 人工审阅。

`load_roles()` 保留为「读种子文件」的同义函数（名字不动，避免调用方误以为还在读
事实源的地方被静默改掉）；它只该出现在**播种**与**文件格式校验**里。

## 为什么删除角色必须拦引用

`LLMClient._system_prompt()` 取不到角色时返回空串，角色就变成「无系统消息裸跑」：
模型照跑、产出照存，只是不再守任何人格约束。这类失效没有异常、没有日志，只能靠
删除前的引用检查兜住。引用有三个来源，缺一不可：

1. `sdlc.yaml` 内置阶段 `roles`（文件）；
2. `stage_templates` 的 `roles` / `phase_roles`（模板覆盖，优先级高于阶段定义）；
3. 需求级自定义阶段 `roles` / `phase_roles`（DB）。

只查第 1 个是最容易犯的错——模板与自定义阶段都改了引用，删除照样放行。

## 为什么版本号单调递增

人格改了但版本不变，就回答不了「这次产出用的是哪版人格」。`version` 进
`config_version` 指纹（`agent_snapshot.compute_config_version`），执行记录因此可回溯。
同值保存不递增：那只是「点了保存」，不是一次变更。
"""

from __future__ import annotations

import logging
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

logger = logging.getLogger(__name__)

_ROOT = Path(__file__).resolve().parent.parent
AGENTS_PATH = _ROOT / "config" / "agents.yaml"
SDLC_PATH = _ROOT / "config" / "sdlc.yaml"

# 角色 id 同时是提示词文件名片段（`<stage>.<role>.prompt.md`）与覆盖键 / 依赖图键，
# 只允许小写标识符——放宽白名单会让「角色 id」变成任意字符串，改名风险不降反升。
_ROLE_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")



# ----------------------------------------------------------------------
# 种子文件
# ----------------------------------------------------------------------
def load_roles(path: Path = None) -> Dict[str, Any]:
    """读取种子文件（`config/agents.yaml`）的原始结构。

    **不是运行时事实源**（那是 `roles` 表）；只在播种与「文件格式是否仍然合法」的
    校验里使用。每次现读不缓存，便于测试 monkeypatch 路径。
    """
    p = path or AGENTS_PATH
    with open(p, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _normalize_tools(tools) -> List[str]:
    """工具白名单归一：去空、去重、保序（`--allowedTools` 拼串顺序要稳定）。"""
    out: List[str] = []
    for t in tools or []:
        s = str(t or "").strip()
        if s and s not in out:
            out.append(s)
    return out


# ----------------------------------------------------------------------
# 人格里的「工具引用」校验
# ----------------------------------------------------------------------
# 为什么需要：人格里写「必须使用 `search_code` / `find_files` 打开文件」时，模型会
# 真的去调这些工具（不存在），或者在没有文件系统的自研 runner 里**编造**「我看过这个
# 文件」的结论——后者比调不通更危险，因为产出看起来完全正常。实测：code_analyst 人格
# 曾声明四个不存在的工具，而 design 阶段是 `execution_mode: self`（无工具、无文件系统）。
#
# 校验口径刻意收窄：只看**同一行里带「工具 / 技能 / 检索 / 调用 / 搜索」等上下文**的
# 反引号 snake_case 标识符。这样 `safeDays` 这类字段名、`supported` 这类 Mermaid class
# 不会被误报，而 `search_code` 这种「像工具名又谈工具」的写法一定被抓到。
_KNOWN_TOOL_NAMES = frozenset({
    # Claude Code 执行器可交给模型的工具（`allowed_tools` 里的名字，小写比较）
    "read", "write", "edit", "multiedit", "glob", "grep", "ls", "bash",
    "task", "todowrite", "webfetch", "websearch", "notebookedit",
})

_TOOL_CONTEXT_RE = re.compile(r"工具|技能|检索|调用|搜索")
_TOOL_TOKEN_RE = re.compile(r"`([a-z][a-z0-9]*(?:_[a-z0-9]+)+)`")

# 已告警过的 (role, tokens)：注册表每次装载都会校验，同一问题不必刷屏。
_REPORTED_TOOL_ISSUES: set = set()


def persona_tool_issues(prompt: str) -> List[str]:
    """人格里引用的、forge 并不提供的工具名（按出现顺序去重）。空列表 = 没问题。"""
    issues: List[str] = []
    for line in (prompt or "").splitlines():
        if not _TOOL_CONTEXT_RE.search(line):
            continue
        for name in _TOOL_TOKEN_RE.findall(line):
            if name.lower() not in _KNOWN_TOOL_NAMES and name not in issues:
                issues.append(name)
    return issues


def validate_registry(registry: Dict[str, Dict[str, Any]]) -> Dict[str, List[str]]:
    """整份注册表的工具引用校验：`{role_id: [不存在的工具名, ...]}`（只含有问题的角色）。"""
    out: Dict[str, List[str]] = {}
    for rid, rec in (registry or {}).items():
        bad = persona_tool_issues((rec or {}).get("system_prompt") or "")
        if bad:
            out[rid] = bad
    return out


def _report_tool_issues(registry: Dict[str, Dict[str, Any]]) -> None:
    """装载时把工具引用问题写进日志（同一问题只报一次）。"""
    for rid, tokens in validate_registry(registry).items():
        key = (rid, tuple(tokens))
        if key in _REPORTED_TOOL_ISSUES:
            continue
        _REPORTED_TOOL_ISSUES.add(key)
        logger.warning(
            "角色 %s 的人格引用了 forge 不提供的工具：%s。请改成描述「能拿到的材料」，"
            "而不是要求模型调用工具——自研 runner 没有工具也没有文件系统，"
            "模型只会据此编造「已查看 / 已检索」的结论。",
            rid, "、".join(tokens))


def _role_record(role_id: str, body: Dict[str, Any], *, version: int = 1,
                 builtin: bool = True, actor: Optional[str] = None,
                 created_at: Optional[str] = None) -> Dict[str, Any]:
    """把任意来源（yaml 块 / 请求体）整形成一个完整角色记录。"""
    entry = body if isinstance(body, dict) else {}
    stamp = _now()
    return {
        "role_id": role_id,
        "label": str(entry.get("label") or "").strip() or role_id,
        "system_prompt": entry.get("system_prompt") or "",
        "allowed_tools": _normalize_tools(entry.get("allowed_tools")),
        "version": int(version or 1),
        "builtin": bool(builtin),
        "created_at": created_at or stamp,
        "updated_at": stamp,
        "updated_by": actor,
    }


# ----------------------------------------------------------------------
# 播种
# ----------------------------------------------------------------------
async def seed_if_empty(db) -> int:
    """`roles` 表为空时用 `agents.yaml` 播种；非空则原样跳过（返回 0）。

    只在「空表」播种，不做「文件里有、库里没有就补」的差集同步：那样会让
    「管理员删掉的角色」在下次重启时复活，删除操作变成假的。
    """
    if await db.count_roles() > 0:
        return 0
    seed = load_roles()
    if not seed:
        logger.warning("agents.yaml 为空，角色注册表未播种（doc 阶段将回落默认角色人格）")
        return 0
    n = 0
    for role_id, body in seed.items():
        rid = str(role_id or "").strip()
        if not _ROLE_NAME_RE.match(rid):
            logger.warning("跳过非法角色 id：%r（来自 agents.yaml）", role_id)
            continue
        await db.save_role(rid, _role_record(rid, body, actor="seed:agents.yaml"))
        n += 1
    logger.info("角色注册表已从 agents.yaml 播种：%d 个角色", n)
    return n


# ----------------------------------------------------------------------
# 读取
# ----------------------------------------------------------------------
async def load_registry(db) -> Dict[str, Dict[str, Any]]:
    """运行时角色注册表：`{role_id: {label, system_prompt, allowed_tools, version}}`。

    结构与 `agents.yaml` 的顶层一致，因此 `LLMClient.apply_roles()` 直接吃这份，
    `_system_prompt()` / `allowed_tools` 等既有读取点一行都不用改。
    """
    rows = await db.list_roles() or []
    out: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        rid = str(r.get("role_id") or "").strip()
        if not rid:
            continue
        out[rid] = {
            "label": r.get("label") or rid,
            "system_prompt": r.get("system_prompt") or "",
            "allowed_tools": _normalize_tools(r.get("allowed_tools")),
            "version": int(r.get("version") or 1),
        }
    # 装载即校验：人格声明的工具必须是 forge 真能给的（问题只报一次，不刷屏）
    _report_tool_issues(out)
    return out


# ----------------------------------------------------------------------
# 种子同步（改了 agents.yaml 之后，怎么让它到库里）
# ----------------------------------------------------------------------
# 事实源是 `roles` 表：只改 agents.yaml 对**已经跑起来过的环境**没有任何效果
# （`seed_if_empty` 只在空表时播种）。这不是理论问题：修人格里的工具幻觉时，
# 改完文件重启，库里的旧人格照旧生效，看起来像「改了没用」。
#
# 但也不能无脑覆盖——人格是允许人工编辑的（管理端 / API），静默盖掉别人改过的
# 人设比不生效更糟。所以按 `updated_by` 分账：种子播种出来的（`seed:` 前缀 / 空）
# 才许被种子覆盖，人工编辑过的一律报出来交给人决定。
SEED_ACTOR = "seed:agents.yaml"


def _seed_owned(row: Dict[str, Any]) -> bool:
    """这条角色记录是否「只被种子写过」（从未被人工编辑）。"""
    actor = str((row or {}).get("updated_by") or "").strip()
    return (not actor) or actor.startswith("seed")


async def diff_seed(db, seed: Dict[str, Any] = None) -> List[Dict[str, Any]]:
    """对比 agents.yaml 与 `roles` 表，给出每个角色该做什么（纯读，不写库）。

    action：
      - `create`：库里没有 → 播种；
      - `update`：内容不同、且从未被人工编辑过 → 可以用种子覆盖；
      - `skip_same`：内容相同 → 不动（不虚增 version）；
      - `skip_custom`：内容不同但被人改过 → 跳过，交给人决定（不静默覆盖人设）。
    """
    seed = seed if seed is not None else load_roles()
    rows: List[Dict[str, Any]] = []
    for rid, body in (seed or {}).items():
        role_id = str(rid or "").strip()
        if not _ROLE_NAME_RE.match(role_id):
            continue
        want = _role_record(role_id, body)
        cur = await db.get_role(role_id)
        if not cur:
            rows.append({"role": role_id, "action": "create", "version": 1,
                         "label": want["label"]})
            continue
        same_prompt = (cur.get("system_prompt") or "") == want["system_prompt"]
        same_tools = _normalize_tools(cur.get("allowed_tools")) == want["allowed_tools"]
        if same_prompt and same_tools:
            rows.append({"role": role_id, "action": "skip_same",
                         "version": int(cur.get("version") or 1), "label": want["label"]})
            continue
        if _seed_owned(cur):
            rows.append({"role": role_id, "action": "update",
                         "version": int(cur.get("version") or 1) + 1, "label": want["label"]})
        else:
            rows.append({"role": role_id, "action": "skip_custom",
                         "version": int(cur.get("version") or 1), "label": want["label"],
                         "updated_by": cur.get("updated_by")})
    return rows


async def apply_seed(db, *, overwrite_custom: bool = False,
                     actor: str = SEED_ACTOR,
                     seed: Dict[str, Any] = None) -> Dict[str, Any]:
    """把 agents.yaml 的差异写入 `roles` 表。

    `overwrite_custom=False`（默认）时只写「库里没有」与「从未被人工改过」的两种；
    显式传 True 才连人工编辑过的一起覆盖——这是明确的运维决定，不是默认行为。
    `seed` 仅供测试注入（缺省读 `agents.yaml`）。
    """
    seed = seed if seed is not None else load_roles()
    rows = await diff_seed(db, seed)
    written: List[str] = []
    for r in rows:
        rid = r["role"]
        act = r["action"]
        if act == "create":
            await db.save_role(rid, _role_record(rid, seed[rid], version=1,
                                                builtin=True, actor=actor))
            written.append(rid)
        elif act == "update" or (act == "skip_custom" and overwrite_custom):
            cur = await db.get_role(rid) or {}
            await db.save_role(rid, _role_record(
                rid, seed[rid], version=int(cur.get("version") or 1) + 1,
                builtin=bool(cur.get("builtin", True)), actor=actor,
                created_at=_iso(cur.get("created_at"))))
            written.append(rid)
    logger.info("角色种子同步：写入 %d 个（共比对 %d 个）", len(written), len(rows))
    return {"written": written, "rows": rows, "count": len(rows)}


def _builtin_role_usage() -> Dict[str, List[str]]:
    """内置阶段（`sdlc.yaml` 的 `stage_catalog`）引用的角色 → 阶段 id 列表。"""
    with open(SDLC_PATH, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    sdlc = cfg.get("sdlc") or {}
    stages = sdlc.get("stage_catalog") or sdlc.get("stages") or {}
    items = stages.items() if isinstance(stages, dict) else [
        (s.get("id"), s) for s in stages
    ]
    usage: Dict[str, List[str]] = {}
    for sid, body in items:
        for role in (body or {}).get("roles") or []:
            if isinstance(role, str) and role.strip():
                usage.setdefault(role.strip(), []).append(str(sid))
    return usage


async def role_usage(db) -> Dict[str, List[str]]:
    """角色被谁引用（三个来源合并；见模块 docstring「为什么删除角色必须拦引用」）。"""
    usage: Dict[str, List[str]] = {}

    def _add(role, ref: str) -> None:
        r = str(role or "").strip()
        if r:
            usage.setdefault(r, []).append(ref)

    for role, refs in _builtin_role_usage().items():
        for ref in refs:
            _add(role, ref)
    try:
        templates = await db.list_stage_templates() or []
    except Exception as e:  # 读不到模板不应让「列角色」整页 500
        logger.warning("读取阶段模板失败（角色引用统计可能不全）：%s", e)
        templates = []
    for t in templates:
        sid = str(t.get("stage_id") or t.get("id") or "")
        for r in t.get("roles") or []:
            _add(r, f"模板:{sid}")
        for r in (t.get("phase_roles") or {}).values():
            _add(r, f"模板:{sid}")
    try:
        customs = await db.list_all_custom_stages() or []
    except Exception as e:
        logger.warning("读取自定义阶段失败（角色引用统计可能不全）：%s", e)
        customs = []
    for st in customs:
        sid = str(st.get("id") or "").split(":", 1)[-1]
        for r in st.get("roles") or []:
            _add(r, f"自定义:{sid}")
        for r in (st.get("phase_roles") or {}).values():
            _add(r, f"自定义:{sid}")
    return usage


async def list_roles(db) -> List[Dict[str, Any]]:
    """管理端结构化列表：人格 / 工具白名单 / 是否被引用 / 版本。"""
    registry = await load_registry(db)
    usage = await role_usage(db)
    rows = await db.list_roles() or []
    meta = {str(r.get("role_id") or ""): r for r in rows}
    out: List[Dict[str, Any]] = []
    for name in sorted(registry):
        rec = registry[name]
        m = meta.get(name) or {}
        out.append({
            "name": name,
            # 中文名（label）；缺失时回落为英文 id，前端不展示空名
            "label": rec["label"] or name,
            "has_persona": bool((rec["system_prompt"] or "").strip()),
            "system_prompt": rec["system_prompt"],
            "allowed_tools": rec["allowed_tools"],
            # 人格引用了不存在的工具 → 管理端直接标出来（模型会据此编造「已查看」结论）
            "persona_tool_issues": persona_tool_issues(rec["system_prompt"]),
            "used_by_stages": usage.get(name, []),
            "builtin": bool(m.get("builtin", True)),
            "version": rec["version"],
            "updated_at": m.get("updated_at"),
            "updated_by": m.get("updated_by"),
        })
    return out


# ----------------------------------------------------------------------
# 写入
# ----------------------------------------------------------------------
def _require_role_name(role: str) -> str:
    s = str(role or "").strip()
    if not _ROLE_NAME_RE.match(s):
        raise ValueError(
            f"非法的角色 id: {role!r}（仅允许小写字母开头、字母数字下划线，≤64 字符）")
    return s


async def update_role_prompt(db, role: str, prompt: str,
                             actor: Optional[str] = None) -> Dict[str, Any]:
    """改人格并把 `version` 递增。内容相同则不写库（幂等，不虚增版本）。

    人格不能清空成纯空白：否则系统消息被跳过，角色又变成「静默裸跑」。
    """
    rid = _require_role_name(role)
    if not str(prompt or "").strip():
        raise ValueError("人格内容不能为空")
    existing = await db.get_role(rid)
    if not existing:
        raise KeyError(f"角色 {rid!r} 未在注册表登记")
    if (existing.get("system_prompt") or "") == prompt:
        return {"role": rid, "changed": False,
                "version": int(existing.get("version") or 1)}
    patch = _role_record(
        rid, {**existing, "system_prompt": prompt},
        version=int(existing.get("version") or 1) + 1,
        builtin=bool(existing.get("builtin", True)),
        actor=actor,
        created_at=_iso(existing.get("created_at")),
    )
    await db.save_role(rid, patch)
    logger.info("角色人格已更新：role=%s version=%d by=%s", rid, patch["version"], actor)
    return {"role": rid, "changed": True, "version": patch["version"]}


async def update_role_tools(db, role: str, tools: List[str],
                            actor: Optional[str] = None) -> Dict[str, Any]:
    """改工具白名单（**安全字段**，调用方必须已过 `_require_admin`）。"""
    rid = _require_role_name(role)
    existing = await db.get_role(rid)
    if not existing:
        raise KeyError(f"角色 {rid!r} 未在注册表登记")
    normalized = _normalize_tools(tools)
    if _normalize_tools(existing.get("allowed_tools")) == normalized:
        return {"role": rid, "changed": False,
                "version": int(existing.get("version") or 1)}
    patch = _role_record(
        rid, {**existing, "allowed_tools": normalized},
        version=int(existing.get("version") or 1) + 1,
        builtin=bool(existing.get("builtin", True)),
        actor=actor,
        created_at=_iso(existing.get("created_at")),
    )
    await db.save_role(rid, patch)
    logger.warning("角色工具白名单已变更：role=%s tools=%s by=%s",
                   rid, normalized, actor)
    return {"role": rid, "changed": True, "version": patch["version"]}


async def create_role(db, role: str, label: str = None, system_prompt: str = "",
                      allowed_tools: List[str] = None,
                      actor: Optional[str] = None) -> Dict[str, Any]:
    """新增角色（`builtin=False`：不是种子文件带来的，导出时会一并写回）。

    边界：无提示词文件的新角色只能用于纯 `system_prompt` 驱动的 doc 阶段；
    multi_doc 阶段按 `<stage>.<role>.prompt.md` 找文件，找不到即回落（方案 §5.1）。
    """
    rid = _require_role_name(role)
    if await db.get_role(rid):
        raise ValueError(f"角色 {rid!r} 已存在")
    patch = _role_record(
        rid, {"label": label or rid, "system_prompt": system_prompt,
              "allowed_tools": allowed_tools or []},
        version=1, builtin=False, actor=actor)
    await db.save_role(rid, patch)
    logger.info("角色已新增：role=%s by=%s", rid, actor)
    return {"role": rid, "created": True, "version": 1}


async def delete_role(db, role: str) -> Dict[str, Any]:
    """删除角色；被任何阶段 / 模板引用即拒绝（否则该角色静默裸跑）。"""
    rid = _require_role_name(role)
    existing = await db.get_role(rid)
    if not existing:
        raise KeyError(f"角色 {rid!r} 未在注册表登记")
    refs = (await role_usage(db)).get(rid) or []
    if refs:
        raise ValueError(
            f"角色 {rid!r} 仍被 {len(refs)} 处引用（{('、'.join(refs[:5]))}"
            f"{'…' if len(refs) > 5 else ''}），请先解除引用再删除")
    await db.delete_role(rid)
    logger.warning("角色已删除：role=%s", rid)
    return {"role": rid, "deleted": True}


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


# ----------------------------------------------------------------------
# 导出（agents.yaml 作为「导出产物」的那一半）
# ----------------------------------------------------------------------
def dump_yaml(registry: Dict[str, Dict[str, Any]]) -> str:
    """把注册表序列化为 agents.yaml 文本（不含注释——导出产物以库为准）。"""
    body: Dict[str, Any] = {}
    for role in sorted(registry or {}):
        rec = registry[role]
        entry: Dict[str, Any] = {"label": rec.get("label") or role}
        tools = _normalize_tools(rec.get("allowed_tools"))
        if tools:
            entry["allowed_tools"] = tools
        entry["system_prompt"] = rec.get("system_prompt") or ""
        body[role] = entry
    header = (
        "# 由 forge 角色注册表导出（事实源是 roles 表，本文件只用于首启种子 / 人工审阅）。\n"
        "# 直接改本文件不会生效：请到「角色管理」里改，再重新导出。\n"
    )
    return header + yaml.safe_dump(body, allow_unicode=True, sort_keys=False,
                                   default_flow_style=False, width=100)


async def export_yaml(db) -> Dict[str, Any]:
    """导出当前注册表为 YAML 文本（不写盘：写不写由调用方决定）。"""
    registry = await load_registry(db)
    return {"count": len(registry), "yaml": dump_yaml(registry),
            "roles": sorted(registry)}


async def write_seed_file(db, path: Path = None) -> Dict[str, Any]:
    """把注册表写回种子文件（显式的运维动作，不在任何写路径上隐式执行）。"""
    p = Path(path or AGENTS_PATH)
    reg = await load_registry(db)
    text = dump_yaml(reg)
    if p.exists() and p.read_text(encoding="utf-8") == text:
        return {"path": str(p), "changed": False, "count": len(reg)}
    p.write_text(text, encoding="utf-8")
    logger.info("角色注册表已导出到种子文件：%s（%d 个角色）", p, len(reg))
    return {"path": str(p), "changed": True, "count": len(reg)}
