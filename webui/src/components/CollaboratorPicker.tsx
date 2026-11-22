import { X } from "lucide-react";
import { cn } from "../lib/utils";
import type { User } from "../lib/api";

// 协作人员多选：以用户为单位切换选中，返回选中的用户 id 列表。
// 用于需求创建 / 编辑时关联「谁参与本需求」。
//
// 「失效协作人」：需求里已选中、但 users 表中找不到的 id（账号被删除后的残留，
// 或早期写入的裸用户名 / 脏数据）。旧实现只按 users 渲染按钮，这类 id 在侧栏
// 显示为协作者、编辑弹窗里却没有任何可点元素 → 用户永远无法把它们移除。
// 这里把它们单独列成可移除的 chip，并提供一次性清理入口。
export function CollaboratorPicker({
  users, selected, onChange, currentUserId,
}: {
  users: User[];
  selected: string[];
  onChange: (ids: string[]) => void;
  currentUserId?: string;
}) {
  const list = users || [];
  const ids = selected || [];
  const knownIds = new Set(list.map((u) => u.id));
  const orphans = ids.filter((id) => !knownIds.has(id));

  const toggle = (id: string) => {
    if (ids.includes(id)) onChange(ids.filter((x) => x !== id));
    else onChange([...ids, id]);
  };

  const removeOrphan = (id: string) => onChange(ids.filter((x) => x !== id));
  const clearOrphans = () => onChange(ids.filter((id) => knownIds.has(id)));

  return (
    <div className="space-y-2">
      {list.length === 0 && (
        <p className="text-[11px] text-muted-foreground">
          暂无可选用户，请先在顶栏「用户管理」中创建账号后再关联协作人。
        </p>
      )}
      {list.length > 0 && (
        <div className="flex flex-wrap gap-2">
          {list.map((u) => {
            const on = ids.includes(u.id);
            const isMe = u.id === currentUserId;
            return (
              <button
                type="button"
                key={u.id}
                onClick={() => toggle(u.id)}
                title={`${u.display_name}（${u.username}）${u.disabled ? " · 已禁用" : ""}`}
                className={cn(
                  "inline-flex items-center gap-1.5 rounded-full px-2.5 py-1 text-[12px] border transition",
                  on
                    ? "bg-brand text-brand-foreground border-brand"
                    : "bg-muted text-muted-foreground border-transparent hover:border-border",
                  u.disabled && !on ? "opacity-50" : "",
                )}
              >
                <span>{u.display_name}</span>
                {isMe && <span className="opacity-70 text-[11px]">我</span>}
              </button>
            );
          })}
        </div>
      )}
      {orphans.length > 0 && (
        <div className="rounded-lg border border-bad/40 bg-bad-soft px-2.5 py-2">
          <div className="mb-1.5 flex items-center justify-between gap-2">
            <span className="text-[11px] font-medium text-foreground">
              失效协作人 {orphans.length} 个：账号已删除或 id 无法识别，点 × 可移除
            </span>
            <button
              type="button"
              onClick={clearOrphans}
              className="shrink-0 text-[11px] font-semibold text-bad hover:underline"
            >
              全部移除
            </button>
          </div>
          <div className="flex flex-wrap gap-1.5">
            {orphans.map((id) => (
              <button
                type="button"
                key={id}
                onClick={() => removeOrphan(id)}
                title={`移除失效协作人 ${id}`}
                className="inline-flex max-w-full items-center gap-1 rounded-full border border-bad/40 bg-card px-2 py-0.5 text-[11px] text-foreground hover:border-bad"
              >
                <span className="max-w-[180px] truncate">{id}</span>
                <X className="h-3 w-3 shrink-0" />
              </button>
            ))}
          </div>
        </div>
      )}
    </div>
  );
}
