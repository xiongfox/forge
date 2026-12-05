import { useCallback, useEffect, useState } from "react";
import { Archive, Inbox, Loader2, RotateCcw } from "lucide-react";
import { api, type Requirement } from "../lib/api";
import { fmtDate } from "../lib/utils";
import { Button, Modal } from "./ui";

/**
 * RecycleBinDialog：回收站（软删需求的恢复入口）。
 *
 * 背景：archiveRequirement 走 DELETE 软删（status=archived），列表与 summary 都会过滤它。
 * 若没有本入口，用户归档后界面上再也找不回来——是数据丢失级陷阱。
 * 恢复走现成的 api.restoreRequirement（status 回 open），成功后通知父层刷新主列表。
 */
export function RecycleBinDialog({
  open, onClose, onRestored,
}: {
  open: boolean;
  onClose: () => void;
  /** 恢复成功后通知父层刷新主列表 / 摘要 / 阶段 */
  onRestored?: (id: string) => void | Promise<void>;
}) {
  const [items, setItems] = useState<Requirement[]>([]);
  const [loading, setLoading] = useState(false);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [err, setErr] = useState("");

  const load = useCallback(async () => {
    setLoading(true);
    setErr("");
    try {
      setItems(await api.listArchivedRequirements());
    } catch (e) {
      setErr(e instanceof Error ? e.message : "加载回收站失败");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    if (open) void load();
  }, [open, load]);

  const restore = async (id: string) => {
    setBusyId(id);
    setErr("");
    try {
      await api.restoreRequirement(id);
      setItems((prev) => prev.filter((r) => r.id !== id));
      await onRestored?.(id);
    } catch (e) {
      setErr(e instanceof Error ? e.message : "恢复失败");
    } finally {
      setBusyId(null);
    }
  };

  return (
    <Modal
      open={open}
      onClose={onClose}
      title="回收站"
      description="已归档的需求保留全部阶段产出与关联数据，可随时恢复到需求列表。"
      width="max-w-2xl"
    >
      {err && (
        <div className="mb-3 rounded-lg border border-bad/25 bg-bad-soft px-3 py-2 text-[12px] text-bad">
          {err}
        </div>
      )}
      {loading ? (
        <div className="flex items-center gap-2 py-8 text-[13px] text-fg-2">
          <Loader2 className="h-4 w-4 animate-spin" />加载中…
        </div>
      ) : items.length === 0 ? (
        <div className="flex flex-col items-center gap-2 py-10 text-fg-3">
          <Inbox className="h-8 w-8" aria-hidden="true" />
          <span className="text-[13px]">回收站是空的</span>
          <span className="text-[11px]">归档的需求会出现在这里</span>
        </div>
      ) : (
        <ul className="space-y-2">
          {items.map((r) => (
            <li
              key={r.id}
              className="flex items-center gap-3 rounded-lg border border-border bg-muted/20 px-3 py-2.5"
            >
              <Archive className="h-4 w-4 shrink-0 text-fg-3" aria-hidden="true" />
              <div className="min-w-0 flex-1">
                <div className="truncate text-[13px] text-foreground">{r.name}</div>
                <div className="mt-0.5 text-[11px] text-fg-3">
                  归档于 {r.updated_at ? fmtDate(r.updated_at) : "—"}
                  {r.closed_reason ? ` · 原因：${r.closed_reason}` : ""}
                </div>
              </div>
              <Button
                size="sm"
                disabled={busyId === r.id}
                onClick={() => void restore(r.id)}
              >
                {busyId === r.id ? (
                  <Loader2 className="h-3.5 w-3.5 animate-spin" />
                ) : (
                  <RotateCcw className="h-3.5 w-3.5" />
                )}
                恢复
              </Button>
            </li>
          ))}
        </ul>
      )}
    </Modal>
  );
}
