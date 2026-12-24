import { useState } from "react";
import { CheckCircle2, XCircle, CircleSlash, ChevronDown, Terminal, Hammer } from "lucide-react";
import { cn } from "../lib/utils";

export interface BuildCheckRepo {
  repo: string;
  command?: string | null;
  // passed=null + inconclusive=true：缺依赖 / 缺工具链 / setup 未成功「验不了」，不是「未通过」（红线 6 不编数）
  passed?: boolean | null;
  inconclusive?: boolean;
  // 环境预检缺失的工具链（inconclusive 时给出）
  missing_tools?: string[];
  exit_code?: number;
  stdout_tail?: string;
  stderr_tail?: string;
  output_tail?: string;
  error?: string;
  skipped?: string;
}

export interface BuildCheck {
  checked: boolean;
  per_repo: BuildCheckRepo[];
}

function RepoRow({ r }: { r: BuildCheckRepo }) {
  const [open, setOpen] = useState(false);
  const skipped = !!r.skipped;
  const inconclusive = !!r.inconclusive && r.passed == null;
  const passed = r.passed === true;
  const failed = !skipped && !inconclusive && r.passed === false;
  // error 单独呈现（三态里的「验不了」原因就在里面）；输出摘要是命令真的跑过才有的 tail
  const tail = r.output_tail || r.stderr_tail || "";

  const badge = skipped ? (
    <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded-full text-[11px] font-medium bg-muted text-muted-foreground">
      <CircleSlash className="h-3 w-3" /> 跳过
    </span>
  ) : inconclusive ? (
    <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded-full text-[11px] font-medium bg-warn-soft text-warn-text">
      <CircleSlash className="h-3 w-3" /> 验不了
    </span>
  ) : passed ? (
    <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded-full text-[11px] font-medium bg-emerald-50 text-emerald-700">
      <CheckCircle2 className="h-3 w-3" /> 通过
    </span>
  ) : (
    <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded-full text-[11px] font-medium bg-rose-50 text-rose-700">
      <XCircle className="h-3 w-3" /> 未通过
    </span>
  );

  return (
    <div
      className={cn(
        "rounded-lg border p-3",
        skipped ? "border-border bg-muted/50"
          : inconclusive ? "border-warn-line bg-warn-soft/40"
          : passed ? "border-emerald-200 bg-emerald-50/40"
          : "border-rose-200 bg-rose-50/40",
      )}
    >
      <div className="flex items-center justify-between gap-2">
        <div className="flex items-center gap-2 min-w-0">
          <Terminal className="h-3.5 w-3.5 text-muted-foreground shrink-0" />
          <span className="font-mono text-[13px] text-muted-foreground truncate">{r.repo}</span>
          {badge}
        </div>
        {r.command && (
          <button
            onClick={() => setOpen((v) => !v)}
            className="inline-flex items-center gap-0.5 text-[11px] text-muted-foreground hover:text-muted-foreground shrink-0"
          >
            <ChevronDown className={cn("h-3 w-3 transition", open && "rotate-180")} /> 命令
          </button>
        )}
      </div>
      {skipped ? (
        <p className="mt-1.5 text-[12px] text-muted-foreground">{r.skipped}</p>
      ) : (
        <>
          {r.command && (
            <p className="mt-1.5 font-mono text-[11px] text-muted-foreground break-all">{r.command}</p>
          )}
          {typeof r.exit_code === "number" && (
            <p className="mt-1 text-[11px] text-muted-foreground">退出码：{r.exit_code}</p>
          )}
          {r.error && (
            <p
              className={cn(
                "mt-1 text-[12px] leading-relaxed break-words",
                inconclusive ? "text-warn-text" : "text-rose-600",
              )}
            >
              {r.error}
            </p>
          )}
          {r.missing_tools && r.missing_tools.length > 0 && (
            <p className="mt-1 text-[11px] text-muted-foreground">
              缺少工具：{r.missing_tools.join("、")}
            </p>
          )}
          {tail && (
            <div className="mt-2">
              {open || failed ? (
                <pre className="max-h-[200px] overflow-auto thin-scroll rounded-md bg-slate-900/90 text-slate-100 text-[11px] leading-relaxed p-2 whitespace-pre-wrap break-words">
{tail.trim()}
                </pre>
              ) : (
                <button
                  onClick={() => setOpen(true)}
                  className="text-[11px] text-muted-foreground hover:text-muted-foreground"
                >
                  查看输出摘要…
                </button>
              )}
            </div>
          )}
        </>
      )}
    </div>
  );
}

export function BuildVerifyPanel({ buildCheck }: { buildCheck: BuildCheck }) {
  return (
    <ObjectiveVerifyPanel
      check={buildCheck}
      title="本地构建 / 编译验证"
      hint="（构建结束后自动在代码库目录执行；代码库绑定里的 verify 命令优先，否则零配置探测）"
      failHint="构建/编译未通过，违反「本地构建/编译通过」验收标准——已记入运行后反思，但不阻断你确认本阶段。"
    />
  );
}

// 测试阶段：与构建验证同构，自动在代码库目录执行「自动化测试」命令（零配置探测），
// 作为「已执行自动化测试」「通过率达标」等验收标准的硬证据。
export function TestVerifyPanel({ testCheck }: { testCheck: BuildCheck }) {
  return (
    <ObjectiveVerifyPanel
      check={testCheck}
      title="自动化测试验证"
      hint="（测试阶段结束后自动在代码库目录执行，零配置探测命令）"
      failHint="自动化测试未通过，违反「已执行自动化测试」「通过率达标」等验收标准——已记入运行后反思，但不阻断你确认本阶段。"
    />
  );
}

// 通用「客观验证」面板：构建验证 / 测试验证 共用（标题 / 提示语 / 失败提示语由调用方传入）。
function ObjectiveVerifyPanel({
  check,
  title,
  hint,
  failHint,
}: {
  check: BuildCheck;
  title: string;
  hint?: string;
  failHint?: string;
}) {
  const repos = check.per_repo || [];
  const passedN = repos.filter((r) => !r.skipped && r.passed === true).length;
  const failedN = repos.filter((r) => !r.skipped && r.passed === false && !r.inconclusive).length;
  const inconclusiveN = repos.filter((r) => !r.skipped && r.inconclusive && r.passed == null).length;
  const skippedN = repos.filter((r) => r.skipped).length;

  return (
    <div className="rounded-lg border border-border bg-card p-3 space-y-2">
      <div className="flex items-center gap-1.5 text-[12px] font-bold text-muted-foreground">
        <Hammer className="h-3.5 w-3.5" />
        {title}
        {hint && <span className="font-normal text-muted-foreground">{hint}</span>}
      </div>
      {!check.checked ? (
        <p className="text-[12px] text-muted-foreground">本次未执行{title}。</p>
      ) : (
        <>
          <div className="flex flex-wrap items-center gap-3 text-[12px]">
            <span className="text-emerald-600">✅ 通过 {passedN}</span>
            <span className="text-rose-600">❌ 未通过 {failedN}</span>
            {inconclusiveN > 0 && <span className="text-warn-text">⚠️ 验不了 {inconclusiveN}</span>}
            {skippedN > 0 && <span className="text-muted-foreground">⚪ 跳过 {skippedN}</span>}
          </div>
          <div className="space-y-2">
            {repos.map((r, i) => (
              <RepoRow key={`${r.repo}-${i}`} r={r} />
            ))}
          </div>
          {failedN > 0 && failHint && (
            <p className="text-[12px] text-rose-600">{failHint}</p>
          )}
        </>
      )}
    </div>
  );
}
