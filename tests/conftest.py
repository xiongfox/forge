"""forge 测试基建：内存版存储桩 + 免 LLM 的编排器实例。

为什么不直接 `StageOrchestrator()`：它的 `__init__` 会构造 LLMClient（读 providers.yaml /
探活 LiteLLM 4000）与 ForgeDB（连 SurrealDB 8001）。跨系统契约台账的单元测试只关心
「解析 / 归并 / 门禁 / 传导」逻辑，故用 `__new__` 绕过构造函数，注入内存版
`state` 与 `forge_db`；**配置仍从真实的 config/sdlc.yaml 装载**，保证测的是线上同一份
阶段开关（`require_ledger_confirmed` / `interaction_ledger`）。

内存桩的语义刻意与真实实现对齐：
- `get_state(codebase_id=cb)` 在本系统无独立记录时回落「无系统」共享记录；
- `list_states` 返回 `(stage_id, codebase_id)` 复合键，`codebase_id=""` 表示无系统记录；
- `_persist` 会把 codebase_id 写回记录本体（与真实实现一致，供按系统归类）。
"""

import copy
from pathlib import Path

import pytest

from forge.stage_orchestrator import StageOrchestrator
from forge.stage_config import REFLECTION_STALE_KEY
from forge.stage_store import StageStateStore

REQ = "requirements:utreq"
CB_ORDER = "requirement_codebases:aa"
CB_PAY = "requirement_codebases:bb"

BINDINGS = [
    {"id": CB_ORDER, "name": "订单系统", "git_url": "git@example.com:order.git",
     "branch": "main", "local_path": "/tmp/order", "owner": "张三"},
    {"id": CB_PAY, "name": "支付系统", "git_url": "git@example.com:pay.git",
     "branch": "main", "local_path": "/tmp/pay", "owner": "李四"},
]


class MemoryStore:
    """StageStateStore 的内存替身（只实现台账 / 门禁 / 传导用到的方法）。"""

    def __init__(self):
        self.records = {}          # (stage_id, codebase_id) -> dict
        self.forge_db = None

    # ---- 种子 & 读取 ----
    def put(self, stage_id: str, codebase_id: str, content: str,
            status: str = "draft", **extra) -> dict:
        """直接写入一条阶段状态（测试种子数据用，等价于跑完一次阶段 + 确认/未确认）。"""
        rec = {
            "requirement_id": REQ,
            "stage_id": stage_id,
            "codebase_id": codebase_id or "",
            "status": status,
            "draft_content": content,
            "confirmed_content": content if status == "confirmed" else "",
            "updated_at": "2026-01-01T00:00:00",
        }
        rec.update(extra)
        self.records[(stage_id, codebase_id or "")] = rec
        return rec

    async def get_state(self, requirement_id, stage_id: str, codebase_id: str = None):
        rec = self.records.get((stage_id, codebase_id or ""))
        if rec is None and codebase_id:
            rec = self.records.get((stage_id, ""))
        return copy.deepcopy(rec) if rec else None

    async def list_states(self, requirement_id: str):
        return {k: copy.deepcopy(v) for k, v in self.records.items()}

    async def list_states_for_system(self, requirement_id: str, codebase_id: str = None):
        cb = codebase_id or ""
        out = {}
        for (sid, key_cb), rec in self.records.items():
            if key_cb == cb:
                out[sid] = copy.deepcopy(rec)
            elif cb and key_cb == "":
                out.setdefault(sid, copy.deepcopy(rec))
        return out

    def is_confirmed(self, state) -> bool:
        return bool(state and state.get("status") == "confirmed"
                    and state.get("confirmed_content"))

    async def get_confirmed_input(self, requirement_id, stage_id: str,
                                  codebase_id: str = None) -> str:
        st = await self.get_state(requirement_id, stage_id, codebase_id)
        if not self.is_confirmed(st):
            return ""
        return st.get("confirmed_content") or ""

    async def _persist(self, requirement_id, stage_id: str, state: dict,
                       codebase_id: str = None):
        rec = copy.deepcopy({k: v for k, v in (state or {}).items() if k != "id"})
        rec["codebase_id"] = codebase_id or ""
        self.records[(stage_id, codebase_id or "")] = rec

    # 「反思过期」只有一个写实现：内存替身直接复用 StageStateStore 的方法（它有
    # list_states / _persist，语义一致），避免测试里再写一份会漂移的判定。
    mark_reflection_stale = StageStateStore.mark_reflection_stale
    # 编辑 / 采纳接口的单记录置标入口：同上复用真实实现（纯 dict 操作，替身安全）。
    apply_reflection_stale = StageStateStore.apply_reflection_stale

    async def delete_stage_state_for_stage(self, requirement_id, stage_id: str) -> int:
        """对齐真实 StageStateStore：删除自定义阶段时级联清理其全部系统产出。"""
        keys = [k for k in self.records if k[0] == stage_id]
        for k in keys:
            self.records.pop(k, None)
        return len(keys)

    async def save_draft(self, requirement_id, stage_id: str, content: str,
                         codebase_id: str = None, section_fill_applied=None,
                         fix_mode=None, iteration=None, minor_version=None,
                         reflection=None, facts_stamp=None, **_ignored):
        state = await self.get_state(requirement_id, stage_id, codebase_id) or {}
        state.update({"status": "draft", "draft_content": content})
        # 与真实 StageStateStore.save_draft 对齐：持久化缺章自愈 / 反思闭环相关标记
        if section_fill_applied is not None:
            state["section_fill_applied"] = section_fill_applied
        if fix_mode is not None:
            state["fix_mode"] = fix_mode
        if iteration is not None:
            state["iteration"] = iteration
        if minor_version is not None:
            state["minor_version"] = minor_version
        if reflection is not None:
            state["reflection"] = reflection
        # 引用门禁的「存量豁免」依据就靠这个字段：替身若把它吞掉，跑完整链路再确认的
        # 用例会以为「没注入过」而静默放行，门禁等于没被测到。
        if facts_stamp is not None:
            state["facts_stamp"] = facts_stamp
        await self._persist(requirement_id, stage_id, state, codebase_id)

    async def update_reflection(self, requirement_id, stage_id: str,
                                reflection: dict, codebase_id: str = None):
        """保鲜 / 决策确认后局部重验：原地换反思结论并清过期标记（与真实实现同语义）。"""
        state = await self.get_state(requirement_id, stage_id, codebase_id) or {}
        state["reflection"] = reflection
        state.pop(REFLECTION_STALE_KEY, None)
        await self._persist(requirement_id, stage_id, state, codebase_id)
        return state

    async def confirm(self, requirement_id, stage_id: str, by: str = None,
                      codebase_id: str = None, confirm_exemptions=None):
        state = await self.get_state(requirement_id, stage_id, codebase_id) or {}
        if not state.get("draft_content"):
            raise ValueError(f"阶段 {stage_id} 尚无 draft 产出，无法确认")
        state.update({"status": "confirmed",
                      "confirmed_content": state.get("draft_content"),
                      "confirmed_by": by or "human"})
        # 带责确认豁免留痕（与真实 StageStateStore.confirm 同口径）
        if confirm_exemptions is not None:
            state["confirm_exemptions"] = confirm_exemptions
        else:
            state.pop("confirm_exemptions", None)
        await self._persist(requirement_id, stage_id, state, codebase_id)
        return state

    async def clear_stage_docs(self, requirement_id, except_stage_ids=()):
        """测试桩：删除除 except_stage_ids 外的全部阶段状态记录（与真实实现语义一致：
        删除即回到「未运行」态）。"""
        exc = set(except_stage_ids or ())
        before = len(self.records)
        self.records = {(s, c): r for (s, c), r in self.records.items()
                        if s in exc}
        return before - len(self.records)


class MemoryForgeDB:
    """ForgeDB 的内存替身：绑定 / 需求 / 评审范围确认状态 / 阶段覆盖。

    覆盖层只为「显式声明依赖（needs）」提供最小实现：依赖没有默认值，凡是需要
    串行语义的用例都得自己声明（`await db.save_stage_override(REQ, "plan",
    {"needs": ["research"]})`），所以基类也要能存。
    """

    def __init__(self, bindings=None):
        self.bindings = copy.deepcopy(bindings or BINDINGS)
        self.scope_states = {}
        self.overrides = {}     # (req, stage) -> dict

    async def list_stage_overrides(self, requirement_id):
        return {sid: copy.deepcopy(ov)
                for (rid, sid), ov in self.overrides.items() if rid == requirement_id}

    async def get_stage_override(self, requirement_id, stage_id):
        # 生产 ForgeDB 用记录 id 直查；内存替身按 (需求, 阶段) 键取，语义等价。
        ov = self.overrides.get((requirement_id, stage_id))
        return copy.deepcopy(ov) if ov else None

    async def save_stage_override(self, requirement_id, stage_id, patch):
        key = (requirement_id, stage_id)
        merged = dict(self.overrides.get(key) or {})
        for k, v in patch.items():
            if v is None:
                merged.pop(k, None)
            else:
                merged[k] = v
        merged["requirement_id"] = requirement_id
        merged["stage_id"] = stage_id
        if len(merged) <= 2:
            self.overrides.pop(key, None)
        else:
            self.overrides[key] = merged
        return dict(merged)

    async def delete_stage_override(self, requirement_id, stage_id):
        self.overrides.pop((requirement_id, stage_id), None)

    async def list_codebase_bindings(self, requirement_id):
        return copy.deepcopy(self.bindings)

    async def get_requirement(self, requirement_id):
        return {"id": REQ, "name": "跨系统支付改造"}

    async def get_review_scope_state(self, requirement_id, codebase_id: str = None):
        rec = self.scope_states.get(codebase_id or "")
        return copy.deepcopy(rec) if rec else None

    async def save_review_scope_state(self, requirement_id, data: dict,
                                      codebase_id: str = None):
        self.scope_states[codebase_id or ""] = copy.deepcopy(data)
        return data

    async def delete_review_scope_state(self, requirement_id, codebase_id: str = None):
        self.scope_states.pop(codebase_id or "", None)
        return True


class FakeRolesDB:
    """`roles` / `config_snapshots` 的内存替身（外加引用统计要读的两张表）。

    只实现 `role_service` 消费的方法，语义与 `store/db_roles.py` 对齐（save_role 整体
    覆盖、同 version 快照只认第一次写入），但**不模拟 SurrealQL**——SQL 契约
    （参数绑定 / 注入防护 / 幂等语句）由 `tests/test_db_roles.py` 用查询记录桩单独守护。
    """

    def __init__(self):
        self.roles = {}          # role_id -> dict
        self.snapshots = {}      # version -> dict
        self.templates = []      # list_stage_templates()
        self.custom_stages = []  # list_all_custom_stages()
        self.calls = []          # 写调用留痕，供「端点真的改了库」断言

    # ---- 角色 ----
    async def list_roles(self):
        return [copy.deepcopy(r) for _, r in sorted(self.roles.items())]

    async def get_role(self, role_id):
        r = self.roles.get(str(role_id or "").strip())
        return copy.deepcopy(r) if r else None

    async def save_role(self, role_id, data):
        rid = str(role_id or "").strip()
        rec = {**copy.deepcopy(data), "role_id": rid}
        self.roles[rid] = rec
        self.calls.append(("save_role", rid))
        return copy.deepcopy(rec)

    async def delete_role(self, role_id):
        rid = str(role_id or "").strip()
        if self.roles.pop(rid, None) is None:
            return False
        self.calls.append(("delete_role", rid))
        return True

    async def count_roles(self):
        return len(self.roles)

    # ---- 配置快照 ----
    async def get_config_snapshot(self, version):
        s = self.snapshots.get(str(version or ""))
        return copy.deepcopy(s) if s else None

    async def save_config_snapshot(self, version, data):
        v = str(version or "")
        if not v or v in self.snapshots:
            return False
        self.snapshots[v] = {**copy.deepcopy(data), "version": v}
        return True

    # ---- 引用统计依赖的两张表 ----
    async def list_stage_templates(self):
        return [copy.deepcopy(t) for t in self.templates]

    async def list_all_custom_stages(self):
        return [copy.deepcopy(s) for s in self.custom_stages]


class RolesOnlyLLM:
    """只有角色注册表的 LLM 替身：不发任何请求，但 `_system_prompt` 语义与真实实现一致。

    为什么要给测试编排器装一个 `llm`：`role_ids()` 是「角色写入即合法」的唯一判据，
    取的是 `llm.config` 的键。若测试实例没有 `llm`，任何走角色校验的端点都会
    AttributeError —— 那不是「免 LLM」，而是「少了一个不变式」。
    """

    def __init__(self, config_path):
        import yaml
        self.config_path = str(config_path)
        with open(self.config_path, "r", encoding="utf-8") as f:
            self.config = yaml.safe_load(f) or {}

    def apply_roles(self, roles):
        self.config = dict(roles or {})
        return len(self.config)

    def _system_prompt(self, agent_type: str, override: str = None) -> str:
        if override:
            return override
        return self.config.get(agent_type, {}).get("system_prompt", "")


def make_orchestrator(bindings=None) -> StageOrchestrator:
    """构造「免 LLM 请求 / 免 DB」的编排器（配置来自真实 sdlc.yaml）。"""
    orch = StageOrchestrator.__new__(StageOrchestrator)
    root = Path(__file__).resolve().parents[1]
    orch.sdlc_config_path = root / "config" / "sdlc.yaml"
    orch.agents_config = str(root / "config" / "agents.yaml")
    orch.state = MemoryStore()
    orch.forge_db = MemoryForgeDB(bindings)
    orch.state.forge_db = orch.forge_db
    # 角色来自种子文件、且标记为「非库来源之外」——即不再尝试读库（测试无 DB）
    orch.llm = RolesOnlyLLM(orch.agents_config)
    orch._roles_from_snapshot = True
    orch._load_sdlc()
    return orch


# ---------------------------------------------------------------------------
# 研究产出样本（真实形态：`## 跨代码库数据交互梳理` + 三列表格）
# ---------------------------------------------------------------------------
RESEARCH_ORDER = """# 需求调研报告

## 一、可行性结论

结论：可实现。

## 二、跨代码库数据交互梳理

| 接口 / 事件 | 对端系统 | 契约要点 |
| --- | --- | --- |
| POST /api/pay/deduct | 支付系统 | 字段：orderNo/amount（PayDeductReq）；方向：订单系统 → 支付系统；时机：下单后扣款；幂等：orderNo 唯一键；补偿：超时 3s 重试 + 冲正；证据：order-core/src/main/java/com/x/order/client/PayClient.java:1、pay-api/src/main/java/com/x/pay/dto/PayDeductReq.java:1 |
| topic: order.paid | 支付系统 | 字段：orderNo/tradeNo（OrderPaidMessage）；方向：支付系统 → 订单系统；时机：支付成功后；幂等：按 tradeNo 去重；证据：pay-core/src/main/java/com/x/pay/mq/OrderPaidProducer.java:1、order-core/src/main/java/com/x/order/mq/OrderPaidListener.java:1 |
| POST /api/pay/cancel | 支付系统 | 字段：orderNo（PayCancelReq）；方向：订单系统 → 支付系统；时机：取消订单时；幂等：按 orderNo 幂等；证据：order-core/src/main/java/com/x/order/client/PayClient.java:1、pay-core/src/main/java/com/x/pay/controller/PayCancelController.java:1 |
| POST /api/pay/refund | 支付系统 | 字段：tradeNo/amount（PayRefundReq）；方向：订单系统 → 支付系统；时机：售后退款；幂等：按 tradeNo 幂等；证据：order-core/src/main/java/com/x/order/client/PayClient.java:1 |

## 三、业务影响范围

订单域与支付域联调。
"""

RESEARCH_PAY = """# 需求调研报告

## 一、可行性结论

结论：可实现。

## 二、跨代码库数据交互梳理

| 接口 / 事件 | 对端系统 | 契约要点 |
| --- | --- | --- |
| POST /api/pay/deduct | 订单系统 | 字段：orderNo/amount（PayDeductReq）；方向：订单系统 → 支付系统；时机：下单后扣款；幂等：orderNo 唯一键；补偿：超时 3s 重试 + 冲正；证据：pay-core/src/main/java/com/x/pay/controller/PayDeductController.java:1、pay-api/src/main/java/com/x/pay/dto/PayDeductReq.java:1 |
| topic: order.paid | 订单系统 | 契约不同：支付侧只投递 orderNo、未携带 tradeNo，且仅「最多一次」投递（无重试）；方向：支付系统 → 订单系统；证据：pay-core/src/main/java/com/x/pay/mq/OrderPaidProducer.java:1 |

## 三、业务影响范围

同上。
"""

# 章节契约（section contract）要求 research 必备的三类结构章节补齐尾缀：
# 对照表（capability_gap）/ 业务影响范围（business_impact）。（冲突识别已不再单列章节，
# 统一收口为待确认 / 已确认事项，故从 required_sections 移除，此处尾缀也不再含冲突识别。）
# 用于让「只覆盖交互专章」的调研样例也能通过新增的章节契约门禁（与交互格式门禁并联）。
SECTION_CONTRACT_TAIL = """

## 三、需求功能点 ↔ 参考借鉴实现 对照分析

| 需求功能点 | 参考实现 | 判定 |
| --- | --- | --- |
| 扣款 | YeshangCardPayService.doPre | 直接复用 |

## 四、业务影响范围

影响订单域与支付域联调，涉及跨服务调用。

## 五、冲突识别

需求要求 X，代码实现 Y（闭环结论见已确认事项）。
"""



# ---------------------------------------------------------------------------
# 让「双方代码佐证」在单测里可成立
# ---------------------------------------------------------------------------
# 新口径：跨系统契约只有**双方系统代码都能佐证**才自动确认。夹具里的 `证据：` 路径
# （order-core/... / pay-core/...）此前只是字符串，`evidence_by_system` 找不到真实文件
# 就会判「无代码依据」，所有条目恒为待确认——那样测不到归并与自动闭环。
# 这里在 tmp 下按路径前缀物化两棵最小的仓库树，让「路径真实存在」这个前提成立。
import re as _re
import tempfile as _tempfile


def _materialize_repos() -> dict:
    """按 `order-*` / `pay-*` 前缀把测试里出现的证据路径物化到两棵仓库树。

    扫描范围是整个 tests 目录：各用例自带的 research 文案也要能通过「证据可核实」，
    否则打开校验后会把无关用例一起判成「疑似臆造」（实测：reconcile 用例里的
    `order-core/.../BalanceQueryReq.java`）。归属前缀规则与真实数据的仓库布局一致。
    """
    root = Path(_tempfile.mkdtemp(prefix="forge-ledger-repos-"))
    repos = {"order": root / "order", "pay": root / "pay"}
    for repo in repos.values():
        repo.mkdir(parents=True, exist_ok=True)
    paths = set()
    here = Path(__file__).parent
    for py in here.glob("*.py"):
        try:
            text = py.read_text(encoding="utf-8")
        except Exception:
            continue
        for m in _re.finditer(r"[\w./-]+\.(?:java|py|ts|go)", text):
            paths.add(m.group(0))
    for rel in paths:
        repo = (repos["order"] if rel.startswith("order-")
                else repos["pay"] if rel.startswith("pay-") else None)
        if repo is None:
            continue
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("// fixture\n", encoding="utf-8")
    # 2026-11-24「引用的代码都要验证存在性」：纯类名符号也按文件 stem 核对。合法样本
    # RESEARCH_ORDER 的字段括号里有三个 DTO 类名只以类型说明形态出现、没有带 .java 的
    # 证据路径，上面扫描建不出文件 → 会被新判据当臆造。这里显式补建它们是「真实存在的
    # 测试 DTO」（与臆造回归用例里故意编造的 AfterSaleNotifyReqDto 性质不同，后者绝不
    # 能建文件，否则回归测试失效）。不要改成从括号文本批量扫描——那会把假类名一起建了。
    for name in ("OrderPaidMessage", "PayCancelReq", "PayRefundReq"):
        target = repos["pay"] / f"pay-api/src/main/java/com/x/pay/dto/{name}.java"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("// fixture\n", encoding="utf-8")
    return {k: str(v) for k, v in repos.items()}


_REPOS = _materialize_repos()
BINDINGS[0]["local_path"] = _REPOS["order"]
BINDINGS[1]["local_path"] = _REPOS["pay"]



@pytest.fixture
def orch() -> StageOrchestrator:
    """双系统需求（订单系统 + 支付系统）。"""
    return make_orchestrator()


@pytest.fixture
def single_orch() -> StageOrchestrator:
    """单系统需求（只绑订单系统）——台账全程零感知。"""
    return make_orchestrator(bindings=BINDINGS[:1])


@pytest.fixture
def seeded(orch):
    """两套系统各有一段未确认的 research 产出（准备入账）。"""
    orch.state.put("research", CB_ORDER, RESEARCH_ORDER, status="confirmed")
    orch.state.put("research", CB_PAY, RESEARCH_PAY, status="confirmed")
    return orch


def seed_downstream(orch):
    """给两个系统铺上 research / plan / build 产出，供 stale 传导断言使用。"""
    researches = {CB_ORDER: RESEARCH_ORDER, CB_PAY: RESEARCH_PAY}
    for cb in (CB_ORDER, CB_PAY):
        orch.state.put("research", cb, researches[cb], status="confirmed")
        orch.state.put("plan", cb, f"# 规划（{cb}）", status="confirmed")
        orch.state.put("build", cb, f"# 构建（{cb}）", status="confirmed")


def stale_of(orch, stage_id: str, codebase_id: str) -> bool:
    return bool(orch.state.records.get((stage_id, codebase_id), {}).get("stale"))
