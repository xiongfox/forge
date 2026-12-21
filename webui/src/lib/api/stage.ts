// 阶段列表 / 管道编排 / 运行 / 确认门 / 产出 / 待确认事项（由 api.ts 机械拆分而来，方法体零改写）。

import type { ForgeRequestInit } from "../requestTimeout";
import { errDetail, jget, jreq } from "./http";
import type {
  CustomStageDef,
  CustomStagePayload,
  FanoutResult,
  GroupRunResult,
  LedgerMode,
  PipelineConfig,
  PipelineHealth,
  ReflectionRevalidation,
  SharedStage,
  StageInfo,
  StageReflection,
  StageRunStatusAll,
  StageStatus,
} from "./types";

export const stageApi = {
  // 阶段产出按 (需求, 阶段, 系统) 独立存储，codebaseId 决定取哪一套产出。
  listStages: (requirementId: string, codebaseId?: string | null) =>
    jget(
      `/api/stages?requirement_id=${encodeURIComponent(requirementId)}` +
        (codebaseId ? `&codebase_id=${encodeURIComponent(codebaseId)}` : "")
    ).then(
      (d) => ({
        stages: d.stages as StageInfo[],
        codebaseStatuses: (d.codebase_statuses || {}) as Record<string, "done" | "running" | "waiting">,
        currentCodebaseId: (d.current_codebase_id ?? null) as string | null,
        // 旧后端缺字段时回落 null：工作台不显示横幅，保持升级期兼容
        pipelineHealth: (d.pipeline_health ?? null) as PipelineHealth | null,
      })
    ),

  // 管道阶段定义（无需 requirement；供全局提示词维护入口用）
  getPipeline: () =>
    jget("/api/pipeline").then((d) => d.stages as { id: string; order: number; name: string }[]),

  // ---- 需求级管道定制（顺序 / 启停 / 自定义阶段）----
  getPipelineConfig: (requirementId: string) =>
    jget(`/api/requirements/${encodeURIComponent(requirementId)}/pipeline`)
      .then((d) => d as PipelineConfig),

  /** 共享阶段库（只读）：public 所有人可见 + private 仅创建人可见。 */
  getSharedStages: (requirementId: string) =>
    jget(`/api/requirements/${encodeURIComponent(requirementId)}/pipeline/shared`)
      .then((d) => d.stages as SharedStage[]),

  /** 跨需求列举全部自定义阶段定义（⌘K「阶段定义」治理台，须管理员）。 */
  listCustomStageDefs: () =>
    jget("/api/admin/custom-stages").then((d) => d.stages as CustomStageDef[]),

  setPipelineOrder: (requirementId: string, orders: Record<string, number | null>) =>
    jreq("PUT", `/api/requirements/${encodeURIComponent(requirementId)}/pipeline/order`, { orders })
      .then((d) => d as PipelineConfig),

  setStageEnabled: (requirementId: string, stageId: string, enabled: boolean) =>
    jreq("PUT", `/api/requirements/${encodeURIComponent(requirementId)}/pipeline/enabled`,
      { stage_id: stageId, enabled }).then((d) => d as PipelineConfig),

  /** 声明 / 取消阶段级并行（true = 与上一阶段同层，上游取上一阶段的上游）。 */
  setStageParallel: (requirementId: string, stageId: string, parallel: boolean) =>
    jreq("PUT", `/api/requirements/${encodeURIComponent(requirementId)}/pipeline/parallel`,
      { stage_id: stageId, parallel }).then((d) => d as PipelineConfig),

  /**
   * 编辑阶段的显式上游（DAG 的边）。
   * 默认没有任何依赖，`needs=[]` / `null` 都表示无上游（独立节点）。
   */
  setStageNeeds: (requirementId: string, stageId: string, needs: string[] | null) =>
    jreq("PUT", `/api/requirements/${encodeURIComponent(requirementId)}/pipeline/needs`,
      { stage_id: stageId, needs }).then((d) => d as PipelineConfig),

  /** 批量重排依赖：chain = 按顺序串成线性链，clear = 全部断开（独立节点）。 */
  bulkSetStageNeeds: (requirementId: string, mode: "chain" | "clear") =>
    jreq("POST", `/api/requirements/${encodeURIComponent(requirementId)}/pipeline/needs/bulk`,
      { mode }).then((d) => d as PipelineConfig),

  /**
   * 设置某阶段参与跨系统契约台账的模式（off / consume / require；null = 恢复默认）。
   *
   * 不是所有阶段都需要契约台账：build / review / test 往往只是「按已有契约执行 / 复核」，
   * 对它们用 require 会把确认反复卡在台账面板上；off 则连投影都不注入。
   */
  setStageLedgerMode: (requirementId: string, stageId: string, mode: LedgerMode | null) =>
    jreq("PUT", `/api/requirements/${encodeURIComponent(requirementId)}/pipeline/ledger-mode`,
      { stage_id: stageId, mode }).then((d) => d as PipelineConfig),

  createCustomStage: (requirementId: string, payload: CustomStagePayload) =>
    jreq("POST", `/api/requirements/${encodeURIComponent(requirementId)}/pipeline/stages`, payload)
      .then((d) => d as PipelineConfig),

  updateCustomStage: (requirementId: string, stageId: string, payload: CustomStagePayload) =>
    jreq("PUT",
      `/api/requirements/${encodeURIComponent(requirementId)}/pipeline/stages/${encodeURIComponent(stageId)}`,
      payload).then((d) => d as PipelineConfig),

  deleteCustomStage: (requirementId: string, stageId: string) =>
    jreq("DELETE",
      `/api/requirements/${encodeURIComponent(requirementId)}/pipeline/stages/${encodeURIComponent(stageId)}`)
      .then((d) => d as PipelineConfig),

  resetPipeline: (requirementId: string) =>
    jreq("POST", `/api/requirements/${encodeURIComponent(requirementId)}/pipeline/reset`)
      .then((d) => d as PipelineConfig),

  // 查询某阶段后台运行状态：供前端决定「启动运行」还是「订阅续看」（页面刷新 / 断线重连用）。
  // 数据源 = Agent 任务表（与 getActiveTask / 任务事件流同一事实源）；旧的本地执行通道已下线。
  getStageRunStatus: async (stage: string, requirementId: string, codebaseId?: string | null) => {
    const r = await fetch(
      `/api/stage/run/${encodeURIComponent(stage)}/status?requirement_id=${encodeURIComponent(requirementId)}` +
        (codebaseId ? `&codebase_id=${encodeURIComponent(codebaseId)}` : "")
    );
    if (!r.ok) return { running: false, status: null, started_at: null, event_count: 0, error: null };
    return (await r.json()) as {
      running: boolean;
      status: string | null;
      started_at: string | null;
      event_count: number;
      error: string | null;
    };
  },

  // 查询该 (需求, 阶段, 系统) 当前进行中的 **Agent 任务**；没有则返回 null（404）。
  // 与 getStageRunStatus 同读 Agent 任务表：前端订阅的就是任务通道，判断「还在跑吗」
  // 必须问同一个来源。
  getActiveTask: async (stage: string, requirementId: string, codebaseId?: string | null) => {
    const p = new URLSearchParams({ requirement_id: requirementId, stage });
    if (codebaseId) p.set("codebase_id", codebaseId);
    const r = await fetch(`/api/agent/tasks/active?${p.toString()}`);
    if (!r.ok) return null;   // 404 = 没有进行中的任务（常态，不是错误）
    const d = await r.json().catch(() => null);
    return d && d.task_id ? (d as { task_id: string; status?: string }) : null;
  },

  // ---------------------------------------------------------------
  // 阶段间并行（跨系统扇出）：一次在多个绑定系统上启动同一阶段
  // ---------------------------------------------------------------
  fanoutStageRun: (
    stage: string,
    requirementId: string,
    opts?: {
      provider?: string | null;
      model?: string | null;
      mode?: string | null;
      shellCli?: string | null;
      fixMode?: string | null;
      codebaseIds?: string[] | null;
    }
  ) => {
    const p = new URLSearchParams({ requirement_id: requirementId });
    if (opts?.provider) p.set("provider", opts.provider);
    if (opts?.model) p.set("model", opts.model);
    if (opts?.mode) p.set("mode", opts.mode);
    if (opts?.shellCli) p.set("shell_cli", opts.shellCli);
    if (opts?.fixMode) p.set("fix_mode", opts.fixMode);
    if (opts?.codebaseIds?.length) p.set("codebase_ids", opts.codebaseIds.join(","));
    return jreq("POST", `/api/stage/run/${encodeURIComponent(stage)}/fanout?${p.toString()}`)
      .then((d) => d as FanoutResult);
  },

  /** 跨系统聚合运行状态：逐系统 running / done / error / blocked / idle。 */
  getStageRunStatusAll: (stage: string, requirementId: string) =>
    jget(
      `/api/stage/run/${encodeURIComponent(stage)}/status/all?requirement_id=${encodeURIComponent(requirementId)}`
    ).then((d) => d as StageRunStatusAll),

  /** 取消该阶段所有系统的执行器子进程（自研路径无长驻子进程，不会出现在返回列表）。 */
  cancelStageRunAll: (stage: string, requirementId: string) =>
    jreq(
      "POST",
      `/api/stage/run/${encodeURIComponent(stage)}/cancel/all?requirement_id=${encodeURIComponent(requirementId)}`
    ).then((d) => d as { cancelled: (string | null)[]; count: number }),

  /**
   * 在**同一个系统**内并行启动一组阶段（编排里声明为并行的兄弟阶段）。
   * 各阶段沿用自身配置（供应商 / 模型 / 执行器），后端按阶段逐个走门禁。
   */
  runStageGroup: (requirementId: string, stages: string[], codebaseId?: string | null) => {
    const p = new URLSearchParams({ requirement_id: requirementId, stages: stages.join(",") });
    if (codebaseId) p.set("codebase_id", codebaseId);
    return jreq("POST", `/api/stage/group/run?${p.toString()}`)
      .then((d) => d as GroupRunResult);
  },

  getOutput: (
    requirementId: string,
    stage: string,
    which: "draft" | "confirmed" = "draft",
    codebaseId?: string | null
  ) =>
    jget(
      `/api/stage/output/${stage}?requirement_id=${encodeURIComponent(requirementId)}&which=${which}` +
        (codebaseId ? `&codebase_id=${encodeURIComponent(codebaseId)}` : "")
    ).then((d) => ({ status: d.status as StageStatus, content: d.content as string | null })),

  confirm: async (requirementId: string, stage: string, codebaseId?: string | null,
                  exemptReason?: string | null,
                  acceptVerdictReason?: string | null,
                  acceptRefsReason?: string | null) => {
    const r = await fetch(
      `/api/stage/confirm/${stage}?requirement_id=${encodeURIComponent(requirementId)}` +
        (codebaseId ? `&codebase_id=${encodeURIComponent(codebaseId)}` : ""),
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        // 三个带责放行字段互斥：反思豁免发 exempt_reason，结论值放行发 accept_verdict，
        // 代码引用放行发 accept_refs（后端分别留痕 confirm_exemptions / verdict_ack /
        // code_facts_ack）。每一个都只在「其余门禁全过」时才生效。
        body: JSON.stringify({
          by: "human",
          ...(exemptReason ? { exempt_reason: exemptReason } : {}),
          ...(acceptVerdictReason
            ? { accept_verdict: true, accept_verdict_reason: acceptVerdictReason }
            : {}),
          ...(acceptRefsReason
            ? { accept_refs: true, accept_refs_reason: acceptRefsReason }
            : {}),
        }),
      }
    );
    const body = await r.json().catch(() => ({}));
    // 失败也抛错（此前直接返回 body，调用方无法区分成败）：
    // 409 = 上一阶段尚有未确认的待确认事项，detail.upstream_pending 带结构化清单
    //       或 反思质量门禁（blocked_by=reflection_unmet / reflection_stale），detail.items 带未达标项
    if (!r.ok) {
      const detail: any = body?.detail;
      const err = new Error(
        (detail && typeof detail === "object" ? detail.message : detail) || `确认失败 ${r.status}`
      ) as Error & { status?: number; detail?: any };
      err.status = r.status;
      err.detail = detail;
      throw err;
    }
    return body;
  },

  // F5 重新反思：产出被编辑 / 重跑后既有反思过期 → 仅基于当前产出重跑反思（不改写产出、不进迭代），
  // 返回的 reflection 即最新判定。前端据此清掉「反思已过期」黄条并刷新反思面板。
  // 该请求后端要等 LLM（本地 Ollama 冷加载 + 长提示词预填充）跑完才返回，耗时可达数分钟
  // （providers.yaml 已把 ollama 读超时放宽到 600s）；前端套用默认 60s 超时必然早于后端中断，
  // 故 forgeTimeoutMs=0 豁免，改由按钮 loading 态 + 后端自身超时兜底。
  reReflect: async (requirementId: string, stage: string, codebaseId?: string | null) => {
    const r = await fetch(
      `/api/stages/${encodeURIComponent(stage)}/re-reflect?requirement_id=${encodeURIComponent(requirementId)}` +
        (codebaseId ? `&codebase_id=${encodeURIComponent(codebaseId)}` : ""),
      { method: "POST", forgeTimeoutMs: 0 } as ForgeRequestInit
    );
    const body = await r.json().catch(() => ({}));
    if (!r.ok) {
      const detail: any = body?.detail;
      throw new Error((detail && typeof detail === "object" ? detail.message : detail) || `重新反思失败 ${r.status}`);
    }
    return body as { reflection?: StageReflection };
  },

  reject: async (requirementId: string, stage: string, codebaseId?: string | null) => {
    const r = await fetch(
      `/api/stage/reject/${stage}?requirement_id=${encodeURIComponent(requirementId)}` +
        (codebaseId ? `&codebase_id=${encodeURIComponent(codebaseId)}` : ""),
      { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ reason: "" }) }
    );
    return r.json();
  },

  saveDraft: async (requirementId: string, stage: string, content: string, codebaseId?: string | null) => {
    const r = await fetch(
      `/api/stage/draft/${stage}?requirement_id=${encodeURIComponent(requirementId)}` +
        (codebaseId ? `&codebase_id=${encodeURIComponent(codebaseId)}` : ""),
      { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ content }) }
    );
    return r.json();
  },

  confirmPending: async (
    requirementId: string,
    stage: string,
    text: string,
    input?: string,
    codebaseId?: string | null
  ): Promise<{
    success: boolean;
    reflection_revalidation?: ReflectionRevalidation;
    // 落库后的阶段产出全文：后端在确认时已把该条从「待确认事项」整块迁入「已确认事项」，
    // 并用 separate_confirmed 清掉了被掏空的空壳章节。前端据此覆盖本地乐观版本，
    // 保证「界面看到的文档结构」与「库里的文档结构」不会各说各话。
    confirmed_content?: string | null;
  }> => {
    const r = await fetch(
      `/api/stage/pending/confirm?requirement_id=${encodeURIComponent(requirementId)}` +
        (codebaseId ? `&codebase_id=${encodeURIComponent(codebaseId)}` : ""),
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ stage, text, input: input ?? null }),
      }
    );
    if (!r.ok) throw new Error(await errDetail(r, `确认失败 ${r.status}`));
    return r.json();
  },

  // ---- 跨系统交互契约台账（需求级虚拟阶段 interaction_ledger）----
  // 台账不是管道阶段：不归属任何单一系统（codebase_id=None 的共享记录），
};
