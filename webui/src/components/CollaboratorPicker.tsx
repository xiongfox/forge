import { cn } from "../lib/utils";
import type { User } from "../lib/api";

// 协作人员多选：以用户为单位切换选中，返回选中的用户 id 列表。
// 用于需求创建 / 编辑时关联「谁参与本需求」。
export function CollaboratorPicker({
  users, selected, onChange, currentUserId,
}: {
  users: User[];
  selected: string[];
  onChange: (ids: string[]) => void;
  currentUserId?: string;
}) {
  const toggle = (id: string) => {
    if (selected.includes(id)) onChange(selected.filter((x) => x !== id));
    else onChange([...selected, id]);
  };

  if (!users || users.length === 0) {
    return (
      <p className="text-[11px] text-muted-foreground">
        暂无可选用户，请先在顶栏「用户管理」中创建账号后再关联协作人。
      </p>
    );
  }

  return (
    <div className="flex flex-wrap gap-2">
      {users.map((u) => {
        const on = selected.includes(u.id);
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
            {isMe && <span className="opacity-70 text-[10px]">我</span>}
          </button>
        );
      })}
    </div>
  );
}
