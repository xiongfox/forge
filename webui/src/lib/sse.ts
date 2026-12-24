// 阶段运行流式消费（前端运行入口统一走 Agent 任务通道）。
//
// 后端模型：POST /api/agent/tasks 只**建任务**（控制面不执行），执行节点认领后跑，
// 节点把事件成批上报、结果一次性提交。浏览器订阅 GET /api/agent/tasks/{id}/stream：
// 从 run_events 按 seq 补发，断线/刷新后接着看。B1 的隔离因此真正生效——
// 默认部署也在独立进程里执行，服务端进程只存状态与结论。
//
// 事件形态（每行 `data: {...}`）：
//   {content} / {done:true} / {error} / {type:"thought"} /
//   {type:"blocked_pending", items, message} / {type:"own_pending_blocked", ...} /
//   {type:"review_config_required"|"review_collect_failed"|"review_scope_unconfirmed", ...}
//
// A6：连接生命周期
//  - 每条流可传 signal，切需求 / 卸载时由上层 abort；abort 不报「运行失败」、不自动续订；
//  - client_id 让服务端替换同一客户端的旧订阅，防止双流并存导致正文翻倍；
//  - 断线续订统一在 connectStageRun 的单循环里做，退避 + 「无新事件」上限防止空转轮询。

import type { ForgeRequestInit } from "./requestTimeout";
import type { RequirementLockDetail } from "./api";

export interface PendingItem {
  stage: string;
  stageName: string;
  text: string;
  suggestion?: string;
  impact?: string;
  // 「需输入」类事项：模型无法替用户决策，需用户提供具体资料（如标准字典 / 字段映射）
  needs_input?: boolean;
  input_hint?: string;
}

export interface RunHandlers {
  /** seq 为该事件在流中的序号；上层可据此对补发/重连事件做幂等去重 */
  onChunk: (text: string, seq?: number) => void;
  // 模型思考过程（Qwen3 / DeepSeek-R1 等 reasoning）：可折叠展示用，不计入草稿
  onThought?: (text: string, seq?: number) => void;
  // 阶段状态播报（如「进入阶段 / 评审范围 / 缺章自愈」）：仅作状态条展示，不计入实时产出
  // （区别于 onChunk 的文档正文），因此不会提前把思考过程（S0）收起。
  onBanner?: (text: string) => void;
  onDone?: () => void;
  onError?: (msg: string) => void;
  onBlocked?: (items: PendingItem[]) => void;
  // review 阶段：未配置评审范围（本地地址 / 分支 / 时间范围）→ 前端弹配置窗
  onReviewConfigRequired?: () => void;
  // review 阶段：按配置采集代码失败（路径 / 分支 / 时间窗等问题）→ 前端提示错误
  onReviewCollectFailed?: (msg: string) => void;
  // review 阶段：评审范围（4 要素）尚未确认 → 提示用户先确认范围
  onReviewScopeUnconfirmed?: (msg: string) => void;
  // 执行器本机未登录（codebuddy 依赖终端 /login）→ 展示登录步骤，不是普通失败
  onExecutorLoginRequired?: (msg: string, detail?: { command?: string; steps?: string[] }) => void;
  // 代码可信门禁：绑定分支与本地检出不一致 / 分支不存在 / HEAD 游离 → 未执行即拦截
  onBindingUntrusted?: (msg: string, bindings: any[]) => void;
  // 构建副本待处理：上次构建的隔离副本还有未合入改动 → 未执行即拦截（去合入或丢弃）
  onBuildSandboxPending?: (msg: string, pending: any[]) => void;
  /** 需求被**别的执行**占着（跨节点 / 跨用户互斥）：本机没有可订阅的会话，
   *  必须停手并展示占用条，**不能**当作「本机已在跑」去订阅（那是另一回事）。 */
  onLocked?: (detail: RequirementLockDetail) => void;
}

export interface ConnectStageRunOptions {
  stage: string;
  requirementId: string;
  provider?: string | null;
  model?: string | null;
  // 执行模式（self=自研 / shell=执行器）与执行器 CLI（claude）
  mode?: string | null;
  shellCli?: string | null;
  /** true=仅订阅（续看/刷新）；false=建任务启动运行。 */
  subscribeOnly?: boolean;
  /** 已知任务 id（订阅续看时传入可跳过 active 探测；启动后由本模块回填）。 */
  taskId?: string;
  /** 订阅时从哪个事件序号开始补发（用于断线后续看，避免重复接收）。 */
  cursor?: number;
  /** 每消费一个事件回传最新序号：上层按 (阶段,系统) 缓存，下次订阅续看从该序号开始。
   *  若只在连接结束时取返回值，中途断线/切系统会丢失进度并全量重放缓冲。 */
  onCursor?: (cursor: number) => void;
  /** 选中某一「系统」（代码库）运行阶段时传入：使 research/plan/design 聚焦该代码库，
   *  而非跨库合一。缺省为空 = 全部代码库（现有行为）。 */
  codebaseId?: string | null;
  /** 运行模式：run（普通运行）/ reflection_fix（依据上一轮反思改进重跑，F2/F7）/
   *  gate_fix（带确认门驳回反馈重跑；普通重跑同样会自动注入驳回反馈）。
   *  非空时作为 fix_mode 查询参数传给后端，驱动差分反馈注入与迭代序号递增。 */
  fixMode?: "run" | "reflection_fix" | "section_fill" | "gate_fix" | null;
  /** 取消信号：abort 后本流与它的自动续订链立即静默终止（A6）。 */
  signal?: AbortSignal;
  /** 真的**开出一条事件流**时回调（响应 200 且有 body）。
   *
   * 为什么需要它：`connectStageRun` 有两条「什么也没连上」的早退路径——找不到活跃任务
   * （probeActiveTask 空）、任务已被清理（404）。上层若把「函数返回」一律当作
   * 「本轮运行结束」去刷新看板，就会在「探测不到任务」这种**稳态**下反复刷新，
   * 而刷新又会改变上层依赖（stages / followStage 身份），形成自激刷新环——表现为
   * 页面持续闪烁。有了这个回调，「连过」和「没连上」才分得开。 */
  onOpen?: () => void;
  /** 同一浏览器标签页的稳定标识：服务端据此替换残留的旧订阅（A6）。 */
  clientId?: string;
  handlers: RunHandlers;
}

/** 把一条已解析的 SSE 事件派发到 handlers（门禁 / 思考 / 正文 / 终态）。返回是否终态。
 *  seq 透传给正文/思考 handler：断线重连时服务端可能补发边界事件，上层据此幂等去重。 */
function dispatch(ev: any, handlers: RunHandlers, seq?: number): boolean {
  if (ev.type === "blocked_pending") {
    handlers.onBlocked?.(ev.items || []);
    return true;
  }
  // 跨系统交互契约台账门禁：items 的 stage 为 interaction_ledger（虚拟阶段，无阶段卡片），
  // 由上层识别后打开台账弹窗逐条确认。
  if (ev.type === "interaction_ledger_blocked") {
    const items = ev.items || [];
    // 未定稿（provisional）时没有「可勾选的条目」——pending 的是「某系统还没调研完」。
    // 直接 onBlocked([]) 会弹一个空清单（看起来像界面坏了），这里用 message 合成一条
    // 纯提示项，把动作指向「去跑那几个系统的 research」。
    handlers.onBlocked?.(items.length ? items : [{
      text: String(ev.message || "跨系统交互契约尚未定稿：请先完成各系统的研究并确认"),
      suggestion: "跑完未调研系统（" +
        (ev.pending_systems || []).map((s: any) => s.name || s.id).join("、") +
        "）的 research 并确认，台账会自动定稿后放行本阶段",
      impact: "定稿前台账里只有单侧依据，下游按它设计等于认可一份对端从未看过的契约",
      needs_input: false,
      stage: "interaction_ledger",
      stageName: "跨系统交互契约（待定稿）",
    } as any]);
    return true;
  }
  if (ev.type === "own_pending_blocked") {
    const items = (ev.items || []).map((it: any) => ({
      ...it,
      stage: ev.stage,
      stageName: "Build · 构建",
    }));
    handlers.onBlocked?.(items);
    return true;
  }
  if (ev.type === "review_config_required") {
    handlers.onReviewConfigRequired?.();
    return true;
  }
  if (ev.type === "review_collect_failed") {
    handlers.onReviewCollectFailed?.(String(ev.message || "代码采集失败"));
    return true;
  }
  if (ev.type === "review_scope_unconfirmed") {
    handlers.onReviewScopeUnconfirmed?.(String(ev.message || "评审范围待确认"));
    return true;
  }
  if (ev.type === "executor_login_required") {
    handlers.onExecutorLoginRequired?.(
      String(ev.message || "执行器尚未登录，请先在本机终端完成登录"),
      { command: String(ev.command || ""), steps: Array.isArray(ev.steps) ? ev.steps : [] },
    );
    return true;
  }
  if (ev.type === "binding_untrusted") {
    handlers.onBindingUntrusted?.(String(ev.message || "代码分支与绑定不一致"), ev.bindings || []);
    return true;
  }
  if (ev.type === "build_sandbox_pending") {
    handlers.onBuildSandboxPending?.(
      String(ev.message || "构建副本待处理：请先合入或丢弃上次的构建副本"),
      Array.isArray(ev.pending) ? ev.pending : [],
    );
    return true;
  }
  if (ev.error) {
    handlers.onError?.(String(ev.error));
    return true;
  }
  if (ev.type === "thought") {
    handlers.onThought?.(String(ev.text || ""), seq);
    return false;
  }
  // 落库前正文改写链报告：把「流式所见 vs 最终落库」的差异显式告知（清单第 6 条）。
  // 复用 banner 通道，不改接口；raw_text 原文快照随事件下发，供需要时对比。
  if (ev.type === "draft_transforms" && Number(ev.changed_count) > 0) {
    const names = (Array.isArray(ev.steps) ? ev.steps : [])
      .filter((s: any) => s?.changed)
      .map((s: any) => String(s.name || ""));
    handlers.onBanner?.(
      `ℹ️ 落库前已自动处理 ${Number(ev.changed_count)} 处：${names.join("、")}`
      + `（原文 ${Number(ev.original_length) || 0} 字 → 落库 ${Number(ev.final_length) || 0} 字）`
    );
    return false;
  }
  // banner / notice 均为「状态播报」：只进状态条，不进实时产出（避免阶段刚启动就
  // 因这行播报把思考过程提前收起）。notice 是 shell 执行器与旧事件的既有类型，一并兼容。
  if (ev.type === "banner" || ev.type === "notice") {
    handlers.onBanner?.(String(ev.text || ""));
    return false;
  }
  if (ev.content) handlers.onChunk(String(ev.content), seq);
  if (ev.done) {
    handlers.onDone?.();
    return true;
  }
  return false;
}

export interface StreamOutcome {
  /** 已收到终态事件 / 出错 / 被取消，无需再续订 */
  terminal: boolean;
  /** 已消费的事件序号，用作下次订阅的 cursor */
  cursor: number;
}

/** 消费一条 SSE 响应体：逐行解析 data，派发事件；返回终态与 cursor。 */
async function consumeStageStream(
  body: ReadableStream<Uint8Array>,
  opts: ConnectStageRunOptions,
  startCursor: number
): Promise<StreamOutcome> {
  const handlers = opts.handlers;
  const reader = body.getReader();
  const dec = new TextDecoder();
  let buf = "";
  let cursor = startCursor;
  try {
    while (true) {
      if (opts.signal?.aborted) return { terminal: true, cursor };
      const { done, value } = await reader.read();
      if (done) break;
      buf += dec.decode(value, { stream: true });
      const lines = buf.split("\n");
      buf = lines.pop() || "";
      for (const line of lines) {
        const t = line.trim();
        if (!t.startsWith("data:")) continue;
        const payload = t.slice(5).trim();
        if (!payload) continue;
        let ev: any;
        try {
          ev = JSON.parse(payload);
        } catch {
          continue; // 忽略半包
        }
        cursor += 1;
        // 实时回传进度：即便流中途断开、被 abort 或组件卸载，上层也已缓存到最新序号
        opts.onCursor?.(cursor);
        if (dispatch(ev, handlers, cursor)) {
          return { terminal: true, cursor };
        }
      }
    }
  } catch (e) {
    // 切需求 / 卸载触发的 abort 不是「运行失败」，静默结束且不触发续订
    if (opts.signal?.aborted) return { terminal: true, cursor };
    handlers.onError?.(e instanceof Error ? e.message : String(e));
    return { terminal: true, cursor };
  } finally {
    // 终态 / 取消时主动 cancel 读端，避免未读完的响应体把 TCP 连接一直挂着
    try { void reader.cancel().catch(() => undefined); } catch { /* 流已关闭 */ }
    try { reader.releaseLock(); } catch { /* 流已关闭 */ }
  }
  return { terminal: false, cursor };
}

/** 需求被别的执行占着：与「本机已在跑」是两种动作，不能合并成一句错误。 */
class LockedError extends Error {
  constructor(public detail: RequirementLockDetail) {
    super(detail.message || "需求已被占用");
  }
}

/** 建任务：控制面只登记意图，不执行。重复点击返回既有任务（deduplicated）。 */
async function createTaskRun(opts: ConnectStageRunOptions): Promise<{ taskId: string; deduplicated: boolean }> {
  const params: Record<string, string> = {};
  if (opts.provider) params.provider = opts.provider;
  if (opts.model) params.model = opts.model;
  if (opts.mode) params.mode = opts.mode;
  if (opts.mode === "shell" && opts.shellCli) params.shell_cli = opts.shellCli;
  if (opts.fixMode && opts.fixMode !== "run") params.fix_mode = opts.fixMode;
  const res = await fetch("/api/agent/tasks", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      type: "stage_run",
      requirement_id: opts.requirementId,
      stage: opts.stage,
      codebase_id: opts.codebaseId || "",
      params,
    }),
    signal: opts.signal,
  } as ForgeRequestInit);
  if (!res.ok) {
    const detail = await readErrorDetail(res);
    if (res.status === 409 && detail?.code === "requirement_locked") throw new LockedError(detail);
    // 其它 409 视为「已有在跑」：交给 active 探测继续订阅，不打断用户
    if (res.status === 409) return { taskId: "", deduplicated: true };
    throw new Error(`建任务失败 HTTP ${res.status}${detail?.message ? "：" + detail.message : ""}`);
  }
  const data = await res.json();
  return { taskId: String(data?.task_id || ""), deduplicated: !!data?.deduplicated };
}

/** 刷新 / 断线后续看：找该 (需求, 阶段, 系统) 当前在跑的任务。 */
async function probeActiveTask(opts: ConnectStageRunOptions): Promise<string> {
  try {
    const p = new URLSearchParams({
      requirement_id: opts.requirementId,
      stage: opts.stage,
    });
    if (opts.codebaseId) p.set("codebase_id", opts.codebaseId);
    const res = await fetch(`/api/agent/tasks/active?${p.toString()}`, { signal: opts.signal });
    if (!res.ok) return "";
    const data = await res.json();
    return String(data?.task_id || "");
  } catch {
    return "";
  }
}

/** 构造订阅 URL：从上次消费的 seq 补发。 */
function buildTaskStreamUrl(taskId: string, afterSeq: number, clientId?: string): string {
  const p = new URLSearchParams({ after_seq: String(afterSeq) });
  if (clientId) p.set("client_id", clientId);
  return `/api/agent/tasks/${encodeURIComponent(taskId)}/stream?${p.toString()}`;
}

/** 断线后探测任务是否仍在运行（只有仍在跑才值得续订）。 */
async function probeRunning(taskId: string, signal?: AbortSignal): Promise<boolean> {
  try {
    const res = await fetch(`/api/agent/tasks/${encodeURIComponent(taskId)}`, { signal });
    if (!res.ok) return false;
    const task = await res.json();
    return ["pending", "claimed", "running"].includes(String(task?.status || ""));
  } catch {
    return false;   // 探测失败不向上抛，也不无限续订
  }
}

/** 读取错误响应体里的结构化 detail（尽力而为：读不出/不是 JSON 都返回 null）。
 *
 * 只用于**需要按 code 分流**的响应（目前是 409）。其它错误路径不看 body，
 * 免得为了一个状态码把整段响应体读进内存。 */
async function readErrorDetail(res: Response): Promise<RequirementLockDetail | null> {
  try {
    const body = await res.json();
    const d = body && typeof body === "object" ? (body.detail ?? body) : null;
    if (typeof d === "string") return { message: d };
    if (d && typeof d === "object") return d as RequirementLockDetail;
    return null;
  } catch {
    return null;
  }
}

/** 可中断退避：返回 false 表示等待期间被取消。 */function interruptibleDelay(ms: number, signal?: AbortSignal): Promise<boolean> {
  return new Promise((resolve) => {
    if (signal?.aborted) return resolve(false);
    const onAbort = () => {
      clearTimeout(timer);
      signal?.removeEventListener("abort", onAbort);
      resolve(false);
    };
    const timer = setTimeout(() => {
      signal?.removeEventListener("abort", onAbort);
      resolve(true);
    }, ms);
    signal?.addEventListener("abort", onAbort, { once: true });
  });
}

/** 连续「断开且无新事件」达此上限即停止续订，避免空转高频轮询；有进展会清零。 */
const MAX_STALE_RECONNECTS = 30;

/** 统一的阶段运行连接入口：启动运行（POST）或订阅续看（GET），并自动、有界地重连。 */
export async function connectStageRun(opts: ConnectStageRunOptions): Promise<void> {
  const { handlers, signal } = opts;
  let subscribeOnly = !!opts.subscribeOnly;
  let cursor = opts.cursor ?? 0;
  let stale = 0;

  let taskId = String(opts.taskId || "");
  while (!signal?.aborted) {
    // ① 启动：建任务（控制面不执行）。需求被别人占着 → 如实上报，不能当「已在跑」去订阅。
    if (!subscribeOnly && !taskId) {
      try {
        taskId = (await createTaskRun(opts)).taskId;
      } catch (e) {
        if (signal?.aborted) return;
        if (e instanceof LockedError) handlers.onLocked?.(e.detail);
        else handlers.onError?.(e instanceof Error ? e.message : String(e));
        return;
      }
      subscribeOnly = true;   // 建完任务后本连接只订阅，不再重复建
    }
    // ② 续看：无任务 id 时按 (需求, 阶段, 系统) 找活跃任务；找不到就直接结束。
    if (!taskId) {
      taskId = await probeActiveTask(opts);
      if (!taskId || signal?.aborted) return;
    }
    let res: Response;
    try {
      res = await fetch(buildTaskStreamUrl(taskId, cursor, opts.clientId), {
        signal,
        forgeTimeoutMs: 0,   // SSE 是长流，绝不套用普通请求超时
      } as ForgeRequestInit);
    } catch (e) {
      if (signal?.aborted) return;
      handlers.onError?.(e instanceof Error ? e.message : String(e));
      return;
    }
    if (!res.ok || !res.body) {
      if (res.status === 404) return;   // 任务已清理 / 无进行中的会话
      handlers.onError?.(`订阅任务失败 HTTP ${res.status}`);
      return;
    }
    // 到这里才算「连上了」：上层据此区分「流真的跑过」与「什么都没连上就返回」。
    opts.onOpen?.();

    const prevCursor = cursor;
    const outcome = await consumeStageStream(res.body, opts, prevCursor);
    cursor = outcome.cursor;
    if (outcome.terminal || signal?.aborted) return;

    // 非终态断开：仅当任务仍在跑才续订，且从已消费 cursor 接着看
    if (!(await probeRunning(taskId, signal)) || signal?.aborted) return;
    // 本轮收到过新事件就清零；只有「反复断开 + 零进展」才累计为空转
    const progressed = cursor > prevCursor;
    stale = progressed ? 0 : stale + 1;
    if (stale > MAX_STALE_RECONNECTS) {
      handlers.onError?.("运行流反复断开且无新事件，已停止自动续订；可刷新页面重试");
      return;
    }
    const keepGoing = await interruptibleDelay(Math.min(300 + stale * 200, 2000), signal);
    if (!keepGoing) return;
    subscribeOnly = true;
  }
}
