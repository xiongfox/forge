"""执行快照构建（控制面侧）。

一次运行的**全部输入**在这里定格：需求正文、代码库绑定（剥除 `local_path`）、
各阶段状态（含上游产出与台账）、阶段覆盖、自定义阶段、模板、评审发现与范围确认、
**角色注册表**、**供应商元数据（不含密钥）**、运行参数，外加一个 `config_version` 指纹。

三个作用：

1. **一致性**：执行期间管理员改模板 / 角色 / 模型别名，不影响本次运行（快照不变）；
2. **可追溯**：`config_version` + 快照 = 「这次跑的是哪版输入」，事后可复核；
3. **断网可跑**：拿到快照后即使断网也能跑完，结果先进本地 outbox 再重传。

## 为什么 `inputs` 只是摘要

编排器真正消费的输入是 `states`（上游 `confirmed_content`、台账状态都在里面）。
若在快照里再铺一份 `upstream_outputs` 的正文，就会出现「同一份上游两个副本」，
一旦某个环节只更新了一边，下游到底读了哪一份将无法从数据上判断。故 `inputs`
只放**计数量级**的摘要供 UI / 审计看，权威数据仍是 `states`。
"""

import hashlib
import json
import logging
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from .store.common import jsonable, norm_mid, review_findings_rid, review_scope_rid

logger = logging.getLogger(__name__)

# 参与 config_version 指纹的配置文件。三个例外，都是有意的：
# - `agents.yaml` 已降级为「首启种子 + 导出产物」，运行时事实源是 `roles` 表；
#   把文件算进指纹会让一次无关的「导出」改变版本号，而真正的人格改动反而漏算。
#   角色内容改为按库里的正文入指纹（见 build_snapshot）。
# - `providers.yaml` 同理：别名 / 模型清单做成「服务端下发元数据」后，事实源是
#   服务端内存里生效的那一份（随快照下发），不是本机这份文件。
# - 机器级配置（executors.yaml）决定「用哪个 CLI 跑」，不决定「提示词长什么样」，
#   且各节点本就可以不同，不入指纹。
_CONFIG_FILES = ("sdlc.yaml",)


def compute_config_version(config_dir: Path, overrides: Dict[str, Any] = None,
                           custom_stages: List[dict] = None,
                           templates: Dict[str, Any] = None,
                           roles: Dict[str, Any] = None,
                           providers: Dict[str, Any] = None) -> Optional[str]:
    """配置指纹：文件内容 + 角色注册表 + 供应商元数据 + 需求级覆盖 / 自定义阶段 / 模板。

    为什么把 DB 里的覆盖也算进来：模板与覆盖直接决定提示词正文，改一个字段
    就会让同一阶段产出不同结果。只哈希文件会漏掉这一类变化，事后无法解释
    「同配置同输入为什么两次产出不一样」。

    为什么角色要单独算：`roles` 表是运行时事实源，`version` 只回答「改过没」，
    不回答「改成了什么」——同一个 version 在两个环境里可能是两份不同正文
    （有人在直接改库）。故这里哈希**正文**而不是版本号。

    为什么供应商元数据也要算：「`chat` 现在落到哪个模型」由别名映射决定，
    改一次映射就换了一次大脑，产出差异必须能追溯到版本号上。这里哈希的是
    下发给节点的那一份元数据（不含密钥），因此不会因本机密钥轮换而漂移。

    读不到配置文件返回 None——不编造一个「看起来正常」的版本号（穷举不到的
    配置版本比没有版本更糟：它会让审计误以为已核对过）。
    """
    h = hashlib.sha256()
    missing = []
    base = Path(config_dir) if config_dir else Path(__file__).parent.parent / "config"
    for name in _CONFIG_FILES:
        p = base / name
        try:
            h.update(name.encode("utf-8"))
            h.update(p.read_bytes())
        except OSError:
            missing.append(name)
    if missing:
        logger.warning("config_version 计算时缺少配置文件：%s（返回 None）", "、".join(missing))
        return None
    h.update(json.dumps(jsonable(overrides or {}), sort_keys=True, ensure_ascii=False).encode("utf-8"))
    h.update(json.dumps(jsonable(custom_stages or []), sort_keys=True, ensure_ascii=False).encode("utf-8"))
    h.update(json.dumps(jsonable(templates or {}), sort_keys=True, ensure_ascii=False).encode("utf-8"))
    h.update(json.dumps(jsonable(roles or {}), sort_keys=True, ensure_ascii=False).encode("utf-8"))
    h.update(json.dumps(jsonable(providers or {}), sort_keys=True, ensure_ascii=False).encode("utf-8"))
    return h.hexdigest()[:16]


def execution_id_for(task: dict) -> str:
    """本次执行的唯一标识：直接用任务的 `attempt_no`。

    为什么不另生成 uuid：快照可能被重取（断线重试 / Agent 重启），若每次返回不同
    execution_id，「同一份执行」在服务端就会变成两条，事件与结果都对不上。
    `attempt_no` 天然一次运行一个，且已用于 stage_runs 幂等键。
    """
    return str(task.get("attempt_no") or task.get("task_id") or "")


def _strip_binding(rec: dict) -> dict:
    """绑定上行前剥除本机路径（B4：路径不上行）。

    保留字段但清空，而不是删 key：执行链读 `b.get("local_path")` 拿到 None 与
    拿到空串行为一致，但结构完整更利于排障（能看出「服务端不存这个字段」）。
    """
    out = {k: v for k, v in (rec or {}).items() if k != "local_path"}
    return out


def config_snapshot_record(snapshot: dict, stage_catalog: Dict[str, Any],
                           version: str) -> Dict[str, Any]:
    """把一次快照折叠成「配置快照」留档记录（供重放与审计）。

    为什么不存整份快照：快照里含需求正文 / 状态 / 评审结论，会随每次运行变化，
    按 version 存它等于把同一份配置存很多遍。这里只留**决定提示词正文与模型选择**的
    那几样：角色人格、阶段模板、自定义阶段、需求级覆盖、供应商元数据（不含密钥），
    外加 sdlc.yaml 的结构摘要（结构字段由 git 管，摘要只为回答「当时有哪些阶段、
    各自绑了哪些角色」）。
    """
    return {
        "version": version,
        "created_at": datetime.now().isoformat(),
        "stage_catalog": {
            sid: {"kind": (st or {}).get("kind"),
                  "order": (st or {}).get("order"),
                  "roles": (st or {}).get("roles") or []}
            for sid, st in (stage_catalog or {}).items()
        },
        "roles": snapshot.get("roles") or {},
        # 元数据里没有密钥：留档可以给审计看，不必再脱敏一遍
        "providers": snapshot.get("providers") or {},
        "stage_templates": snapshot.get("templates") or {},
        "custom_stages": snapshot.get("custom_stages") or [],
        "overrides": snapshot.get("overrides") or {},
    }


async def build_snapshot(db, task: dict, config_dir: Path = None,
                         providers: Dict[str, Any] = None) -> dict:
    """组装某任务的执行快照（只读，不产生任何副作用）。

    `providers`：服务端当前生效的供应商元数据（`LLMClient.provider_metadata()`）。
    由调用方注入而不是在这里读文件——`providers.yaml` 不是快照构建的职责，
    而且执行期热改后，内存里的那一份才是真事实（见 `reload_providers`）。
    """
    requirement_id = norm_mid(task.get("requirement_id") or "")
    if not requirement_id or requirement_id == "requirements:":
        raise ValueError("任务缺少 requirement_id，无法构建执行快照")

    requirement = await db.get_requirement(requirement_id)
    if requirement is None:
        raise ValueError(f"需求不存在：{requirement_id}")

    bindings = await db.list_codebase_bindings(requirement_id) or []
    overrides = await db.list_stage_overrides(requirement_id) or {}
    custom_stages = await db.list_custom_stages(requirement_id) or []
    templates_raw = await db.list_stage_templates() or []
    templates = {str(t.get("stage_id") or t.get("id") or ""): t for t in templates_raw}

    # 角色注册表随快照下发：节点侧不再读 agents.yaml，也就没有「服务端改了、节点照旧」
    # 这条静默分叉（方案 §2.2-②）。取不到不阻断——退化为 None，节点侧回落到自己那份
    # 种子文件并告警；把「角色表读失败」升级成「整次运行起不来」代价过大。
    roles: Dict[str, Any] = {}
    try:
        from . import role_service
        roles = await role_service.load_registry(db)
    except Exception as e:
        logger.warning("读取角色注册表失败（快照将不携带角色，节点回落本地种子）: %s", e)

    states_map = await db.list_stage_states(requirement_id) or {}
    states: List[dict] = []
    for (stage_id, codebase_id), rec in (states_map or {}).items():
        states.append({"stage_id": stage_id, "codebase_id": codebase_id or "",
                       "state": rec})

    findings = await db.get_review_findings(requirement_id)
    review_findings: Dict[str, Any] = {}
    if findings:
        review_findings[review_findings_rid(requirement_id)] = findings

    # 评审范围按系统各存一份：把「无系统」与每个已绑定系统都取一遍（最多 N+1 次，
    # 候选集有界；漏取会让评审阶段在本地判成「范围未确认」而白跑一次）
    scope: Dict[str, Any] = {}
    for cb in [None] + [str(b.get("id") or "") for b in bindings if b.get("id")]:
        try:
            st = await db.get_review_scope_state(requirement_id, cb or None)
        except Exception as e:  # 单系统读失败不应让整次运行无法开始
            logger.warning("读取评审范围状态失败（requirement=%s, cb=%s）: %s",
                           requirement_id, cb, e)
            continue
        if st:
            scope[review_scope_rid(requirement_id, cb or None)] = st

    confirmed = [s["stage_id"] for s in states
                 if (s.get("state") or {}).get("status") == "confirmed"]
    params = dict(task.get("params") or {})

    # 本次执行所基于的版本号（乐观锁基准）：节点原样回传，控制面据此判断
    # 「这台机器开始跑之后，有没有别人先交了更新的一版」。查不到就是没有版本链
    # （首次运行 / 历史数据），此时不写 key 而不是写 0——0 会让服务端误判「基准是第 0 版」。
    base_revisions: Dict[str, int] = {}
    for s in states:
        try:
            cur = await db.get_current_revision(requirement_id, s["stage_id"], s["codebase_id"])
        except Exception as e:  # 读版本链失败不应让整次运行无法开始
            logger.warning("读取版本基准失败（%s/%s）：%s", requirement_id, s["stage_id"], e)
            continue
        if cur:
            base_revisions[f"{s['stage_id']}|{s['codebase_id']}"] = int(
                cur.get("revision_no") or 0)

    snapshot = {
        "execution_id": execution_id_for(task),
        "task_id": task.get("task_id") or str(task.get("id") or "").split(":", 1)[-1],
        "type": task.get("type") or "stage_run",
        # stage / codebase_id 一起下发：`forge-agent --task <id>` 这类「只有 task_id」
        # 的补跑入口需要它们，否则本地无从知道跑哪个阶段
        "stage": task.get("stage") or "",
        "codebase_id": task.get("codebase_id") or "",
        "requirement_id": requirement_id,
        "snapshot_at": datetime.now().isoformat(),
        "config_version": compute_config_version(
            config_dir or Path(__file__).parent.parent / "config",
            overrides, custom_stages, templates, roles, providers),
        "requirement": requirement,
        # 角色注册表（运行时事实源的那一份）：`{role_id: {label, system_prompt,
        # allowed_tools, version}}`，结构与 `LLMClient.apply_roles()` 一一对应
        "roles": roles,
        # 供应商元数据（别名映射 / 模型清单 / 真实后端地址 / 预算参数），**不含密钥**：
        # 密钥各节点从自己 .env 取（方案 §5.3 起步策略）。空字典按「未下发」处理，
        # 节点回落本地 providers.yaml 并告警——与 roles 同一条纪律。
        "providers": providers or {},
        "bindings": [_strip_binding(b) for b in bindings],
        "states": states,
        # 本次执行所基于的版本号（乐观锁基准，节点回传后由控制面判定并发冲突）
        "base_revisions": base_revisions,
        "overrides": overrides,
        "custom_stages": custom_stages,
        "templates": templates,
        "review": {"findings": review_findings, "scope": scope},
        # 仅供 UI / 审计看：权威输入是 states（见模块 docstring）
        "inputs": {
            "confirmed_stages": confirmed,
            "ledger_present": any(s["stage_id"] == "__ledger__" for s in states),
            "state_count": len(states),
        },
        "params": params,
    }
    # 统一过一遍 jsonable：SurrealDB 的 RecordID / datetime 直接进 HTTP 响应会 500，
    # 而失败点正好落在「拿到快照才能开跑」这一步（整次运行起不来），必须在这里收口
    return jsonable(snapshot)
