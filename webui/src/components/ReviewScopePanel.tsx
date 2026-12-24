import { useEffect, useMemo, useState } from "react";
import { AlertTriangle, Check, FolderGit2, Loader2, Pencil } from "lucide-react";
import { Badge, Button } from "./ui";
import type { ReviewScope, ReviewScopeRepo } from "../lib/api/types";

/** 评审范围是 review 阶段的**前置条件**（独立于阶段产出文档的输入边界），
 *  不是普通待确认事项。卡片顶部以独立面板承载：状态徽标 + 生效范围摘要 +
 *  参数行内调整 + 一次整体确认（调参后回到待确认，须重新确认才放行运行）。 */

type ScopeState = "no_codebase" | "collect_failed" | "unconfirmed" | "stale"
  | "tuning_error" | "confirmed";

function fmtTime(iso?: string | null): string {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return String(iso).slice(0, 16).replace("T", " ");
  const p = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

function resolveState(scope: ReviewScope | null | undefined): ScopeState {
  const s = (scope?.state || "") as ScopeState;
  if (s === "no_codebase" || s === "collect_failed" || s === "unconfirmed"
      || s === "stale" || s === "tuning_error" || s === "confirmed") return s;
  if (!scope || !scope.ok) return "no_codebase";
  return scope.confirmed ? "confirmed" : "unconfirmed";
}

const BADGE_BY_STATE: Record<ScopeState, { text: string; tone: "ok" | "warn" | "bad" | "info" }> = {
  no_codebase: { text: "未绑定代码库", tone: "warn" },
  collect_failed: { text: "采集失败", tone: "bad" },
  unconfirmed: { text: "待确认", tone: "warn" },
  stale: { text: "已失效 · 需重新确认", tone: "warn" },
  tuning_error: { text: "参数无法生效", tone: "bad" },
  confirmed: { text: "已确认", tone: "ok" },
};

function repoSummary(r: ReviewScopeRepo): string {
  const total = r.total_commits ?? 0;
  const matched = r.matched_commits ?? 0;
  const files = r.file_count ?? 0;
  const add = r.insertions ?? 0;
  const del = r.deletions ?? 0;
  return `窗口内 ${total} 提交 → 命中纳入 ${matched} 提交 · 文件 ${files} · +${add}/-${del} 行`;
}

export function ReviewScopePanel({
  scope, loading, busy, onConfirm, onEditItem, onBindCodebase,
}: {
  scope?: ReviewScope | null;
  loading?: boolean;
  busy?: boolean;
  onConfirm?: () => Promise<unknown> | unknown;
  onEditItem?: (scopeKey: string, value: string, itemText: string) => Promise<unknown> | unknown;
  onBindCodebase?: () => void;
}) {
  const state = resolveState(scope);
  const ok = !!(scope && scope.ok);
  const meta = BADGE_BY_STATE[state];

  const [editingKey, setEditingKey] = useState<string | null>(null);
  const [editValue, setEditValue] = useState("");
  const [savingKey, setSavingKey] = useState<string | null>(null);
  const [confirming, setConfirming] = useState(false);
  // 空范围二次确认：第一次点击只切换按钮文案，第二次才真正确认
  const [confirmEmpty, setConfirmEmpty] = useState(false);

  const reposOk = useMemo(
    () => (ok ? (scope?.repos || []).filter((r) => r.ok !== false) : []),
    [ok, scope],
  );
  const reposFailed = useMemo(
    () => (ok ? (scope?.repos || []).filter((r) => r.ok === false) : []),
    [ok, scope],
  );
  const totalMatched = reposOk.reduce((n, r) => n + (r.matched_commits ?? 0), 0);
  const emptyScope = reposOk.length > 0 && totalMatched === 0;
  const confirmed = state === "confirmed";

  // 范围生效值变化后，清掉「确认空范围」的半次点击态
  const scopeKey = useMemo(
    () => JSON.stringify((reposOk).map((r) => [r.local_path, r.branch, r.since, r.until, r.keywords])),
    [reposOk],
  );
  useEffect(() => { setConfirmEmpty(false); }, [scopeKey, state]);

  const header = (
    <div className="flex flex-wrap items-center gap-2">
      <Badge tone="brand" className="shrink-0">前置条件</Badge>
      <span className="text-[13px] font-semibold text-foreground">评审范围</span>
      {!loading || ok ? <Badge tone={meta.tone} className="shrink-0">{meta.text}</Badge> : null}
      <span className="ml-auto text-[11px] text-fg-3">
        {confirmed
          ? `已锁定${scope?.confirmed_at ? ` · 确认于 ${fmtTime(scope.confirmed_at)}` : ""}`
          : "确认后锁定，运行评审按此范围采集"}
      </span>
    </div>
  );

  if (loading && !ok) {
    return (
      <div className="mb-2 rounded-xl border border-border bg-card px-3.5 py-3">
        {header}
        <div className="mt-2 flex items-center gap-2 text-[12px] text-muted-foreground">
          <Loader2 className="h-4 w-4 shrink-0 animate-spin" />
          正在采集评审范围（解析代码库分支、时间窗与提交关键字）…
        </div>
      </div>
    );
  }

  if (!ok) {
    return (
      <div className="mb-2 rounded-xl border border-warn-line bg-warn-soft px-3.5 py-3">
        {header}
        <div className="mt-2 flex items-start gap-2 text-[12px] leading-6 text-foreground/90">
          <AlertTriangle className="h-4 w-4 shrink-0 mt-0.5 text-warn" />
          <div className="min-w-0 flex-1">
            <span className="font-semibold text-warn-text">{meta.text}</span>
            {scope?.message
              ? `：${scope.message}`
              : "（在「代码库」中绑定本需求的 git 仓库，填写本地路径与分支；评审将自动按整条分支 + 需求名称关键词确定范围）"}
          </div>
          {onBindCodebase && (
            <Button size="xs" variant="outline" onClick={onBindCodebase} className="shrink-0">
              <FolderGit2 className="h-3 w-3" /> 绑定代码库
            </Button>
          )}
        </div>
      </div>
    );
  }

  const submitEdit = async (key: string, itemText: string) => {
    if (!onEditItem) return;
    setSavingKey(key);
    try {
      await onEditItem(key, editValue.trim(), itemText);
      setEditingKey(null);
    } catch {
      // 失败提示由调用方 toast；保留编辑态便于直接修改
    } finally {
      setSavingKey(null);
    }
  };

  const submitConfirm = async () => {
    if (!onConfirm || confirming || busy) return;
    if (emptyScope && !confirmEmpty) { setConfirmEmpty(true); return; }
    setConfirming(true);
    try {
      await onConfirm();
    } finally {
      setConfirming(false);
    }
  };

  return (
    <div className="mb-2 rounded-xl border border-border bg-card px-3.5 py-3">
      {header}

      {/* 状态说明：失效原因 / 自定义参数重采失败 / 刚调整待确认 */}
      {state === "stale" && (
        <div className="mt-2 rounded border border-warn-line bg-warn-soft px-2 py-1 text-[11px] text-warn-text">
          原确认已失效：{scope?.stale_reason || "代码库绑定或需求信息已变更"}。请核对下方范围后重新确认。
        </div>
      )}
      {scope?.scope_error && (
        <div className="mt-2 rounded border border-bad-line bg-bad-soft px-2 py-1 text-[11px] text-bad-text">
          自定义范围重采失败：{scope.scope_error}（当前展示自动解析值，请调整时间窗或关键词）
        </div>
      )}
      {state === "unconfirmed" && scope?.adjusted && (
        <div className="mt-2 rounded border border-warn-line bg-warn-soft px-2 py-1 text-[11px] text-warn-text">
          参数已调整，需重新确认后才会按新范围运行评审。
        </div>
      )}

      <div className="mt-2 space-y-2">
        {reposOk.map((r, okIdx) => {
          const rows = [
            {
              key: `${okIdx}:time_range`,
              label: "时间窗",
              value: `${r.since || "分支最早提交"} ~ ${r.until || "当前"}`,
              input: `${r.since || ""} ~ ${r.until || ""}`,
              placeholder: "YYYY-MM-DD ~ YYYY-MM-DD",
            },
            {
              key: `${okIdx}:keywords`,
              label: "匹配关键词",
              value: (r.keywords || []).join("、") || "（无，纳入全部提交）",
              input: (r.keywords || []).join("、"),
              placeholder: "以「、」分隔；留空保存 = 纳入全部提交",
            },
          ];
          return (
            <div key={r.local_path || okIdx}
              className="rounded-lg border border-border bg-muted/40 px-2.5 py-2">
              <div className="flex flex-wrap items-center gap-2">
                {reposOk.length > 1 && (
                  <span className="text-[12px] font-semibold text-foreground">{r.name || "代码库"}</span>
                )}
                <span className="font-mono text-[12px] text-foreground/90" title="评审分支（由代码库绑定决定）">
                  {r.branch || "—"}
                </span>
                <span className="min-w-0 truncate text-[11px] text-fg-3" title={r.local_path}>
                  {r.local_path}
                </span>
                {onBindCodebase && (
                  <button
                    type="button"
                    className="ml-auto shrink-0 text-[11px] text-brand hover:underline disabled:opacity-50"
                    disabled={busy}
                    onClick={onBindCodebase}
                    title="分支与本地路径由代码库绑定决定；修改绑定会使已确认的范围失效"
                  >
                    去代码库绑定修改
                  </button>
                )}
              </div>

              {rows.map((row) => {
                const item = (scope?.items || []).find((i) => i.scope_key === row.key);
                return editingKey === row.key ? (
                  <div key={row.key} className="flex flex-wrap items-center gap-2 py-1">
                    <span className="w-[76px] shrink-0 text-[12px] text-fg-2">{row.label}</span>
                    <input
                      autoFocus
                      value={editValue}
                      onChange={(e) => setEditValue(e.target.value)}
                      onKeyDown={(e) => {
                        if (e.key === "Enter") void submitEdit(row.key, item?.text || "");
                        else if (e.key === "Escape") setEditingKey(null);
                      }}
                      placeholder={row.placeholder}
                      className="min-w-0 flex-1 rounded-md border border-border bg-background px-2 py-1 font-mono text-[12px] text-foreground outline-none focus:border-brand"
                    />
                    <Button
                      size="xs"
                      variant="primary"
                      disabled={savingKey === row.key || busy}
                      onClick={() => void submitEdit(row.key, item?.text || "")}
                    >
                      {savingKey === row.key
                        ? <Loader2 className="h-3 w-3 animate-spin" />
                        : <Check className="h-3 w-3" />}
                      保存
                    </Button>
                    <Button size="xs" variant="ghost" onClick={() => setEditingKey(null)}>
                      取消
                    </Button>
                  </div>
                ) : (
                  <div key={row.key} className="flex items-center gap-2 py-1" title={row.value}>
                    <span className="w-[76px] shrink-0 text-[12px] text-fg-2">{row.label}</span>
                    <span className="min-w-0 flex-1 truncate font-mono text-[12px] text-foreground/90">
                      {row.value}
                    </span>
                    {onEditItem && (
                      <Button
                        size="xs"
                        variant="ghost"
                        className="shrink-0"
                        disabled={busy}
                        title={confirmed
                          ? "修改后范围会回到「待确认」，需重新确认此范围才生效"
                          : "修改后需重新确认此范围才生效"}
                        onClick={() => {
                          setEditingKey(row.key);
                          setEditValue(row.input);
                        }}
                      >
                        <Pencil className="h-3 w-3" />编辑
                      </Button>
                    )}
                  </div>
                );
              })}

              <div className={`mt-1 rounded px-1.5 py-1 text-[11px] ${
                (r.matched_commits ?? 0) === 0
                  ? "bg-warn-soft text-warn-text border border-warn-line"
                  : "text-fg-3"
              }`}>
                生效范围：{repoSummary(r)}
                {(r.matched_commits ?? 0) === 0
                  ? "。本次范围为空，不会纳入任何 diff，建议放宽时间窗或调整关键词。"
                  : ""}
                {r.truncated ? "（提交 / diff 已超限截断，已纳入的提交可能未全部列出）" : ""}
              </div>

              {(r.commits || []).length > 0 && (
                <details className="mt-1 text-[11px] text-muted-foreground">
                  <summary className="cursor-pointer select-none hover:text-foreground">
                    查看将纳入的提交（{(r.commits || []).length}）
                  </summary>
                  <ul className="mt-1 max-h-[180px] space-y-0.5 overflow-auto thin-scroll rounded border border-border bg-background px-2 py-1.5">
                    {(r.commits || []).map((c, ci) => (
                      <li key={`${c.hash}-${ci}`} className="flex items-start gap-1.5 font-mono text-[11px] leading-5">
                        <span className="shrink-0 text-fg-3">{String(c.hash || "").slice(0, 8)}</span>
                        <span className="min-w-0 flex-1 truncate text-foreground/85" title={c.subject}>
                          {c.subject}
                        </span>
                        <span className="shrink-0 text-fg-3">{String(c.date || "").slice(0, 10)}</span>
                      </li>
                    ))}
                  </ul>
                </details>
              )}
            </div>
          );
        })}

        {reposFailed.map((r, i) => (
          <div key={`${r.local_path || i}`} className="rounded border border-bad-line bg-bad-soft px-2 py-1 text-[11px] text-bad-text">
            采集失败（{r.name || r.local_path || "代码库"}）：{r.message || r.error || "未知原因"}
          </div>
        ))}
      </div>

      <div className="mt-2.5 flex flex-wrap items-center gap-2">
        <span className="min-w-0 flex-1 text-[11px] text-fg-3">
          {confirmed
            ? "调整时间窗 / 关键词后范围会回到「待确认」，需重新点「确认此范围」才放行运行。"
            : emptyScope
              ? "当前范围命中 0 提交：确认后将按空范围评审（不纳入任何 diff），建议先调整时间窗或关键词。"
              : "调参不会自动确认：请核对上方生效范围后点「确认此范围」，确认后运行评审即按此范围采集。"}
        </span>
        {!confirmed && onConfirm && (
          <Button
            size="sm"
            variant={emptyScope ? "outline" : "primary"}
            disabled={busy || confirming || !!scope?.scope_error || state === "tuning_error"}
            loading={confirming}
            title={scope?.scope_error
              ? `自定义范围无法生效：${scope.scope_error}`
              : emptyScope && confirmEmpty
                ? "再次点击确认空范围（命中 0 提交）"
                : "确认并锁定本次评审范围"}
            onClick={() => void submitConfirm()}
          >
            {!confirming && <Check className="h-3.5 w-3.5" />}
            {confirming ? "确认中…" : (emptyScope && confirmEmpty ? "确认空范围（0 提交）" : "确认此范围")}
          </Button>
        )}
      </div>
    </div>
  );
}
