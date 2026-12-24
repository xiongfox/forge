import { useEffect, useState } from "react";
import {
  AlertTriangle,
  Check,
  FolderGit2,
  GitBranch,
  Loader2,
  Trash2,
} from "lucide-react";
import { cn } from "../lib/utils";
import { jget, jreq } from "../lib/api/http";
import type { BuildSandboxInfo } from "../lib/api/types";

function shortPath(p: string): string {
  if (!p) return "";
  return p.length > 96 ? `…${p.slice(-93)}` : p;
}

/**
 * 构建副本（隔离区）卡片：把「改动在哪、有没有未合入改动、怎么处理」摆到构建阶段卡面上。
 *
 * 背景：build 在 git worktree 副本里改码，确认前主工程目录一行不动——此前界面没有任何
 * 入口展示副本路径与状态，用户只看到「工程目录没有待提交文件」；且重跑会静默丢弃旧副本。
 * 这里只做三件事：展示状态、显式「合入绑定分支」、显式「丢弃副本」。
 *
 * 语义红线：「合入」只把副本改动提交并快进回绑定代码库的分支（base_branch），**不等于阶段确认/验收通过**；
 * 阶段门禁仍由卡片上的「确认」按钮负责（需通过门禁）。文案必须让用户看清这一点。
 */
export function BuildSandboxPanel({
  requirementId,
  initial,
  currentCodebaseId,
}: {
  requirementId: string;
  initial?: BuildSandboxInfo | null;
  currentCodebaseId?: string | null;
}) {
  const [sandbox, setSandbox] = useState<BuildSandboxInfo | null>(initial || null);
  const [busy, setBusy] = useState<"" | "apply" | "discard">("");
  const [note, setNote] = useState("");

  useEffect(() => {
    setSandbox(initial || null);
    setNote("");
  }, [initial]);

  if (!sandbox) {
    return note ? (
      <div
        role="status"
        className="rounded-lg border border-border bg-muted/40 px-3 py-2 text-[12px] text-muted-foreground"
      >
        {note}
      </div>
    ) : null;
  }

  const alive = sandbox.alive !== false;
  const dirtyFiles = Number(sandbox.dirty_files || 0);
  const ahead = Number(sandbox.commits_ahead || 0);
  const unapplied =
    sandbox.unapplied ?? (sandbox.dirty || ahead > 0);

  async function refresh(active: BuildSandboxInfo) {
    const rid = encodeURIComponent(requirementId);
    const res = await jget(`/api/requirements/${rid}/build-sandbox`);
    const list = ((res && res.sandboxes) || []) as BuildSandboxInfo[];
    const cid = currentCodebaseId || active.codebase_id || "";
    const next = cid ? list.find((s) => s.codebase_id === cid) : list[0];
    setSandbox(next || null);
  }

  async function run(kind: "apply" | "discard") {
    const active = sandbox;
    if (!active || busy) return;
    if (kind === "discard") {
      const ok = window.confirm(
        `确认丢弃隔离副本中的改动？\n${active.path}\n` +
          "副本里的未合入改动会被删除；原工程目录从头到尾没被改过，保持原样。",
      );
      if (!ok) return;
    }
    setBusy(kind);
    setNote("");
    const rid = encodeURIComponent(requirementId);
    const qs = active.codebase_id
      ? `?codebase_id=${encodeURIComponent(active.codebase_id)}`
      : "";
    try {
      const res = await jreq(
        "POST",
        `/api/requirements/${rid}/build-sandbox/${kind}${qs}`,
      );
      if (res && res.queued) {
        setNote(
          `已交给执行节点处理（任务 ${res.task_id || "已创建"}），稍后重新查看状态。`,
        );
        return;
      }
      if (kind === "apply") {
        const applied = res && res.applied;
        const details = Array.isArray(res?.details) ? res.details : [];
        const appliedDetails = details.filter((d: any) => d?.status === "applied");
        const summary = appliedDetails
          .map((d: any) => {
            const subject = String(d?.message || "").split("\n")[0].trim();
            const branch = d?.branch || active.base_branch || "绑定分支";
            const commit = d?.commit ? `（${String(d.commit).slice(0, 8)}）` : "";
            return `已合入到 ${branch}${commit}${subject ? `：${subject}` : ""}`;
          })
          .join("；");
        setNote(
          applied
            ? `${summary || "已合入绑定分支"}。合入只落盘，不等于本阶段验收通过，阶段确认仍走「确认」按钮。`
            : `副本没有可合入的改动（${(res && res.reason) || "no_changes"}）。`,
        );
      } else {
        setNote("已丢弃构建副本，原工程目录保持不变。");
      }
      await refresh(active);
    } catch (e) {
      setNote(
        `操作失败：${(e as Error)?.message || "未知错误"}` +
          (kind === "apply" ? "（原工程目录未变，副本已保留）" : ""),
      );
    } finally {
      setBusy("");
    }
  }

  return (
    <div
      data-build-sandbox
      className="rounded-lg border border-border bg-card/60 p-3 space-y-2 text-[12px]"
    >
      <div className="flex flex-wrap items-center gap-2">
        <span className="inline-flex items-center gap-1.5 font-medium text-foreground">
          <FolderGit2 className="h-3.5 w-3.5" /> 构建副本（隔离区）
        </span>
        <span
          className={cn(
            "inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[11px] font-medium",
            unapplied
              ? "bg-warn-soft text-warn-text"
              : "bg-muted text-muted-foreground",
          )}
        >
          {unapplied ? (
            <>
              <AlertTriangle className="h-3 w-3" /> 有未合入改动
            </>
          ) : (
            "无未合入改动"
          )}
        </span>
        {sandbox.name && (
          <span className="text-[11px] text-muted-foreground">{sandbox.name}</span>
        )}
      </div>

      <div className="space-y-1 text-[11px] text-muted-foreground">
        <div className="flex flex-wrap items-center gap-1.5">
          <span>副本路径</span>
          <code
            title={sandbox.path}
            className="font-mono text-[11px] text-foreground/80 break-all"
          >
            {shortPath(sandbox.path)}
          </code>
        </div>
        <div className="flex flex-wrap items-center gap-1.5">
          <GitBranch className="h-3 w-3" />
          <span className="font-mono">{sandbox.branch || "—"}</span>
          {sandbox.base_branch && (
            <span>（基于 {sandbox.base_branch}）</span>
          )}
          {!alive && <span className="text-warn-text">· 副本目录已不存在</span>}
        </div>
        {alive && (
          <div>
            {dirtyFiles > 0 && <span>工作区 {dirtyFiles} 个文件</span>}
            {dirtyFiles > 0 && ahead > 0 && <span> · </span>}
            {ahead > 0 && <span>领先基线 {ahead} 个提交</span>}
            {dirtyFiles === 0 && ahead === 0 && <span>副本工作区干净</span>}
          </div>
        )}
        {sandbox.setup && (
          <div className={sandbox.setup.ok === false ? "text-warn-text" : undefined}>
            {sandbox.setup.ok === false
              ? `依赖准备（setup）未成功：${sandbox.setup.error || "未知原因"}`
              : `依赖准备${sandbox.setup.reused ? "已就绪（复用副本内上次结果）" : "已完成"}：${sandbox.setup.command || ""}`}
          </div>
        )}
      </div>

      <p className="text-[11px] leading-5 text-muted-foreground">
        本次构建在隔离副本中进行，<b className="font-medium text-foreground/80">确认前原工程目录不会被改动</b>
        ；副本保留未合入改动时重新运行会被阻止，需先合入或丢弃。
      </p>

      <div className="flex flex-wrap items-center gap-2">
        <button
          type="button"
          onClick={() => run("apply")}
          disabled={busy !== "" || !alive}
          className="inline-flex items-center gap-1 rounded-md border border-border bg-card px-2.5 py-1 text-[12px] font-medium text-foreground hover:bg-muted disabled:opacity-50 disabled:cursor-not-allowed"
        >
          {busy === "apply" ? (
            <Loader2 className="h-3.5 w-3.5 animate-spin" />
          ) : (
            <Check className="h-3.5 w-3.5" />
          )}
          {sandbox.base_branch ? `合入到 ${sandbox.base_branch}` : "合入绑定分支"}
        </button>
        <button
          type="button"
          onClick={() => run("discard")}
          disabled={busy !== ""}
          className="inline-flex items-center gap-1 rounded-md border border-border bg-card px-2.5 py-1 text-[12px] font-medium text-muted-foreground hover:bg-muted disabled:opacity-50 disabled:cursor-not-allowed"
        >
          {busy === "discard" ? (
            <Loader2 className="h-3.5 w-3.5 animate-spin" />
          ) : (
            <Trash2 className="h-3.5 w-3.5" />
          )}
          丢弃副本
        </button>
        {note && (
          <span
            role="status"
            aria-live="polite"
            className="text-[11px] text-muted-foreground break-all"
          >
            {note}
          </span>
        )}
      </div>

      <p className="text-[11px] leading-5 text-muted-foreground/90">
        说明：合入只把副本改动快进回绑定的代码分支
        {sandbox.base_branch ? `（${sandbox.base_branch}）` : ""}
        ，<b className="font-medium text-foreground/80">不等于阶段验收通过</b>
        ；阶段是否通过仍以卡片上的「确认」按钮与门禁为准。
      </p>
    </div>
  );
}
