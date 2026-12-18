"""StageStateStore：阶段状态编排层，持久化委派给可插拔 StorageBackend（G13）。"""

import logging

from datetime import datetime
from typing import (
    Optional,
    Dict,
    Any,
    List,
)
from ..stage_config import (
    ITERATION_KEY,
    REFLECTION_HISTORY_KEY,
    REFLECTION_STALE_KEY,
    REFLECTION_STALLED_KEY,
    FIX_MODE_KEY,
    CONFIRM_EXEMPTIONS_KEY,
    FACTS_STAMP_KEY,
    SECTION_FILL_KEY,
    GATE_FEEDBACK_KEY,
)

from .common import (
    _sys_suffix,
    norm_mid,
    parse_records,
    record_id_to_str,
)
from .forge_db import ForgeDB
from .backend import (
    StorageBackend,
    FileStorageBackend,
    SurrealStorageBackend,
)
# 纯文本处理走顶层无状态模块：依赖方向恒为 store → pending_text（单向）。
# 不再从 `..stage_pending` 反向导入业务 Mixin，避免层次倒置与函数内延迟 import。
from ..pending_text import separate_confirmed

logger = logging.getLogger(__name__)


def _apply_reflection_stale(rec: Dict[str, Any]) -> None:
    """对一条阶段状态记录就地置「反思过期」（纯函数：只改 dict，不落库）。

    为什么收拢成一个入口：置 stale 有三条触发路径——验收标准定制 / 恢复默认
    （``mark_reflection_stale``）、人工编辑草稿（api/stages 编辑接口）、采纳历史
    版本（api/agent 采纳接口）。三者语义相同（产出或判定基准变了，旧反思结论
    不再代表当前判定），行为也必须完全一致：除置标记外还要清掉
    ``REFLECTION_STALLED_KEY``——「多轮未收敛」预警是「同一判定基准下连续两轮
    unmet 不降」的产物，基准已换该预警不再成立（收敛轨迹本身保留，它是历史
    事实）。此前两处 API 直接写字段、漏清停滞标记，会出现「手动改稿后自动修复
    仍被停滞拦住」的矛盾状态。

    模块级纯函数而非 self 方法：测试的内存替身按方法别名复用真实实现
    （conftest ``mark_reflection_stale = StageStateStore.mark_reflection_stale``），
    若在方法里再调 self 的其它方法，替身会静默 AttributeError——全部判定收进
    本函数，任何宿主都能安全借用。
    """
    rec[REFLECTION_STALE_KEY] = True
    rec.pop(REFLECTION_STALLED_KEY, None)
    rec["updated_at"] = datetime.now().isoformat()

class StageStateStore:
    """阶段状态存储：SurrealDB / 本地文件二选一，由注入的 StorageBackend 决定。

    G13 之前本类在每个方法内 `if self.forge_db:` 分支交错两份实现；现在只依赖
    `StorageBackend` 接口，运行模式（DB / 文件）由构造时注入的后端决定：
    - 配了 forge_db → `SurrealStorageBackend`（fail-closed：读写失败上抛，不静默落文件）；
    - 未配 → `FileStorageBackend`（本地 JSON 兜底）。
    """

    def __init__(self, forge_db: Optional[ForgeDB] = None, state_dir: str = None):
        self.forge_db = forge_db
        # G13：持久化委派给后端。DB 模式与文件模式互斥，由构造参数决定。
        if forge_db is not None:
            self.backend: StorageBackend = SurrealStorageBackend(forge_db)
        else:
            self.backend = FileStorageBackend(state_dir)

    # ---- 写入 draft ----
    async def save_draft(self, requirement_id: str, stage_id: str, content: str,
                         minor_version: int = None, changed_files: Dict[str, Any] = None,
                         reflection: Dict[str, Any] = None,
                         build_check: Dict[str, Any] = None,
                         test_check: Dict[str, Any] = None,
                         codebase_id: str = None,
                         iteration: int = None, fix_mode: str = None,
                         facts_stamp: Dict[str, Any] = None,
                         section_fill_applied: bool = False):
        """保存阶段草稿。除既有字段外，新增反思闭环相关字段透传：

        - iteration：修复性迭代计数（fix_mode 重跑 +1，全新重跑归零），由 run_stage 计算；
        - fix_mode：本次产出来源 "run" | "reflection_fix" | "section_fill"；
        - section_fill_applied：缺章自愈已执行（最多 1 次），置位后禁止二次自愈；
        - reflection：运行后反思结论。提供时追加进 reflection_history（≤10）并计算 reflection_stalled；
          迭代号归零（全新重跑）时轨迹一并清空。未提供（如某些旁路保存）则清除过期轨迹。
        """
        now = datetime.now().isoformat()
        # 按 (需求, 阶段, 系统) 主键定位：同一阶段在多个系统下各存一份独立产出（互不覆盖）。
        state = await self.get_state(requirement_id, stage_id, codebase_id) or {}
        # 待确认/已确认分离兜底：阶段运行自动保存前，把「待确认事项」章节内误写的
        # `- [x]` 已确认项迁到独立的「已确认事项」章节，杜绝「标题叫待确认、内容却已确认」
        # 的歧义（幂等：已分离的文档原样返回）。
        # 纯文本处理不涉 IO；仍保留兜底以免格式化缺陷连累草稿落库，但记录完整堆栈而非静默降级。
        try:
            content = separate_confirmed(content or "")
        except Exception:  # noqa: BLE001 —— 兜底保存，异常必须留痕
            logger.exception("保存草稿时待确认/已确认分离失败，按原文保存")
        state.update({
            "requirement_id": requirement_id,
            "stage_id": stage_id,
            "status": "draft",
            "draft_content": content,
            "updated_at": now,
        })
        # 迭代版本号：由 run_stage 计算后透传；人工编辑回写不传 → 保留原版本号。
        if minor_version is not None:
            state["minor_version"] = minor_version
        # 反思闭环：修复性迭代计数与产出来源标记（run_stage 计算后透传）
        if iteration is not None:
            state[ITERATION_KEY] = iteration
        if fix_mode is not None:
            state[FIX_MODE_KEY] = fix_mode
        # 缺章自愈环：本次若为自动补章运行则置位（最多 1 次）；非补章运行不清除已有标记
        # （已自愈过的阶段即便后续普通重跑，仍应保留「已尝试过自愈」的约束）。
        if section_fill_applied:
            state[SECTION_FILL_KEY] = True
        # 构建阶段（执行器直接改码）检测到的变更文件清单（新增 / 修改 / 删除）：
        # 仅 build 阶段传入；写入后前端以「变更文件清单」替代全量构建文档展示。
        # 传空字典也写（区分「已检测但无变更」与「未检测」）。
        if changed_files is not None:
            state["changed_files"] = changed_files
        # 代码事实清单的注入水位线（`{"sig","chars","at"}`，空字典 = 本次没注入）。
        # 确认门判「正文里的代码引用是不是编的」之前先看它：没有水位线说明这份产出
        # 写作时根本没有可抄的真引用，判假等于事后追责。人工编辑回写不传 → 保留旧值。
        if facts_stamp is not None:
            state[FACTS_STAMP_KEY] = facts_stamp
        # 运行后「验收反思」：产出草稿后依据本阶段验收标准逐条评审的结构化结论。
        # 每次运行 / 重跑都会重新生成并覆盖（反思失败 / 未配置验收标准时为 None，
        # 此时清除上一轮的反思，避免展示与当前产出不符的旧结论）。
        if reflection is not None:
            state["reflection"] = reflection
            # 反思闭环：把本轮反思追加进收敛轨迹（最多保留 10 条），并计算停滞标记。
            hist = list(state.get(REFLECTION_HISTORY_KEY) or [])
            if iteration == 0:
                hist = []  # 全新重跑：收敛轨迹归零（与 iteration 语义一致）
            entry = {
                "iteration": iteration if iteration is not None else state.get(ITERATION_KEY, 0),
                "overall": reflection.get("overall"),
                "unmet": reflection.get("unmet", 0),
                "checked": reflection.get("checked", 0),
                "at": datetime.now().isoformat(),
                "model": reflection.get("model", ""),
            }
            hist.append(entry)
            state[REFLECTION_HISTORY_KEY] = hist[-10:]
            # 停滞：最近两轮 unmet>0 且未下降 → 收敛失败预警（自动修复应停用）
            stalled = False
            if len(hist) >= 2:
                a, b = hist[-2], hist[-1]
                if (a.get("unmet", 0) or 0) > 0 and (b.get("unmet", 0) or 0) > 0 \
                        and (b.get("unmet", 0) or 0) >= (a.get("unmet", 0) or 0):
                    stalled = True
            state[REFLECTION_STALLED_KEY] = stalled
        else:
            state.pop("reflection", None)
            # 反思被清除（重跑无反思）时也清掉收敛轨迹与停滞标记，避免展示过期轨迹
            state.pop(REFLECTION_HISTORY_KEY, None)
            state.pop(REFLECTION_STALLED_KEY, None)
        # 构建阶段（执行器直接改码）结束后自动执行的「本地构建/编译验证」客观结果：
        # 仅 build 阶段传入；写入后前端以「客观验证」面板展示真实证据，并作为反思的硬事实。
        # 传空字典也写（区分「已检测但无法探测命令」与「未检测」）。
        if build_check is not None:
            state["build_check"] = build_check
        # 测试阶段结束后自动执行的「自动化测试验证」客观结果（零配置自动探测命令；
        # 通过 / 未通过 / 跳过）：作为「已执行自动化测试」「通过率达标」等验收标准的硬证据，
        # 并喂给运行后反思；失败仅标记违规、不阻断确认。仅 test 阶段写，其余为 None。
        if test_check is not None:
            state["test_check"] = test_check
        # 本阶段产出所基于的代码库（系统）：多代码库需求下，阶段是「按系统」运行的，
        # 记录归属后才能按系统维度展示各系统的进度（前端胶囊状态：等待执行/进行中/全部完成）。
        # 未指定系统（None，如旧数据或跨库合一运行）时清除旧归属，避免展示过期归属。
        if codebase_id:
            state["codebase_id"] = codebase_id
        else:
            state.pop("codebase_id", None)
        # 本阶段已用新产出重跑，自身的「上游过期」标记即解除；
        # 新产出自带重跑后生成的反思 → 一并清除「反思过期」标记（由 run_stage 链重生）
        for k in ("stale", "stale_from", "stale_at", REFLECTION_STALE_KEY):
            state.pop(k, None)
        # 按 (需求, 阶段, 系统) 主键落库：本系统产出写入本系统独立记录
        await self._persist(requirement_id, stage_id, state, codebase_id=codebase_id)

    # ---- re-reflect（F5 保鲜）：仅刷新反思，不动产出/状态机/历史追加 ----
    async def update_reflection(self, requirement_id: str, stage_id: str,
                               reflection: Dict[str, Any],
                               codebase_id: str = None):
        """保鲜 API 用：对当前 draft_content 重跑反思后，原地更新 reflection 并清除过期标记。

        与 save_draft 的区别：只换反思结论、刷新收敛轨迹中**最后一条**（同一次产出的重新
        评估，不算新迭代），不清空历史、不重置 iteration、不触发 stale 传导。
        """
        state = await self.get_state(requirement_id, stage_id, codebase_id) or {}
        if not (state.get("draft_content") or state.get("confirmed_content")):
            raise ValueError(f"阶段 {stage_id} 尚无产出，无法重跑反思")
        state["reflection"] = reflection
        # 刷新收敛轨迹最后一条（同一 iteration 的重新评估）
        hist = list(state.get(REFLECTION_HISTORY_KEY) or [])
        if hist:
            hist[-1] = {
                "iteration": state.get(ITERATION_KEY, 0),
                "overall": reflection.get("overall"),
                "unmet": reflection.get("unmet", 0),
                "checked": reflection.get("checked", 0),
                "at": datetime.now().isoformat(),
                "model": reflection.get("model", ""),
            }
            # 停滞重算（两轮以上仍未下降 → 停滞）
            stalled = False
            if len(hist) >= 2:
                a, b = hist[-2], hist[-1]
                if (a.get("unmet", 0) or 0) > 0 and (b.get("unmet", 0) or 0) > 0 \
                        and (b.get("unmet", 0) or 0) >= (a.get("unmet", 0) or 0):
                    stalled = True
            state[REFLECTION_STALLED_KEY] = stalled
        # 清除反思过期标记（刚重新评估过，对当前产出有效）
        state.pop(REFLECTION_STALE_KEY, None)
        await self._persist(requirement_id, stage_id, state, codebase_id=codebase_id)
        return state

    # ---- 确认门驳回反馈（闭环）：确认被结构类门禁拦下时落驳回意见，供下次运行注入 ----
    async def set_gate_feedback(self, requirement_id: str, stage_id: str,
                               feedback: Optional[Dict[str, Any]],
                               codebase_id: str = None) -> None:
        """写入 / 清除本阶段「确认门驳回反馈」。

        feedback=None（或空 dict）即清除：新草稿落库后由 run_stage 调用清空，
        避免「反馈一直挂着、每次重跑都注入过期意见」。多代码库下按系统独立读写。
        """
        state = await self.get_state(requirement_id, stage_id, codebase_id) or {}
        if feedback:
            state[GATE_FEEDBACK_KEY] = feedback
        else:
            state.pop(GATE_FEEDBACK_KEY, None)
        state["updated_at"] = datetime.now().isoformat()
        await self._persist(requirement_id, stage_id, state, codebase_id=codebase_id)

    def apply_reflection_stale(self, state: Dict[str, Any]) -> None:
        """对一条**已加载**的阶段状态记录就地置「反思过期」。

        不落库：编辑 / 采纳接口本就要把该记录随其余字段一并持久化，这里只改
        dict；落库行为由调用方完成。判定逻辑在模块级 ``_apply_reflection_stale``
        （三处触发路径 + 测试替身共用，见其 docstring）。
        """
        _apply_reflection_stale(state)

    async def mark_reflection_stale(self, requirement_id: str, stage_id: str) -> int:
        """判定基准变更（验收标准被定制 / 恢复默认）后，标记该阶段各系统既有反思过期。

        反思结论 = 「产出」对「验收标准」的判定。两者任一变化，旧结论就不再代表当前
        判定——与「产出被人工编辑」同一条通道（`REFLECTION_STALE_KEY`），确认门据此
        拦截并引导 `re-reflect`，重新评估后由 `update_reflection` 清除。

        只标记**确有反思**的记录：没有反思就没有「过期」可言（尚未运行的阶段改标准，
        不该凭空多出一条黄条）。多代码库下各系统产出独立，逐条标记。
        返回被标记的记录数；读状态失败时返回 0（宁可不标记，也不阻断标准保存本身）。
        记录级的置标行为统一走模块级 ``_apply_reflection_stale``（三处触发路径共用）。
        """
        marked = 0
        try:
            states = await self.list_states(requirement_id)
        except Exception as e:  # noqa: BLE001 —— 标记失败不能连累标准保存
            logger.warning(f"读取阶段状态失败，跳过反思过期标记（req={requirement_id}）: {e}")
            return 0
        for (sid, cb), rec in (states or {}).items():
            if sid != stage_id:
                continue
            if not rec.get("reflection") or rec.get(REFLECTION_STALE_KEY):
                continue
            try:
                _apply_reflection_stale(rec)
                await self._persist(requirement_id, stage_id, rec, codebase_id=cb or None)
            except Exception as e:  # noqa: BLE001
                logger.warning(
                    f"标记反思过期失败（req={requirement_id} stage={stage_id} "
                    f"cb={cb or '-'}），继续其余记录: {e}")
                continue
            marked += 1
        if marked:
            logger.info(
                f"验收标准变更 → 标记反思过期：{stage_id} 共 {marked} 条记录（req={requirement_id}）")
        return marked

    # ---- 确认：把 draft 固化为 confirmed ----
    async def confirm(self, requirement_id: str, stage_id: str, by: str = None,
                     codebase_id: str = None, confirm_exemptions: Dict[str, Any] = None):
        now = datetime.now().isoformat()
        # 按 (需求, 阶段, 系统) 主键定位本系统的产出（多系统各自独立确认）
        state = await self.get_state(requirement_id, stage_id, codebase_id) or {}
        if not state.get("draft_content"):
            raise ValueError(f"阶段 {stage_id} 尚无 draft 产出，无法确认")
        # 待确认/已确认分离兜底（幂等）：draft 保存时通常已分离，这里对「手动编辑草稿 /
        # 历史数据」再兜底一次，确保固化的 confirmed_content 中「待确认事项」章节
        # 不含 `- [x]` 已确认项（避免下游读到标题与内容语义冲突的文档）。
        draft = state.get("draft_content")
        try:
            draft = separate_confirmed(draft or "")
        except Exception:  # noqa: BLE001 —— 兜底固化，异常必须留痕
            logger.exception("确认时待确认/已确认分离失败，按原文固化")
            draft = state.get("draft_content")
        state.update({
            "requirement_id": requirement_id,
            "stage_id": stage_id,
            "status": "confirmed",
            "confirmed_content": draft,
            "confirmed_at": now,
            "confirmed_by": by or "human",
            "updated_at": now,
        })
        # 反思闭环：带责确认（unmet>0 却强确认）的豁免留痕。confirm_exemptions 非空时写入，
        # 否则清除（正常确认不带豁免）。供下游门禁/前端展示「⚠️ 带责确认」徽标与传导风险。
        if confirm_exemptions is not None:
            state[CONFIRM_EXEMPTIONS_KEY] = confirm_exemptions
        else:
            state.pop(CONFIRM_EXEMPTIONS_KEY, None)
        await self._persist(requirement_id, stage_id, state, codebase_id=codebase_id)
        return state

    # ---- 驳回：回到 draft，等待重跑 ----
    async def reject(self, requirement_id: str, stage_id: str, reason: str = "",
                    codebase_id: str = None):
        now = datetime.now().isoformat()
        # 按 (需求, 阶段, 系统) 主键定位本系统的产出
        state = await self.get_state(requirement_id, stage_id, codebase_id) or {}
        state.update({
            "requirement_id": requirement_id,
            "stage_id": stage_id,
            "status": "rejected",
            "reject_reason": reason,
            "updated_at": now,
        })
        # 若已有 confirmed_content，驳回即撤销确认（下游应被锁回）
        state.pop("confirmed_content", None)
        await self._persist(requirement_id, stage_id, state, codebase_id=codebase_id)
        return state

    # ---- 读取 ----
    async def get_state(self, requirement_id, stage_id: str,
                       codebase_id: str = None) -> Optional[Dict[str, Any]]:
        # G13：委派给后端。SurrealStorageBackend 自带 fail-closed（DB 失败上抛，
        # 绝不静默回落文件）；FileStorageBackend 自带无系统共享记录回落。两份实现
        # 不再在此交错。
        return await self.backend.get_stage_state(requirement_id, stage_id, codebase_id)

    async def list_states(self, requirement_id: str) -> Dict[tuple, Dict[str, Any]]:
        """列举某需求全量阶段状态，复合主键 key = (stage_id, codebase_id)。

        codebase_id 为 "" 表示「无系统」共享记录。按复合键返回，供 list_states_for_system
        按系统取用、以及服务端计算各系统胶囊进度。
        """
        # G13：委派给后端（两后端均返回 (stage_id, codebase_id) 复合键字典）。
        return await self.backend.list_stage_states(requirement_id)

    async def list_states_for_system(self, requirement_id: str,
                                    codebase_id: str = None) -> Dict[str, Dict[str, Any]]:
        """取出「聚焦系统」视角下的阶段状态，key = stage_id。

        多代码库下各系统产出独立；但当某系统尚未运行过该阶段时，回落展示历史「无系统」共享记录
        （向后兼容升级前的单记录数据），保证旧产出不被「一刀切」隐藏。一旦该阶段在本系统被保存/确认，
        即产生 (stage, codebase_id) 独立记录，覆盖共享记录。
        """
        all_states = await self.list_states(requirement_id)
        cb = codebase_id or ""
        out: Dict[str, Dict[str, Any]] = {}
        for (sid, key_cb), rec in all_states.items():
            # key_cb 与 cb 均应为完整 codebase_id；历史文件记录可能只有文件名后缀，
            # 用 _sys_suffix 再比一次，避免两套口径互相取不到。
            same = (key_cb == cb) or (
                bool(cb) and bool(key_cb) and _sys_suffix(key_cb) == _sys_suffix(cb))
            if same:
                out[sid] = rec
            elif cb and key_cb == "":
                # 无系统共享记录作为本系统兜底（仅当本系统尚无独立记录时）
                out.setdefault(sid, rec)
        return out

    def is_confirmed(self, state: Optional[Dict[str, Any]]) -> bool:
        return bool(state and state.get("status") == "confirmed" and state.get("confirmed_content"))

    async def clear_stage_docs(self, requirement_id: str,
                              except_stage_ids: List[str] = ()) -> int:
        """清空某需求全部「阶段产出文档」（research / plan / design / build / review / test 等真实阶段），
        仅保留 except_stage_ids 中的虚拟阶段（如 interaction_ledger 由自身 reset 处理）。

        直接删记录而非置空：删除后 list_states 查不到该阶段、list_stages 派生 status=pending、
        胶囊进度 waiting，正是「产出已清空、待重新运行」的干净态（等价于从未运行该阶段）。
        返回被删除的记录数。

        G13：删除分发委派给后端（两后端各自实现「DB DELETE / 文件 unlink」与虚拟阶段跳过）。
        """
        return await self.backend.delete_stage_states(requirement_id, except_stage_ids)

    async def delete_stage_state_for_stage(self, requirement_id: str,
                                           stage_id: str) -> int:
        """级联清理某自定义阶段的全部 (阶段, 系统) 产出状态，返回删除数。

        删除自定义阶段定义后，其 stage_states 不再被 /api/stages 展示，却仍会被
        list_states / mark_all_stages_stale 扫到并标脏；而悬空清理只按「需求已删除」
        判定，需求仍存活时永远回收不了 —— 故在删定义时按阶段精确清理。
        """
        return await self.backend.delete_stage_state_for_stage(requirement_id, stage_id)

    async def get_confirmed_input(self, requirement_id: str, stage_id: str,
                                 codebase_id: str = None) -> str:
        """取某上游阶段的「已确认」产出内容（按系统维度），供下游作为输入。"""
        state = await self.get_state(requirement_id, stage_id, codebase_id)
        if not self.is_confirmed(state):
            return ""
        return state.get("confirmed_content") or ""

    async def _ensure_schema(self):
        """SurrealDB 表结构一次性初始化（带成功缓存，缓存现位于 ForgeDB 实例）。

        G13：缓存从 StageStateStore 下沉到 ForgeDBCore，所有读写路径共享同一份
        `_schema_ready`，避免每次读写都重跑 ~10 条 DEFINE TABLE（阶段总览等批量接口
        的隐藏性能瓶颈）。未配置 DB 时为空操作；失败（DB 不可达）照常上抛，由调用方
        维持 fail-closed 语义。
        """
        if self.forge_db:
            await self.forge_db.ensure_schema()

    # ---- 持久化分发 ----
    async def _persist(self, requirement_id, stage_id: str, state: Dict[str, Any],
                      codebase_id: str = None):
        # 去掉从旧记录反序列化带来的 `id` 字段：UPSERT CONTENT 时若 data 仍携带 `id`，
        # 会与指定的 record id 冲突（SurrealDB 报 "Found ... for the `id` field, but a
        # specific record has been specified"），导致首次按系统落库（共享记录迁移）直接 500。
        # 同时把 codebase_id 写入记录本体，保证各系统记录可被 list_states 正确归类。
        state = {k: v for k, v in (state or {}).items() if k != "id"}
        # 归类字段（requirement_id / stage_id / codebase_id）统一在唯一写入口补齐：
        # `SELECT * FROM stage_states WHERE requirement_id = $mid` 是 list_states 的过滤器，
        # 复合键又靠 codebase_id 分系统。像 `PUT /api/stage/draft/{stage}` 这种「先读后写」
        # 入口，某系统首次落库时 state 从空字典起步（只有 status / draft_content），
        # 漏补这两个字段会让记录变成「孤儿」——写进去了，但按需求列举时查不到，
        # stale 传导 / 系统胶囊进度 / 门禁判断会一起漏算。requirement_id 统一归一化为
        # `requirements:<id>`，与 ForgeDB.list_stage_states 的查询口径对齐。
        state["requirement_id"] = norm_mid(requirement_id)
        state["stage_id"] = stage_id
        state["codebase_id"] = codebase_id or ""
        # G13：写入分发委派给后端。分类后的 state 已是「完整记录」，两后端各自负责
        # 落库（DB UPSERT / 文件写盘）；运行模式由构造时注入的后端决定，此处不再分支。
        await self.backend.save_stage_state(requirement_id, stage_id, state, codebase_id=codebase_id)

    # ---- 幂等迁移：修复历史「孤儿」阶段状态 ----
    async def repair_orphan_states(self, stage_ids=None) -> int:
        """给缺 `requirement_id` / `stage_id` 的历史记录回填归类字段，返回修复条数。

        背景：`_persist` 早期只写 codebase_id，不补 requirement_id / stage_id。经
        `PUT /api/stage/draft/{stage}`（人工编辑草稿）首次为某系统落库的记录因此没有
        归类字段，虽然写入成功，但 `list_states` 的 `WHERE requirement_id = $mid`
        过滤不到它 → list_states_for_system 漏掉该系统产出，进而让 stale 传导、
        系统胶囊进度、门禁判断一起漏算。

        修法：记录 id 由 `_state_rid` 生成，形如 `stage_states:{mid}_{stage}[_{sys}]`；
        mid 是 8 位十六进制、stage 不含下划线，故可无损拆出前两段回填。codebase_id
        本就写的是完整值，无需反推。函数幂等（只处理缺字段的记录），可重复调用。
        """
        if not self.forge_db:
            return 0
        await self._ensure_schema()
        known = set(stage_ids or [])
        try:
            res = await self.forge_db._q(
                "SELECT id, requirement_id, stage_id, codebase_id FROM stage_states "
                "WHERE requirement_id IS NONE OR requirement_id IS NULL")
        except Exception as e:
            logger.warning(f"扫描孤儿阶段状态失败（跳过修复）: {e}")
            return 0
        rows = parse_records(res)
        fixed = 0
        for r in rows or []:
            rid = record_id_to_str(r.get("id") if isinstance(r, dict) else None)
            if not rid or ":" not in rid:
                continue
            tail = rid.split(":", 1)[1]
            parts = tail.split("_")
            if len(parts) < 2:
                logger.warning(f"孤儿阶段状态无法从 record id 反推归类字段（跳过）: {rid}")
                continue
            mid, sid = parts[0], parts[1]
            if known and sid not in known:
                logger.warning(f"孤儿阶段状态阶段名非法（跳过）: {rid}")
                continue
            try:
                await self.forge_db._q(
                    "UPDATE $rid MERGE { requirement_id: $mid, stage_id: $sid }",
                    {"rid": self.forge_db._rid_obj(rid),
                     "mid": norm_mid(mid), "sid": sid})
                fixed += 1
            except Exception as e:
                logger.warning(f"修复孤儿阶段状态失败（{rid}）: {e}")
        if fixed:
            logger.info(f"已修复 {fixed} 条缺归类字段的阶段状态记录（requirement_id / stage_id）")
        return fixed

    # ---- 悬空（孤儿）需求级记录清理 ----
    # 需求级子表：记录都挂在某需求下。需求实体一旦删除，这些记录不会再被任何查询命中
    # （list_states / list_stage_overrides / list_codebase_bindings 都以「存在的需求 id」
    # 为入口），只会随「建需求 → 删需求」反复累积成永久垃圾（本机曾积到 77 条）。
    # 表名均为本模块常量，走 type::table($t) 参数绑定，不拼进 SQL 文本。
    _REQ_SCOPED_TABLES = (
        "stage_states",
        "requirement_codebases",
        "requirement_stage_overrides",
        "requirement_custom_stages",   # 需求级自定义阶段定义（管道定制）
        "review_configs",
        "review_findings",
        "review_scope_states",
        # 产出历史与需求锁：都挂在需求下。不清理的话「建需求 → 删需求」会留下
        # 孤儿版本链（其中含完整正文，是实打实的存储泄漏）。
        "stage_doc_revisions",
        "requirement_locks",
    )

    @staticmethod
    def _mid_from_scoped_rid(rid: str) -> str:
        """从 `<table>:<mid>_<rest>` 反推 `requirements:<mid>`（记录缺 requirement_id 时兜底）。

        mid 由业务生成，形如 8 位十六进制；表名前缀已在 split 时剥掉，故取第一段即可。
        """
        tail = rid.split(":", 1)[1] if ":" in str(rid) else ""
        mid = tail.split("_", 1)[0]
        return norm_mid(mid) if mid else ""

    async def _alive_requirement_ids(self) -> set:
        """当前仍存在的需求 id 集合（`requirements:<mid>` 字符串口径）。读取失败即上抛。"""
        rows = parse_records(await self.forge_db._q("SELECT id FROM requirements"))
        return {norm_mid(record_id_to_str(r.get("id"))) for r in rows if r.get("id") is not None}

    async def purge_orphan_requirement_records(self, requirement_id: str = None) -> Dict[str, int]:
        """删除需求级子表记录，返回 `{表名: 删除条数}`（只含非零项，全无则 `{}`）。

        两种用法：
        - `requirement_id` 给定 → 删除**该需求**的全部需求级记录（需求实体被删后的级联清理）；
        - 不给 → 只删「悬空」记录，即 requirement_id 指向的需求已不存在（历史垃圾回收）。

        归属判定优先读记录的 `requirement_id` 字段（写入侧已统一 norm_mid），字段缺失时
        从 record id 反推——早期写入的 review_scope_states / review_findings 字段曾用裸 id，
        两种口径都要能认。

        **安全阀**：需求表读不到任何需求时直接放弃清理并告警。需求集合异常为空（连错库 /
        DB 抖动）而照常比对的话，"谁都不在 alive 里" 会把全部阶段产出一次删光。
        未配置 DB（文件兜底模式）不做事：文件按需求目录隔离，删需求不会留下可枚举的孤儿。
        """
        if not self.forge_db:
            return {}
        await self._ensure_schema()
        target = norm_mid(requirement_id) if requirement_id else None
        alive = set()
        if target is None:
            alive = await self._alive_requirement_ids()
            if not alive:
                logger.warning("需求表为空，跳过悬空记录清理（避免误删全部阶段产出）")
                return {}
        removed: Dict[str, int] = {}
        for table in self._REQ_SCOPED_TABLES:
            try:
                rows = parse_records(await self.forge_db._q(
                    "SELECT id, requirement_id FROM type::table($t)", {"t": table}))
            except Exception as e:
                logger.warning(f"扫描 {table} 失败（跳过清理）: {e}")
                continue
            for r in rows:
                rid = record_id_to_str(r.get("id"))
                if not rid:
                    continue
                owner = r.get("requirement_id")
                owner = norm_mid(owner) if owner else self._mid_from_scoped_rid(rid)
                hit = (owner == target) if target else (bool(owner) and owner not in alive)
                if not hit:
                    continue
                try:
                    await self.forge_db._q("DELETE $rid", {"rid": self.forge_db._rid_obj(rid)})
                    removed[table] = removed.get(table, 0) + 1
                except Exception as e:
                    logger.warning(f"删除需求级记录失败（{table} {rid}）: {e}")
        if removed:
            scope = f"需求 {target}" if target else "需求已不存在的悬空记录"
            logger.info(f"已清理{scope}：{removed}")
        return removed
