import { useRef, useState } from "react";
import { api, type StageInfo } from "../lib/api";
import { markPendingConfirmed } from "../lib/pendingMark";
import type { ReflectionExemptionState, SectionFillState, GateFixState } from "./useStageRun";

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

/**
 * 错误提示只取「首句」：提示条是一行、3 秒后自动消失，把服务端整段说明
 * （诊断 + 通道原文 + 建议）塞进去既看不完也会溢出。服务端零判定文案已按
 * 「首句自足」写（结论 + 怎么做），完整原文留在控制台供排障。
 */
const reasonLine = (e: unknown): string => {
  const msg = e instanceof Error ? e.message : String(e ?? "");
  const firstLine = (msg.split("\n").find((x) => x.trim()) || "").trim();
  const cut = firstLine.indexOf("。");
  const head = cut > 0 ? firstLine.slice(0, cut + 1) : firstLine;
  if (msg.length > head.length) console.warn("[forge] 完整错误信息：", msg);
  return head;
};

/** 后端 409 门禁响应（confirm_stage 的 detail 结构，按需取用故保持宽松） */
interface GateError extends Error {
  status?: number;
  detail?: any;
}

/**
 * 后端 `upstream_pending` 里混着两类 key：真·上游阶段（stage id）与「本阶段门禁」的
 * 伪阶段 key（台账 / 反思 / 章节 / 交互格式）。后者没有对应的阶段卡片，若按「上游待确认」
 * 引导用户跳过去，会落到一个不存在的阶段上——必须先剥掉再判断。
 *
 * 实测事故（2026-11-15）：台账条目被改脏后确认 plan，前端弹出「上游 跨系统交互契约
 * 尚有 1 项待确认」，点进去什么都没有；真实动作是去台账面板逐条确认。
 */
const SELF_GATE_KEYS = ["interaction_ledger", "ledger_provisional", "reflection_gate",
  "research_sections", "stage_verdict", "research_interaction_format", "contract_regression",
  "build_change", "code_fact_alignment"];

type GateGroups = [string, { name: string; items: unknown[] }][];

/** 从 409 detail 里取出「真·上游阶段」的分组（剥掉本阶段门禁的伪阶段 key） */
function upstreamGroups(detail: any): GateGroups {
  const up = detail?.upstream_pending as Record<string, { name: string; items: unknown[] }> | undefined;
  if (!up) return [];
  return Object.entries(up).filter(([sid]) => !SELF_GATE_KEYS.includes(sid));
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
  /** 确认门驳回反馈闭环对话框（状态由 useStageRun 持有） */
  setGateFix: (v: GateFixState | null) => void;
  /** 反思带责豁免对话框（状态由 useStageRun 持有） */
  exemption: ReflectionExemptionState | null;
  setExemption: (v: ReflectionExemptionState | null) => void;
  push: Push;
  refreshStages: (id: string, codebaseId?: string | null) => Promise<StageInfo[]>;
  refreshMeta: () => Promise<unknown>;
  refreshLedger: (id: string, cb?: string | null) => Promise<void>;
  /** 门禁引导：把上游未确认事项按阶段汇总并跳到首个未确认阶段 */
  gateGuide: (groups: { id: string; name: string; count: number }[]) => void;
  /** 打开台账面板：台账 / 契约回归 409 拦截时直接带用户去处理现场（不只给一句 toast） */
  openLedger: () => void;
}

export function useStageActions(deps: StageActionsDeps) {
  const {
    selectedId, currentCodebaseId, stages, setStages, setCodebaseStatuses, content, setContent,
    editingStateRef, setEditingStage, setEditingDirty, setViewingStage,
    setSectionFill, setGateFix, exemption, setExemption,
    push, refreshStages, refreshMeta, refreshLedger, gateGuide, openLedger,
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

  /**
   * native 执行器的**内建模型**（CLI 命名空间，如 deepseek-v4-pro）。
   *
   * 刻意与 `handleLLMChange` 分开写不同字段：`model` 是自研 / LiteLLM 别名（chat），
   * 把 CLI 模型塞进 `model` 会让「自研模式」拿到一个它不认识的模型名，反之亦然。
   * 空值 = 清除覆盖 → 回落到 `executors.yaml` 或 CLI 自身默认模型。
   */
  const handleShellModelChange = (stageId: string, m: string) =>
    writePlan(stageId, { shell_model: m || null }, "保存执行器模型失败");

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
    patch: {
      execution_mode?: string; shell_cli?: string; provider?: string;
      model?: string; shell_model?: string;
    }
  ) => {
    const body: PlanPatch = {};
    if (patch.execution_mode !== undefined) body.reviewer_execution_mode = patch.execution_mode;
    if (patch.shell_cli !== undefined) body.reviewer_shell_cli = patch.shell_cli;
    if (patch.provider !== undefined) body.reviewer_provider = patch.provider;
    if (patch.model !== undefined) body.reviewer_model = patch.model;
    if (patch.shell_model !== undefined) body.reviewer_shell_model = patch.shell_model;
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
      reviewer_shell_model: "",
    }, "恢复验收方案失败");

  // 「本阶段这次已自动重判过」的凭据：重判失败后再次点确定时不再自动重跑
  // （LLM 冷加载可达数分钟，重复空等比弹豁免框更糟），直接给豁免框让用户选。
  // key 带上需求与系统：切需求 / 切系统后是另一份产出，凭据不能串用。
  const staleAutoTriedRef = useRef<Set<string>>(new Set());
  const staleKey = (stageId: string) =>
    `${selectedId || ""}::${currentCodebaseId || ""}::${stageId}`;

  // 确认响应里「不拦但必须看见」的结论值提示：有条件通过（conclusion=warn）走 items，
  // 非阻塞告警（warnings，如 unverified_claim 默认档）逐条提示——两者都不能静默吞掉。
  const pushVerdictNotices = (verdict?: {
    conclusion?: string; items?: { text?: string }[]; warnings?: string[];
  }) => {
    if (!verdict) return;
    if (verdict.conclusion === "warn") {
      push("已确认（有条件通过）：" + (verdict.items?.[0]?.text
        || "条件清单见评审报告，请在测试前完成限期修复"), "info");
    }
    for (const w of verdict.warnings || []) {
      if (w) push("结论值告警：" + w, "info");
    }
  };

  // 门禁指引：上游 / 本阶段尚有未确认事项时，不在当前阶段卡片展示他阶段（或冗余的）
  // 事项清单——按「每阶段只展示自己的待确认 / 已确认事项」原则，仅提示「哪个阶段、
  // 几项」并自动定位到该阶段卡片，用户在其自己的事项卡片上逐项确认。
  const handleConfirm = async (stageId: string, opts?: { reconfirm?: boolean }) => {
    if (!selectedId) return;
    // 前端预检只在「用户直接点确定」这一条入口跑。自动重判完成后回补的那次确认要跳过：
    // 用户已经点过一次、预检也过一次，重跑只会把「未保存编辑」的 confirm 再弹一遍。
    if (!opts?.reconfirm) {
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
    }
    try {
      const res = await api.confirm(selectedId, stageId, currentCodebaseId);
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
      // 「有条件通过」不拦确认，但条件必须回到界面上——否则它只是一句被忽略的话。
      // `warnings`（如 unverified_claim 非阻塞档告警）同理：确认已放行，提醒不能静默吞掉。
      pushVerdictNotices(res?.verdict as
        { conclusion?: string; items?: { text?: string }[]; warnings?: string[] } | undefined);
    } catch (e) {
      // 后端同款门禁（409）：前端总览数据可能滞后于后端实际状态，以后端校验为准
      const err = e as GateError;
      // research 产出未达验收标准（缺交互专章 / 表头不合规 / 对端名匹配不上 / 引用核不到）：
      // 与「逐条确认待确认事项」不同，这是产出本身不合格。驳回意见已在服务端落库，
      // 弹「带反馈重跑」对话框闭环：意见 + 上一轮产出注入提示词定向修订，而非只给一句报错。
      if (err.status === 409 && err.detail?.blocked_by === "research_interaction_format") {
        const issues = (err.detail.issues || []).filter(Boolean);
        push("研究产出未达验收标准：" + issues.join("；"), "err");
        if (issues.length) setGateFix({ stageId, blockedBy: "research_interaction_format", issues });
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
        // 非「纯缺章」（有 malformed 形态问题 / 已自愈过）→ 走确认门驳回反馈闭环：
        // 形态问题是内容质量问题，自动补章兜不了底，但「意见注入 + 定向修订重跑」可以。
        push(`${target?.name || stageId} 产出缺必备章节，无法确认：`
          + (issues.length ? issues.join("；") : "请按该阶段声明的章节契约补全产出"), "err");
        if (issues.length) setGateFix({ stageId, blockedBy: "research_sections", issues });
        return;
      }
      // 真·上游阶段仍有未确认事项 → 指引并跳到对应阶段卡片逐项确认。
      // 必须先剥掉本阶段门禁的伪阶段 key（见 SELF_GATE_KEYS），否则会给用户指一个不存在的阶段。
      const upGroups = upstreamGroups(err.detail);
      if (upGroups.length > 0) {
        gateGuide(upGroups.map(([sid, g]) => ({ id: sid, name: g.name, count: g.items.length })));
        return;
      }
      const blockedBy = err.detail?.blocked_by;
      // 台账**未定稿**（还有绑定系统没调研完）：动作是去把那几家 research 跑完，
      // 不是在台账里逐条点确认——此刻条目只有单侧依据，用户无从判断真假。
      // 必须排在 interaction_ledger 之前判：两者可能同时存在（后端已按优先级给出主因）。
      if (err.status === 409 && blockedBy === "ledger_provisional") {
        const sys = (err.detail?.pending_systems || []) as { name?: string; id?: string }[];
        const names = sys.map((s) => s.name || s.id || "").filter(Boolean).join("、");
        await refreshLedger(selectedId, currentCodebaseId);
        push(err.detail?.reason
          || `跨系统交互契约尚未定稿：${names || "仍有系统"}还没完成调研，`
            + "台账只有单侧依据。请先跑完这些系统的研究并在卡片上确认，台账会自动定稿后放行本阶段", "err");
        return;
      }
      // 跨系统交互契约台账门禁：条目为 draft / conflict，动作是去台账面板逐条确认，
      // 既不在上游阶段、也不在本阶段卡片上。
      if (err.status === 409 && blockedBy === "interaction_ledger") {
        const entries: { id?: string; iface?: string }[] = err.detail?.entries || [];
        const brief = entries.slice(0, 3)
          .map((e) => `${e.id || "?"} ${(e.iface || "").slice(0, 24)}`).join("、");
        await refreshLedger(selectedId, currentCodebaseId);
        // 直接打开台账面板：拦截提示与处理现场在一起（toast 会消失，面板不会）
        openLedger();
        push(entries.length
          ? `跨系统交互契约台账尚有 ${entries.length} 条未闭环（${brief}${entries.length > 3 ? " 等" : ""}），已在下方台账面板打开，逐条确认后再确认本阶段`
          : (err.detail?.reason || "跨系统交互契约台账未闭环，已打开台账面板，请逐条确认后再确认本阶段"), "err");
        return;
      }
      // 构建变更一致性门禁：执行器声称完成、但 git 工作区零变更。这是确定性事实（不可豁免），
      // 唯一出路是重跑构建；与「契约回归」（改了码但契约弄丢）是两回事，不能共用文案。
      if (err.status === 409 && blockedBy === "build_change") {
        const items: { text?: string }[] = err.detail?.items || [];
        const brief = items.map((i) => i.text || "").join("；");
        push(brief
          || "构建阶段声称已完成，但 git 工作区未检测到任何代码变更，请重跑构建阶段后再确认", "err");
        return;
      }
      // 构建后契约回归核验：已闭环的契约在改码后核不到了。与「台账条目没闭环」不同，
      // 这里不是去逐条确认，而是「把实现补回去」或「在台账里把契约修订成代码里真实的接口」。
      // 文案必须给出这两条出路，否则用户只会看到一句「确认失败」。
      if (err.status === 409 && blockedBy === "contract_regression") {
        const entries: { id?: string; iface?: string; note?: string }[] =
          err.detail?.entries || [];
        const brief = entries.slice(0, 3)
          .map((e) => `${e.id || "?"} ${(e.iface || "").slice(0, 28)}`).join("、");
        await refreshLedger(selectedId, currentCodebaseId);
        // 「在台账里把契约修订成代码里真实的接口」是一条正经出路：直接打开台账面板
        openLedger();
        push((err.detail?.reason
          || `构建后有 ${entries.length} 条已确认契约在代码中核不到（${brief}${entries.length > 3 ? " 等" : ""}）`)
          + "。请把实现补回去，或直接在下方台账面板里把契约修订成代码里真实存在的接口后再确认",
          "err");
        return;
      }
      // 结论值门禁：章节齐备、但结论自己说了「不通过」/ 通过率低于阈值。
      // 与缺章（research_sections）不同：缺章是「没写」，这是「写了但不合格」——
      // 动作是修问题后重跑，或带责放行（accept_verdict，留痕 verdict_ack）。
      if (err.status === 409 && blockedBy === "stage_verdict") {
        setExemption({
          stageId,
          blockedBy: "stage_verdict",
          kind: "verdict",
          verdictCodes: err.detail?.verdict_codes || [],
          items: (err.detail?.items || []).map((i: { text?: string }) => ({ text: i.text })),
          // 非阻塞告警随 409 一起回传（如 pass_rate_low 阻塞 + unverified_claim 告警并存）
          suggestions: err.detail?.verdict_warnings || [],
          reason: "",
        });
        return;
      }
      // 代码引用完整性门禁（design 等 strict 阶段与 {code_facts} 清单比对）：产出里写了
      // 清单外、且仓库里核不到的 path:line / Class:line。与结论值门禁同构——不是「没写」，
      // 是「写了但对不上代码」。出路两条：① 带反馈重跑（服务端已把逐条驳回意见 + 真实行号
      // 定位表存进 gate_feedback，重跑时自动注入）；② accept_refs 带责放行（留痕 code_facts_ack）。
      // 必须排在 stage_verdict 之后、reflection 之前：三者都走同一个放行弹窗但文案不同。
      if (err.status === 409 && blockedBy === "code_fact_alignment") {
        const refs: { token?: string; path?: string; reason?: string }[] =
          err.detail?.refs || [];
        // 形态不全（缺路径 / 缺行号 / 代码块无出处或贴错位置）：与「引用是假的」分开列，
        // 因为要做的动作不同——假引用要换内容，形态问题只要补到 `路径:行号`。
        // 文案由服务端 `CITE_KINDS` 下发（单一来源），前端不再自己写一套措辞。
        const cites: { token?: string; path?: string; kind?: string; reason?: string;
                       suggest?: string; detail?: string }[] = err.detail?.cites || [];
        const counts = err.detail?.counts || {};
        const citeCounts = err.detail?.cite_counts || {};
        const coverage = err.detail?.coverage;
        setExemption({
          stageId,
          blockedBy: "code_fact_alignment",
          kind: "refs",
          items: [
            ...refs.map((r) => ({
              text: r.token || r.path || "（未记引用原文）",
              comment: r.reason,
            })),
            ...cites.map((c) => ({
              text: c.token || c.path || "（未记引用原文）",
              comment: [c.reason, c.suggest ? `应为 ${c.suggest}` : "", c.detail || ""]
                .filter(Boolean).join("；"),
            })),
          ],
          suggestions: [
            refs.length
              ? "优先「带反馈重跑」：本次驳回意见已落库，重跑时会自动带上「真实行号定位表」，"
                + "引用直接从代码事实清单里抄，比自己编行号可靠。"
              : "",
            cites.length
              ? "形态问题照上一行补：仓库内相对路径 + 行号（`order-core/src/.../Foo.java:42`）；"
                + "贴代码块则在围栏上一行写 `出处：<相对路径>:<行号>`，行号取片段第一行。"
              : "",
            typeof coverage === "number"
              ? `本次判定覆盖率 ${Math.round(coverage * 100)}%`
                + `（清单内可抄 ${counts.listed ?? 0} 条、核到 ${counts.fresh_true ?? 0} 条`
                + `、杜撰 ${counts.fabricated ?? 0} 条）`
              : "",
            (counts.external ?? 0) > 0
              ? `外部依赖引用 ${counts.external ?? 0} 条（各语言标准库 / 第三方包，或仓库 `
                + `import/require 过的内部框架，本地仓库无定义，已按不判处理）`
              : "",
            citeCounts.no_line || citeCounts.no_path
              ? `形态不全：缺行号 ${citeCounts.no_line ?? 0} 条、缺路径 ${citeCounts.no_path ?? 0} 条`
              : "",
            err.detail?.truncated || err.detail?.cite_truncated
              ? "仅列出前若干条（已按 max_flag 截断），实际数量见上方计数。" : "",
          ].filter(Boolean),
          reason: "",
        });
        return;
      }
      // 反思闭环门禁（F3）分两种，动作完全不同，不能共用一个「填理由放行」的弹窗：
      // - reflection_stale：旧结论**没有**在当前产出 / 当前验收标准下判过（产出被改、
      //   或验收标准被定制）。它不是「质量不合格」，只是「没判过」。此时的正确动作是重判，
      //   弹「带责豁免」等于逼用户为一件尚未发生的事写理由，而且写了也不改变判定。
      //   故：自动重跑一次反思，成功后把用户本来点的那个「确认」接着做完。
      //   自动重判**失败过**就不再自动重来（LLM 冷加载数分钟，重复等是折磨），
      //   直接落到下面的豁免框，让用户决定重试还是带责放行。
      // - reflection_unmet：反思判过且确有未达标项，这才是需要人决策的（改产出 or 带责放行）。
      if (err.status === 409 && blockedBy === "reflection_stale" && !opts?.reconfirm
          && !staleAutoTriedRef.current.has(staleKey(stageId))) {
        await reReflectAndConfirm(stageId);
        return;
      }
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
  // 该操作后端要等 LLM（本地 Ollama 冷加载 + 长提示词预填充）跑完才返回，耗时可达数分钟，
  // 故用 reReflecting 暴露进行中态：按钮显示 spinner + 「反思中…」并禁用防重复点击，
  // 避免「点击后无任何反馈」被误判为无响应（2026-11-15 实测事故）。
  const [reReflecting, setReReflecting] = useState<string | null>(null);
  // 重入闸用 ref 而非 state：同一渲染周期内连点两次「确定」，两处 catch 都会读到
  // reReflecting=null 而各发一次反思请求——LLM 冷加载数分钟，重复跑等于白等两遍。
  const reReflectingRef = useRef<string | null>(null);

  // 反思过期 → 自动重判，然后接着把用户本来点的那个「确认」做完。
  //
  // 重判完**不直接放行**：仍走一次真实 confirm，让后端按新结论裁决。若新结论确有未达标项，
  // 会转成 reflection_unmet 弹出改进 / 豁免框——绝不替用户跳过质量门。
  const reReflectAndConfirm = async (stageId: string) => {
    if (!selectedId || reReflectingRef.current) return;
    reReflectingRef.current = stageId;
    setReReflecting(stageId);
    push("反思已过期：正在按当前产出与验收标准重新反思，完成后自动确认…", "info");
    try {
      await api.reReflect(selectedId, stageId, currentCodebaseId);
      await refreshStages(selectedId);
      await refreshMeta();
      await handleConfirm(stageId, { reconfirm: true });
      // 重判落地且续确认已走完：本次凭据不再需要（结论已按当前基准更新）
      staleAutoTriedRef.current.delete(staleKey(stageId));
    } catch (e) {
      // 退路必须给足：重判失败时既不能装作已判过，也不能把用户关在这个死结里。
      // 凭据保留 → 用户再点「确定」会直接看到豁免框（可选重试或带责放行），不再空等一轮。
      push("重新反思失败：" + reasonLine(e)
        + " —— 可再次点「确定」选择重试或填写理由带责放行，也可在阶段卡片上点「重新反思」。",
        "err");
    } finally {
      reReflectingRef.current = null;
      setReReflecting(null);
    }
  };

  const handleReReflect = async (stageId: string) => {
    if (!selectedId || reReflectingRef.current) return;
    reReflectingRef.current = stageId;
    setReReflecting(stageId);
    try {
      await api.reReflect(selectedId, stageId, currentCodebaseId);
      await refreshStages(selectedId);
      await refreshMeta();
      push("已重新反思：" + stageId, "ok");
    } catch (e) {
      push("重新反思失败：" + reasonLine(e), "err");
    } finally {
      reReflectingRef.current = null;
      setReReflecting(null);
    }
  };

  // 带责放行：用户在门禁对话框里填理由后放行。三种门禁，三个字段，留痕位置不同：
  //   - kind=reflection（默认）：发 exempt_reason → confirm_exemptions；
  //   - kind=verdict：发 accept_verdict → verdict_ack（评审判不合格 / 通过率不达标）；
  //   - kind=refs：发 accept_refs → code_facts_ack（产出里的代码引用在仓库中核不到）。
  // 三者都只在「其余门禁都过了」时生效，理由为空一律拒绝——留痕要能被追责。
  const confirmWithExemption = async () => {
    if (!exemption || !selectedId) return;
    const { stageId, reason } = exemption;
    const kind = exemption.kind || "reflection";
    if (!reason.trim()) {
      push(kind === "verdict"
        ? "请填写放行理由（带责确认需说明为何在结论不合格时仍要确认）"
        : kind === "refs"
          ? "请填写放行理由（带责确认需说明这些引用为何仍然成立——是仓库没同步，还是判定判错了）"
          : "请填写豁免理由（带责确认需说明为何跳过反思质量门禁）", "err");
      return;
    }
    // 不再先 setExemption(null) 再发请求：失败时用户手输的豁免理由会一次性蒸发。
    // 弹窗只在服务端确认成功后关闭，失败保留理由与弹窗供直接重试。
    try {
      await api.confirm(selectedId, stageId, currentCodebaseId,
        kind === "reflection" ? reason.trim() : null,
        kind === "verdict" ? reason.trim() : null,
        kind === "refs" ? reason.trim() : null);
      const idx = stages.findIndex((s) => s.id === stageId);
      const next = stages[idx + 1];
      await refreshStages(selectedId);
      await refreshMeta();
      await refreshLedger(selectedId, currentCodebaseId);
      setEditingStage(false);
      setEditingDirty(false);
      if (next) setViewingStage(next.id);
      // 三种带责放行的语义不同，提示不能混：豁免=跳过一个本该满足的判据，
      // 结论值放行=接受了一份自己说不合格/不达标的产出（verdict_ack），
      // 引用放行=明知有核不到的引用仍确认（code_facts_ack）。
      push((kind === "verdict" ? "已带责放行（结论值不达标）："
        : kind === "refs" ? "已带责放行（代码引用未核到）：" : "已带责豁免确认：") + stageId, "ok");
      setExemption(null);
    } catch (e) {
      const err = e as GateError;
      // 豁免后仍被其它门禁拦（如仍有上游未确认）→ 重新引导（同样剥掉本阶段门禁的伪阶段 key）
      const upGroups = upstreamGroups(err.detail);
      if (upGroups.length > 0) {
        gateGuide(upGroups.map(([sid, g]) => ({ id: sid, name: g.name, count: g.items.length })));
        return;
      }
      push((kind === "reflection" ? "豁免确认失败：" : "带责放行失败：") + err.message, "err");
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

    // 需求级聚合（pending_scope=requirement）：条目可能来自其它代码库绑定，
    // 确认必须路由到**来源绑定**（后端按 (需求, 阶段, 绑定) 定位草稿）；
    // 未标注（绑定级阶段 / 当前绑定条目）回落当前绑定。
    const originCbId = stages.find((s) => s.id === stageId)
      ?.pending_items?.find((p) => p.text === text)?.codebase_id;
    const confirmCbId = originCbId || currentCodebaseId;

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
      const confirmRes = await api.confirmPending(selectedId, stageId, text, input, confirmCbId);
      // ---- 3) 权威纠偏：用后端落库后的全文覆盖本地乐观版本 ----
      // 乐观更新只是「即时可用」的近似；后端还做了额外归一（迁移进「已确认事项」、
      // 清掉被掏空的空壳章节、台账场景回写表格状态）。不覆盖的话，本地会永久停留在
      // 近似版本——典型症状就是「待确认事项」标题下仍挂着一张已确认卡片，
      // 直到用户手动刷新页面才消失。
      // 注意：返回的全文是**来源绑定**的产出；来源 ≠ 当前查看绑定时（需求级聚合的
      // 跨条目确认）不能覆盖——否则会把另一份草稿内容顶替到当前视图里。
      const authoritative = confirmRes.confirmed_content;
      if (typeof authoritative === "string" && authoritative.trim()
          && (!originCbId || originCbId === currentCodebaseId)) {
        setContent((prev) => ({ ...prev, [stageId]: authoritative }));
      }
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
    reReflecting,
    handleLLMChange,
    handleExecutionModeChange,
    handleReviewerChange,
    handleReviewerReset,
    handleShellModelChange,
  };
}
