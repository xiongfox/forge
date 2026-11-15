import { cn } from "../lib/utils";
import type { StageReflection } from "../lib/api";
import { CheckCircle2, XCircle, Sparkles, ScanSearch, AlertTriangle, Hammer } from "lucide-react";

// 客观验证（系统实际执行命令得到的硬证据，如构建/编译是否通过）：与 LLM 反思并列展示，
// 让「编译不通过」这类事实无法被文字描述掩盖。由构建阶段注入。
export interface ObjectiveCheck {
  label: string;
  passed: boolean;
  command?: string | null;
  detail?: string;
}

// 反思条目来源标签（F8 问责徽章）：后端确定性归类，不依赖 LLM 自报。
// - section_contract / interaction_gate / objective：结构/规格/证据类问题（确定性，可自动修复）
// - llm：纯质量残差（需 AI/人工判断）
const SOURCE_META: Record<
  NonNullable<StageReflection["items"][number]["source"]>,
  { label: string; cls: string }
> = {
  met: { label: "已满足", cls: "text-emerald-700 bg-emerald-50 ring-emerald-200" },
  section_contract: { label: "章节契约", cls: "text-indigo-700 bg-indigo-50 ring-indigo-200" },
  interaction_gate: { label: "交互格式", cls: "text-cyan-700 bg-cyan-50 ring-cyan-200" },
  objective: { label: "客观验证", cls: "text-sky-700 bg-sky-50 ring-sky-200" },
  llm: { label: "质量残差", cls: "text-rose-700 bg-rose-50 ring-rose-200" },
};

// 运行后「验收反思」面板：阶段产出草稿后、保存前依据本阶段验收标准逐条评审的结论。
// 与文档类正文、构建变更清单并列，作为产出的「质量自检」常驻展示——让用户一眼看到
// 「产出是否满足验收标准」，未满足项高亮提示，必要时据改进建议重跑。
const OVERALL_META: Record<
  StageReflection["overall"],
  { label: string; badge: string; icon: typeof CheckCircle2 }
> = {
  pass: { label: "通过", badge: "text-emerald-700 bg-emerald-50 ring-emerald-200", icon: CheckCircle2 },
  partial: { label: "部分满足", badge: "text-amber-700 bg-amber-50 ring-amber-200", icon: AlertTriangle },
  fail: { label: "未满足", badge: "text-rose-700 bg-rose-50 ring-rose-200", icon: XCircle },
  unknown: { label: "未知", badge: "text-muted-foreground bg-muted ring-border", icon: AlertTriangle },
};

// 后端 JSON 解析失败时，会把原始模型输出（往往是合法 JSON）塞进 narrative 兜底。
// 这里做一次前端自救：尝试把 narrative 解析为结构化反思，让历史 / 兜底数据也能正常展示，
// 而不是把原始 JSON 直接甩给用户。模型有时把 met 写成字符串 "true"/"false"，需统一归布尔。
type RecoveredReflection = Pick<
  StageReflection,
  "overall" | "summary" | "items" | "suggestions" | "checked" | "unmet"
>;

const VALID_OVERALL = new Set(["pass", "partial", "fail", "unknown"]);
const VALID_SOURCES = new Set(["met", "section_contract", "interaction_gate", "objective", "llm"]);

function coerceMet(raw: unknown): boolean {
  if (typeof raw === "boolean") return raw;
  if (typeof raw === "string") {
    const v = raw.trim().toLowerCase();
    return v === "true" || v === "1" || v === "yes" || v === "y";
  }
  return !!raw;
}

function recoverFromNarrative(reflection: StageReflection): RecoveredReflection | null {
  if (reflection.overall !== "unknown") return null;
  const raw = reflection.narrative?.trim();
  if (!raw) return null;
  let data: any;
  try {
    data = JSON.parse(raw);
  } catch {
    return null;
  }
  if (!data || typeof data !== "object" || Array.isArray(data)) return null;

  const items = Array.isArray(data.items)
    ? data.items
        .filter((it: any) => it && typeof it === "object")
        .map((it: any) => {
          const crit = String(it.criterion ?? "").trim();
          if (!crit) return null;
          const src = String(it.source ?? "").trim().toLowerCase();
          return {
            criterion: crit,
            met: coerceMet(it.met),
            comment: String(it.comment ?? "").trim(),
            source: VALID_SOURCES.has(src)
              ? (src as StageReflection["items"][number]["source"])
              : undefined,
          };
        })
        .filter((x: any) => x !== null)
    : [];

  const rawOverall = String(data.overall ?? "").trim().toLowerCase();
  let overall: StageReflection["overall"];
  if (VALID_OVERALL.has(rawOverall)) overall = rawOverall as StageReflection["overall"];
  else if (items.length && items.every((i: { met: boolean }) => i.met)) overall = "pass";
  else if (items.length && items.some((i: { met: boolean }) => i.met)) overall = "partial";
  else if (items.length) overall = "fail";
  else overall = "unknown";

  const suggestions = Array.isArray(data.suggestions)
    ? data.suggestions.map((s: any) => String(s ?? "").trim()).filter(Boolean)
    : [];

  return {
    overall,
    summary: String(data.summary ?? "").trim(),
    items,
    suggestions,
    checked: items.length,
    unmet: items.filter((i: { met: boolean }) => !i.met).length,
  };
}

export function ReflectionPanel({
  reflection,
  objectiveChecks,
  onEditModelPlan,
}: {
  reflection: StageReflection;
  objectiveChecks?: ObjectiveCheck[];
  /** 展开本阶段「模型方案」配置区并滚动定位（页脚「去修改 ↗」） */
  onEditModelPlan?: () => void;
}) {
  // 后端 parse 失败时 overall=unknown 且原始输出落在 narrative；前端自救解析一次，
  // 用恢复出的结构化数据覆盖 overall/summary/items/suggestions，裁判 / 时间等仍取原 reflection。
  const recovered = recoverFromNarrative(reflection);
  const eff = recovered ? { ...reflection, ...recovered } : reflection;
  const meta = OVERALL_META[eff.overall] || OVERALL_META.unknown;
  const Icon = meta.icon;
  const items = eff.items || [];
  // 验收裁判身份（G5）：后端记录本次反思由谁判定、是否与生成模型同源。
  // 同模型自评（independent=false）时结论可能存在自评偏差，需显式提示，避免被当成终审判决。
  const rv = reflection.reviewer;
  const reviewerLabel =
    rv && (rv.provider || rv.model)
      ? `${rv.provider ?? "?"}/${rv.model ?? "?"}`
      : reflection.model;
  const reviewerIndependent = rv ? !!rv.independent : undefined;
  // 验收方案用的执行器（与执行方案可不同）：shell=外部 CLI，self=自研内置调用。
  // 显式展示，避免用户以为「验收一定跟着执行方式走」。
  const reviewerExec =
    rv?.execution_mode === "shell"
      ? `${rv.shell_cli === "claude" || !rv.shell_cli ? "Claude CLI" : rv.shell_cli} 执行器`
      : rv?.execution_mode === "self"
        ? "自研"
        : null;
  const reviewerDegraded = rv?.degraded_to === "self";

  return (
    <div className="rounded-lg border border-border bg-card p-3 space-y-2.5">
      {/* 标题 + 整体判定徽章 + 满足计数 */}
      <div className="flex flex-wrap items-center gap-2">
        <div className="flex items-center gap-1.5 text-[12.5px] font-bold text-muted-foreground">
          <ScanSearch className="h-4 w-4 text-brand" />
          验收反思
        </div>
        <span
          className={cn(
            "inline-flex items-center gap-1 rounded-md px-2 py-0.5 text-[12px] font-semibold ring-1",
            meta.badge,
          )}
        >
          <Icon className="h-3.5 w-3.5" />
          {meta.label}
        </span>
        {items.length > 0 && (
          <span className="text-[11.5px] text-muted-foreground">
            满足 {items.length - eff.unmet}/{items.length} 条验收标准
            {eff.unmet > 0 && `，${eff.unmet} 条待完善`}
          </span>
        )}
      </div>

      {/* 客观验证（系统实际执行命令得到的硬证据）：与 LLM 反思并列，先于逐条判定展示 */}
      {objectiveChecks && objectiveChecks.length > 0 && (
        <div className="rounded-md bg-muted p-2 ring-1 ring-border/70 space-y-1">
          <div className="flex items-center gap-1.5 text-[12px] font-semibold text-muted-foreground">
            <Hammer className="h-3.5 w-3.5" />
            客观验证（系统实跑，事实证据）
          </div>
          {objectiveChecks.map((v, i) => (
            <div key={i} className="flex items-center gap-2 text-[12px]">
              {v.passed ? (
                <CheckCircle2 className="h-3.5 w-3.5 shrink-0 text-emerald-600" />
              ) : (
                <XCircle className="h-3.5 w-3.5 shrink-0 text-rose-600" />
              )}
              <span className={cn("font-medium", v.passed ? "text-muted-foreground" : "text-rose-700")}>
                {v.label}
              </span>
              <span className={v.passed ? "text-emerald-600" : "text-rose-600"}>
                {v.passed ? "通过" : "未通过"}
              </span>
            </div>
          ))}
        </div>
      )}

      {/* 一句话整体结论 */}
      {eff.summary && (
        <p className="text-[12.5px] leading-relaxed text-muted-foreground">{eff.summary}</p>
      )}

      {/* 逐条验收标准判定 */}
      {items.length > 0 && (
        <ul className="space-y-1.5">
          {items.map((it, i) => (
            <li key={i} className="flex gap-2 text-[12.5px] leading-relaxed">
              {it.met ? (
                <CheckCircle2 className="h-4 w-4 shrink-0 text-emerald-600 mt-0.5" />
              ) : (
                <XCircle className="h-4 w-4 shrink-0 text-rose-600 mt-0.5" />
              )}
              <div className="min-w-0">
                <span className={cn("font-medium", it.met ? "text-muted-foreground" : "text-rose-700")}>
                  {it.criterion}
                </span>
                {/* F8 问责徽章：标注该验收项的来源（确定性分类），未达标项据此区分
                    「结构/规格问题（可自动修复）」与「质量残差（需判断）」 */}
                {it.source && SOURCE_META[it.source] && (
                  <span
                    className={cn(
                      "ml-1.5 inline-flex items-center rounded px-1.5 py-0.5 text-[10px] font-semibold ring-1 align-middle",
                      SOURCE_META[it.source].cls
                    )}
                    title={
                      it.source === "llm"
                        ? "纯质量残差：需 AI / 人工判断，不在自动修复范围内"
                        : "结构 / 规格 / 证据类问题：可由确定性规则自动修复"
                    }
                  >
                    {SOURCE_META[it.source].label}
                  </span>
                )}
                {it.comment && (
                  <span className="text-muted-foreground"> —— {it.comment}</span>
                )}
              </div>
            </li>
          ))}
        </ul>
      )}

      {/* JSON 解析失败时的原始反思文本兜底：仅当 overall=unknown 且无法从 narrative 自救时才展示 */}
      {reflection.overall === "unknown" && reflection.narrative && !recovered && (
        <pre className="whitespace-pre-wrap rounded-md bg-muted p-2 text-[12px] leading-relaxed text-muted-foreground border border-border">
          {reflection.narrative}
        </pre>
      )}

      {/* 改进建议 */}
      {eff.suggestions && eff.suggestions.length > 0 && (
        <div className="rounded-md bg-amber-50/60 p-2 ring-1 ring-amber-200/70">
          <div className="flex items-center gap-1.5 text-[12px] font-semibold text-amber-700">
            <Sparkles className="h-3.5 w-3.5" />
            改进建议
          </div>
          <ul className="mt-1 space-y-0.5">
            {eff.suggestions.map((s, i) => (
              <li key={i} className="text-[12px] leading-relaxed text-amber-800">· {s}</li>
            ))}
          </ul>
        </div>
      )}

      {/* 页脚：裁判身份（含独立性）+ 生成时间 + 决策确认后的局部重验标记 */}
      {(reviewerLabel || reflection.generated_at || reflection.revalidated_at) && (
        <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-[11px] text-muted-foreground">
          {reviewerLabel && (
            <span className="inline-flex flex-wrap items-center gap-1">
              验收裁判
              <code className="rounded bg-muted px-1 py-px">{reviewerLabel}</code>
              {reviewerExec && (
                <span className="inline-flex items-center rounded px-1 py-0.5 text-[10px] text-foreground/70 bg-muted/70 ring-1 ring-border">
                  {reviewerExec}
                </span>
              )}
              {reviewerDegraded && (
                <span
                  className="inline-flex items-center gap-0.5 rounded px-1 py-0.5 text-[10px] font-semibold text-amber-700 bg-amber-50 ring-1 ring-amber-200"
                  title="验收执行器启动失败（CLI 未安装 / 预算超限 / 代理不可达），已自动降级为自研同模型重跑；结论有效，但执行方式与配置不一致"
                >
                  <AlertTriangle className="h-3 w-3" />
                  已降级自研
                </span>
              )}
              {reviewerIndependent === true && (
                <span className="inline-flex items-center gap-0.5 rounded px-1 py-0.5 text-[10px] font-semibold text-emerald-700 bg-emerald-50 ring-1 ring-emerald-200">
                  <CheckCircle2 className="h-3 w-3" />
                  独立裁判
                </span>
              )}
              {/* 本轮事实：这个结论当时确实由同模型自评产生，改配置也不会追溯改写它。
                  所以用中性徽标陈述事实，不做成可撤销的告警；要改的是「下一轮」，
                  由旁边的「去修改 ↗」直达模型方案配置区。 */}
              {reviewerIndependent === false && (
                <span className="inline-flex flex-wrap items-center gap-1">
                  <span
                    title="本轮验收由与生成相同的模型判定，结论可能存在自评偏差；下方「模型方案」可调整下一轮的配置"
                    className="inline-flex items-center gap-0.5 rounded px-1 py-0.5 text-[10px] font-medium text-muted-foreground bg-muted ring-1 ring-border"
                  >
                    本轮为同模型自评
                  </span>
                  {onEditModelPlan && (
                    <button
                      type="button"
                      onClick={onEditModelPlan}
                      className="inline-flex items-center gap-0.5 rounded px-1 py-0.5 text-[10px] font-semibold text-info-text hover:bg-info-soft focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-1 focus-visible:outline-info"
                      title="展开本阶段的「模型方案」配置，调整下一轮的验收模型"
                    >
                      去修改 ↗
                    </button>
                  )}
                </span>
              )}
            </span>
          )}
          {reviewerLabel && reflection.generated_at && <span> · </span>}
          {reflection.generated_at && <span>{new Date(reflection.generated_at).toLocaleString("zh-CN")}</span>}
          {reflection.revalidated_at && (
            <span className="text-emerald-600 dark:text-emerald-400">
              · 决策确认后已重验未达标项
            </span>
          )}
        </div>
      )}
    </div>
  );
}
