import { useMemo, type ReactNode } from "react";
import {
  Activity, AlertTriangle, CheckCircle2, ChevronRight, GitBranch, Layers,
  ListTodo, Plus, RefreshCw, RotateCcw, MessageSquareCode,
} from "lucide-react";
import { cn, fmtDate } from "../lib/utils";
import { stageLabel } from "../lib/stageView";
import { summarizeRequirements } from "../lib/reqStats";
import { Badge, Button, Card, Hint } from "./ui";
import { GateMetricsCard } from "./GateMetricsCard";
import type { RequirementSummary } from "../lib/api";

/**
 * 首页工作台（未选中需求时展示）。
 *
 * 设计意图：不做"请你从左侧选一个需求"的空态，而是把首页当成值班看板——
 * 概览（总 / 进行中 / 待确认 / 需重跑）+ 待我处理（卡在门禁或需重跑的需求）+ 最近需求
 * + 默认管道预览。所有数字都来自 `/api/requirements/summary`，不额外发请求。
 *
 * 待确认 / 需重跑依赖后端 summary 的 pending_count / stale_count（跨系统聚合）；
 * 老后端不返回这两个字段时按 0 处理，页面自动退化为"概览 + 最近需求"。
 *
 * 设计（与全站 design token 对齐）：
 * - 页面级 header（不包卡片）→ 运行概览 → 待我处理 / 最近需求 → 默认管道，四级信息层级。
 *   此前所有区块都是同一个 rounded-xl 卡片、权重完全相等，看不出先看哪里。
 * - 概览四项口径不同（需求数 vs 事项数 / 阶段数），每张卡补一行 note 写明统计口径；
 *   「需重跑」从 warn 黄改回 bad 红，与 lib/stageView.ts 的五档状态色一致。
 * - 卡点徽标统一走 Badge tone，不再出现「列表里是灰、概览里是黄」的同物异色。
 * - 字号收口到 11 / 12 / 13 / 18 / 26，字重只用 400 / 500；管道阶段补 01.. 编号，
 *   与流程编排页的节点编号一一对应。
 * - 主区 App.tsx 已有 p-4，这里不再叠加 px-4，避免左右双倍内边距。
 */
export function HomeWorkbench({
  summaries, pipeline, lastReq,   onSelect, onNew, onBrowse, onContinue,
  onOpenStageTemplates, showGateMetrics,
}: {
  summaries: RequirementSummary[];
  /** 默认阶段管道（catalog 顺序），用于让新用户 3 秒看懂产品形态 */
  pipeline: { id: string; order: number; name: string }[];
  /** 上次选中的需求：自动恢复失败时才作为手动入口出现 */
  lastReq: RequirementSummary | null;
  onSelect: (id: string, focusStage?: string | null) => void;
  onNew: () => void;
  onBrowse: () => void;
  onContinue: (id: string) => void;
  /** 仅管理员传入：默认管道区块的「管理默认模板」一级入口（与顶栏按钮同一回调） */
  onOpenStageTemplates?: () => void;
  /** 仅管理员：显示「门禁有效性」卡（效果度量 UI，数据来自 /api/effect-metrics） */
  showGateMetrics?: boolean;
}) {
  // 需求分桶（进行中 / 已完成 / 未开始）与顶栏摘要、侧栏筛选同源：
  // 全部走 lib/reqStats.ts → lib/stageState.ts 的 deriveRequirementExec，
  // 不再在本页另写一份 confirmed/total 组合条件（硬约束 3「单一判据源」）。
  // 「进行中」= doing + error（需重跑 / 已驳回同样属于未收口），与顶栏口径一致。
  const stats = useMemo(() => {
    const b = summarizeRequirements(summaries);
    let pending = 0, stale = 0;
    for (const s of summaries) {
      pending += s.pending_count ?? 0;
      stale += s.stale_count ?? 0;
    }
    return { ...b, pending, stale };
  }, [summaries]);

  // 待我处理：有待确认事项或需重跑阶段的需求，按卡点数量降序（最多 3 条，避免首页变列表页）
  const blocked = useMemo(
    () => summaries
      .map((s) => ({ s, score: (s.pending_count ?? 0) + (s.stale_count ?? 0) }))
      .filter((x) => x.score > 0)
      .sort((a, b) => b.score - a.score)
      .slice(0, 3)
      .map((x) => x.s),
    [summaries],
  );
  // 最近需求：按创建时间倒序，并排除已在「待我处理」里出现的需求（同一需求不在首屏列两遍）
  const recent = useMemo(() => {
    const blockedIds = new Set(blocked.map((s) => s.id));
    return [...summaries]
      .filter((s) => !blockedIds.has(s.id))
      .sort((a, b) => (b.created_at || "").localeCompare(a.created_at || ""))
      .slice(0, 3);
  }, [summaries, blocked]);

  return (
    <div className="mx-auto max-w-5xl space-y-6 pb-2">
      {/* 页面头：标题 / 价值说明 + 两个主操作，独立成层，不再与统计卡同权重 */}
      <header className="flex flex-wrap items-start justify-between gap-x-6 gap-y-3">
        <div className="flex min-w-0 items-start gap-3">
          <div className="flex h-11 w-11 shrink-0 items-center justify-center rounded-xl bg-brand/10 text-brand ring-1 ring-inset ring-brand/15">
            <GitBranch className="h-5 w-5" aria-hidden="true" />
          </div>
          <div className="min-w-0">
            <p className="text-[11px] font-medium tracking-[.08em] text-fg-3">工作台 · 概览</p>
            <h2 className="mt-0.5 text-[18px] font-medium leading-tight text-foreground">
              从一个需求开始
            </h2>
            <p className="mt-1.5 max-w-xl text-[12px] leading-relaxed text-fg-2">
              每个需求按可编排的阶段管道推进：逐阶段产出、逐级确认后解锁下游，不用的阶段可随时移除、也能改序或新增。
            </p>
          </div>
        </div>
        <div className="flex shrink-0 flex-wrap items-center gap-2 pt-1">
          <Button size="sm" variant="primary" onClick={onNew}>
            <Plus className="h-3.5 w-3.5" aria-hidden="true" /> 新建需求
          </Button>
          {stats.total > 0 && (
            <Button size="sm" variant="outline" onClick={onBrowse}>
              浏览已有需求（{stats.total}）
            </Button>
          )}
        </div>
      </header>

      {/* 恢复上下文单独一行：与主操作分开，避免三个按钮挤成一行分不清主次 */}
      {lastReq && (
        <button
          type="button"
          onClick={() => onContinue(lastReq.id)}
          className="group -mt-3 inline-flex max-w-full items-center gap-1.5 rounded-md text-[12px] text-fg-2 transition-colors hover:text-brand"
        >
          <RotateCcw className="h-3 w-3 shrink-0" aria-hidden="true" />
          <span className="truncate">继续上次：{lastReq.name}</span>
          <ChevronRight className="h-3 w-3 shrink-0 text-fg-3 transition-transform group-hover:translate-x-0.5" aria-hidden="true" />
        </button>
      )}

      {stats.total > 0 && (
        <>
          {/* 运行概览：四项口径不同，逐张注明统计单位，避免被误读成可加总的分布 */}
          <section aria-labelledby="wb-overview-title">
            <SectionTitle
              id="wb-overview-title"
              icon={<Activity className="h-3.5 w-3.5 text-fg-3" aria-hidden="true" />}
              title="运行概览"
              hint="数字来自需求列表聚合，无需切换需求即可判断今天该先看哪里"
            />
            <div className="mt-2.5 grid grid-cols-2 gap-3 sm:grid-cols-4">
              <Stat label="需求总数" value={stats.total} unit="个" note={`已完成 ${stats.done} 个`}
                icon={<Layers className="h-3.5 w-3.5" aria-hidden="true" />} />
              {/* 警示色只在真有值时出现：0 是「没有」不是「有问题」，
                  否则两个彩色 0 会盖过真实数字，还和下方「进展正常」自相矛盾。 */}
              <Stat label="进行中" value={stats.doing} unit="个"
                note={stats.error > 0 ? `未收口 · ${stats.error} 个异常` : "未收口的需求"}
                tone={stats.doing > 0 ? "info" : "neutral"}
                icon={<Activity className="h-3.5 w-3.5" aria-hidden="true" />} />
              <Stat label="待确认事项" value={stats.pending} unit="项" note="跨需求累计"
                tone={stats.pending > 0 ? "warn" : "neutral"}
                icon={<ListTodo className="h-3.5 w-3.5" aria-hidden="true" />} />
              <Stat label="需重跑阶段" value={stats.stale} unit="个" note="上游变更后失效"
                tone={stats.stale > 0 ? "bad" : "neutral"}
                icon={<RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />} />
            </div>
          </section>

          {/* 两栏不再强制等高：左侧「待我处理」常为空态，强行撑到右侧高度会留出大片空白，
              视线第一落点反而是全屏信息量最低的那块。 */}
          <div className="grid items-start gap-4 md:grid-cols-2">
            {/* 待我处理：把散落在各需求的卡点提到首屏 */}
            <Card role="region" aria-labelledby="wb-blocked-title">
              <div className="flex items-center gap-2 border-b border-border px-3.5 py-2.5">
                {/* 图标跟着语义走：没有卡点时是「一切正常」的确认色，不是警告三角 */}
                {blocked.length > 0 ? (
                  <AlertTriangle className="h-3.5 w-3.5 text-warn-line" aria-hidden="true" />
                ) : (
                  <CheckCircle2 className="h-3.5 w-3.5 text-ok-line" aria-hidden="true" />
                )}
                <h3 id="wb-blocked-title" className="text-[13px] font-medium text-foreground">待我处理</h3>
                <Badge tone={blocked.length > 0 ? "warn" : "ok"}>{blocked.length} 个需求</Badge>
                <span className="ml-auto text-[11px] text-fg-3">按卡点数排序</span>
              </div>
              <div className="p-1.5">
                {blocked.length === 0 ? (
                  <p className="flex items-center gap-1.5 px-2 py-4 text-[12px] text-fg-2">
                    <CheckCircle2 className="h-3.5 w-3.5 text-ok-line" aria-hidden="true" />
                    没有卡住的事项，进展正常。
                  </p>
                ) : (
                  blocked.map((s) => {
                    // 直达阶段：副行说清「卡在哪」，点击直接落到卡点阶段卡
                    // （pending_stage 由后端 summary 下发：首个有待确认事项的阶段 id）
                    const stageLabel = s.pending_stage
                      ? (pipeline.find((p) => p.id === s.pending_stage)?.name
                         || s.pending_stage)
                      : null;
                    const subline = stageLabel
                      ? `卡在 ${stageLabel} · 待确认 ${s.pending_count ?? 0} 项，点击直达`
                      : `有 ${s.stale_count ?? 0} 个阶段需重跑，点击处理`;
                    return (
                    <button
                      key={s.id}
                      type="button"
                      onClick={() => onSelect(s.id, s.pending_stage || undefined)}
                      title={`打开「${s.name}」${stageLabel ? `并定位到 ${stageLabel}` : "处理卡点"}`}
                      aria-label={`打开「${s.name}」处理卡点`}
                      className="group flex w-full items-center gap-2 rounded-lg px-2.5 py-2 text-left transition-colors hover:bg-muted"
                    >
                      <span className="min-w-0 flex-1">
                        <span className="block truncate text-[13px] font-medium text-foreground">{s.name}</span>
                        <span className="mt-0.5 block truncate text-[11px] text-fg-3">
                          {subline}
                        </span>
                      </span>
                      {(s.pending_count ?? 0) > 0 && (
                        <Badge tone="warn">待确认 {s.pending_count}</Badge>
                      )}
                      {(s.stale_count ?? 0) > 0 && (
                        <Badge tone="bad">需重跑 {s.stale_count}</Badge>
                      )}
                      <ChevronRight className="h-3.5 w-3.5 shrink-0 text-fg-3 group-hover:text-brand" aria-hidden="true" />
                    </button>
                    );
                  })
                )}
              </div>
            </Card>

            {/* 最近需求：继续手头工作的最短路径 */}
            <Card role="region" aria-labelledby="wb-recent-title">
              <div className="flex items-center gap-2 border-b border-border px-3.5 py-2.5">
                <h3 id="wb-recent-title" className="text-[13px] font-medium text-foreground">最近需求</h3>
                <button
                  type="button"
                  onClick={onBrowse}
                  className="ml-auto inline-flex items-center gap-0.5 rounded text-[11px] text-fg-2 transition-colors hover:text-brand"
                >
                  全部 <ChevronRight className="h-3 w-3" aria-hidden="true" />
                </button>
              </div>
              <div className="p-1.5">
                {recent.length === 0 && (
                  <p className="px-2 py-4 text-[12px] text-fg-2">其余需求都在「待我处理」中。</p>
                )}
                {recent.map((s) => {
                  // total=0 表示还没生成生效阶段，不等于「进度 0%」：
                  // 不画空进度条、不写 0/0，改说「尚未编排阶段」——把「没有」当成 0 上报
                  // 会让分母为 0 的需求看起来像「一个阶段都没确认」（硬约束 7 不编数）。
                  const hasStages = s.total > 0;
                  const pct = hasStages ? Math.round((s.confirmed / s.total) * 100) : 0;
                  return (
                    <button
                      key={s.id}
                      type="button"
                      onClick={() => onSelect(s.id)}
                      title={hasStages
                        ? `打开「${s.name}」· 已确认 ${s.confirmed} / ${s.total} 个阶段`
                        : `打开「${s.name}」· 尚未生成阶段管道`}
                      className="group flex w-full items-center gap-3 rounded-lg px-2.5 py-2 text-left transition-colors hover:bg-muted"
                    >
                      <span className="min-w-0 flex-1">
                        <span className="block truncate text-[13px] font-medium text-foreground">{s.name}</span>
                        <span className="mt-0.5 block truncate text-[11px] text-fg-3">
                          {fmtDate(s.created_at) || "—"}
                        </span>
                      </span>
                      {hasStages ? (
                        <>
                          <span
                            role="progressbar"
                            aria-label={`「${s.name}」阶段确认进度`}
                            aria-valuemin={0} aria-valuemax={100} aria-valuenow={pct}
                            className="h-1.5 w-14 shrink-0 overflow-hidden rounded-full bg-muted"
                          >
                            <span
                              className={cn("block h-full rounded-full", pct >= 100 ? "bg-ok-line" : "bg-brand")}
                              style={{ width: `${pct}%` }}
                            />
                          </span>
                          <span className="shrink-0 text-[11px] tabular-nums text-fg-2">
                            {s.confirmed}/{s.total}
                          </span>
                        </>
                      ) : (
                        <span className="shrink-0 text-[11px] text-fg-3">尚未编排阶段</span>
                      )}
                      <ChevronRight className="h-3.5 w-3.5 shrink-0 text-fg-3 group-hover:text-brand" aria-hidden="true" />
                    </button>
                  );
                })}
              </div>
            </Card>
          </div>
        </>
      )}

      {/* 无需求时的上手引导：空态不能只有一句口号和一个按钮 */}
      {stats.total === 0 && (
        <section aria-label="上手步骤" className="grid gap-3 sm:grid-cols-3">
          {[
            ["1", "创建需求", "粘贴需求文档，或直接描述要做什么"],
            ["2", "逐级确认", "每个阶段产出后确认，才解锁下游阶段"],
            ["3", "自由编排", "依赖、启停、并行与阶段内容都按需求调整"],
          ].map(([no, title, desc]) => (
            <div key={no} className="rounded-xl border border-border bg-card px-3.5 py-3">
              <div className="flex items-baseline gap-2">
                <span className="text-[11px] tabular-nums text-brand">{no}</span>
                <span className="text-[13px] font-medium text-foreground">{title}</span>
              </div>
              <p className="mt-1.5 text-[11px] leading-relaxed text-fg-2">{desc}</p>
            </div>
          ))}
        </section>
      )}

      {/* 门禁有效性（仅管理员）：拦截→建议→重跑闭环的效果自证入口。
          数据独立请求 /api/effect-metrics（summary 不带），管理员首页一张卡。 */}
      {showGateMetrics && <GateMetricsCard />}

      {/* 默认管道预览：编号与流程编排页节点一一对应，让新用户不用点开弹窗就知道产品怎么跑。
          样式与上方两张卡统一为实线卡片——虚线在本站是「空态 / 提示」的专用语言，
          这里承载的是实体内容（阶段序列 + 管理按钮），不应占用同一视觉符号。 */}
      {pipeline.length > 0 && (
        <section aria-labelledby="wb-pipeline-title" className="rounded-xl border border-border bg-card shadow-sm px-3.5 py-3">
          <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
            <GitBranch className="h-3.5 w-3.5 shrink-0 self-center text-brand" aria-hidden="true" />
            <h3 id="wb-pipeline-title" className="text-[13px] font-medium text-foreground">默认阶段管道</h3>
            <span className="text-[11px] text-fg-3">新建需求即按此顺序推进，之后可按需求单独编排</span>
            {/* 上下文一级入口：看到默认管道就能一步去改默认模板，不必先想起 ⌘K 或头像菜单 */}
            {onOpenStageTemplates && (
              <Button size="sm" variant="outline" className="ml-auto"
                title="阶段模板管理 · 维护新需求的默认提示词 / 验收标准 / 关联技能（仅管理员，不影响已有需求）"
                onClick={onOpenStageTemplates}>
                <MessageSquareCode className="h-3.5 w-3.5" /> 管理默认模板
              </Button>
            )}
          </div>
          <ol className="mt-3 flex flex-wrap items-center gap-1.5">
            {pipeline.map((s, i) => (
              <li key={s.id} className="flex items-center gap-1.5">
                {i > 0 && <ChevronRight className="h-3 w-3 text-fg-3" aria-hidden="true" />}
                <span className="inline-flex items-center gap-1.5 rounded-lg border border-border bg-muted px-2 py-1">
                  <span className="text-[11px] tabular-nums text-fg-3">{String(i + 1).padStart(2, "0")}</span>
                  <span className="text-[12px] font-medium text-foreground">{stageLabel(s)}</span>
                </span>
              </li>
            ))}
          </ol>
          <Hint className="mt-2.5">
            上方为系统默认顺序；各需求的实际流程可在「流程编排」里增删阶段、连线，或移除不用的阶段。
          </Hint>
        </section>
      )}
    </div>
  );
}

/** 区块标题：图标 + 标题 + 口径说明（+ 可选右侧操作），全站通用的一行式小标题 */
function SectionTitle({ id, icon, title, hint, action }: {
  id?: string; icon?: ReactNode; title: string; hint?: string; action?: ReactNode;
}) {
  return (
    <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
      {icon}
      <h3 id={id} className="text-[13px] font-medium text-foreground">{title}</h3>
      {hint && <span className="text-[11px] text-fg-3">{hint}</span>}
      {action && <div className="ml-auto">{action}</div>}
    </div>
  );
}

type StatTone = "neutral" | "info" | "warn" | "bad";
const STAT_TONE: Record<StatTone, { value: string; icon: string }> = {
  neutral: { value: "text-foreground", icon: "text-fg-3" },
  info: { value: "text-info-text", icon: "text-info-line" },
  warn: { value: "text-warn-text", icon: "text-warn-line" },
  bad: { value: "text-bad-text", icon: "text-bad-line" },
};

/** 概览卡：数字 + 单位 + 统计口径。note 是刻意的——四项口径不同，不写会被当成可加总的分布。 */
function Stat({ label, value, unit, note, tone = "neutral", icon }: {
  label: string; value: number; unit: string; note: string;
  tone?: StatTone; icon: ReactNode;
}) {
  const t = STAT_TONE[tone];
  return (
    <Card className="px-3.5 py-3">
      <div className="flex items-center justify-between gap-2">
        <span className="text-[11px] text-fg-2">{label}</span>
        <span className={cn("shrink-0", t.icon)}>{icon}</span>
      </div>
      <div className="mt-2 flex items-baseline gap-1">
        <span
          aria-label={`${label}：${value} ${unit}`}
          className={cn("text-[26px] font-medium leading-none tabular-nums tracking-tight", t.value)}
        >
          {value}
        </span>
        <span className="text-[11px] text-fg-3">{unit}</span>
      </div>
      <p className="mt-2 truncate text-[11px] text-fg-3" title={note}>{note}</p>
    </Card>
  );
}
