import { useRef } from "react";
import { api, type StageInfo } from "../lib/api";
import { markPendingConfirmed } from "../lib/pendingMark";
import type { ReflectionExemptionState, SectionFillState } from "./useStageRun";

/**
 * useStageActions：从 App 上帝组件中抽出的「阶段动作」hook（G10 第三步）。
 *
 * 负责一个阶段从「草稿」走向「已确认」的全部人工动作：
 * 确认（含前端预检 + 后端 409 门禁分类处理）、带责豁免确认、驳回、保存草稿、
 * 待确认事项逐项确认（含乐观更新 + 权威刷新）、重新反思，以及需求级覆盖
 * 的写入（每阶段模型 / 执行方式）。
 *
 * 取舍：状态机与副作用全在这里，对话框（ReflectionExemption / SectionFill）只渲染。
 * 「确认 → 刷新阶段 / 摘要 / 台账 → 自动推进下一环节」属编排，留在本 hook 内，
 * 不下沉到弹窗，也不上升回 App。
 *
 * 对外暴露与原组件同名的 handler，调用点零改动。
 */

type Push = (m: string, k?: "ok" | "err" | "info") => void;

/** 后端 409 门禁响应（confirm_stage 的 detail 结构，按需取用故保持宽松） */
interface GateError extends Error {
  status?: number;
  detail?: any;
}

export interface StageActionsDeps {
  selectedId: string | null;
  currentCodebaseId: string | null;
  stages: StageInfo[];
  setStages: React.Dispatch<React.SetStateAction<StageInfo[]>>;
  setCodebaseStatuses: React.Dispatch<React.SetStateAction<Record<string, any>>>;
  /** 当前各阶段产出的快照，用于待确认项乐观更新失败时逐阶段回滚（不冲掉其它阶段的并发变更） */
  content: Record<string, string | null>;
  setContent: React.Dispatch<React.SetStateAction<Record<string, string | null>>>;
  /** 编辑态守卫的最新快照（编辑中 / 有未保存改动），避免把 editingStage 塞进每个 useCallback 依赖 */
  editingStateRef: React.MutableRefObject<{ stage: boolean; dirty: boolean }>;
  setEditingStage: (v: boolean) => void;
  setEditingDirty: (v: boolean) => void;
  setViewingStage: (v: string | null) => void;
  /** 缺章自愈对话框（状态由 useStageRun 持有） */
  setSectionFill: (v: SectionFillState | null) => void;
  /** 反思带责豁免对话框（状态由 useStageRun 持有） */
  exemption: ReflectionExemptionState | null;
  setExemption: (v: ReflectionExemptionState | null) => void;
  push: Push;
  refreshStages: (id: string, codebaseId?: string | null) => Promise<StageInfo[]>;
  refreshMeta: () => Promise<unknown>;
  refreshLedger: (id: string, cb?: string | null) => Promise<void>;
  /** 门禁引导：把上游未确认事项按阶段汇总并跳到首个未确认阶段 */
  gateGuide: (groups: { id: string; name: string; count: number }[]) => void;
}

export function useStageActions(deps: StageActionsDeps) {
  const {
    selectedId, currentCodebaseId, stages, setStages, setCodebaseStatuses, content, setContent,
    editingStateRef, setEditingStage, setEditingDirty, setViewingStage,
    setSectionFill, exemption, setExemption,
    push, refreshStages, refreshMeta, refreshLedger, gateGuide,
  } = deps;

  /**
   * 模型方案写入的唯一通道（执行侧 2 个 + 验收侧 2 个 handler 共用）。
   *
   * 卡片上的每个 select 都是「选择即写后端」（saveStageOverride → refreshStages），
   * 没有「保存 / 取消」二段式；因此：
   * 1. 同一时刻只允许一个写入在飞（in-flight 锁），否则快速连点会让后到的响应
   *    覆盖先到的选择，出现「显示 A、生效 B」；
   * 2. 返回 boolean 明确告诉调用方这次是否真的落库——失败时卡片要回滚本地
   *    的供应商筛选态（execProvider / rvProvider），不能让下拉停在一个后端不认的值上。
   */
  type PlanPatch = Parameters<typeof api.saveStageOverride>[2];
  const planWriteRef = useRef(false);
  const writePlan = async (stageId: string, patch: PlanPatch, errLabel: string): Promise<boolean> => {
    if (!selectedId) return false;
    if (planWriteRef.current) {
      push("上一条模型方案仍在保存，请稍候再改", "info");
      return false;
    }
    planWriteRef.current = true;
    try {
      await api.saveStageOverride(selectedId, stageId, patch);
      await refreshStages(selectedId);
      return true;
    } catch (e) {
      push(errLabel + "：" + (e as Error).message, "err");
      return false;
    } finally {
      planWriteRef.current = false;
    }
  };

  // 每阶段模型下拉变更 → 持久化为「需求级覆盖」（写 requirement_stage_overrides）
  const handleLLMChange = (stageId: string, p: string, m: string) =>
    writePlan(stageId, { provider: p || null, model: m || null }, "保存模型定制失败");

  // 卡片内直接切换执行方式（自研 / 执行器）→ 持久化为需求级覆盖
  const handleExecutionModeChange = (
    stageId: string, mode: string, cli?: string, _clear?: boolean
  ) => {
    // 重要：后端 save_stage_override 对「全 null」patch 会返回 400（无可保存字段）。
    // 当所选执行方式恰为该阶段默认值（_clear=true）时，不能发送 {null,null}，否则触发
    // 400 → 前端报「保存失败」。这里统一按所选 mode/cli 发送「显式等于默认值」的 patch：
    // 既保证非空可写库，又使生效值回归默认（等价于清除覆盖），且不影响同行已定制的
    // 模型 / 验收标准 / 提示词 / 技能等其它字段。_clear 仅为兼容卡片侧调用签名保留。
    const patch: PlanPatch = mode === "self"
      ? { execution_mode: "self", shell_cli: null }
      : { execution_mode: "shell", shell_cli: cli || null };
    return writePlan(stageId, patch, "保存执行方式失败");
  };

  /**
   * 验收方案（谁判本阶段产出是否达标）→ 持久化为需求级覆盖。
   *
   * 与 handleLLMChange / handleExecutionModeChange 完全独立：写的是 reviewer_* 前缀字段，
   * 只更新传入的维度——未传的维度继续向外回落（阶段定义 → 全局策略 → 跟随执行方案）。
   * 这样「只换验收模型」不会顺手把执行器或供应商一起改掉。
   */
  const handleReviewerChange = (
    stageId: string,
    patch: { execution_mode?: string; shell_cli?: string; provider?: string; model?: string }
  ) => {
    const body: PlanPatch = {};
    if (patch.execution_mode !== undefined) body.reviewer_execution_mode = patch.execution_mode;
    if (patch.shell_cli !== undefined) body.reviewer_shell_cli = patch.shell_cli;
    if (patch.provider !== undefined) body.reviewer_provider = patch.provider;
    if (patch.model !== undefined) body.reviewer_model = patch.model;
    // 切回自研时顺手清掉执行器 CLI 残留（自研模式没有 CLI 概念，留着只会误导）
    if (patch.execution_mode === "self" && patch.shell_cli === undefined) {
      body.reviewer_shell_cli = "";
    }
    if (!Object.keys(body).length) return Promise.resolve(false);
    return writePlan(stageId, body, "保存验收方案失败");
  };

  /** 清除本阶段验收方案的全部覆盖 → 恢复「跟随执行方案」（后端空串 = 清除该字段）。 */
  const handleReviewerReset = (stageId: string) =>
    writePlan(stageId, {
      reviewer_execution_mode: "",
      reviewer_shell_cli: "",
      reviewer_provider: "",
      reviewer_model: "",
    }, "恢复验收方案失败");

  // 门禁指引：上游 / 本阶段尚有未确认事项时，不在当前阶段卡片展示他阶段（或冗余的）
  // 事项清单——按「每阶段只展示自己的待确认 / 已确认事项」原则，仅提示「哪个阶段、
  // 几项」并自动定位到该阶段卡片，用户在其自己的事项卡片上逐项确认。
  const handleConfirm = async (stageId: string) => {
    if (!selectedId) return;
    // 确认门（前端预检）：上一阶段（上游）待确认事项未全部确认 → 指引并跳转到对应阶段
    // 卡片逐项确认（不在本阶段展示他阶段事项；后端 confirm_stage 同款校验，409 兜底）
    const st = stages.find((s) => s.id === stageId);
    const upPending = st?.upstream_pending;
    if (upPending && Object.keys(upPending).length > 0) {
      gateGuide(Object.entries(upPending).map(([sid, g]) => ({ id: sid, name: g.name, count: g.items.length })));
      return;
    }
    // 确认门（前端预检）：review 阶段自身的待确认事项（评审范围 4 要素 + 产出中的
    // 待确认项）未全部确认 → 指引在本卡片逐项确认，不允许直接确认整个阶段
    const ownPending = stageId === "review" ? (st?.pending_items || []) : [];
    if (ownPending.length > 0) {
      push(`本阶段尚有 ${ownPending.length} 项待确认事项，请先在本卡片逐项确认后再「确认」`, "info");
      return;
    }
    // 防丢失守卫：编辑态有未保存改动时，确认会基于已保存旧内容并丢弃本次编辑，先提示
    if (editingStateRef.current.stage && editingStateRef.current.dirty) {
      if (!window.confirm("当前阶段有未保存的编辑，确认将基于已保存内容并放弃本次编辑。建议先保存。确定继续吗？")) return;
    }
    try {
      await api.confirm(selectedId, stageId, currentCodebaseId);
      const idx = stages.findIndex((s) => s.id === stageId);
      const next = stages[idx + 1];
      await refreshStages(selectedId);
      await refreshMeta();
      // 确认 research 会触发跨系统交互契约台账入账：同步刷新台账
      await refreshLedger(selectedId, currentCodebaseId);
      setEditingStage(false);
      setEditingDirty(false);
      // 确认后自动推进到下一环节（若正在看当前确认的阶段）
      if (next) setViewingStage(next.id);
      push("已确认：" + stageId, "ok");
    } catch (e) {
      // 后端同款门禁（409）：前端总览数据可能滞后于后端实际状态，以后端校验为准
      const err = e as GateError;
      // research 产出未达验收标准（缺交互专章 / 表头不合规 / 对端名匹配不上）：
      // 与「逐条确认待确认事项」不同，这是产出本身不合格，要把缺什么逐条讲清楚。
      if (err.status === 409 && err.detail?.blocked_by === "research_interaction_format") {
        const issues = err.detail.issues || [];
        push("研究产出未达验收标准：" + issues.join("；"), "err");
        return;
      }
      // 章节契约门禁（section contract）：本阶段必备章节缺失 / 形态不符（如「能力缺口对照」
      // 有标题无表格、可行性结论缺四选一判定词、评审缺「综合评审结论」、测试缺用例表）。
      // 后端返回 blocked_by=research_sections（历史键名，机制对所有声明了 required_sections
      // 的阶段通用）+ issues（逐条精确补写指令）+ entries（含 kind：missing=纯缺章可自愈 /
      // malformed=形态不符转人工）。
      if (err.status === 409 && err.detail?.blocked_by === "research_sections") {
        const entries: { section_id: string; guidance: string; kind?: string }[] =
          (err.detail.entries || []).map((e: any) => ({
            section_id: e.section_id, guidance: e.guidance, kind: e.kind,
          }));
        const issues = entries.map((e) => e.guidance).filter(Boolean);
        // 仅当「全部失败项都是纯缺章」且「本阶段尚未自愈过」时，提供一键自动补章入口；
        // 任一为 malformed（有标题但形态不符，属内容质量问题）则转人工，不兜底自动改写。
        const allMissing = entries.length > 0 && entries.every((e) => e.kind === "missing");
        const target = stages.find((s) => s.id === stageId);
        if (allMissing && !target?.section_fill_applied) {
          setSectionFill({ stageId, entries });
          return;
        }
        push(`${target?.name || stageId} 产出缺必备章节，无法确认：`
          + (issues.length ? issues.join("；") : "请按该阶段声明的章节契约补全产出"), "err");
        return;
      }
      const up = err.detail?.upstream_pending as Record<string, { name: string; items: unknown[] }> | undefined;
      if (up && Object.keys(up).length > 0) {
        gateGuide(Object.entries(up).map(([sid, g]) => ({ id: sid, name: g.name, count: g.items.length })));
        return;
      }
      // 反思闭环门禁（F3）：反思质量未达标（reflection_unmet）或反思已过期（reflection_stale）。
      // 前者可弹「带责豁免」对话框（填理由后放行）；后者引导先「重新反思」。
      const blockedBy = err.detail?.blocked_by;
      if (err.status === 409 && (blockedBy === "reflection_unmet" || blockedBy === "reflection_stale")) {
        setExemption({
          stageId,
          blockedBy,
          items: err.detail?.items || [],
          suggestions: err.detail?.suggestions || [],
          reason: "",
        });
        return;
      }
      push("确认失败：" + err.message, "err");
    }
  };

  // F5 重新反思：产出被编辑 / 重跑后既有反思结论过期 → 仅重跑反思（不改写产出、不进迭代），
  // 清掉「反思已过期」黄条并刷新反思面板。供卡片上的「重新反思」按钮调用。
  const handleReReflect = async (stageId: string) => {
    if (!selectedId) return;
    try {
      await api.reReflect(selectedId, stageId, currentCodebaseId);
      await refreshStages(selectedId);
      await refreshMeta();
      push("已重新反思：" + stageId, "ok");
    } catch (e) {
      push("重新反思失败：" + (e as Error).message, "err");
    }
  };

  // F3 带责豁免确认：用户在反思质量门禁下填理由后放行（后端记录 confirm_exemptions，仅当
  // 无其他上游 / 章节 / 台账门禁时才能豁免；理由为空则拒绝）。
  const confirmWithExemption = async () => {
    if (!exemption || !selectedId) return;
    const { stageId, reason } = exemption;
    if (!reason.trim()) {
      push("请填写豁免理由（带责确认需说明为何跳过反思质量门禁）", "err");
      return;
    }
    // 不再先 setExemption(null) 再发请求：失败时用户手输的豁免理由会一次性蒸发。
    // 弹窗只在服务端确认成功后关闭，失败保留理由与弹窗供直接重试。
    try {
      await api.confirm(selectedId, stageId, currentCodebaseId, reason.trim());
      const idx = stages.findIndex((s) => s.id === stageId);
      const next = stages[idx + 1];
      await refreshStages(selectedId);
      await refreshMeta();
      await refreshLedger(selectedId, currentCodebaseId);
      setEditingStage(false);
      setEditingDirty(false);
      if (next) setViewingStage(next.id);
      push("已带责豁免确认：" + stageId, "ok");
      setExemption(null);
    } catch (e) {
      const err = e as GateError;
      // 豁免后仍被其它门禁拦（如仍有上游未确认）→ 重新引导
      const up = err.detail?.upstream_pending as Record<string, { name: string; items: unknown[] }> | undefined;
      if (up && Object.keys(up).length > 0) {
        gateGuide(Object.entries(up).map(([sid, g]) => ({ id: sid, name: g.name, count: g.items.length })));
        return;
      }
      push("豁免确认失败：" + err.message, "err");
    }
  };

  const handleReject = async (stageId: string) => {
    if (!selectedId) return;
    try {
      await api.reject(selectedId, stageId, currentCodebaseId);
      await refreshStages(selectedId);
      await refreshMeta();
      push("已驳回：" + stageId, "info");
    } catch (e) { push("驳回失败：" + (e as Error).message, "err"); }
  };

  const handleSave = async (stageId: string, newContent: string) => {
    if (!selectedId) return;
    try {
      await api.saveDraft(selectedId, stageId, newContent, currentCodebaseId);
      setContent((c) => ({ ...c, [stageId]: newContent }));
      await refreshStages(selectedId);
      // 已确认阶段被编辑降回草稿、或草稿被修改 → 下游已由后端标记 stale，这里提示
      const st = stages.find((s) => s.id === stageId);
      const downCount = stages.filter((s) => s.order > (st?.order ?? 0)).length;
      push(`已保存编辑：${stageId}${downCount > 0 ? `（下游 ${downCount} 个阶段已标记「上游已变更」）` : ""}`, "ok");
    } catch (e) { push("保存失败：" + (e as Error).message, "err"); }
  };

  // 确认单项待确认事项（看板内联入口）：勾除 - [ ] 项、写回用户意见并即时更新本地状态。
  // 支持「重新确认」：项已 - [x] 时幂等保持并刷新用户意见，仍停留在「已确认事项」区。
  //
  // 「点击即生效」：后端确认成功后还要做一次反思局部重验（真实 LLM 调用），历史上把它
  // 同步 await 在响应路径上，导致「库已写入、HTTP 几十秒不返回」——前端若等请求回来才
  // 更新界面，用户点「采纳 / 确认」后界面纹丝不动，表现就是按钮失效。服务端已改为
  // 「有界等待 + 超时转后台」；这里再把本地更新前置到发请求之前，做到零等待的可视反馈，
  // 并在失败时按快照回滚（只覆盖本阶段，不冲掉其它阶段正在编辑的内容）。
  const handleConfirmPending = async (stageId: string, text: string, input?: string) => {
    if (!selectedId) return;

    // 回滚快照：只保存本阶段的产出与卡片状态，避免失败回滚时覆盖其它阶段的并发编辑
    const snapshotContent = content[stageId];
    const snapshotStage = stages.find((s) => s.id === stageId);

    // ---- 1) 乐观更新：不等网络往返，点击后立即把事项从「待确认」迁到「已确认」 ----
    setContent((prev) => {
      const c = prev[stageId];
      if (!c) return prev;
      return { ...prev, [stageId]: markPendingConfirmed(c, text, input) };
    });
    setStages((prev) =>
      prev.map((s) => {
        if (s.id !== stageId) return s;
        const fromPending = (s.pending_items || []).find((p) => p.text === text);
        const existing = (s.confirmed_items || []).find((p) => p.text === text);
        const pending = (s.pending_items || []).filter((p) => p.text !== text);
        let confirmed = (s.confirmed_items || []).slice();
        // 决策意见 = 用户填写的意见；未填写则沿用该项建议（后端同一口径写进文档）
        const newDecision = input && input.trim()
          ? input.trim()
          : (existing?.decision || existing?.confirmation
             || fromPending?.suggestion || fromPending?.confirmation || "");
        if (existing) {
          confirmed = confirmed.map((p) =>
            p.text === text ? { ...p, decision: newDecision } : p
          );
        } else if (fromPending) {
          // 普通确认：从未确认区移到已确认区；已确认区只展示决策意见，不带建议
          confirmed = [
            ...confirmed,
            {
              text: fromPending.text,
              decision: newDecision,
              impact: fromPending.impact,
              needs_input: fromPending.needs_input,
              input_hint: fromPending.input_hint,
            },
          ];
        }
        return { ...s, pending_items: pending, confirmed_items: confirmed };
      })
    );

    // ---- 2) 权威同步：成功 / 失败都尽力拉一次服务端状态（以后端为最终事实源） ----
    // 只刷 stages（不动 content），避免冲掉其它阶段正在编辑但未保存的内容。
    // 失败时尤其重要：后端可能「已写库但响应丢失」，这正是原缺陷的表现，此时权威
    // 刷新会把界面纠正为「已确认」，比单纯本地回滚更贴近真实状态。
    const syncFromServer = async (): Promise<boolean> => {
      try {
        const { stages: sts, codebaseStatuses: cbs } = await api.listStages(
          selectedId, currentCodebaseId);
        setStages(sts);
        setCodebaseStatuses(cbs);
        return true;
      } catch {
        return false;
      }
    };

    const rollback = () => {
      // 网络彻底不可用时才用得上；逐阶段回滚，保留其它阶段的并发变更
      setContent((prev) => {
        if (snapshotContent === undefined && !(stageId in prev)) return prev;
        return { ...prev, [stageId]: snapshotContent ?? null };
      });
      if (snapshotStage) {
        setStages((prev) => prev.map((s) => (s.id === stageId ? snapshotStage : s)));
      }
    };

    try {
      const confirmRes = await api.confirmPending(selectedId, stageId, text, input, currentCodebaseId);
      // 后端在确认后会自动对反思「未达标项」做局部重验；结果随 syncFromServer 回到卡片。
      // 这里把重验状态并入提示，让用户立刻知道验收门是否已解除、是否还在后台重验。
      const rv = confirmRes.reflection_revalidation;
      const revalMsg = rv?.revalidated
        ? `；已按新决策重验验收：${rv.turned_met ?? 0} 项转为通过` +
          (rv.after_unmet ? `，仍有 ${rv.after_unmet} 项未通过` : "，全部通过")
        : rv?.reason === "error"
          ? "；反思重验未完成（可点「重新反思」手动刷新）"
          : rv?.reason === "async"
            ? `；${rv.detail || "验收结论正在后台重验，稍后刷新阶段即可看到最新结果"}`
            : "";
      push("已确认：" + text + revalMsg, "ok");
    } catch (e) {
      rollback();
      // 回滚后再尽力权威同步：若后端其实已落库，把界面拉回「已确认」；
      // 同步失败则保持回滚态，提示用户刷新页面。
      const synced = await syncFromServer();
      push("确认失败：" + (e as Error).message
        + (synced ? "（已按服务端最新状态刷新）" : "，请刷新页面核对状态"), "err");
      return;
    }
    // 成功后的权威刷新：乐观更新只补了本阶段的 pending/confirmed，不会重算其他阶段的
    // upstream_pending——不刷新的话，下游阶段「确认」按钮上的上游待确认计数会基于旧数据
    // 一直残留（直到手动刷新页面）。刷新失败不影响已落库的确认结果。
    if (!await syncFromServer()) {
      push("状态刷新失败（确认已保存，刷新页面即可）", "err");
    }
  };

  return {
    handleConfirm,
    confirmWithExemption,
    handleReject,
    handleSave,
    handleConfirmPending,
    handleReReflect,
    handleLLMChange,
    handleExecutionModeChange,
    handleReviewerChange,
    handleReviewerReset,
  };
}
