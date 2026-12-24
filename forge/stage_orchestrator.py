"""
forge · 阶段编排器（Stage Orchestrator）—— 协调器 / 门面

「按阶段」的 AI Native SDLC 管道：Research → Plan → Design → Build → Review → Test。
每个阶段：校验上游已确认 → 加载已确认上游为输入 → 按 roles 依次调 LLM 流式产出 → 存为 draft；
人工在 UI 确认后，draft 固化为 confirmed，并解锁下游阶段。

本文件只保留「协调」职责：
  - `StageOrchestrator.__init__`：装配共享资源（llm / forge_db / state / sdlc 配置）；
  - `run_stage`：阶段运行主入口，只保留四段骨架——
      ① 门禁链（stage_gates.GATE_CHAIN 有序判定对象，按 pipeline/prerun/exec 分段）
      ② 执行（按 kind 派发给各 runner）
      ③ 落库前处理（`_apply_post_run_transforms` 显式改写链）
      ④ 收尾（`_finalize_stage_draft` 落库 + 反思自动修复；token 统计与 ctx 解绑留在本层）
其余关注点（配置/确认门/提示词/内容/仓库扫描/research 判定/待确认/review/运行引擎/台账/编排）
已拆到独立模块，由本类多重继承组合——所有 `self.` 语义保持不变，对外公开 API 完全兼容：

- 顶层 Mixin：`stage_config` / `stage_gate` / `stage_prompts` / `stage_content` /
  `stage_repo` / `stage_research` / `stage_review` / `stage_reflection` / `stage_pipeline`；
- 子包组合根：`pending`（待确认）、`runners`（运行引擎）、`ledger`（契约台账）、
  `facts`（代码事实清单）；
- 状态容器：`StageContextMixin`（`self.ctx`，运行态 / 配置缓存 / 写锁的唯一归口）。

无状态纯文本处理在 `pending_text`（存储层与 API 层可直接调用，避免反向依赖业务 Mixin）。
旧路径 `stage_pending` / `stage_runners` / `stage_ledger` 仅为兼容 shim，内部代码禁止再引用
（由 `tests/test_architecture.py` 守护）。
"""

import asyncio
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Any, AsyncIterator, List, Optional

from .llm_client import LLMClient
from .stage_store import StageStateStore, ForgeDB
from .stage_constants import _acc_usage
from .stage_config import StageConfigMixin, RESEARCH_STAGE_ID, BUILD_STAGE_ID, ITERATION_KEY, REFLECTION_STALLED_KEY, SECTION_FILL_KEY, GATE_FEEDBACK_KEY
from .stage_gate import StageGateMixin, UpstreamPendingError
from .stage_prompts import StagePromptsMixin
from .stage_content import StageContentMixin
from .stage_repo import StageRepoMixin
from .stage_research import StageResearchMixin
from .pending import StagePendingMixin
from .stage_sections import validate_required_sections, extract_section_block
from .stage_review import StageReviewMixin
from .runners import StageRunnersMixin, format_test_evidence
from .runners.runners_verify import defer_objective_verify_to_phase
from .stage_reflection import StageReflectionMixin
from .ledger import StageLedgerMixin
from .facts import CodeFactsMixin
from .stage_pipeline import StagePipelineMixin
from .stage_context import StageContextMixin
from .stage_gates import (
    GateContext, run_checkpoint,
    CHECKPOINT_PIPELINE, CHECKPOINT_PRERUN, CHECKPOINT_EXEC,
)
from .repo_state import unreliable_bindings
from .ledger.evidence import evidence_line, locate_ref_lines, ref_snippet

logger = logging.getLogger(__name__)

# 供内部 / 其它模块按原路径引用的阶段 id 常量（亦可从 stage_config 直接导入）。
__all__ = ["StageOrchestrator", "UpstreamPendingError", "RESEARCH_STAGE_ID", "BUILD_STAGE_ID"]


@dataclass
class FinalizeContext:
    """收尾段（草稿落库 + 落库后处理 + 反思自动修复）的输入快照。

    审查清单第 3 条：把 `run_stage` 的「收尾」拆成独立方法。18 个输入一次性取齐，
    避免逐个透传把方法签名变成噪声；只读快照——section_fill 合并后的正文是方法内
    局部变量，不回写主流程（原实现也不回写）。
    """

    full: str
    requirement_id: str
    stage_id: str
    codebase_id: Optional[str]
    stage: Dict[str, Any]
    fix_mode: Optional[str]
    reflection: Optional[Dict[str, Any]]
    section_fill_original: Optional[str]
    section_fill_missing: List[Dict[str, Any]]
    fatal_error: Optional[str]
    degraded_reason: Optional[str]
    failure_notice_sent: bool
    auto_fix_depth: int
    provider: Optional[str]
    model: Optional[str]
    mode: Optional[str]
    shell_cli: Optional[str]


# 门禁意见里的一处待修项：`「交互名」→ 路径`（可带尾部括号说明）。
# 与前端 `GateFixDialog.parseGateIssue` 同一句式（后端生成、前端解析），
# 任一侧改了句式，这一侧只会退化成「不拆条」，不会报错。
_FEEDBACK_ITEM_RE = re.compile(
    r"「([^」]{1,120})」\s*(?:→|->)\s*([^\s，,；;。、（）()]+)"
    # 尾部括号说明允许嵌套一层：门禁会写「（行 1 附近无引用符号（X））」，
    # 只认到第一个右括号会截成半个括号，注入里看着像排版错误。
    r"(?:\s*[（(]((?:[^（()）]|[（(][^）)]*[）)]){1,80})[）)])?")
# 路径尾部的行号 / 符号注记：`a/B.java:14`、`a/B.java:1`，匹配定位表时要去掉。
_PATH_LINE_TAIL_RE = re.compile(r":\d{1,6}(?:\([^)]*\))?$")


def _feedback_checklist(issues: List[str],
                        located: Optional[List[Dict[str, Any]]] = None
                        ) -> List[Dict[str, Any]]:
    """把驳回意见拆成「逐项待修清单」。

    一条 issue 常把「判定规则 + 若干问题 + 证据行」揉成一整段，模型读到的是「1. 一大段」，
    很自然只处理其中第一处；门禁下一轮仍报同类问题，用户看到的就是「重跑只带上了第一条」。
    这里按同一句式把每处问题抽成一项（去重），并挂上系统已定位到的证据行，让「所有反馈」
    成为可枚举、可勾选的清单。
    """
    if not issues:
        return []
    # 证据索引：规范化路径 → 证据串（同一文件多符号时取第一条，够模型照抄）
    ev_by_path: Dict[str, str] = {}
    for item in (located or []):
        f = str(item.get("file") or "")
        refs = item.get("refs") or []
        if not f or not refs:
            continue
        r = refs[0]
        ev_by_path[f] = evidence_line(f, r.get("symbol"), r.get("line"))
        ev_by_path[Path(f).name] = ev_by_path[f]

    out: List[Dict[str, Any]] = []
    seen = set()
    for s in issues:
        for m in _FEEDBACK_ITEM_RE.finditer(s or ""):
            iface, raw_path, note = m.group(1).strip(), m.group(2).strip(), (m.group(3) or "").strip()
            key = (iface, _PATH_LINE_TAIL_RE.sub("", raw_path))
            if key in seen:
                continue
            seen.add(key)
            path = key[1]
            ev = (ev_by_path.get(path) or ev_by_path.get(Path(path).name)
                  or next((v for k, v in ev_by_path.items() if path.endswith(k)), ""))
            out.append({"iface": iface, "path": path, "note": note, "evidence": ev})
    return out


class StageOrchestrator(
    StageConfigMixin,
    StageGateMixin,
    StagePromptsMixin,
    StageContentMixin,
    StageRepoMixin,
    StageResearchMixin,
    StagePendingMixin,
    StageReviewMixin,
    StageRunnersMixin,
    StageReflectionMixin,
    StageLedgerMixin,
    CodeFactsMixin,
    StagePipelineMixin,
    # 放最后（最低优先级）：只为提供 `self.ctx`，不覆盖任何既有方法。
    StageContextMixin,
):
    """多阶段 SDLC 编排器（协调 / 门面）。

    组合各关注点 Mixin；共享资源在 __init__ 装配，所有子方法经 self 互调，
    对外暴露的公开 API 与拆分前完全一致（server.py 无需改动调用点）。
    """

    def __init__(self, agents_config: str = None, sdlc_config: str = None,
                 state_store: StageStateStore = None, provider: str = None,
                 forge_db=None, roles: Dict[str, dict] = None,
                 providers: Dict[str, Any] = None):
        """装配编排器。

        forge_db：数据访问入口，缺省 `ForgeDB()`（连 SurrealDB，单进程形态）。
        控制面/执行面分离后，本地 ForgeAgent 注入 `RemoteForgeDB`（读执行快照、
        写内存缓冲），执行链（runners / build_sandbox / ledger / repo_state）
        因此**一行都不用改**——所有存储访问本来就经 `self.forge_db` / `self.state`。

        roles：角色注册表。**传了就冻结**——执行节点从快照拿到这一份，全程不再读库
        （与 `RemoteForgeDB` 的「一次快照、断网可跑」同一条纪律）。传 None 表示本进程
        是控制面，由 `sync_roles()` 从 `roles` 表装载。

        providers：供应商元数据（别名 / 模型清单 / 真实后端地址，不含密钥）。
        传了就覆盖本地 `providers.yaml` 的对应字段，**密钥与网关地址仍用本机**——
        `chat` 落到哪个模型必须两边一致，否则界面写一个、实际跑另一个。
        """
        self.sdlc_config_path = Path(
            sdlc_config or (Path(__file__).parent.parent / "config" / "sdlc.yaml")
        )
        self.agents_config = agents_config or str(
            Path(__file__).parent.parent / "config" / "agents.yaml"
        )
        # LLM 调用层：OpenAI 兼容多供应商（providers.yaml）+ 角色注册表（roles 表 / 快照）
        self.llm = LLMClient(self.agents_config, provider=provider)
        # 供应商元数据在角色之前装载：角色只决定「用哪家的人设」，元数据决定
        # 「这家叫什么、模型清单有哪些」——顺序反了会让 provider 校验先撞上旧清单。
        if providers:
            self.llm.apply_provider_metadata(providers)
            # 任务显式选了供应商时别被「服务端默认」冲掉；但该供应商必须真实存在，
            # 否则就留一个指向不存在条目的 default，炸在第一次调用那里（离原因很远）。
            if provider and provider in self.llm.providers:
                self.llm.default_provider = provider
            elif provider:
                logger.warning("任务指定的供应商 %s 不在下发清单里，改用默认 %s",
                               provider, self.llm.default_provider)
        # 角色来源：True = 来自快照（执行节点），之后一切 sync 都是空操作；
        # False = 控制面，由 sync_roles() 从 `roles` 表装载（启动一次 + 每次写库后）。
        # 注意别把「已同步过」也塞进这个标志：那样管理员改完人格再同步就永远不生效。
        self._roles_from_snapshot = roles is not None
        if roles is not None:
            self.llm.apply_roles(roles)
        self.default_provider = self.llm.default_provider
        forge_db = forge_db if forge_db is not None else ForgeDB()
        self.forge_db = forge_db
        self.state = state_store or StageStateStore(forge_db=forge_db)

        # 状态容器（运行态 / 配置缓存 / 写锁）：新实例从干净状态起步。
        # 此前这些状态散落在各 Mixin 里靠 getattr 懒初始化，见 stage_context.py。
        self.ctx.clear()

        self._load_sdlc()

    # ============ 角色注册表 ============
    async def sync_roles(self, *, seed: bool = False) -> int:
        """把 `roles` 表装载进 `self.llm`（控制面唯一入口）。

        seed=True 时先按需播种（表为空才从 agents.yaml 导入），供启动生命周期调用。
        快照注入的实例（节点侧）直接返回，**永不读库**——节点没有 DB 凭据（B3）。

        读库失败不抛：保持当前内存里的那一份（构造时来自种子文件），并告警。原因是
        角色装载失败 ≠ 本次运行不该开始——所有环节都会因为 DB 不可用而降级，
        在「角色」这一处单独炸掉只会让报错点离现场更远。
        """
        if self._roles_from_snapshot:
            return len(self.llm.config)
        from . import role_service
        try:
            if seed:
                await role_service.seed_if_empty(self.forge_db)
            registry = await role_service.load_registry(self.forge_db)
        except Exception as e:
            logger.warning("角色注册表装载失败（沿用当前内存副本）: %s", e)
            return len(self.llm.config)
        if not registry:
            # 空注册表会把所有角色变空人格，比沿用种子文件更糟：宁可不换
            logger.warning("roles 表为空（未播种？），沿用种子文件的角色定义")
            return len(self.llm.config)
        return self.llm.apply_roles(registry)

    def role_ids(self) -> set:
        """当前生效的角色 id 集合（写入即合法的校验口径，与运行时同源）。"""
        return {str(k) for k in (self.llm.config or {})}

    # ============ 阶段执行主入口 ============
    async def _untrusted_bindings(self, requirement_id: str,
                                  codebase_id: str = None) -> List[Dict[str, Any]]:
        """本次运行涉及的绑定里，会让代码核验失真的库。

        判据与台账 verdict 完全同源（`repo_state.unreliable_bindings`）：分支不一致 /
        绑定分支不存在 / HEAD 游离。这三种的共同点是「代码读得到、但读的不是该读的那份」，
        不报错、没痕迹，结论看起来跟真的一样，是最贵的一类失真。

        codebase_id 指定时只看该系统的绑定；未指定（跨库运行）时看全部。
        读不到绑定（无绑定 / DB 不可达）返回空——没有绑定就谈不上「读错分支」。
        """
        try:
            binds = await self.forge_db.list_codebase_bindings(requirement_id) or []
        except Exception as e:
            logger.warning(f"读取代码库绑定失败（跳过代码可信门禁）: {e}")
            return []
        if codebase_id:
            binds = [b for b in binds if (b.get("id") or "") == codebase_id]
        return unreliable_bindings(binds)

    def _objective_verifications_for_reflection(self, codebase_id: str = None) -> List[Dict[str, Any]]:
        """把构建 / 测试等客观验证的结果整理为反思可用的「硬证据」列表。

        返回形如 [{"label": "本地构建/编译（repo）", "passed": bool, "command": str,
        "detail": str}]；跳过项（skipped）不计入。供 _reflect_on_acceptance 作为事实证据注入提示词，
        使反思无法对「编译不通过 / 测试不通过」之类的事实视而不见。

        codebase_id: 选中单一「系统」时传入，仅取该系统槽位的验证结果（C2 按系统隔离）。
        """
        outs: List[Dict[str, Any]] = []
        cb_key = codebase_id or ""
        run = self.ctx.run
        for bc, kind_label in (
            (run.build_check.get(cb_key, None), "本地构建/编译"),
            (run.test_check.get(cb_key, None), "自动化测试"),
        ):
            if not bc or not bc.get("checked"):
                continue
            for r in bc.get("per_repo", []):
                # skipped（无可探测命令）/ inconclusive（验不了：缺依赖或缺工具）都不是
                # 通过/未通过的结论，不进反思客观证据——否则评审员会把「验不了」当未通过
                # 强制判 met=false（红线 6；与前端 StageCard 的过滤口径一致）。
                if r.get("skipped") or r.get("inconclusive"):
                    continue
                detail = (r.get("output_tail") or r.get("error") or "")[:1500]
                outs.append({
                    "label": f"{kind_label}（{r.get('repo')}）",
                    "passed": bool(r.get("passed")),
                    "command": r.get("command"),
                    "detail": detail,
                })
        return outs

    # ============ F7 分级自动修复决策（G1）============
    # 反思未达标项按 source 标签归类：三类「格式类」可由确定性检查覆盖，可安全自动修复；
    # 其余（llm / met）属实质质量判定，禁止自动修复（应交人工按钮 F2）。
    _FORMAT_SOURCES = ("section_contract", "interaction_gate", "objective")

    def _auto_fix_decision(self, stage_id: str, reflection: Dict[str, Any],
                          stalled: bool, auto_fix_depth: int) -> tuple:
        """F7：判断本轮产出后是否应自动发起一次修复性重跑。

        返回 (should: bool, reason: str)。触发须同时满足：
        - reflection_policy.auto_fix != off；
        - 本次自动修复深度（auto_fix_depth+1）未超过 max_auto_fix 上限；
        - 存在未达标项；
        - 未陷入停滞（连续两轮 unmet 不降 → 停下交人工，避免空转烧 token）；
        - 全部未达标项均为「格式类」（source ∈ _FORMAT_SOURCES）。

        source 标签由后端确定性归类（_classify_reflection_sources）兜底，不依赖 LLM 运气。
        """
        policy = self.reflection_policy(stage_id)
        if policy.get("auto_fix") == "off":
            return False, "策略关闭(auto_fix=off)"
        max_auto = int(policy.get("max_auto_fix") or 0)
        next_depth = auto_fix_depth + 1
        if next_depth > max_auto:
            return False, f"已达自动修复上限(max_auto_fix={max_auto})"
        if not reflection:
            return False, "无反思结论"
        unmet = [i for i in (reflection.get("items") or []) if not i.get("met")]
        if not unmet:
            return False, "无未达标项"
        if stalled:
            return False, "已停滞(连续两轮未收敛)"
        if not all((i.get("source") in self._FORMAT_SOURCES) for i in unmet):
            return False, "存在质量类未达标项(需人工修复)"
        return True, f"检测到 {len(unmet)} 条格式类验收缺陷"

    # ============ 缺章自愈环（第三批）辅助 ============
    def _build_section_fill_block(self, missing: List[Dict[str, Any]], prev_draft: str,
                                 max_prev: int = 8000) -> str:
        """构造「缺章自愈」提示词块：列出缺失章节（纯 kind=missing）+ 上一轮产出。

        约束模型**仅补写缺失章节、不得改动其余内容**（结构性保障由 _merge_fill 兜底：
        落库时只从补写产出中抽取缺失章节区块、锚定回原文，模型即使改写其它部分也不入库）。
        prev_draft 无内容时退化为空串（不注入反馈）。
        """
        if not missing:
            return ""
        lines = [
            "# 章节契约自动补写（本次为章节补全任务）",
            "以下必备章节在既有产出中**完全缺失**（标题都不存在）。请基于下方既有产出，",
            "**仅补写这些缺失章节**；**不得改动、删除或重写其余任何已有章节与内容**：",
        ]
        for i, m in enumerate(missing, 1):
            lines.append(f"{i}. 缺失章节【{m.get('id')}】—— {m.get('guidance', '')}")
        lines.append("")
        prev = (prev_draft or "").strip()
        if prev:
            if len(prev) > max_prev:
                prev = prev[:max_prev] + "\n…(已截断)"
            lines.append("# 既有产出（请仅在其后追加缺失章节，勿改动以下正文）")
            lines.append("<PREVIOUS_OUTPUT>")
            lines.append(prev)
            lines.append("</PREVIOUS_OUTPUT>")
        return "\n".join(lines)

    def _merge_fill(self, original: str, filled: str, missing_defs: List[Dict[str, Any]]) -> str:
        """按锚点合并：从「补写产出」filled 中仅抽取缺失章节区块，锚定回 original 末尾。

        结构性保证「不得改动其余内容」——无论模型是否在 filled 里重写了其它章节，
        最终入库内容 = 原文 + 仅缺失章节。任一缺失章节在 filled 中未产出则跳过（不强行插入空块）。
        original / filled 为空时退化返回 original。
        """
        if not original:
            return filled or ""
        if not filled or not missing_defs:
            return original  # 补写无产出 → 合并无变化
        extracted: List[str] = []
        for sec in missing_defs:
            m = extract_section_block(filled, sec.get("match") or sec.get("id") or "")
            if m:
                extracted.append(m.strip())
        if not extracted:
            return original  # 补写未产出任何缺章 → 不改动原文
        return original.rstrip() + "\n\n" + "\n\n".join(extracted)

    # ============ 落库前正文改写链（显式处理链 + 可审计） ============
    async def _apply_post_run_transforms(
            self, full: str, stage: Dict[str, Any], requirement_id: str,
            stage_id: str, codebase_id: Optional[str],
            stage_provider: str, stage_model: str) -> tuple:
        """把「流式所见」到「落库正文」之间的所有隐式改写收敛到一个显式有序链。

        历史问题（11-30 审查清单第 6 条）：stream 结束后，正文还会被 5 步隐式改写
        （追加断言核对 / 待确认-已确认分离 / 自问自答清洗 / 本阶段历史回填 / 跨阶段
        已确认勾除），用户实时看到的是改写前的流，落库的是改写后的稿——差异无从得知。

        这里把每步变成链上一个有名字的变换，执行顺序、异常兜底文案与旧代码逐字一致
        （不改变落库语义），并返回一份结构化报告：每步是否真的改动了正文、原文长度、
        最终长度。run_stage 据此发一条 `draft_transforms` 事件供前端提示「已自动处理
        N 处」并保留原文快照供对比。

        返回 ``(new_full, report)``；report 为 dict：
          steps: [{"name": str, "changed": bool}]  # 按顺序
          original_length / final_length: int
          raw_text: 改写前原文（仅事件携带，不落库，避免 schema 变更）
        """
        raw = full
        steps: List[Dict[str, Any]] = []

        def _record(name: str, before: str, after: str) -> str:
            steps.append({"name": name, "changed": after != before})
            return after

        # 1) research/声明了 assertion_loop 的阶段：R2 断言级自查表追加到末尾（不覆盖结论）
        if stage.get("assertion_loop") is True:
            check = await self._run_assertion_self_check(
                stage, requirement_id, full,
                provider=stage_provider, model=stage_model,
                codebase_id=codebase_id)
            if check:
                full = _record(
                    "断言核对", full,
                    full.rstrip() + "\n\n## 断言核对（自动自查，仅核对不改写）\n\n"
                    + check.strip() + "\n")

        # 1b) 测试阶段客观验证（objective_verify）：不改正文，但在落库前跑真实测试并
        #     写 ctx.run.test_check（随后随草稿持久化）。为让「落库前处理」在一处可见，
        #     纳入本链；它不改变 full，故不计入正文改写数。
        if stage.get("objective_verify") is True:
            cb_key = codebase_id or ""
            # 预跑（run_stage 执行提示词前）已写槽位：不再重跑，避免同一轮测试跑两遍
            # （且重跑可能因环境波动给出与已注入证据不一致的结论）。
            if cb_key not in self.ctx.run.test_check:
                eff = await self.effective_pipeline(requirement_id)
                from .runners.runners_verify import parse_plan_test_commands
                _plan_cmds = parse_plan_test_commands(full or "")
                await self._run_test_verify_now(
                    requirement_id, eff, codebase_id,
                    plan_commands=_plan_cmds or None)
            steps.append({"name": "测试客观验证", "changed": False})

        # 2) 待确认/已确认分离（幂等）：把误写在「待确认事项」下的 - [x] 迁到「已确认事项」
        try:
            full = _record("待确认/已确认分离", full, self.separate_confirmed(full))
        except Exception as e:
            logger.warning(f"待确认/已确认分离失败（按原文继续）: {e}")

        # 3) research 声明开关：剔除「正文已给答案」的自问自答型待确认项
        if stage.get("pending_self_answer_cleanup") is True:
            try:
                full = _record("自问自答清洗", full,
                               StagePendingMixin.cleanup_self_answered_pending(full))
            except Exception as e:
                logger.warning(f"自问自答待确认项清洗失败（按原文继续）: {e}")

        # 4) 本阶段历史已确认项回填（state 此刻仍是上一次产出，正好取「前序已确认项」）
        try:
            if full:
                full = _record("本阶段已确认回填", full,
                               await self.reconcile_prior_confirmed(
                                   full, requirement_id, stage_id, codebase_id))
        except Exception as e:
            logger.warning(f"重跑已确认项对齐失败（按原文继续）: {e}")

        # 5) 跨阶段：下游产出把上游已确认决策重新列为 - [ ] 时，就地勾除并归并
        try:
            if full:
                full = _record("跨阶段已确认勾除", full,
                               await self.reconcile_upstream_confirmed(
                                   full, requirement_id, stage_id, codebase_id))
        except Exception as e:
            logger.warning(f"跨阶段已确认项对齐失败（按原文继续）: {e}")

        report = {
            "steps": steps,
            "original_length": len(raw),
            "final_length": len(full),
            "raw_text": raw,
        }
        return full, report

    # ============ 确认门驳回反馈闭环 ============
    def _build_gate_feedback_block(self, fb: Dict[str, Any], prev_draft: str,
                                   max_prev: int = 8000,
                                   bindings: Optional[List[Dict[str, Any]]] = None) -> str:
        """构造「确认门驳回反馈」提示词块：上次确认被结构类门禁拦下的意见 + 上一轮产出。

        与 reflection_fix / section_fill 同一范式：上一轮产出以 <PREVIOUS_OUTPUT> 包裹注入，
        让模型在既有稿上**定向修订**而非空白重写（空白重写大概率再撞一次同样的门）。
        fb 无可用意见时返回空串（不注入空反馈）。

        **真实行号定位表**（2026-12-02）：驳回意见里「缺行号」类问题的真正堵点是模型
        拿不到行号——它只能抄注入的源码片段，而驳回点名的文件常没进片段。所以这里按
        意见里的路径 / 接口方法名在绑定库定位真实行，直接给一张「照着抄」的表。
        """
        issues: List[str] = [s for s in (fb.get("issues") or []) if s]
        sections = [s for s in (fb.get("sections") or []) if s]
        items = [t for t in (fb.get("items") or []) if t]
        if not (issues or sections or items):
            return ""
        # 待修「项」数：一条意见里常并列多个交互（「A」→ x；「B」→ y），只按意见条数
        # 说话会把 5 处问题说成 1 条，模型也就只顺手改第一处。
        located = locate_ref_lines("\n".join(issues), bindings or [])
        checklist = _feedback_checklist(issues, located)
        # 一条意见里拆不出条目时（句式不同 / 章节类），仍按「一条意见一项」计，
        # 不能把整类意见从计数里漏掉。
        n_total = max(len(checklist), len(issues)) + len(sections) + len(items)
        lines = [
            f"# 人工确认门驳回反馈（本次为定向修订任务，共 {n_total} 项待修）",
            "上一轮产出在人工确认门被以下问题拦下、未能确认。请**在既有产出上定向修订**，",
            f"逐条解决下列 {n_total} 项问题后重新交付：**不要空白重写、不要丢弃已通过的部分**；"
            "**也不要只改第一项**——门禁按全部问题一起裁决，漏改任何一项本轮仍会被同一门禁拦下。",
            "修订只针对被驳回的问题，其余章节保持原样：",
        ]
        n = 0
        for s in issues:
            n += 1
            lines.append(f"{n}. {s}")
        for s in sections:
            n += 1
            kind = s.get("kind")
            prefix = "缺失章节（标题都不存在，须整章补写）" if kind == "missing" \
                else "章节存在但形态不符（须按契约改写该章内容形态）"
            lines.append(f"{n}. {prefix}【{s.get('section_id')}】—— {s.get('guidance', '')}")
        for t in items:
            n += 1
            lines.append(f"{n}. {t}")
        # 逐项待修清单：一条意见里并列多处问题时，把它们拆成可勾选的行。
        # 为什么必须拆：模型面对「1. 以下交互…A…；B…；C…」时容易只处理 A，
        # 于是每轮重跑都只修一条、门禁每轮都报同一类问题——表现为「反馈只带上了第一条」。
        if len(checklist) > 1:
            lines.append("")
            lines.append(f"# 逐项待修清单（共 {len(checklist)} 项，**逐项勾掉，漏一项本轮等于没改**）")
            for i, it in enumerate(checklist, 1):
                tail = f"  → 照抄：`{it['evidence']}`" if it.get("evidence") else ""
                note = f"（{it['note']}）" if it.get("note") else ""
                lines.append(f"- [ ] {i}. 「{it['iface']}」→ `{it['path']}`{note}{tail}")
        # 真实行号定位表：门禁既然能判出「缺行号 / 行号不对」，就一并把正确行号算出来，
        # 否则模型只能再省略一次行号，重跑必然复现同一个拦截。
        if located:
            lines.append("")
            lines.append("# 真实行号定位表（系统已从绑定代码库读源码算出，**整行照抄**）")
            lines.append("下面每一行都是最终形态，可直接粘进你产出的「证据」字段；"
                         "这些行号来自系统实际读取的源码文件，等同于你亲眼看到，"
                         "**不要再因为「片段里没出现过」而省略行号**：")
            for item in located:
                for r in item["refs"]:
                    lines.append(f"- `{evidence_line(item['file'], r['symbol'], r['line'])}`")
                    for s in ref_snippet(item["file"], r["line"], bindings, ctx=1):
                        lines.append(f"      {s}")
            lines.append("用法：在上一轮产出里找到那条交互的「证据 / 代码引用」位置，"
                         "把旧路径整段**替换**为对应这一行——相对路径、行号、括号里的符号"
                         "都要原样保留（接口文件写方法名，DTO / 实体写类名）。")
            lines.append("若某个符号不在表里（说明该文件没有这个方法），就不要为它编行号——"
                         "只写接口类名并标「方法签名待代码核对」。")
        # 代码引用门禁的逐条修复建议（`cites` 给的真符号 / 真行号）：每条标了「应为 证据：…」。
        # 这类意见没有「「iface」→ path」句式（token 本身就是 path:line），上面两条定位通道
        # 不会命中；必须显式说明「整串替换」，否则模型只看到报错措辞又会凭印象改行号。
        if any("应为 证据：" in x for x in issues):
            lines.append("")
            lines.append("# 代码引用修复对照（**整串替换，不要自己改行号或括号内符号**）")
            lines.append("上文中标有「应为 证据：<相对路径>:<行号>(<符号>)」的条目，"
                         "请把正文里对应的旧引用整串替换成所给证据串；"
                         "仍找不到真引用（如类名在仓库中不存在）就删掉该名字或改成不带类名的描述，"
                         "不要换个猜的路径/行号再试一次。")
        prev = (prev_draft or "").strip()
        if prev:
            if len(prev) > max_prev:
                prev = prev[:max_prev] + "\n…(已截断)"
            lines.append("")
            lines.append("# 上一轮产出（在其基础上修订，勿从零重写）")
            lines.append("<PREVIOUS_OUTPUT>")
            lines.append(prev)
            lines.append("</PREVIOUS_OUTPUT>")
        return "\n".join(lines)

    # ============ 运行前代理探活（F8）============
    def _probe_proxy(self) -> bool:
        """探测本地 LiteLLM 代理是否在线（/health/liveliness，免鉴权）。

        运行阶段前调用，避免代理挂掉时执行器要跑很久才在首次 API 调用失败、白白消耗时间。
        返回 True 表示代理可达。
        """
        from .llm_client import DEFAULT_PROXY_URL
        import urllib.request
        root = DEFAULT_PROXY_URL.rstrip("/")
        root = root[:-3] if root.endswith("/v1") else root
        try:
            # 探活目标永远是本地代理（127.0.0.1:4000）。必须绕过 HTTP_PROXY/HTTPS_PROXY
            # 等环境代理：否则会被沙箱 / 企业出口代理转发到不存在的端口，导致「代理明明在跑
            # 却误报未响应」。ProxyHandler({}) 强制直连，与 llm_client 主调用的 trust_env=False 一致。
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(root + "/health/liveliness", timeout=5) as r:
                return 200 <= r.status < 300
        except Exception as e:
            logger.warning(f"代理探活失败: {e}")
            return False

    async def _run_test_verify_now(self, requirement_id: str, eff: Dict[str, Any],
                                   codebase_id: Optional[str],
                                   plan_commands: Optional[List[Dict[str, Any]]] = None
                                   ) -> Dict[str, Any]:
        """跑一次测试客观验证（范围按 build 变更收窄 + 计划命令优先）。

        预跑与「子阶段产出计划后重跑」共用这一处，返回已验证结果字典；异常一律
        降级为 `{checked: False, per_repo: []}`（非致命，不影响阶段运行）。
        """
        cb_key = codebase_id or ""
        try:
            valid = await self._list_valid_codebases(
                requirement_id, codebase_id=codebase_id)
            _scope = await self._test_verify_scope(requirement_id, eff, codebase_id)
            if _scope is not None:
                _narrowed = [cb for cb in valid if (
                    cb.get("name") or Path(str(cb.get("local_path") or "")).name
                ) in _scope]
                if _narrowed:
                    valid = _narrowed
            if plan_commands:
                res = await asyncio.to_thread(
                    self._run_test_verification_sync, valid, plan_commands)
            else:
                res = await asyncio.to_thread(self._run_test_verification_sync, valid)
            self.ctx.run.test_check[cb_key] = res
            return res
        except Exception as e:
            logger.warning(f"测试验证执行失败（非致命）: {e}")
            self.ctx.run.test_check[cb_key] = {"checked": False, "per_repo": []}
            return self.ctx.run.test_check[cb_key]

    async def _verify_refresh_from_plan(self, requirement_id: str, stage: Dict[str, Any],
                                        codebase_id: Optional[str],
                                        phase_ctx: Dict[str, str]) -> str:
        """子阶段产出《自动化测试计划》后，按计划里的「自动化执行命令」重跑客观验证。

        建议 4（计划 / 执行对齐）：计划声明了「该怎么跑测试」（可能是 UI 自动化、自定义脚本），
        预跑阶段的零配置探测大概率跑不到这些命令。这里在消费证据的子阶段（提示词引用
        `{test_evidence}` 的那个）渲染前，从上游子阶段正文抽命令并重跑，返回新证据文本。

        计划未给出命令 / 命令全跑不出结论时，回落到已有证据（不覆盖、不报错）。
        """
        from .runners.runners_verify import parse_plan_test_commands
        cmds: List[Dict[str, Any]] = []
        for txt in (phase_ctx or {}).values():
            found = parse_plan_test_commands(txt or "")
            if found:
                cmds = found
                break
        eff = await self.effective_pipeline(requirement_id)
        if not cmds:
            # 计划没给命令（或抽不到）：若预跑槽位为空，回落零配置探测跑一次，
            # 不因为「计划没写」就把整个阶段降级成未执行（预跑已跑过则直接复用）。
            if (codebase_id or "") in self.ctx.run.test_check:
                return format_test_evidence(
                    self.ctx.run.test_check.get(codebase_id or ""))
            res = await self._run_test_verify_now(requirement_id, eff, codebase_id)
            return format_test_evidence(res)
        res = await self._run_test_verify_now(
            requirement_id, eff, codebase_id, plan_commands=cmds)
        return format_test_evidence(res)

    async def _test_verify_scope(self, requirement_id: str, eff: Dict[str, Any],
                                 codebase_id: Optional[str]) -> Optional[set]:
        """测试客观验证的范围收窄：未选中单一系统时，只跑 build 阶段实际改到的仓库。

        未选中系统时把全部绑定库都跑一遍，会把「本次需求没碰过的库」里的陈旧测试结果
        一并当成本次证据（红了误拦、绿了虚高）。命中集合来自写码阶段状态里
        `changed_files.per_repo`（git 真实检测结果，checked=True 才算）。

        返回命中的仓库名集合；返回 None 表示不收窄（选中了单一系统 / 找不到写码阶段 /
        没有 checked 的变更记录 / 探测失败），调用方按原范围跑。
        """
        if codebase_id:
            return None
        try:
            code_stages = {
                sid for sid, sdef in ((eff or {}).get("stages") or {}).items()
                if isinstance(sdef, dict) and self.stage_writes_code(sdef)
            }
            if not code_stages:
                return None
            states = await self.state.list_states(requirement_id) or {}
            hit: set = set()
            found = False
            for (sid, _cb), rec in states.items():
                if sid not in code_stages or not isinstance(rec, dict):
                    continue
                changed = rec.get("changed_files")
                if not isinstance(changed, dict) or not changed.get("checked"):
                    continue
                found = True
                for row in changed.get("per_repo") or []:
                    if isinstance(row, dict) and row.get("repo") and (
                            row.get("added") or row.get("modified") or row.get("deleted")):
                        hit.add(str(row["repo"]))
            return hit if (found and hit) else None
        except Exception as e:
            logger.warning(f"测试验证范围收窄失败（按全量绑定跑）: {e}")
            return None

    async def _finalize_stage_draft(self, c: FinalizeContext) -> AsyncIterator[dict]:
        """收尾段：草稿落库 → 落库后处理 → 反思自动修复。

        审查清单第 3 条：原为 `run_stage` 的 `finally` 中 135 行的 `if full:` 块。
        所有事件经调用方 `async for` 原样透传，顺序、文案、异常兜底与递归重跑逐字不变；
        任何写库异常都在此就地兜住，不冒泡污染 run_stage 的 finally。
        """
        if not c.full:
            # 已有具体失败原因播报时不重复：前端收尾只留最后一条 banner，追加这条
            # 通用文案会把「预算超限 / 缺 CLI / 落库失败」等可操作原因整段挤掉。
            if not c.failure_notice_sent:
                yield {"type": "banner", "text": "⚠️ 阶段未产生有效产出（或执行失败），未保存可确认草稿。"}
            return
        full = c.full
        # 迭代版本号：首次运行（之前无任何产出）→ V1.0（minor=0）；
        # 重跑（已有 draft/confirmed 产出）→ minor 递增（V1.1、V1.2…），
        # 供下载文件名区分同一阶段的多次迭代。
        # 按 (需求, 阶段, 系统) 读取本系统既有产出，决定版本号是否递增
        st = await self.state.get_state(c.requirement_id, c.stage_id, c.codebase_id) or {}
        had_output = bool(st.get("draft_content") or st.get("confirmed_content"))
        new_minor = (st.get("minor_version", 0) + 1) if had_output else 0
        # 反思闭环：迭代计数。修复性重跑（fix_mode=reflection_fix / gate_fix）+1；全新重跑归零。
        prev_iter = st.get(ITERATION_KEY, 0) or 0
        new_iteration = (prev_iter + 1) if c.fix_mode in ("reflection_fix", "gate_fix") else 0
        # build 阶段（执行器直接改码）把检测到的变更文件随草稿一并持久化，
        # 供前端以「变更文件清单」替代全量构建文档展示。
        _run_state = self.ctx.run
        changed_files = _run_state.build_changes.get(c.codebase_id or "")
        # build 阶段（执行器直接改码）把「本地构建/编译验证」的客观结果随草稿一并持久化，
        # 供前端展示客观验证证据、并喂给运行后反思作为硬事实。
        build_check = _run_state.build_check.get(c.codebase_id or "")
        # test 阶段把「自动化测试验证」的客观结果随草稿一并持久化（与 build_check 同构）。
        test_check = _run_state.test_check.get(c.codebase_id or "")
        # 本次运行是否真的把 `{code_facts}` 塞进了提示词（空 = 没注入）。确认门的
        # 代码引用判定只认有水位线的产出：人工编辑回写不传此参，旧水位线保留。
        facts_stamp = _run_state.facts_stamp.get(c.codebase_id or "") or {}
        # ---- 缺章自愈环（第三批）：本次为 section_fill 时，把 LLM 补写产出按锚点
        # 合并回既有正文（仅抽取缺失章节、绝不改动其余内容），再复检；通过则入库，
        # 仍缺则停止自愈（SECTION_FILL_KEY 置位，最多 1 次）转人工。 ----
        section_fill_applied = False
        if c.fix_mode == "section_fill" and c.section_fill_original is not None:
            merged = self._merge_fill(c.section_fill_original, full, c.section_fill_missing)
            reval = validate_required_sections(c.stage, merged)
            still = [r for r in reval if not r["ok"]]
            if still:
                yield {
                    "type": "notice",
                    "text": (f"\n⚠️ 自动补章后仍有 {len(still)} 项章节未达标"
                             f"（{', '.join(r['id'] for r in still)}），已停止自愈（每阶段最多 1 次），请人工补写。\n"),
                }
            else:
                yield {
                    "type": "notice",
                    "text": "\n✅ 自动补章完成，缺失章节已合并入产出并通过结构校验。\n",
                }
            full = merged
            section_fill_applied = True
        try:
            await self.state.save_draft(
                c.requirement_id, c.stage_id, full,
                minor_version=new_minor, changed_files=changed_files,
                build_check=build_check, test_check=test_check, reflection=c.reflection,
                facts_stamp=facts_stamp,
                # 反思闭环：迭代计数与产出来源标记（run_stage 计算后透传）
                iteration=new_iteration, fix_mode=(c.fix_mode or "run"),
                # 缺章自愈标记：已执行过一次自动补章（最多 1 次），禁止二次自愈
                section_fill_applied=section_fill_applied,
                # 记录本次产出所基于的代码库（系统），供前端按系统维度展示进度
                codebase_id=c.codebase_id)
            logger.debug("[diag] save_draft 成功 落库长度=%d", len(full))
        except Exception as _save_err:
            # D1: 兜底捕获落库异常——此前 save_draft 在 finally 中直接 await，
            # 一旦抛错会冒泡出 finally 而不留痕，导致「有产出却查不到草稿」难定位。
            logger.debug("[diag] save_draft 异常: %r", _save_err)
            yield {"type": "banner", "text": f"❌ 草稿落库失败：{_save_err}"}
        else:
            # 确认门驳回反馈闭环（清环）：新草稿已落库，上一轮的驳回意见已消费完毕；
            # 不清的话之后每次普通重跑都会注入同一份过期意见。若新稿仍不过确认门，
            # confirm 的 409 会带着新意见重新落一份，闭环继续。
            try:
                await self.state.set_gate_feedback(
                    c.requirement_id, c.stage_id, None, codebase_id=c.codebase_id)
            except Exception as _fb_err:
                logger.debug("[diag] 清除确认门驳回反馈失败（不影响产出）: %r", _fb_err)
        # 本次运行改了码 → 证据索引缓存（进程级「仓库里有哪些文件」）必须失效。
        # 不失效的话，之后重跑 research 或做台账准入核验时，构建新建的真实文件
        # 会被判成「臆造路径」（缓存来自构建前的 walk），且要等到重启后端才恢复。
        # 单独兜底：清缓存失败绝不能影响「草稿已保存」这一既成事实。
        if isinstance(changed_files, dict) and (
                changed_files.get("added") or changed_files.get("modified")
                or changed_files.get("deleted")):
            try:
                from .ledger.evidence import invalidate_bindings
                try:
                    binds = await self.forge_db.list_codebase_bindings(c.requirement_id)
                except Exception:  # 读不到绑定就全清（宁可多 walk 一次）
                    binds = None
                invalidate_bindings(binds)
            except Exception as _idx_err:
                logger.debug("[diag] 证据索引失效失败（不影响产出）: %r", _idx_err)
        # 注意：重跑到「草稿」阶段不再向下游传播 stale——下游输入取自上游的
        # 「已确认」内容，上游仅草稿变更不影响下游输入；待上游「确认（定稿）」时
        # 再由 confirm_stage 标记下游，避免每次草稿重跑误打扰。
        # P0-1 / M1-1：致命失败但保留了正文时，落库 banner 不能说「请确认解锁」——
        # 前端只显示最后一条 banner，会把前面的失败原因挤掉（误导用户确认一份不可信产出）。
        if c.fatal_error:
            yield {"type": "banner", "text":
                   f"⚠️ 阶段 `{c.stage_id}` 本次运行报告失败（{c.fatal_error}），正文已作为草稿保留但"
                   "**不可直接确认**：请先核对内容完整性，必要时重新运行。"}
        elif c.degraded_reason:
            yield {"type": "banner", "text":
                   f"⚠️ 阶段 `{c.stage_id}` 产出已保存为草稿（{c.degraded_reason}：内容可能不完整），"
                   "请在右侧审阅确认后再解锁下一阶段。"}
        else:
            yield {"type": "banner", "text":
                   f"✅ 阶段 `{c.stage_id}` 产出已保存为草稿（draft），请在右侧审阅后点击「确认」解锁下一阶段。"}

        # ---- F7 分级自动修复（G1）：本轮反思存在「格式类」未达标项且策略允许时，
        # 自动发起一次修复性重跑（受 max_auto_fix 上限约束；已停滞则停下交人工）。
        # 递归复用 run_stage(fix_mode="reflection_fix")，所有事件经本生成器一并吐出，
        # 与前端既有 SSE 通道一致（不新开会话、不破坏 running 状态机）。----
        saved_state = await self.state.get_state(c.requirement_id, c.stage_id, c.codebase_id) or {}
        stalled = bool(saved_state.get(REFLECTION_STALLED_KEY))
        # 缺章自愈（section_fill）本身不级联触发反思自动修复，避免两轮自动运行叠加、违背「最多 1 次」预期
        should, why = self._auto_fix_decision(
            c.stage_id, c.reflection, stalled, c.auto_fix_depth) if c.fix_mode != "section_fill" else (False, "section_fill 不级联反思自动修复")
        if should:
            max_auto = self.reflection_policy(c.stage_id).get("max_auto_fix")
            n_unmet = len([i for i in (c.reflection.get("items") or []) if not i.get("met")])
            yield {
                "type": "notice",
                "text": (
                    f"\n🔁 检测到 {n_unmet} 条格式类验收缺陷，自动修复重跑"
                    f"（第 {c.auto_fix_depth + 1}/{max_auto} 次）…\n"
                ),
            }
            async for ev in self.run_stage(
                c.stage_id, c.requirement_id,
                provider=c.provider, model=c.model, mode=c.mode, shell_cli=c.shell_cli,
                codebase_id=c.codebase_id,
                fix_mode="reflection_fix", auto_fix_depth=c.auto_fix_depth + 1,
            ):
                yield ev

    async def run_stage(self, stage_id: str, requirement_id: str,
                        provider: str = None, model: str = None,
                        mode: str = None, shell_cli: str = None,
                        codebase_id: str = None, fix_mode: str = None,
                        auto_fix_depth: int = 0) -> AsyncIterator[str]:
        """运行某阶段，流式产出；结束时把结果存为该阶段的 draft。

        provider: 自研(self)模式使用的 LLM 供应商（覆盖全局默认/阶段配置）；
                  优先级：调用参数 > 阶段 sdlc.yaml 的 provider 字段 > 全局默认供应商。
        model:    自研模式使用的模型（覆盖供应商默认模型），未指定则取供应商 default_model。
        mode:     执行模式（self 自研 / shell 执行器）；缺省按 需求覆盖 > 阶段配置 > 默认 解析。
        shell_cli: 执行器模式借用的外部 CLI（claude）；仅 mode=shell 时生效。
        codebase_id: 前端选中的「系统」（代码库）id——多代码库下阶段产出按系统独立，
                     本次运行只针对该系统（代码扫描范围 + 产出落库主键）。
        """
        # 有效管道：一次解析同时完成「自定义阶段缓存预热」「停用阶段拦截」「门禁口径复用」。
        eff = await self.effective_pipeline(requirement_id)
        # 前置门禁链：七道门禁改为有序列表 + 独立对象（stage_gates.GATE_CHAIN），
        # 按三个检查点分段执行，事件顺序与提前 return 语义与拆分前逐字一致。
        # pipeline 检查点：阶段有效 / 代码可信（绑定分支）/ 确认门。
        gate_ctx = GateContext(
            orc=self, requirement_id=requirement_id, stage_id=stage_id,
            codebase_id=codebase_id, eff=eff)
        _block = await run_checkpoint(gate_ctx, CHECKPOINT_PIPELINE)
        if _block is not None:
            yield _block
            return

        # 用有效定义：依赖（input_doc_types）已由 effective_pipeline 按编排顺序推导，
        # 下游 runner 的上下文注入 / 待确认扫描 / 门禁都据此走同一口径。
        stage = eff["stages"][stage_id]
        gate_ctx.stage = stage
        # F1 闭环：修复性重跑（fix_mode=reflection_fix）时，读取上一轮产出与反思，构造反馈块注入提示词。
        # 上一轮产出以 <PREVIOUS_OUTPUT> 包裹注入，让模型在既有稿上修订而非空白重写（见 _build_fix_feedback_block）。
        # 缺章自愈环（fix_mode=section_fill）时，把缺失的必备章节清单 + 上一轮产出注入，让模型**仅补写缺章**；
        # 运行后再做锚点合并（_merge_fill）与复检，确保「不得改动其余内容」「最多 1 次」（见 SECTION_FILL_KEY）。
        fix_feedback = ""
        section_fill_original = None   # 自愈合并锚点：本轮运行前的既有产出
        section_fill_missing = []      # 待补写的缺章定义（含 match 正则），供合并时抽取
        if fix_mode == "reflection_fix":
            prev = await self.state.get_state(requirement_id, stage_id, codebase_id) or {}
            prev_draft = prev.get("draft_content") or prev.get("confirmed_content") or ""
            fix_feedback = self._build_fix_feedback_block(prev.get("reflection"), prev_draft)
        elif fix_mode == "section_fill":
            prev = await self.state.get_state(requirement_id, stage_id, codebase_id) or {}
            prev_draft = prev.get("draft_content") or prev.get("confirmed_content") or ""
            # 自愈上限：已执行过一次（SECTION_FILL_KEY=True）则拒绝，避免无限循环。
            if prev.get(SECTION_FILL_KEY):
                yield {"type": "banner", "text":
                       "⛔ 缺章自愈已达上限（每阶段最多自动补章 1 次）。可手动补写缺失章节，"
                       "或「重新运行」整篇产出后再次尝试自愈。"}
                return
            # 仅把「纯缺章」（kind=missing，标题完全不存在）纳入自愈；有标题但形态不符
            # （malformed）属内容质量问题，不自动补写，转人工（避免模型乱改已有章节）。
            results = validate_required_sections(stage, prev_draft)
            missing = [r for r in results if (not r["ok"]) and r.get("kind") == "missing"]
            if not missing:
                yield {"type": "banner", "text":
                       "ℹ️ 当前无「纯缺章」可自动补写（缺失项均为内容形态问题或已齐全），请人工补写。"}
                return
            # 取缺章定义（含 match 正则）以便合并时抽取补写区块
            missing_ids = {r["id"] for r in missing}
            sec_defs = stage.get("required_sections") or []
            section_fill_missing = [s for s in sec_defs if s.get("id") in missing_ids]
            section_fill_original = prev_draft
            fix_feedback = self._build_section_fill_block(missing, prev_draft)
            # 缺章自愈播报：同样是「状态播报」而非文档正文，以 banner 事件透传，不提前收起思考过程
            yield {"type": "banner", "text": (
                "🩹 缺章自愈：正在基于既有产出**仅补写**以下缺失章节（不得改动其余内容）…\n"
                + "\n".join(f"- {m['id']}" for m in missing))}
        else:
            # 确认门驳回反馈闭环（默认运行路径自动注入）：上次确认被结构类门禁
            # （章节契约 / 交互格式 / 结论值）拦下时，api/confirm 已把驳回意见落在本阶段
            # 状态（GATE_FEEDBACK_KEY）。这里读出并注入提示词——模型在上一轮产出上定向
            # 修订，而不是空白重写后再撞一次同样的门。无论用户点的是普通「重新运行」
            # 还是带反馈重跑（fix_mode=gate_fix），只要反馈在，就注入。
            prev_fb = await self.state.get_state(requirement_id, stage_id, codebase_id) or {}
            fb = prev_fb.get(GATE_FEEDBACK_KEY) or None
            if fb:
                fb_prev_draft = prev_fb.get("draft_content") or prev_fb.get("confirmed_content") or ""
                # 绑定库列表：用于把驳回意见点名的文件定位成真实行号（否则模型无处抄行号）
                try:
                    fb_binds = await self.forge_db.list_codebase_bindings(requirement_id) or []
                except Exception as _bind_err:
                    logger.debug("[diag] 取绑定库失败，跳过行号定位: %r", _bind_err)
                    fb_binds = []
                fix_feedback = self._build_gate_feedback_block(
                    fb, fb_prev_draft, bindings=fb_binds)
                if fix_feedback:
                    # 按「待修项」计数而非「意见条数」：一条意见常包含多处问题，
                    # 说「1 条」会让人以为只有一处要改（用户看到的正是这个偏差）。
                    n_fb = len(_feedback_checklist(fb.get("issues") or []))
                    n_fb += len(fb.get("sections") or []) + len(fb.get("items") or [])
                    n_fb = max(n_fb, len(fb.get("issues") or []))
                    yield {"type": "banner", "text": (
                        f"🔁 确认门驳回反馈闭环：上一轮产出被确认门拦下，已把 {n_fb} 项驳回意见"
                        "（含系统定位的真实行号）全部注入本次提示词，正在基于上一轮产出定向修订…")}
        # prerun 检查点：上游待确认 / 自身待确认 / 跨系统交互契约台账。
        _block = await run_checkpoint(gate_ctx, CHECKPOINT_PRERUN)
        if _block is not None:
            yield _block
            return

        kind = stage.get("kind", "doc")
        # 解析实际供应商：参数 > 需求覆盖 > 阶段配置 > 全局默认
        stage_provider, stage_model = await self._effective_llm(
            stage, requirement_id, param_provider=provider, param_model=model
        )
        # 解析执行模式（自研 self / 执行器 shell）与执行器 CLI（claude）
        stage_mode, stage_shell_cli = await self._effective_mode(
            stage, requirement_id, param_mode=mode, param_shell_cli=shell_cli
        )
        # 登录态门禁（exec 检查点）要知道「是不是 shell 模式 + 哪个 CLI」才能只在
        # native 执行器路径上探测，不能对自研 / 网关模式误拦。
        gate_ctx.stage_mode = stage_mode
        gate_ctx.shell_cli = stage_shell_cli or ""

        # exec 检查点：运行前代理探活（fail-fast）+ 评审范围采集 / 确认。
        # 放行时 review_scope 门禁把 code_changes / review_scope_note 写回 gate_ctx。
        _block = await run_checkpoint(gate_ctx, CHECKPOINT_EXEC)
        if _block is not None:
            yield _block
            return
        code_changes = gate_ctx.code_changes
        review_scope_note = gate_ctx.review_scope_note

        mode_label = (f"执行器(shell) · {stage_shell_cli}" if stage_mode == "shell"
                      else f"自研(self) · {stage_provider}{('/' + stage_model) if stage_model else ''}")
        # 阶段入口 / 评审范围说明属于「状态播报」而非文档正文：以独立 banner 事件透传前端，
        # 不计入草稿（本就不在 buf 内），且前端不把它当作「实时产出」——避免刚进入阶段就
        # 因这行播报把思考过程（S0）提前收起，思考过程应保留到真正的文档正文开始生成。
        yield {"type": "banner", "text": f"🚦 进入阶段：{stage['name']}（执行模式：{mode_label}）"}
        if review_scope_note:
            # 原本是 Markdown 源码（`# 📦 …`）直接贴在实时产出里；改为状态条后去掉
            # 行首的标题标记，让播报读起来是自然语言而非 Markdown 源码。
            scope_lines = [ln.strip().lstrip("#").strip()
                           for ln in review_scope_note.strip().splitlines()]
            yield {"type": "banner", "text": "\n".join(ln for ln in scope_lines if ln)}

        full = ""
        # ---- 本次运行的运行态作用域 ----
        # 构建变更 / 构建验证 / 测试验证 / 最近一次构建正文统一挂在 StageContext 的
        # RunState 上（见 stage_context.py），随本次 run 产生、随本次 run 销毁：
        #   · 并发隔离：两个需求并发跑 build 时各自一份。旧实现把这三个字典挂在编排器
        #     单例上、按 codebase 分槽，再靠下面三行 pop 手工清槽位——同一 codebase 的
        #     两个需求并发时仍会互相覆盖，而「记得清上一轮」本身是条靠注释维护的约定。
        #   · 作用域天然干净：新 run 的槽位本来就是空的，不存在「上一轮旧结论残留」
        #     （旧注释担心的「构建提前失败 → 读到上一轮验证结论」由作用域消除，而非靠清槽）。
        _, _run_token = self.ctx.enter(requirement_id, codebase_id)
                # 本次运行的 token 消耗累计（multi_doc 会串行调用多次 LLM，需累加）
        usage_acc: Dict[str, Any] = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "cost_usd": 0.0,
                                "cache_read_tokens": 0, "cache_creation_tokens": 0}
        # 运行后「验收反思」结构化结论：产出草稿后、保存前依据验收标准评审生成，
        # 随草稿一并持久化（反思失败 / 无验收标准时为 None，不写该字段）。
        reflection: Dict[str, Any] = None
        # 运行期错误文本（如提示词体量预检拦截 / 模型侧错误事件）。运行器把这类错误当正文
        # 流给前端看，但上层 run_manager 只收到字符串、无法判定失败——故单独记录，
        # 在收尾时补一条结构化终态事件（详见下方 run_failed）。
        run_error: Optional[str] = None
        # 是否已经吐过「带具体原因」的失败播报。收尾时若已播报过，就不再追加那条
        # 通用文案——前端运行结束后只展示**最后一条** banner，通用文案会把真实原因
        # （预算超限的具体数字 + 处理建议）挤掉，用户只看到「未产生有效产出」而无从下手。
        failure_notice_sent = False
        # P0-1 / M1-1：失败语义三态判定。此前 error 事件一律只记 run_error 文本，
        # 且收尾时 `if run_error and not full` —— 一旦有正文（哪怕是中间轮叙述）就把失败吞掉，
        # 会话谎报 done。现在按事件显式标志分三类：
        #   fatal（fatal=True）           → 致命，无产出也发 run_failed，有产出也标不可信；
        #   degraded（degraded_reason）   → 有产出但不完整（如 length 截断），留降级标记；
        #   过程性（无标志）              → 只展示、不改会话状态（如 max_tokens 自动降级重试提示）。
        fatal_error: Optional[str] = None   # 致命失败的 reason（10 值之一）
        degraded_reason: Optional[str] = None
        def _track_error(ev: dict) -> None:
            nonlocal run_error, fatal_error, degraded_reason
            run_error = ev.get("text") or ev.get("error") or "运行失败"
            if ev.get("fatal"):
                # fatal 事件的 reason 优先于展示文案（展示文案带 ⚠️ 与排查建议，不适合做 reason）
                fatal_error = ev.get("reason") or "upstream_error"
            elif ev.get("degraded_reason"):
                degraded_reason = ev.get("degraded_reason")
        try:
            # ---- 测试客观验证（objective_verify）前移：必须在任何子阶段提示词渲染之前完成 ----
            # 旧时序把它放在 _apply_post_run_transforms（子阶段都写完之后），导致《测试执行报告》
            # 永远拿不到真实执行记录，只能写「未执行」，而门禁又只读报告文本 → 真跑通也会被拦。
            # 这里先跑一次、写 ctx.run.test_check，并格式化为 test_evidence 注入提示词；
            # 后续 post_run_transforms 的 1b 步发现槽位已有结果就不再重跑。
            #
            # 例外（建议 4）：计划命令只能由前序子阶段产出（如 test_architect 写《自动化测试计划》）。
            # 这种形态下预跑探测命令只会白跑一遍（随后按计划命令重跑、结果还可能互相矛盾），
            # 故推迟到消费 `{test_evidence}` 的子阶段执行（由 `_verify_refresh_from_plan` 完成）。
            test_evidence = ""
            if stage.get("objective_verify") is True:
                cb_key = codebase_id or ""
                deferred = defer_objective_verify_to_phase(stage)
                if deferred:
                    yield {"type": "notice",
                           "text": "\n🔧 自动化测试验证将在《自动化测试计划》产出后按其「自动化执行命令」执行…\n"}
                else:
                    yield {"type": "notice",
                           "text": "\n🔧 正在对各绑定代码库执行自动化测试验证（探测测试命令并实跑）…\n"}
                if not deferred:
                    try:
                        res = await self._run_test_verify_now(requirement_id, eff, codebase_id)
                        for r in res.get("per_repo", []):
                            if r.get("skipped"):
                                yield {"type": "notice",
                                       "text": f"  · {r['repo']}: 跳过（{r['skipped']}）\n"}
                                continue
                            if r.get("inconclusive"):
                                status = "⚠️ 验不了（缺工具/依赖，非未通过）"
                            elif r.get("passed") is True:
                                status = "✅ 通过"
                            elif r.get("passed") is False:
                                status = "❌ 未通过"
                            else:
                                status = "⚠️ 结果不明"
                            yield {"type": "notice",
                                   "text": f"  · {r['repo']}: {status}（命令：{r.get('command')}）\n"}
                    except Exception as e:
                        logger.warning(f"测试验证执行失败（非致命）: {e}")
                        self.ctx.run.test_check[cb_key] = {"checked": False, "per_repo": []}
                test_evidence = format_test_evidence(self.ctx.run.test_check.get(cb_key))
            # 仅当确有客观证据时才缀上该 kwarg：测试桩（_fake_run_doc 等）签名未必
            # 接受新参数，无条件传会让与本改动无关的用例失败。
            evidence_kw: Dict[str, Any] = {"test_evidence": test_evidence} if test_evidence else {}
            if stage_mode == "shell":
                # 执行器：借用外部 CLI（claude）的执行能力执行本阶段
                buf = []
                async for chunk in self._run_shell_stage(
                    stage, requirement_id, provider, model, stage_shell_cli,
                    code_changes=code_changes, codebase_id=codebase_id,
                    fix_feedback=fix_feedback, **evidence_kw
                ):
                    # 区分事件（dict，如 notice/thought/usage）与正文（str）：
                    # 正文进草稿 buf；usage 事件由 _acc_usage 累加（token/cost 落库通道，
                    # 与 doc/multi_doc/claude_code 分支一致）；其余事件仅透传前端展示、不进草稿。
                    if isinstance(chunk, dict):
                        et = chunk.get("type", "content")
                        if et == "usage":
                            _acc_usage(usage_acc, chunk)
                            continue
                        if et == "error":
                            _track_error(chunk)
                        yield chunk
                    else:
                        buf.append(chunk)
                        yield chunk
                full = self.strip_narration("".join(buf))
                logger.debug("[diag] shell 分支 buf 项数=%d 拼接长度=%d",
                             len(buf), len(''.join(buf)))
            elif kind == "doc":
                buf = []
                async for ev in self._run_doc(stage, requirement_id, stage_provider, stage_model,
                                              code_changes=code_changes, codebase_id=codebase_id,
                                              fix_feedback=fix_feedback, **evidence_kw):
                    et = ev.get("type", "content")
                    if et == "content":
                        buf.append(ev["text"])
                        yield self._render_run_chunk(ev)
                    elif et == "usage":
                        _acc_usage(usage_acc, ev)
                    elif et == "thought":
                        # 思考过程：透传给前端做可折叠展示（不计入草稿正文）
                        yield {"type": "thought", "text": ev.get("text", ""), "stage": stage_id}
                    elif et == "notice":
                        # 过程性提示（如提示词来源 / 工具调用）：只作状态播报、不进草稿，
                        # 也**不计入实时产出**（否则阶段刚启动就把思考过程提前收起）。
                        # 否则 LLM 失败 / 被拦截时 banner 会成为草稿唯一内容，
                        # 把已确认阶段降级成草稿并误标下游 stale。
                        yield {"type": "banner", "text": ev.get("text", "")}
                    else:
                        if et == "error":
                            _track_error(ev)
                        yield self._render_run_chunk(ev)
                full = self.strip_narration("".join(buf))
            elif kind == "multi_doc":
                buf = []
                async for ev in self._run_multi_doc(stage, requirement_id, stage_provider, stage_model,
                                                    code_changes=code_changes, codebase_id=codebase_id,
                                                    fix_feedback=fix_feedback, **evidence_kw):
                    et = ev.get("type", "content")
                    if et == "content":
                        buf.append(ev["text"])
                        yield self._render_run_chunk(ev)
                    elif et == "usage":
                        _acc_usage(usage_acc, ev)
                    elif et == "thought":
                        # 思考过程：透传给前端做可折叠展示（不计入草稿正文）
                        yield {"type": "thought", "text": ev.get("text", ""), "stage": stage_id}
                    elif et == "notice":
                        # 过程性提示：只作状态播报、不进草稿、不计入实时产出（同 doc 分支）
                        yield {"type": "banner", "text": ev.get("text", "")}
                    else:
                        if et == "error":
                            _track_error(ev)
                        yield self._render_run_chunk(ev)
                full = self.strip_narration("".join(buf))
            elif kind == "claude_code":
                # 自研构建：forge 自带 LLM 通过工具循环直接修改代码库（与 shell 构建同构：
                # 隔离副本 + 变更检测 + 构建验证），并在最后输出《构建变更说明》文档。
                buf = []
                async for ev in self._run_build_self(stage, requirement_id, stage_provider, stage_model,
                                                     code_changes=code_changes,
                                                     codebase_id=codebase_id,
                                                     fix_feedback=fix_feedback):
                    et = ev.get("type", "content")
                    if et == "content":
                        buf.append(ev["text"])
                        yield self._render_run_chunk(ev)
                    elif et == "usage":
                        _acc_usage(usage_acc, ev)
                    elif et == "thought":
                        # 思考过程：透传给前端做可折叠展示（不计入草稿正文）
                        yield {"type": "thought", "text": ev.get("text", ""), "stage": stage_id}
                    elif et == "notice":
                        # 过程性提示：只作状态播报、不进草稿、不计入实时产出
                        yield {"type": "banner", "text": ev.get("text", "")}
                    else:
                        if et == "error":
                            _track_error(ev)
                        yield self._render_run_chunk(ev)
                full = self.strip_narration("".join(buf))
            else:
                # 不允许静默空跑：未知 kind 若只发一条 banner 就 return，阶段会显示
                # 「执行完成」却没有任何产出，用户无从察觉。直接抛出，由运行链路
                # 统一转成可见的失败事件。
                raise RuntimeError(
                    f"未知阶段类型 {kind}：有效类型为 doc / multi_doc / claude_code。"
                    "请检查阶段定义（自定义阶段 kind 已在创建时校验）。")
            # ---- 零产出闸门（唯一实现）：
            # 清洗后一个字都不剩，就是不成立的一次运行。典型成因（2026-11-20 实测）：
            # 文档阶段禁用工具，但执行器 CLI 的 agent 提示词仍教模型「先建任务再写」，
            # 模型只回了两句开场白 + 一个 `<taskCreate>` 块，工具又执行不了 → 文本止步于此。
            # 此前这里会静默走下去：`if full:` 不成立 → 不落库、也不报错，会话照报 done，
            # 用户只看到「有思考过程、没有任何产出」而无从归因。现在判零产出失败，
            # 复用既有 fatal 通道（reason=zero_output），由 stage_runs 落一行可归因记录。
            # 构建/写码类阶段除外：它的交付物是**改过的代码**，正文可以是空的，
            # 不能拿「没有文档」判失败。判据走 stage_writes_code（用途判定唯一实现），
            # 与 runners_shell 的 is_build、契约回归门禁同口径——显式 writes_code 优先，
            # 自定义写码阶段（kind 未必是 claude_code）同样得到豁免。
            _is_build = self.stage_writes_code(stage)
            if not full and not fatal_error and not _is_build:
                run_error = (
                    "未产生阶段产出：正文清洗后为空（模型只返回了过程叙述或工具调用标记，"
                    "没有输出 Markdown 文档）。草稿未保存，请重跑；若反复只回开场白，"
                    "说明该执行器在「先规划再写」，可改用 forge 自带 LLM（执行模式 self）。")
                fatal_error = "zero_output"
                logger.error(
                    "[diag] %s 零产出：清洗后正文为空，判 zero_output（未落库）", stage_id)
            # ---- 运行失败要如实上报（P0-1 / M1-1 失败语义闭环）：
            #  ① 显式 fatal 事件（is_error / 网关错误 / 超时 / 预检拦截）→ 一律判失败，
            #     **不再以 `not full` 为前提**——此前有正文（哪怕是中间轮叙述）就把失败吞掉、
            #     会话谎报 done，正是「假成功」的直接成因；
            #  ② 兜底：无结构化 fatal 但确实零产出且有错误文本 → 仍判失败（兼容旧路径）。
            #  run_failed 只喂 run_manager（前端忽略该类型），据此把会话标为 error。
            is_fatal = bool(fatal_error) or (bool(run_error) and not full)
            if is_fatal:
                first_line = (run_error.strip().splitlines() or ["运行失败"])[0]
                # 结构化的 reason 优先（timeout/upstream_error/ctx_exceeded…），
                # 没有时回落到展示文案首行（旧路径兼容）。
                fail_reason = fatal_error or first_line[:300]
                failure_notice_sent = True
                # 有产出但判失败时，明确告诉用户「正文不可信」，别让他以为能直接用。
                banner_tail = "（正文已保留但标记为不可信，请人工复核）" if full else "（未保存草稿）"
                yield {"type": "banner",
                       "text": f"❌ 阶段执行失败{banner_tail}：{run_error.strip()}"}
                # 字段名刻意用 reason 而不是 error：前端把带 error 键的事件当**终止**信号，
                # 会把后续 done 事件吞掉（既不刷新阶段列表、又多弹一个重复 toast）。
                # reason = 结构化归因码（写进 stage_runs 的 failure_reason）；
                # reason_detail = 人类可读的错误正文（写进 stage_runs 的 reason_detail），
                # 两者不可混用——失败留痕要让人看懂，而不是只给一个码。
                _detail = run_error.strip()[:300]
                yield {"type": "run_failed", "reason": fail_reason,
                       "failure_reason": fail_reason,
                       "reason_detail": _detail if _detail and _detail != fail_reason else None,
                       "stage": stage_id}
            # 落库前正文改写链（显式、有序、可审计）：原本散落在本段的 5 步隐式改写
            # （断言核对 / 待确认分离 / 自问自答清洗 / 本阶段历史回填 / 跨阶段已确认勾除）
            # 连同测试客观验证，统一收敛到 _apply_post_run_transforms。落库语义不变，
            # 但产出一条结构化事件，让用户实时所见与最终落库的差异可解释、可对比。
            full, transform_report = await self._apply_post_run_transforms(
                full, stage, requirement_id, stage_id, codebase_id,
                stage_provider, stage_model)
            _changed_steps = [s["name"] for s in transform_report["steps"] if s["changed"]]
            yield {"type": "draft_transforms",
                   "steps": transform_report["steps"],
                   "changed_count": len(_changed_steps),
                   "original_length": transform_report["original_length"],
                   "final_length": transform_report["final_length"],
                   "raw_text": transform_report["raw_text"],
                   "stage": stage_id}
            if full:
                acceptance = await self._effective_acceptance(stage, requirement_id)
                if acceptance:
                    # 构建 / 测试等客观验证的结果作为硬证据喂给反思（仅对应阶段有值，其余阶段为空）。
                    # 例如构建/编译失败、或自动化测试未通过时，反思必须把对应的验收标准判定为未满足。
                    verifications = self._objective_verifications_for_reflection(codebase_id)
                    # 构建阶段：把系统 git 检测到的真实落盘文件清单作为事实证据喂给反思。
                    # 否则反思只能读到正文自述与历史确认项，会把「已完成代码落地」一律当
                    # 自声明判未满足（2026-12-18 build 复盘误判）。
                    change_evidence = self._change_evidence_from_changes(
                        (self.ctx.run.build_changes or {}).get(codebase_id or ""))
                    _refl_kwargs = {"verifications": verifications}
                    # 仅在确有 git 证据时传新参数：保持对测试替身 / 旧调用签名的兼容
                    if change_evidence:
                        _refl_kwargs["change_evidence"] = change_evidence
                    async for ev in self._reflect_on_acceptance(
                            stage, requirement_id, full, acceptance,
                            stage_provider, stage_model, **_refl_kwargs):
                        et = ev.get("type", "content")
                        if et == "content":
                            # 反思 Markdown：仅进控制台实时展示，不计入草稿 full
                            yield self._render_run_chunk(ev)
                        elif et == "usage":
                            _acc_usage(usage_acc, ev)
                        elif et == "reflection_result":
                            # 本轮反思结论随事件流返回（不再读单例属性）：同一阶段的多系统
                            # 可并行运行，实例属性会被并发运行互相覆盖。
                            reflection = ev.get("data")
                        else:
                            # notice 等过程事件：透传前端展示
                            yield ev
        except Exception as e:
            # 不可恢复的前置错误（缺 design / 缺代码库 / 缺 claude CLI 等）
            # 不应保存为可确认草稿，避免误导人工确认一个失败的阶段。
            logger.error(f"阶段 {stage_id} 执行失败: {e}", exc_info=True)
            failure_notice_sent = True
            full = ""
            yield {"type": "banner", "text": f"❌ 阶段执行失败（未保存草稿）：{e}"}
            # 兜底异常同样必须走结构化失败通道：只播 banner 不发 run_failed 时，
            # 上层（run_manager._run / forge_agent.run_stage_task）收不到 failure，
            # 会话标 done、stage_runs 记 outcome=success——「运行器或后处理中途抛异常」
            # 会被统计成成功并进成功率分子（假成功）。reason 复用闭集里既有的
            # upstream_error（与两处上层兜底的码一致，不新增第 11 个值）；异常类型 +
            # 正文进 reason_detail，供 stage_runs 定位。
            yield {"type": "run_failed", "reason": "upstream_error",
                   "failure_reason": "upstream_error",
                   "reason_detail": f"{type(e).__name__}: {e}"[:300],
                   "stage": stage_id}
        finally:
            logger.debug("[diag] finally full 类型=%s 长度=%s 落库=%s",
                         type(full).__name__,
                         len(full) if isinstance(full, str) else "n/a",
                         "Y" if full else "N")
            # 记录本次运行的 token 消耗（累加到该阶段的累计值，供看板展示）。
            # ⚠️ 必须在 `if full:` 之外：失败 / 零产出的运行同样烧了 token（甚至更多——
            # 重试与长提示词都在失败前发生），记 0 会系统性低估成本。全零 delta 由
            # record_token_usage 自行跳过（预检失败等未触达 LLM 的场景不写库）。
            # 单独兜底：统计写库失败绝不能污染后续收尾——此前它与 save_draft 同在
            # finally 且无保护，一旦抛错会冒泡出 finally。
            try:
                await self._record_token_usage(requirement_id, stage_id, usage_acc,
                                               codebase_id=codebase_id)
            except Exception as _usage_err:
                logger.debug("[diag] token 统计写入失败（不影响运行收尾）: %r", _usage_err)
            # 收尾段（草稿落库 + 落库后处理 + 反思自动修复）已抽出为独立方法，
            # 事件经此原样透传，顺序与文案不变；token 统计与 ctx 解绑仍留在本 finally。
            async for _ev in self._finalize_stage_draft(FinalizeContext(
                full=full, requirement_id=requirement_id, stage_id=stage_id,
                codebase_id=codebase_id, stage=stage, fix_mode=fix_mode,
                reflection=reflection, section_fill_original=section_fill_original,
                section_fill_missing=section_fill_missing,
                fatal_error=fatal_error, degraded_reason=degraded_reason,
                failure_notice_sent=failure_notice_sent, auto_fix_depth=auto_fix_depth,
                provider=provider, model=model, mode=mode, shell_cli=shell_cli,
            )):
                yield _ev
            # 解除本次 run 的状态绑定。必须放在 finally 的最后：上面的落库 / 自动修复
            # 重跑都还要读本次 run 的验证结果。递归 run_stage（反思自动修复）各自持有
            # 独立 token，这里的 reset 只还原本层，不会清掉父层的作用域。
            self.ctx.exit(_run_token)
