import { useState } from "react";
import { FileText, Link as LinkIcon, RefreshCw, Trash2 } from "lucide-react";
import { api, type RequirementReference } from "../lib/api";
import { stripCitation } from "../lib/citations";
import { usePlane } from "../lib/plane";

// 引用管理列表：展示当前需求已建立的引用（本地文件 / 外部链接），
// 删除时同步把正文中的 [文字](ref:<id>) 标记还原为纯文字，保持引用关系与正文一致。
// url 引用额外展示服务端快照状态（预取成功 / 失败 / 未抓取），支持手动刷新。
export function CitationList({
  requirementId,
  references,
  content,
  onChange,
}: {
  requirementId: string;
  references: RequirementReference[];
  content: string;
  onChange: (refs: RequirementReference[], content: string) => void;
}) {
  const { executionAvailable } = usePlane();
  const [refreshing, setRefreshing] = useState<string>("");

  if (references.length === 0) {
    return (
      <p className="text-[11px] text-muted-foreground">
        暂无引用。在上方正文中选中文字后点「引用」按钮，即可建立引用关系。
      </p>
    );
  }

  const remove = (id: string) => {
    const nextRefs = references.filter((r) => r.id !== id);
    const nextContent = stripCitation(content, id);
    onChange(nextRefs, nextContent);
  };

  // 手动刷新快照：调服务端重新抓取，成功后把快照合并回本条引用（正文不变）
  const refresh = async (id: string) => {
    if (refreshing || !executionAvailable) return;
    setRefreshing(id);
    try {
      const snap = await api.refreshReferenceSnapshot(requirementId, id);
      onChange(
        references.map((r) => (r.id === id ? { ...r, snapshot: snap } : r)),
        content,
      );
    } catch {
      // 失败静默：快照状态以服务端落库为准，用户可再次点击重试
    } finally {
      setRefreshing("");
    }
  };

  return (
    <div className="flex flex-col gap-1.5">
      {references.map((r) => {
        const snap = r.kind === "url" ? r.snapshot : undefined;
        return (
          <div
            key={r.id}
            className="flex items-start gap-2 rounded-md border border-border bg-background px-2.5 py-1.5"
          >
            <span className="mt-0.5 text-brand">
              {r.kind === "url" ? <LinkIcon className="h-3.5 w-3.5" /> : <FileText className="h-3.5 w-3.5" />}
            </span>
            <div className="min-w-0 flex-1">
              <div className="flex items-center gap-1.5">
                <span className="text-[12px] font-medium text-foreground truncate">{r.name}</span>
                <span className="text-[11px] px-1 rounded bg-brand/10 text-brand">
                  {r.kind === "url" ? "外部链接" : "本地文件"}
                </span>
                {r.kind === "url" && (
                  <span
                    className={
                      "text-[11px] px-1 rounded " +
                      (snap?.status === "ok"
                        ? "bg-green-100 text-green-700"
                        : snap?.status === "failed"
                        ? "bg-red-100 text-red-700"
                        : "bg-muted text-muted-foreground")
                    }
                  >
                    {snap?.status === "ok"
                      ? `快照 ${(snap.fetched_at || "").slice(0, 10)}`
                      : snap?.status === "failed"
                      ? "快照失败"
                      : "未抓取"}
                  </span>
                )}
              </div>
              {r.kind === "url" ? (
                <a
                  href={r.url}
                  target="_blank"
                  rel="noreferrer"
                  title={`打开外部链接：${r.url}`}
                  className="block text-[11px] text-brand break-all hover:underline"
                >
                  {r.url}
                </a>
              ) : (
                <p className="text-[11px] text-muted-foreground break-all">{r.path}</p>
              )}
              {r.description && <p className="text-[11px] text-muted-foreground">{r.description}</p>}
              {snap?.status === "failed" && (
                <p className="text-[11px] text-bad break-all">{snap.error}</p>
              )}
            </div>
            {r.kind === "url" && (
              <button
                onClick={() => refresh(r.id)}
                disabled={!!refreshing || !executionAvailable}
                className="text-muted-foreground hover:text-brand shrink-0 disabled:opacity-40"
                title={snap?.status === "ok" ? "重新抓取快照（页面内容已变化时用）" : "抓取快照"}
              >
                <RefreshCw className={"h-3.5 w-3.5" + (refreshing === r.id ? " animate-spin" : "")} />
              </button>
            )}
            <button
              onClick={() => remove(r.id)}
              className="text-muted-foreground hover:text-bad shrink-0"
              title="删除引用（同步移除正文中的引用标记）"
            >
              <Trash2 className="h-3.5 w-3.5" />
            </button>
          </div>
        );
      })}
    </div>
  );
}
