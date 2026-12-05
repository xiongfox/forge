"""需求级管道定制（有效管道解析 / 自定义阶段注册与校验）。

**为什么从 Mixin 里搬出来**：「有效管道」是所有运行链路、门禁、前端编排面板的
**唯一权威口径**，但它此前读 `self.stages` / `self.stage_order` / `self.forge_db`
三处隐式实例属性，且判定结果与 `get_stage()` 的缓存是同一份可变 dict ——
谁在什么时候注册了自定义阶段，只能靠调用顺序保证。现在依赖显式化：

- `config`（`ConfigService`）：catalog 与阶段级策略的唯一来源；
- `db`：覆盖记录 / 自定义阶段定义的读取面；
- `cache`（`ConfigCache`）：实例级自定义阶段索引，与 `ConfigService.get_stage`
  共用同一份 dict（不再各存一份）。

设计要点
--------
1. 「有效管道」= catalog + 需求级覆盖(order/enabled) + 需求级自定义阶段，
   按 (有效 order, catalog 序) 稳定排序。未定制时与 catalog 顺序逐字节一致。
2. 自定义阶段 id **全局唯一**，故可注册进实例级缓存，让同步的
   `ConfigService.get_stage(stage_id)` 直接认识自定义阶段——无需改写 20+ 处调用点。
3. 所有 DB 读取都对存储桩（MemoryForgeDB）兼容：缺少方法时回落空集合。
4. **依赖只由显式 DAG 声明给出**：生效阶段的 `input_doc_types` 一律即时按覆盖记录里的
   `needs` 重算，不落库、不在新建时选择。**没有声明 = 没有上游**（每个阶段是独立节点，
   可以单独运行、单独确认），只有用户在编排面板里连了线才产生依赖。
   顺序（order）只决定「允许把上游指向谁」（顺序即拓扑序）以及列表 / 图的排布，
   本身不暗示任何依赖。`input_doc_types` 是历史字段名：其中存的是「上游阶段 id 列表」，
   产出也按 stage_id 存取，并非文档类型。
"""

from __future__ import annotations

import logging
import re

from typing import Any, Dict, List, Optional, Set, Tuple

from .cli_executors import DEFAULT_SHELL_CLI, SHELL_CLI_IDS as SHELL_CLIS
from .doc_roles import normalize_doc_roles
from .stage_config import FACTS_MODES, LEDGER_MODES, LEDGER_MODE_OFF
from .stage_context import ConfigCache

logger = logging.getLogger(__name__)

# 自定义阶段 id：小写字母开头 + 小写/数字/下划线，长度 2-41
CUSTOM_STAGE_ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,40}$")
# 仅放行 run_stage 真实分派的三种 kind。历史上白名单多了 "shell"，但 run_stage
# 不认识它 → 只发一条 banner 就 return，阶段静默产出空草稿。执行器是
# execution_mode（self/shell）维度，不是独立 kind。
VALID_STAGE_KINDS = ("doc", "multi_doc", "claude_code")
# 内置阶段 id 与虚拟阶段 id 不允许被自定义阶段占用
RESERVED_STAGE_IDS = ("interaction_ledger", "code_facts")
# 阶段人格覆盖文本上限（字符）：persona 直接进 system 消息，与其它提示词共享上下文预算；
# 设上限防止误贴整本书把窗口撑爆（真正的大素材应放阶段 prompt 由预算预检处理）。
PERSONA_OVERRIDE_MAX_CHARS = 20000


def _num(v: Any, default: float) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _validate_required_sections(raw: Any) -> Tuple[bool, str, List[Dict[str, Any]]]:
    """自定义阶段的章节契约声明须满足内置阶段同款纪律。

    内置阶段靠静态不变量测试锁住（id 唯一 / ≤5 项 / guidance 非空 / 正则可编译），
    但自定义阶段定义在 DB、测试根本不遍历。若这里不校验：非法 match 正则会被
    stage_sections 静默放行、缺 guidance 会让确认门禁 409 却给不出补写提示。
    """
    if raw is None:
        return True, "", []
    if not isinstance(raw, list):
        return False, "required_sections 须为列表", []
    if len(raw) > 5:
        return False, "required_sections 最多 5 项（与内置阶段同款纪律）", []
    out: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            return False, f"第 {i + 1} 项章节声明须为对象", []
        sec_id = str(item.get("id") or "").strip()
        if not sec_id:
            return False, f"第 {i + 1} 项章节声明缺少 id", []
        if sec_id in seen:
            return False, f"章节 id '{sec_id}' 重复", []
        seen.add(sec_id)
        if not str(item.get("guidance") or "").strip():
            return False, f"章节 '{sec_id}' 缺少 guidance（缺章时无法提示如何补写）", []
        for key in ("match", "must_contain"):
            expr = item.get(key)
            if expr in (None, ""):
                continue
            try:
                re.compile(str(expr))
            except re.error as e:
                return False, f"章节 '{sec_id}' 的 {key} 不是合法正则：{e}", []
        if "table_required" in item and not isinstance(item["table_required"], bool):
            return False, f"章节 '{sec_id}' 的 table_required 须为布尔值", []
        out.append(dict(item))
    return True, "", out


class PipelineService:
    """有效管道解析、自定义阶段注册与校验。"""

    def __init__(self, config, db=None, cache: Optional[ConfigCache] = None):
        self._config = config
        self._db = db
        self._cache = cache or ConfigCache()

    @property
    def db(self):
        """当前绑定的存储（转发层据此判断是否需要重建服务）。"""
        return self._db

    # ------------------------------------------------------------------
    # 存储读取（对内存桩 / DB 未就绪一律安全回落）
    # ------------------------------------------------------------------
    async def read_overrides(self, requirement_id: str) -> Dict[str, Dict[str, Any]]:
        fn = getattr(getattr(self, "_db", None), "list_stage_overrides", None)
        if not callable(fn):
            return {}
        try:
            return await fn(requirement_id) or {}
        except Exception as e:  # 表不存在 / DB 未就绪不能让管道整体失效
            logger.warning("读取阶段覆盖失败（按未定制处理）req=%s: %s", requirement_id, e)
            return {}

    async def read_custom_stages(self, requirement_id: str) -> List[Dict[str, Any]]:
        fn = getattr(getattr(self, "_db", None), "list_custom_stages", None)
        if not callable(fn):
            return []
        try:
            return list(await fn(requirement_id) or [])
        except Exception as e:
            logger.warning("读取自定义阶段失败（按无自定义处理）req=%s: %s", requirement_id, e)
            return []

    async def read_all_custom_stages(self) -> List[Dict[str, Any]]:
        fn = getattr(getattr(self, "_db", None), "list_all_custom_stages", None)
        if not callable(fn):
            return []
        try:
            return list(await fn() or [])
        except Exception as e:
            logger.warning("全量加载自定义阶段失败: %s", e)
            return []

    # ------------------------------------------------------------------
    # 实例级自定义阶段缓存（供同步 get_stage 使用）
    # ------------------------------------------------------------------
    def custom_index(self) -> Dict[str, Dict[str, Any]]:
        # 实例级缓存（跨 run 复用）：阶段定义在进程生命周期内稳定，清掉只是
        # 「下次重扫一遍」，不影响任何一次运行的结论。
        if self._cache.custom_stages is None:
            self._cache.custom_stages = {}
        return self._cache.custom_stages

    def known_stage_ids(self) -> Set[str]:
        """当前进程认识的全部阶段 id（catalog + 已加载的需求级自定义阶段）。

        供启动期孤儿状态修复做白名单：只传 catalog 的 id 会让自定义阶段的
        历史 stage_states 被判「阶段名非法」而永久跳过修复（门禁 / stale / 进度漏算）。
        """
        return set(self._config.stages) | set(self.custom_index())

    def register_custom_stage(self, defn: Dict[str, Any]) -> None:
        sid = (defn or {}).get("id")
        if sid:
            self.custom_index()[sid] = dict(defn)

    def unregister_custom_stage(self, stage_id: str) -> None:
        self.custom_index().pop(stage_id, None)

    async def refresh_custom_stages(self) -> int:
        """服务启动时全量预热缓存（CRUD 时同步增删，正常运行无需重扫）。"""
        idx = self.custom_index()
        idx.clear()
        for d in await self.read_all_custom_stages():
            self.register_custom_stage(d)
        return len(idx)

    # ------------------------------------------------------------------
    # 唯一权威口径：有效管道
    # ------------------------------------------------------------------
    async def effective_pipeline(self, requirement_id: Optional[str] = None,
                                overrides: Optional[Dict[str, Dict[str, Any]]] = None,
                                custom_stages: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        """返回该需求的生效管道。

        {
          "stages":   {id: def}   # 仅含生效阶段（已剔除停用），按有效顺序排列
          "order":    [id, ...]   # 有效顺序
          "custom":   [id, ...]   # 本需求注入的自定义阶段
          "disabled": [id, ...]   # 被停用的内置阶段
          "overrides": {...}      # 原始覆盖记录（供调用方复用，避免重复读库）
          "derived":  bool       # 依赖是否由编排顺序推导（需求级恒 True）
        }

        requirement_id 为空时返回 catalog 原序（供全局提示词维护等场景，行为不变）。
        需求级调用**始终**按显式 `needs` 重算每个阶段的 input_doc_types：**未声明即无上游**。
        """
        catalog = {sid: dict(d) for sid, d in self._config.stages.items()}
        catalog_order = [s["id"] for s in self._config.stage_order]
        if not requirement_id:
            return {"stages": catalog, "order": list(catalog_order),
                    "custom": [], "disabled": [], "overrides": {}, "derived": False}

        if overrides is None:
            overrides = await self.read_overrides(requirement_id)
        if custom_stages is None:
            custom_stages = await self.read_custom_stages(requirement_id)
        overrides = overrides or {}
        custom_stages = custom_stages or []

        # 顺带预热实例缓存：任何运行链路入口经过 effective_pipeline 后，
        # 同步的 get_stage(自定义id) 即可命中。
        for d in custom_stages:
            self.register_custom_stage(d)

        disabled: Set[str] = set()
        order_override: Dict[str, float] = {}
        # 显式上游声明（DAG）：覆盖记录里的 needs 是「本阶段依赖哪些阶段」。
        # 未声明 = 无上游（独立节点），绝不回落到「顺序全前序」那种隐含依赖。
        needs_decl: Dict[str, List[str]] = {}
        for sid, ov in overrides.items():
            if not isinstance(ov, dict):
                continue
            if ov.get("enabled") is False:
                disabled.add(sid)
            if ov.get("order") is not None:
                order_override[sid] = _num(ov.get("order"), 0.0)
            if isinstance(ov.get("needs"), (list, tuple)):
                needs_decl[sid] = [str(x).strip() for x in ov["needs"] if str(x).strip()]

        stages: Dict[str, Dict[str, Any]] = {
            sid: d for sid, d in catalog.items() if sid not in disabled
        }
        custom_ids: List[str] = []
        reserved = set(catalog) | set(RESERVED_STAGE_IDS)
        for d in custom_stages:
            sid = (d or {}).get("id")
            if not sid or sid in reserved:
                continue
            custom_ids.append(sid)
            if sid in disabled:
                # 自定义阶段的「停用」同样由覆盖记录表达：记录仍在 custom_ids
                # （供配置面板展示），但不进入生效集合 / 顺序。
                continue
            stages[sid] = dict(d)

        custom_rank = {sid: i for i, sid in enumerate(custom_ids)}
        n_catalog = len(catalog_order)
        catalog_rank = {sid: i for i, sid in enumerate(catalog_order)}

        def sort_key(item: Tuple[str, Dict[str, Any]]):
            sid, d = item
            if sid in order_override:
                eff = order_override[sid]
            elif sid in custom_ids:
                eff = _num(d.get("order"), 999.0)
            else:
                eff = _num(d.get("order"), 0.0)
            tie = catalog_rank.get(sid, n_catalog + custom_rank.get(sid, 0))
            return (eff, tie)

        ordered = sorted(stages.items(), key=sort_key)
        order_ids = [sid for sid, _ in ordered]

        # ---- 依赖 = 显式 DAG 声明；未声明即无上游 -----------------------------
        # 单一来源：覆盖记录 `needs`。**没有默认依赖**——初始状态每个阶段都是独立
        # 节点（needs 缺省 = 空），依赖完全由用户在编排面板里连接产生。
        #
        # 只允许把上游指向前面的阶段：**顺序即拓扑序**，DAG 由构造保证无环。
        #
        # 注意：不再读取历史 `parallel` 覆盖。那只是并行组方案的中转字段，保留会让
        # 「升级后依赖突然被悄悄改写」——DAG 口径下只认显式 needs。
        derived: Dict[str, Dict[str, Any]] = {}
        pos = {sid: i for i, sid in enumerate(order_ids)}
        layer_of: Dict[str, int] = {}
        head_of_layer: Dict[int, str] = {}   # 层号 → 该层第一个阶段（同层互为兄弟）
        for i, (sid, d) in enumerate(ordered):
            raw = list(needs_decl.get(sid) or [])
            # 去重 + 只保留「存在于有效管道且排在本阶段之前」的上游：停用 / 删除的
            # 上游不会留下悬空边，指向后序的请求也被静默收敛（顺序仍是拓扑序）。
            ups = [u for u in dict.fromkeys(raw) if u in pos and pos[u] < i]
            # 层号 = 最长路径深度，允许回退：`needs=[]` 的阶段确实可以第一步就跑，
            # 不该为了「列表顺眼」把它的层级硬抬到最后（那会误导依赖语义）。
            layer = 0 if not ups else max(layer_of[u] for u in ups) + 1
            head = head_of_layer.setdefault(layer, sid)
            layer_of[sid] = layer
            nd = dict(d)
            nd["input_doc_types"] = ups
            nd["pipeline_derived"] = True
            # 执行角色：需求级覆盖（阶段模板播种 / 阶段定制写入）> 阶段定义声明。
            # 合并进生效阶段定义，运行侧 resolve_persona / 提示词渲染全部读这一份，
            # 不在 runners / render 各自判一套。空列表 = 未设置，沿用 catalog 默认。
            ov_roles = (overrides.get(sid) or {}).get("roles")
            if isinstance(ov_roles, (list, tuple)):
                roles = [str(r).strip() for r in ov_roles if str(r).strip()]
                if roles:
                    nd["roles"] = roles
            # 子阶段角色绑定（multi_doc）：换人设不换任务——写入 phases[].agent
            # （运行侧 run_agent_stream 的人设），phases[].role 保留为提示词存储键 /
            # {phase.*} 占位符锚点 / 依赖图键，不改动。nd 是 catalog 浅拷贝，phases
            # 列表仍是全局共享引用，必须重建列表和被修改的子阶段 dict，防止污染 catalog。
            ov_phase_roles = (overrides.get(sid) or {}).get("phase_roles")
            if isinstance(ov_phase_roles, dict) and isinstance(nd.get("phases"), list) \
                    and nd["phases"]:
                new_phases: List[Dict[str, Any]] = []
                changed = False
                for ph in nd["phases"]:
                    if not isinstance(ph, dict):
                        new_phases.append(ph)
                        continue
                    key = str(ph.get("role") or "").strip()
                    new_agent = str(ov_phase_roles.get(key) or "").strip() if key else ""
                    if new_agent and new_agent != key:
                        ph = {**ph, "agent": new_agent}
                        changed = True
                    new_phases.append(ph)
                if changed:
                    nd["phases"] = new_phases
            # 契约台账参与模式：需求级覆盖（流程编排面板写入）> 阶段定义声明。
            # 与 provider/model 不同，这里立刻解析成**生效值**回传，因为提示词注入 /
            # 门禁 / stale 传导三处都只读这个字段——三处各判一套必然漂移。
            raw_mode = str((overrides.get(sid) or {}).get("ledger_mode") or "").strip().lower()
            if raw_mode in LEDGER_MODES:
                nd["ledger_mode"] = raw_mode
            nd["ledger_mode"] = self._config.ledger_mode(sid, nd)
            # 代码事实清单参与模式：与上面同一口径。此前只读阶段定义里的 `facts_mode`，
            # 需求级覆盖被丢掉 → 「流程编排里把某阶段设成不参与清单」只关了 UI 上的开关，
            # 提示词照注入、门禁照拦、失效照标脏。
            raw_fm = str((overrides.get(sid) or {}).get("facts_mode") or "").strip().lower()
            if raw_fm in FACTS_MODES:
                nd["facts_mode"] = raw_fm
            nd["facts_mode"] = self._config.facts_mode(sid, nd)
            # layer / parallel / parallel_group 仅供前端画 DAG 与折叠同层泳道，
            # 运行链路只读 input_doc_types，不依赖这三个展示字段。
            nd["layer"] = layer
            nd["parallel"] = bool(ups) and head != sid
            nd["parallel_group"] = head if (bool(ups) and head != sid) else ""
            derived[sid] = nd
        return {
            "stages": derived,
            "order": order_ids,
            "custom": custom_ids,
            "disabled": sorted(disabled),
            "overrides": overrides,
            "derived": True,
        }

    async def effective_stage(self, requirement_id: Optional[str], stage_id: str,
                              pipeline: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """取该需求有效管道下的阶段定义（含按编排顺序推导的依赖）。

        有需求上下文但阶段不在有效管道时，返回一份「依赖为空」的浅定义，
        绝不回落 catalog 里那份兜底依赖（否则改了编排顺序仍会沿旧依赖做闭包）。
        """
        if requirement_id:
            eff = pipeline or await self.effective_pipeline(requirement_id)
            if stage_id in eff["stages"]:
                return eff["stages"][stage_id]
            base: Dict[str, Any] = {}
            try:
                base = dict(self._config.get_stage(stage_id) or {})
            except (KeyError, AttributeError):
                pass
            base["id"] = stage_id
            base["input_doc_types"] = []
            base["pipeline_derived"] = True
            return base
        return self._config.get_stage(stage_id)

    async def effective_stage_order(self, requirement_id: Optional[str] = None,
                                    overrides=None) -> List[Dict[str, Any]]:
        """便捷口：返回有序阶段定义列表，直接替换 `for st in stage_order`。"""
        eff = await self.effective_pipeline(requirement_id, overrides=overrides)
        return [eff["stages"][sid] for sid in eff["order"]]

    async def ledger_active_stage_count(self, requirement_id: str) -> int:
        """生效管道里「实际消费台账」的阶段数（非来源阶段 + ledger_mode != off）。

        主看板系统条上的「跨系统契约」入口胶囊据此显隐：没有阶段消费台账时隐藏。

        来源阶段是台账的**产生者**——它在自己提示词里把「跨代码库交互」写进台账，
        本身不算「消费台账」。与门禁 / 提示词投影同源：只读 effective_pipeline
        写回的生效 ledger_mode，不在 UI 另判一套。
        """
        eff = await self.effective_pipeline(requirement_id)
        source = self._config.ledger_source_stage()
        return sum(
            1 for sid in eff["order"]
            if sid != source
            and (eff["stages"].get(sid) or {}).get("ledger_mode") != LEDGER_MODE_OFF
        )

    # ------------------------------------------------------------------
    # 依赖图（stale 传导改用反向依赖，剔除停用阶段）
    # ------------------------------------------------------------------
    @staticmethod
    def downstream_ids(stages: Dict[str, Dict[str, Any]], order: List[str],
                       stage_id: str) -> List[str]:
        """返回传递依赖于 stage_id 的全部生效阶段，按 order 顺序。

        下游 = 在 input_doc_types 中（直接或经由其它阶段）引用 stage_id 的阶段。
        与旧的「order 索引切片」相比，天然支持自定义顺序 / 停用 / 分支 DAG。
        """
        rev: Dict[str, List[str]] = {}
        for sid in order:
            d = stages.get(sid) or {}
            for up in d.get("input_doc_types") or []:
                rev.setdefault(up, []).append(sid)
        seen: Set[str] = set()
        queue = list(rev.get(stage_id, []))
        while queue:
            cur = queue.pop(0)
            if cur in seen or cur == stage_id:
                continue
            seen.add(cur)
            queue.extend(rev.get(cur, []))
        return [sid for sid in order if sid in seen]

    # ------------------------------------------------------------------
    # 自定义阶段校验（写入前）
    # ------------------------------------------------------------------
    def validate_custom_stage(self, defn: Dict[str, Any], requirement_id: str,
                              all_custom: Optional[List[Dict[str, Any]]] = None,
                              provider_names: Optional[Set[str]] = None
                              ) -> Tuple[bool, str, Dict[str, Any]]:
        """返回 (ok, error, normalized)。normalize 会补齐默认值 / 类型收敛。"""
        d = dict(defn or {})
        sid = str(d.get("id") or "").strip()
        if not CUSTOM_STAGE_ID_RE.match(sid):
            return False, "阶段 id 须为小写字母开头、仅含小写/数字/下划线，长度 2-41", d
        if sid in self._config.stages or sid in RESERVED_STAGE_IDS:
            return False, f"阶段 id '{sid}' 与内置阶段冲突，请换一个", d
        for other in (all_custom or []):
            if other.get("id") == sid and other.get("requirement_id") != requirement_id:
                return False, f"阶段 id '{sid}' 已被其它需求使用（自定义阶段 id 须全局唯一）", d

        kind = str(d.get("kind") or "doc").strip()
        if kind not in VALID_STAGE_KINDS:
            return False, f"执行器 kind 须为 {' / '.join(VALID_STAGE_KINDS)}", d
        d["kind"] = kind
        # multi_doc 必须带子阶段：否则 _run_multi_doc 的 phases 循环零次，不报错却只产出
        # 一份空草稿（自定义阶段历史上缺 phases 字段时的静默失败）。子阶段提示词随定义
        # 内联存储——内置阶段才走 config/stage_content/<id>.<role>.prompt.md 外置文件。
        raw_phases = d.get("phases") or []
        if kind == "multi_doc":
            if not isinstance(raw_phases, list) or not raw_phases:
                return False, "multi_doc 阶段至少需要一个子阶段（phases），否则运行不会产生任何产出", d
            norm_phases: List[Dict[str, Any]] = []
            seen_roles: Set[str] = set()
            for i, ph in enumerate(raw_phases):
                if not isinstance(ph, dict):
                    return False, f"第 {i + 1} 个子阶段格式不正确（须为对象）", d
                role = str(ph.get("role") or "").strip()
                if not CUSTOM_STAGE_ID_RE.match(role):
                    return False, "子阶段 role 须为小写字母开头、仅含小写/数字/下划线，长度 2-41", d
                if role in seen_roles:
                    return False, f"子阶段 role '{role}' 重复", d
                seen_roles.add(role)
                prompt = str(ph.get("prompt") or "")
                if not prompt.strip():
                    return False, f"子阶段「{role}」的提示词不能为空", d
                entry: Dict[str, Any] = {
                    "role": role,
                    "label": str(ph.get("label") or role).strip(),
                    "prompt": prompt,
                }
                # 并行声明：needs 只在显式给出时落库。缺省代表「依赖此前全部子阶段」，
                # 即改造前的串行语义——不给存量定义凭空加字段。
                if "needs" in ph and ph["needs"] is not None:
                    raw_needs = ph["needs"]
                    if not isinstance(raw_needs, (list, tuple)):
                        return False, f"子阶段「{role}」的 needs 须为列表（如 needs: [] 表示无依赖可并行）", d
                    entry["needs"] = [str(x).strip() for x in raw_needs if str(x).strip()]
                norm_phases.append(entry)
            # 依赖图静态校验：只允许指向声明在前面的子阶段（由此 DAG 由构造保证）。
            # 复用运行期同一个校验器，避免「配置能存、跑起来才炸」的两套规则漂移。
            try:
                from .runners.phase_graph import PhaseGraphError, normalize_phases
                normalize_phases(norm_phases)
            except PhaseGraphError as e:
                return False, str(e), d
            d["phases"] = norm_phases
        else:
            d.pop("phases", None)
        mode = str(d.get("execution_mode") or "").strip()
        if kind == "claude_code":
            mode = "shell"          # 执行器型阶段强制外部 CLI
        elif mode not in ("self", "shell"):
            mode = "self"
        d["execution_mode"] = mode
        if mode == "shell":
            _cli = str(d.get("shell_cli") or "").strip().lower()
            d["shell_cli"] = _cli if _cli in SHELL_CLIS else DEFAULT_SHELL_CLI
        else:
            d.pop("shell_cli", None)

        name = str(d.get("name") or "").strip()
        if not name:
            return False, "阶段名称不能为空", d
        d["name"] = name
        d["label"] = str(d.get("label") or name).strip()
        d["id"] = sid
        d["order"] = _num(d.get("order"), 999.0)
        # doc_type 只读派生：产出实际按 stage_id 存取，允许请求体自定义只会让定义
        # 与真实产出键脱钩（共享库复制尤其明显）。
        d["doc_type"] = sid
        d["prompt"] = str(d.get("prompt") or "")
        acc = d.get("acceptance") or []
        if isinstance(acc, str):
            acc = [x.strip() for x in acc.splitlines() if x.strip()]
        d["acceptance"] = [str(x) for x in acc]
        if not d["acceptance"]:
            return False, "验收标准至少填写一条", d
        # 依赖不写入定义：由 effective_pipeline 按编排顺序即时推导。旧记录 / 旧客户端
        # 带来的 input_doc_types 一律忽略，落库保持空数组，避免顺序改了依赖却没跟上。
        d["input_doc_types"] = []
        ok_secs, err_secs, secs = _validate_required_sections(d.get("required_sections"))
        if not ok_secs:
            return False, err_secs, d
        d["required_sections"] = secs
        # doc 阶段落库即写入合法角色：UI 已下线 roles 输入，旧逻辑把缺失角色存成 []
        # 再让运行期兜底；现在写入侧就用与运行侧同一个判据源收敛，数据落库即合法。
        # multi_doc（角色来自 phases[].role）/ claude_code（shell，不读 roles）不受影响。
        if kind == "doc":
            d["roles"] = normalize_doc_roles(d)
            # 阶段人格覆盖：仅 doc 有效；空串视为未设置，去掉首尾空白但保留内部换行。
            persona = d.get("persona_override")
            if isinstance(persona, str) and persona.strip():
                persona = persona.strip()
                if len(persona) > PERSONA_OVERRIDE_MAX_CHARS:
                    return False, (f"阶段人格过长（{len(persona)} 字符），"
                                   f"上限 {PERSONA_OVERRIDE_MAX_CHARS}"), d
                d["persona_override"] = persona
            else:
                d.pop("persona_override", None)
        else:
            d["roles"] = d.get("roles") or []
            d.pop("persona_override", None)  # multi_doc / shell 不消费人格覆盖
        d["skills"] = d.get("skills") or []
        d["provider"] = str(d.get("provider") or "").strip()
        d["model"] = str(d.get("model") or "").strip()
        # 验收方案（执行器 / 供应商 / 模型）：与执行方案解耦。未声明时不写字段，
        # 让解析器逐字段向外回落（全局策略 → 跟随执行方案），与内置阶段口径一致。
        al = d.get("acceptance_llm")
        if al is None:
            d.pop("acceptance_llm", None)
        else:
            if not isinstance(al, dict):
                return False, "acceptance_llm 须为对象（execution_mode / shell_cli / provider / model）", d
            al_mode = str(al.get("execution_mode") or "").strip().lower()
            if al_mode and al_mode not in ("self", "shell"):
                return False, "acceptance_llm.execution_mode 只能是 self 或 shell", d
            norm_al = {
                "execution_mode": al_mode,
                "shell_cli": str(al.get("shell_cli") or "").strip(),
                "provider": str(al.get("provider") or "").strip(),
                "model": str(al.get("model") or "").strip(),
            }
            if not norm_al["execution_mode"] and not norm_al["provider"] and not norm_al["model"]:
                # 只写了 shell_cli 之类无效组合：视为未声明，不落库无意义字段
                d.pop("acceptance_llm", None)
            else:
                if norm_al["execution_mode"] != "shell":
                    norm_al["shell_cli"] = ""
                d["acceptance_llm"] = norm_al
        # 阶段级引擎策略：与 stage_catalog 对齐。未声明时不写字段，让
        # ledger_require_confirmed / reflection_policy 走各自的全局默认口径。
        d["accept_role"] = str(d.get("accept_role") or "").strip() or None
        rp = d.get("reflection_policy")
        if rp is not None:
            if not isinstance(rp, dict):
                return False, "reflection_policy 须为对象（auto_fix / max_auto_fix / gate_on_confirm）", d
            d["reflection_policy"] = {
                k: v for k, v in rp.items()
                if k in ("auto_fix", "max_auto_fix", "gate_on_confirm")
            }
        else:
            d.pop("reflection_policy", None)
        if d.get("require_ledger_confirmed") is None:
            d.pop("require_ledger_confirmed", None)
        else:
            d["require_ledger_confirmed"] = bool(d["require_ledger_confirmed"])
        # 契约台账参与模式（off / consume / require）：不写 = 走全局默认口径。
        # 非法值直接拒绝——静默回落会让「我明明关了，为什么还在注入契约」无法排查。
        raw_lm = str(d.get("ledger_mode") or "").strip().lower()
        if raw_lm:
            if raw_lm not in LEDGER_MODES:
                return False, "ledger_mode 只能是 off / consume / require（不写=按全局默认）", d
            d["ledger_mode"] = raw_lm
        else:
            d.pop("ledger_mode", None)
        # 代码事实清单参与模式（off / consume / strict）：与 ledger_mode 同律。
        # 少了这段校验，自定义阶段的 facts_mode 会被原样写进定义：存成 "always" 时
        # 解析器只当没写过，用户看到的就是「配了不注入，结果照注入」。
        raw_fm = str(d.get("facts_mode") or "").strip().lower()
        if raw_fm:
            if raw_fm not in FACTS_MODES:
                return False, "facts_mode 只能是 off / consume / strict（不写=按全局默认）", d
            d["facts_mode"] = raw_fm
        else:
            d.pop("facts_mode", None)
        # 共享范围三态：requirement（默认，仅本需求）/ private（创建人自己的所有需求）/
        # public（所有人）。`shared` 是派生兼容字段，恒等于 scope == "public"——
        # 旧记录只有 bool，按 true→public / false→requirement 归一化，不凭空扩大可见范围。
        raw_scope = str(d.get("shared_scope") or "").strip()
        if raw_scope not in ("requirement", "private", "public"):
            raw_scope = "public" if bool(d.get("shared", False)) else "requirement"
        d["shared_scope"] = raw_scope
        d["shared"] = raw_scope == "public"
        d["created_by"] = str(d.get("created_by") or "").strip()
        d["confirm_without_run"] = bool(d.get("confirm_without_run", False))
        if provider_names is not None and d["provider"] and d["provider"] not in provider_names:
            return False, f"供应商 '{d['provider']}' 不在 providers.yaml 注册表中", d
        return True, "", d

    def validate_dependency_graph(self, stages: Dict[str, Dict[str, Any]]
                                  ) -> Tuple[bool, str]:
        """输入依赖图须无环（保存自定义阶段 / 调整顺序时调用）。"""
        color: Dict[str, int] = {}

        def visit(sid: str) -> bool:
            if color.get(sid) == 1:
                return True
            if color.get(sid) == 2:
                return False
            color[sid] = 1
            for up in (stages.get(sid) or {}).get("input_doc_types") or []:
                if up in stages and visit(up):
                    return True
            color[sid] = 2
            return False

        for sid in stages:
            if visit(sid):
                return False, "阶段依赖存在环（input_doc_types 形成循环），请调整"
        return True, ""

    def pipeline_health(self, eff: Dict[str, Any],
                        overrides: Optional[Dict[str, Dict[str, Any]]] = None
                        ) -> Dict[str, Any]:
        """只读检查有效管道的配置健康度（不改编排、不写库、不拦门禁）。

        返回 `{"ok": bool, "issues": [{"code", "message", ...}]}`。判据分两类：

        - 结构：生效阶段为空；有效依赖图成环（防御性，正常编排不可能构造出）。
        - 声明：`needs` 自指 / 指向已停用或已删除阶段 / 指向后序阶段，以及自定义
          multi_doc 子阶段 DAG 非法。这些声明会被 `effective_pipeline` 静默收敛
          （保证运行不卡死），但用户看到的是「连了线却没生效」——工作台必须点出来，
          否则编排 UI 与实际执行语义对不上。

        从有效管道 + 原始覆盖记录即可判定，绝不重新读库。
        """
        issues: List[Dict[str, Any]] = []
        stages: Dict[str, Dict[str, Any]] = eff.get("stages") or {}
        order: List[str] = list(eff.get("order") or [])
        pos = {sid: i for i, sid in enumerate(order)}

        def label(sid: str) -> str:
            d = stages.get(sid) or {}
            return str(d.get("label") or d.get("name") or sid)

        def add(code: str, message: str, **extra: Any) -> None:
            item: Dict[str, Any] = {"code": code, "message": message}
            item.update(extra)
            issues.append(item)

        if not order:
            add("empty_pipeline", "没有配置任何可运行阶段，请在流程编排里启用阶段或新建自定义阶段。")
            return {"ok": False, "issues": issues}

        graph_ok, graph_err = self.validate_dependency_graph(stages)
        if not graph_ok:
            add("cycle", graph_err or "阶段依赖存在环，请调整连线。")

        for sid in order:
            ov = (overrides or {}).get(sid)
            if not isinstance(ov, dict) or "needs" not in ov:
                continue
            raw = ov.get("needs")
            if raw is None:
                continue
            if not isinstance(raw, (list, tuple)):
                add("invalid_needs", f"阶段「{label(sid)}」的上游配置格式不正确（须为列表）。", stage=sid)
                continue
            for up in dict.fromkeys(str(x).strip() for x in raw if str(x).strip()):
                if up == sid:
                    add("self_dependency", f"阶段「{label(sid)}」把自身配成了上游，该依赖已被忽略。",
                        stage=sid, upstream=up)
                elif up not in pos:
                    add("unknown_upstream",
                        f"阶段「{label(sid)}」的上游「{up}」不在生效流程中（已停用 / 已删除 / 不存在），该依赖已被忽略。",
                        stage=sid, upstream=up)
                elif pos[up] >= pos[sid]:
                    add("upstream_not_before",
                        f"阶段「{label(sid)}」的上游「{label(up)}」排在它之后，该依赖已被忽略（流程顺序即拓扑序）。",
                        stage=sid, upstream=up)

        # 写入时已校验子阶段 DAG，但历史 / 外部导入的定义可能绕过写入口。
        for sid in eff.get("custom") or []:
            d = stages.get(sid)
            if not d or d.get("kind") != "multi_doc":
                continue
            try:
                from .runners.phase_graph import PhaseGraphError, normalize_phases
                normalize_phases(d.get("phases") or [])
            except PhaseGraphError as e:
                add("invalid_phases", f"自定义阶段「{label(sid)}」的子阶段依赖非法：{e}", stage=sid)

        return {"ok": not issues, "issues": issues}
