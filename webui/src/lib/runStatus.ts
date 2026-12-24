/**
 * 运行结果的展示口径（失败信息落地的前端唯一入口）。
 *
 * 背景（2026-11-18 P0）：后端 stage_runs 一直有事实（attempt_no / failure_reason /
 * interrupted / 起止时间），但此前只有 /api/run-metrics 用它，前端一个字段都没接 →
 * 运行失败只剩一枚 3 秒 toast（useStageRun → ui.tsx 的 setTimeout(3000)）。
 * 用户事后无法回答三个问题：**为什么失败 / 试了几次 / 是不是被打断了**。
 *
 * 口径约定：
 * 1. **只认后端归一化的 result**（runs_store.summarize_run），前端不自行组合
 *    status / outcome——否则又是一套平行口径，必然漂移。
 * 2. 运行维度与阶段产出状态（status：未运行 / 草稿待确认 / 已确认 / 已驳回）**正交**：
 *    失败不把阶段改成「已驳回」，而是叠加一条留痕。产出状态由 stageState.ts 说了算。
 * 3. 归因文案（failure_reason → 中文）只在本模块维护一处，徽标 / 详情条 / tooltip 共用。
 */

import { fmtDate } from "./utils";
import type { RunSummary } from "./api";

/** 后端 10 值 failure_reason 的中文标签（唯一映射处；后端给的是码，前端给的是话） */
const FAILURE_REASON_LABELS: Record<string, string> = {
  timeout: "执行超时",
  cancelled: "运行被取消",
  nonzero_exit: "执行器非零退出",
  parse_miss: "输出解析失败",
  truncated: "输出被截断",
  upstream_error: "上游阶段异常",
  zero_output: "零产出（没拿到任何内容）",
  contract_unmet: "验收标准未满足",
  ctx_exceeded: "超出上下文预算（已拦截）",
  eta_exceed: "超出时长预算（已拦截）",
};

/** 结果 → 语气。与 stageState.ts 的 5 档语义色对齐，不引入新色 */
export type RunNoticeTone = "bad" | "warn" | "ok" | "brand" | "muted";

const RESULT_META: Record<
  string,
  { label: string; tone: RunNoticeTone; notice: boolean }
> = {
  running:     { label: "运行中",   tone: "brand", notice: false },
  success:     { label: "成功",     tone: "ok",    notice: false },
  partial:     { label: "部分完成", tone: "warn",  notice: true  },
  degraded:    { label: "降级完成", tone: "warn",  notice: true  },
  failed:      { label: "运行失败", tone: "bad",   notice: true  },
  blocked:     { label: "被拦截",   tone: "warn",  notice: true  },
  cancelled:   { label: "已取消",   tone: "warn",  notice: true  },
  interrupted: { label: "已中断",   tone: "warn",  notice: true  },
  unknown:     { label: "状态未知", tone: "muted", notice: false },
};

export interface RunNotice {
  tone: RunNoticeTone;
  /** 徽标短文案（阶段卡标题栏 / 流程进度节点旁） */
  label: string;
  /** 窄栏短文案（右侧流程进度节点下方一行，如「运行失败 · 第 2 次」） */
  short: string;
  /** 详情条标题 */
  title: string;
  /** 详情条正文：次数 · 耗时 · 时间 · 原始细节 */
  detail: string;
  /** tooltip 全文（窄栏截断时的完整信息） */
  tooltip: string;
  /**
   * 附加入口类型。卡片据此在详情条右侧补一个动作按钮——提示必须和能解决问题的
   * 入口在一起，只写现象不给点开的地方，等于把问题留在原地。
   *  - conflict：产出未生效 → 「查看待决版本」
   *  - build_sandbox：构建副本待处理 → 「处理构建副本」（滚动到副本面板）
   */
  kind?: "conflict" | "build_sandbox";
}

/** 耗时格式化：毫秒 → 「820ms / 12.4s / 2m14s」。缺值给空串，不编造 */
export function fmtDuration(ms?: number | null): string {
  if (ms == null || !isFinite(ms)) return "";
  if (ms < 1000) return `${Math.round(ms)}ms`;
  const s = ms / 1000;
  if (s < 60) return `${s.toFixed(1)}s`;
  const m = Math.floor(s / 60);
  const rest = Math.round(s % 60);
  return `${m}m${rest}s`;
}

/** 失败归因的中文标签；未知码原样透出（不吞、不猜） */
export function failureReasonLabel(code?: string | null): string {
  if (!code) return "";
  return FAILURE_REASON_LABELS[code] || code;
}
/**
 * 「跑完了但产出没生效」的独立留痕。
 *
 * 触发条件：服务端落库时判定本次正文与更新版本并发冲突 → 正文进 conflict 版本、
 * **指针不移动**（这是 forge 写栅栏的正确选择：不覆盖别人的产出）。代价是用户
 * 看到「运行成功」，实际正文还是旧的。这条提示就是那个代价的对冲——
 * 不给它，安全性就变成了静默失败。
 */
function conflictNotice(run: RunSummary, conflicts: number): RunNotice {
  const when = fmtDate(run.finished_at || run.started_at || undefined);
  const dur = fmtDuration(run.duration_ms);
  const bits = [dur && `耗时 ${dur}`, when].filter(Boolean).join(" · ");
  const title = "本次产出未生效";
  const detail = [
    `有 ${conflicts} 条产出与更新版本冲突，已留作「待决」版本，正文未变更`,
    bits,
    "在「历史版本」里对比后采用",
  ].filter(Boolean).join(" · ");
  return {
    tone: "warn",
    label: "产出待决",
    short: "产出待决",
    title,
    detail,
    tooltip: `${title}\n${detail}`,
    kind: "conflict",
  };
}

/**
 * 由最近一次运行生成「留痕提示」。
 *
 * 返回 null = 无需留痕（还没跑过 / 运行中 / 成功且无冲突 / 状态未知）。
 * 有提示时：徽标 + 详情条共用同一份文案，保证两处说的不是两件事。
 */
export function runNotice(run?: RunSummary | null): RunNotice | null {
  if (!run) return null;
  const meta = RESULT_META[run.result] || RESULT_META.unknown;
  const conflicts = run.result_conflicts || 0;
  // 先于 notice 判据：`success` 本来不提示，但「成功却没生效」必须提示，
  // 否则这条路径只能靠用户主动点开「历史版本」才发现。
  if (conflicts > 0 && !meta.notice) return conflictNotice(run, conflicts);
  if (!meta.notice) return null;

  const when = fmtDate(run.finished_at || run.started_at || undefined);
  const dur = fmtDuration(run.duration_ms);
  const reason = failureReasonLabel(run.failure_reason);
  const attempts = run.attempts > 1 ? `第 ${run.attempts} 次尝试` : "第 1 次尝试";
  const detailBits = [
    attempts,
    dur && `耗时 ${dur}`,
    when,
    // 失败/拦截同时还有冲突时不能吞掉冲突计数：两条事实都要说
    conflicts > 0 && `另有 ${conflicts} 条产出未生效`,
  ].filter(Boolean).join(" · ");
  // reason_detail 与 failure_reason 相同时不重复展示（避免「… · upstream_error」这种冗余）
  let raw = (run.reason_detail || "").trim();
  if (raw && raw === (run.failure_reason || "")) raw = "";
  // 正文可能很长（错误栈 / CLI 输出）：卡片上截断展示，全文进 tooltip
  const shownRaw = raw.length > 120 ? `${raw.slice(0, 120)}…` : raw;

  // 构建副本待处理：本质是「未执行即拦截」，不是一次运行失败——
  // 标题要说清该去处理什么，别让用户照着「被拦截」去上游找原因。
  const sandboxPending = run.result === "blocked" && run.blocked_type === "build_sandbox_pending";

  let title = meta.label;
  if (run.result === "failed") title = reason ? `运行失败：${reason}` : "运行失败";
  else if (run.result === "blocked") {
    title = sandboxPending ? "运行被拦截：构建副本待处理" : "运行被拦截";
  } else if (run.result === "cancelled") title = "运行已取消";
  else if (run.result === "interrupted") title = "运行已中断";
  else if (run.result === "degraded") title = "运行降级完成";
  else if (run.result === "partial") title = "运行部分完成";

  const detail = shownRaw ? `${detailBits} · ${shownRaw}` : detailBits;
  const short = run.attempts > 1 ? `${meta.label} · 第 ${run.attempts} 次` : meta.label;
  return {
    tone: meta.tone,
    label: meta.label,
    short,
    title,
    detail,
    tooltip: [title, detail, raw && raw !== shownRaw ? raw : ""].filter(Boolean).join("\n"),
    ...(sandboxPending ? { kind: "build_sandbox" as const } : {}),
  };
}
