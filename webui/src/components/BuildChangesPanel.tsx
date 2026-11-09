import type { ReactNode } from "react";
import { cn } from "../lib/utils";
import { FilePlus2, FileEdit, FileX2, FileCode2 } from "lucide-react";

// 构建阶段（执行器直接改码）的「变更文件清单」视图：以文件名列表替代全量构建文档，
// 与文档类阶段（调研 / 设计 / 评审）明显区分——构建产出的本质是「改了哪些代码文件」。
// 三类变更以不同色块分组展示：新增 / 修改 / 删除；无变更时给出友好提示。
export function BuildChangesPanel({
  changedFiles,
}: {
  changedFiles: { added: string[]; modified: string[]; deleted?: string[] };
}) {
  const added = changedFiles.added || [];
  const modified = changedFiles.modified || [];
  const deleted = changedFiles.deleted || [];
  const total = added.length + modified.length + deleted.length;

  if (total === 0) {
    return (
      <div className="rounded-lg border border-dashed border-border bg-muted/60 p-6 text-center text-[13px] text-muted-foreground">
        本次构建未检测到文件变更（可能 CLI 未实际改码，或仅改动工作区临时文件）。
      </div>
    );
  }

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center gap-2 text-[12px]">
        <span className="rounded-md bg-emerald-50 px-2 py-0.5 font-medium text-emerald-700 ring-1 ring-emerald-200">
          新增 {added.length}
        </span>
        <span className="rounded-md bg-amber-50 px-2 py-0.5 font-medium text-amber-700 ring-1 ring-amber-200">
          修改 {modified.length}
        </span>
        {deleted.length > 0 && (
          <span className="rounded-md bg-rose-50 px-2 py-0.5 font-medium text-rose-700 ring-1 ring-rose-200">
            删除 {deleted.length}
          </span>
        )}
        <span className="text-muted-foreground">· 共 {total} 个文件</span>
      </div>

      <div className="space-y-3">
        <ChangeGroup
          title="新增文件"
          icon={<FilePlus2 className="h-3.5 w-3.5" />}
          items={added}
          tone="emerald"
        />
        <ChangeGroup
          title="修改文件"
          icon={<FileEdit className="h-3.5 w-3.5" />}
          items={modified}
          tone="amber"
        />
        {deleted.length > 0 && (
          <ChangeGroup
            title="删除文件"
            icon={<FileX2 className="h-3.5 w-3.5" />}
            items={deleted}
            tone="rose"
          />
        )}
      </div>
    </div>
  );
}

function ChangeGroup({
  title,
  icon,
  items,
  tone,
}: {
  title: string;
  icon: ReactNode;
  items: string[];
  tone: "emerald" | "amber" | "rose";
}) {
  if (items.length === 0) return null;
  const toneMap = {
    emerald: "text-emerald-700 bg-emerald-50 ring-emerald-200",
    amber: "text-amber-700 bg-amber-50 ring-amber-200",
    rose: "text-rose-700 bg-rose-50 ring-rose-200",
  } as const;
  return (
    <div>
      <div
        className={cn(
          "inline-flex items-center gap-1.5 rounded-md px-2 py-0.5 text-[12px] font-semibold ring-1",
          toneMap[tone],
        )}
      >
        {icon}
        {title}
      </div>
      <ul className="mt-2 divide-y divide-border/60 rounded-lg border border-border overflow-hidden">
        {items.map((p, i) => (
          <li
            key={p + i}
            className="flex items-center gap-2 bg-card px-3 py-2 text-[12.5px] text-muted-foreground"
          >
            <FileCode2 className="h-3.5 w-3.5 shrink-0 text-muted-foreground" />
            <span className="font-mono break-all">{p}</span>
          </li>
        ))}
      </ul>
    </div>
  );
}
