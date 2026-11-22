import { useEffect, useMemo, useState, type ReactNode } from "react";
import { AlertTriangle, Pencil, Search, ShieldCheck, Trash2, UserPlus, X } from "lucide-react";
import { Button, Callout, Input, Modal, Spinner } from "./ui";
import { api, type User } from "../lib/api";
import { cn } from "../lib/utils";

type Role = "admin" | "member";

/**
 * 用户管理弹窗。
 *
 * 设计约束（与 ui.tsx 的基础组件层保持一致）：
 * - 表单一律「label 左列 + 控件右列」同行对齐，窄屏才退化为上下堆叠；
 * - 原生 select 复用 Input 的焦点语言（outline-none 必须配 focus-visible 环）；
 * - 新建 / 编辑表单是列表上方的临时卡片，列表**始终常驻**，编辑行就地高亮，
 *   不再把整张表藏起来导致用户丢失上下文；
 * - 破坏性操作走行内二次确认（不再弹浏览器原生 confirm，破坏视觉与键盘链路）；
 * - 所有图标按钮有可访问名与 36px 触控目标，状态一律「色点 + 文字」。
 */
const SELECT_CLASS =
  "h-9 w-full rounded-lg border border-input bg-card px-3 text-sm outline-none " +
  "focus:border-brand focus-visible:ring-2 focus-visible:ring-ring transition-colors duration-150";

const EMPTY_CREATE = { username: "", display_name: "", password: "", role: "member" as Role };

/** 单行表单字段：桌面端标签与控件同行，移动端才堆叠。 */
function Field({ label, htmlFor, children }: { label: string; htmlFor: string; children: ReactNode }) {
  return (
    <div className="grid grid-cols-1 gap-1 sm:grid-cols-[76px_minmax(0,1fr)] sm:items-center sm:gap-3">
      <label htmlFor={htmlFor} className="whitespace-nowrap text-[12px] font-medium text-fg-2">{label}</label>
      <div className="min-w-0">{children}</div>
    </div>
  );
}

export function UserManagementDialog({
  open, currentUser, onClose, onChanged,
}: {
  open: boolean;
  currentUser: User | null;
  onClose: () => void;
  onChanged: () => void | Promise<void>;
}) {
  const [users, setUsers] = useState<User[]>([]);
  const [err, setErr] = useState("");
  const [busy, setBusy] = useState(false);
  const [loading, setLoading] = useState(false);
  const [q, setQ] = useState("");
  const [showCreate, setShowCreate] = useState(false);
  const [form, setForm] = useState(EMPTY_CREATE);

  const [editing, setEditing] = useState<User | null>(null);
  const [editForm, setEditForm] = useState({ display_name: "", password: "", role: "member" as Role, disabled: false });
  /** 行内二次确认：记录待删除用户 id，第一次点删除只展开确认，再点才真删 */
  const [confirmDeleteId, setConfirmDeleteId] = useState<string | null>(null);

  const load = async () => {
    setLoading(true);
    try {
      setUsers(await api.listUsers());
    } catch (e) {
      setErr(e instanceof Error ? e.message : "加载用户失败");
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    if (!open) return;
    setErr("");
    setQ("");
    setShowCreate(false);
    setEditing(null);
    setConfirmDeleteId(null);
    setForm(EMPTY_CREATE);
    void load();
  }, [open]);

  const filtered = useMemo(() => {
    const kw = q.trim().toLowerCase();
    if (!kw) return users;
    return users.filter((u) =>
      u.display_name.toLowerCase().includes(kw) || u.username.toLowerCase().includes(kw));
  }, [users, q]);

  const submitCreate = async () => {
    if (!form.username.trim() || !form.password) {
      setErr("用户名与密码均为必填");
      return;
    }
    setBusy(true);
    setErr("");
    try {
      await api.createUser({
        username: form.username.trim(),
        password: form.password,
        display_name: form.display_name.trim() || undefined,
        role: form.role,
      });
      setShowCreate(false);
      setForm(EMPTY_CREATE);
      await load();
      await onChanged();
    } catch (e) {
      setErr(e instanceof Error ? e.message : "创建失败");
    } finally {
      setBusy(false);
    }
  };

  const startEdit = (u: User) => {
    setShowCreate(false);
    setConfirmDeleteId(null);
    setErr("");
    setEditing(u);
    setEditForm({ display_name: u.display_name, password: "", role: u.role, disabled: u.disabled });
  };

  const submitEdit = async () => {
    if (!editing) return;
    setBusy(true);
    setErr("");
    try {
      const patch: { display_name: string; role: Role; disabled: boolean; password?: string } = {
        display_name: editForm.display_name,
        role: editForm.role,
        disabled: editForm.disabled,
      };
      if (editForm.password) patch.password = editForm.password;
      await api.updateUser(editing.id, patch);
      setEditing(null);
      await load();
      await onChanged();
    } catch (e) {
      setErr(e instanceof Error ? e.message : "更新失败");
    } finally {
      setBusy(false);
    }
  };

  const doDelete = async (u: User) => {
    if (u.id === currentUser?.id) {
      setErr("不能删除当前登录账号");
      return;
    }
    if (confirmDeleteId !== u.id) {
      setConfirmDeleteId(u.id);
      setErr("");
      return;
    }
    setBusy(true);
    setErr("");
    try {
      await api.deleteUser(u.id);
      setConfirmDeleteId(null);
      await load();
      await onChanged();
    } catch (e) {
      setErr(e instanceof Error ? e.message : "删除失败");
    } finally {
      setBusy(false);
    }
  };

  const formOpen = showCreate || !!editing;
  const footer = <Button variant="ghost" onClick={onClose}>关闭</Button>;

  return (
    <Modal open={open} onClose={onClose} title="用户管理" description="新增 / 编辑账号、分配角色（管理员 / 成员）、启用或禁用。" width="max-w-2xl" footer={footer}>
      <div className="space-y-4">
        {err && (
          <div role="alert">
            <Callout tone="bad" icon={<AlertTriangle className="h-3.5 w-3.5" />}>{err}</Callout>
          </div>
        )}

        {/* 工具条：搜索 / 人数 / 新建，位置固定，不随表单开合跳动 */}
        <div className="flex items-center justify-between gap-3">
          <div className="relative w-full max-w-[240px]">
            <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-fg-3" />
            <Input
              id="user-search"
              aria-label="搜索用户"
              value={q}
              onChange={(e) => { setQ(e.target.value); setConfirmDeleteId(null); }}
              placeholder="搜索用户名 / 显示名"
              className="h-8 pl-8 text-[12px]"
            />
          </div>
          <div className="flex shrink-0 items-center gap-2">
            <span className="text-[11px] tabular-nums text-fg-3">
              {q.trim() ? `${filtered.length}/${users.length}` : users.length} 人
            </span>
            <Button
              size="sm"
              variant="outline"
              disabled={formOpen || busy}
              onClick={() => { setEditing(null); setConfirmDeleteId(null); setErr(""); setShowCreate(true); }}
            >
              <UserPlus className="h-3.5 w-3.5" /> 新建用户
            </Button>
          </div>
        </div>

        {/* 新建表单 */}
        {showCreate && (
          <form
            className="space-y-3 rounded-xl border border-border bg-muted/40 p-4"
            onSubmit={(e) => { e.preventDefault(); void submitCreate(); }}
          >
            <div className="flex items-center justify-between">
              <h4 className="text-[13px] font-semibold text-foreground">新建用户</h4>
              <Button type="button" size="icon" variant="ghost" aria-label="关闭新建表单" title="取消新建"
                onClick={() => setShowCreate(false)} className="h-8 w-8">
                <X className="h-4 w-4" />
              </Button>
            </div>
            <div className="grid gap-3 sm:grid-cols-2">
              <Field label="用户名 *" htmlFor="new-username">
                <Input id="new-username" autoComplete="off" value={form.username}
                  onChange={(e) => setForm({ ...form, username: e.target.value })} placeholder="登录用户名" />
              </Field>
              <Field label="显示名" htmlFor="new-display">
                <Input id="new-display" value={form.display_name}
                  onChange={(e) => setForm({ ...form, display_name: e.target.value })} placeholder="展示名称" />
              </Field>
              <Field label="密码 *" htmlFor="new-password">
                <Input id="new-password" type="password" autoComplete="new-password" value={form.password}
                  onChange={(e) => setForm({ ...form, password: e.target.value })} placeholder="初始密码" />
              </Field>
              <Field label="角色" htmlFor="new-role">
                <select id="new-role" value={form.role}
                  onChange={(e) => setForm({ ...form, role: e.target.value as Role })} className={SELECT_CLASS}>
                  <option value="member">成员</option>
                  <option value="admin">管理员</option>
                </select>
              </Field>
            </div>
            <div className="flex justify-end gap-2 pt-1">
              <Button type="button" variant="ghost" onClick={() => setShowCreate(false)} disabled={busy}>取消</Button>
              <Button type="submit" variant="primary" loading={busy}>创建</Button>
            </div>
          </form>
        )}

        {/* 编辑表单（列表保持可见，正在编辑的行在下方高亮） */}
        {editing && (
          <form
            className="space-y-3 rounded-xl border border-brand/25 bg-muted/40 p-4"
            onSubmit={(e) => { e.preventDefault(); void submitEdit(); }}
          >
            <div className="flex items-center justify-between">
              <h4 className="text-[13px] font-semibold text-foreground">编辑用户：<span className="font-mono text-brand">{editing.username}</span></h4>
              <Button type="button" size="icon" variant="ghost" aria-label="关闭编辑表单" title="取消编辑"
                onClick={() => setEditing(null)} className="h-8 w-8">
                <X className="h-4 w-4" />
              </Button>
            </div>
            <div className="grid gap-3 sm:grid-cols-2">
              <Field label="显示名" htmlFor="edit-display">
                <Input id="edit-display" value={editForm.display_name}
                  onChange={(e) => setEditForm({ ...editForm, display_name: e.target.value })} />
              </Field>
              <Field label="新密码" htmlFor="edit-password">
                <Input id="edit-password" type="password" autoComplete="new-password" value={editForm.password}
                  onChange={(e) => setEditForm({ ...editForm, password: e.target.value })} placeholder="留空则不修改" />
              </Field>
              <Field label="角色" htmlFor="edit-role">
                <select id="edit-role" value={editForm.role}
                  onChange={(e) => setEditForm({ ...editForm, role: e.target.value as Role })} className={SELECT_CLASS}>
                  <option value="member">成员</option>
                  <option value="admin">管理员</option>
                </select>
              </Field>
              <Field label="账号状态" htmlFor="edit-disabled">
                <span className="inline-flex h-9 items-center gap-2 text-[12px] text-foreground">
                  <input id="edit-disabled" type="checkbox" checked={editForm.disabled}
                    onChange={(e) => setEditForm({ ...editForm, disabled: e.target.checked })} className="h-4 w-4" />
                  禁用该账号
                </span>
              </Field>
            </div>
            <div className="flex justify-end gap-2 pt-1">
              <Button type="button" variant="ghost" onClick={() => setEditing(null)} disabled={busy}>取消</Button>
              <Button type="submit" variant="primary" loading={busy}>保存</Button>
            </div>
          </form>
        )}

        {/* 用户列表：常驻，编辑 / 删除确认都在行内体现 */}
        <div className="overflow-hidden rounded-xl border border-border">
          <table className="w-full text-[13px]">
            <caption className="sr-only">账号列表</caption>
            <thead className="bg-muted/60 text-fg-2">
              <tr>
                <th scope="col" className="px-3 py-2 text-left font-semibold">显示名</th>
                <th scope="col" className="px-3 py-2 text-left font-semibold">用户名</th>
                <th scope="col" className="px-3 py-2 text-left font-semibold">角色</th>
                <th scope="col" className="px-3 py-2 text-left font-semibold">状态</th>
                <th scope="col" className="px-3 py-2 text-right font-semibold">操作</th>
              </tr>
            </thead>
            <tbody>
              {loading ? (
                <tr>
                  <td colSpan={5} className="px-3 py-8 text-center text-fg-3">
                    <span className="inline-flex items-center gap-2"><Spinner className="h-3.5 w-3.5" /> 正在加载用户…</span>
                  </td>
                </tr>
              ) : filtered.length === 0 ? (
                <tr>
                  <td colSpan={5} className="px-3 py-8 text-center text-fg-3">
                    {users.length === 0 ? "暂无用户，点「新建用户」创建第一个账号" : "没有匹配的账号，试试别的关键词"}
                  </td>
                </tr>
              ) : filtered.map((u) => {
                const isSelf = u.id === currentUser?.id;
                const confirming = confirmDeleteId === u.id;
                return (
                  <tr key={u.id} className={cn(
                    "border-t border-border transition-colors",
                    editing?.id === u.id && "bg-brand/[0.06]",
                    confirming && "bg-bad-soft/40",
                  )}>
                    <td className="px-3 py-2">
                      <div className="flex items-center gap-2">
                        <span className="flex h-7 w-7 shrink-0 items-center justify-center rounded-full bg-brand/10 text-[11px] font-semibold text-brand">
                          {u.display_name.slice(0, 1) || "?"}
                        </span>
                        <span className="font-medium text-foreground">{u.display_name}</span>
                        {isSelf && <span className="text-[11px] text-fg-3">(我)</span>}
                      </div>
                    </td>
                    <td className="px-3 py-2 font-mono text-[12px] text-fg-2">{u.username}</td>
                    <td className="px-3 py-2">
                      {u.role === "admin" ? (
                        <span className="inline-flex items-center gap-1 rounded-full bg-brand/10 px-2 py-0.5 text-[11px] font-semibold text-brand">
                          <ShieldCheck className="h-3 w-3" /> 管理员
                        </span>
                      ) : (
                        <span className="inline-flex items-center rounded-full bg-muted px-2 py-0.5 text-[11px] font-semibold text-fg-2">成员</span>
                      )}
                    </td>
                    <td className="px-3 py-2">
                      <span className="inline-flex items-center gap-1.5 text-[11px] font-medium">
                        <span className={cn("h-1.5 w-1.5 rounded-full", u.disabled ? "bg-bad" : "bg-ok")} />
                        <span className={u.disabled ? "text-bad-text" : "text-ok-text"}>{u.disabled ? "已禁用" : "正常"}</span>
                      </span>
                    </td>
                    <td className="whitespace-nowrap px-3 py-2 text-right">
                      {confirming ? (
                        <span aria-live="polite" className="inline-flex items-center gap-1.5">
                          <span className="mr-1 text-[11px] font-medium text-bad-text">确认删除？</span>
                          <Button size="sm" variant="destructive" disabled={busy}
                            aria-label={`确认删除用户 ${u.display_name}`} onClick={() => void doDelete(u)}>删除</Button>
                          <Button size="sm" variant="ghost" disabled={busy}
                            onClick={() => setConfirmDeleteId(null)}>取消</Button>
                        </span>
                      ) : (
                        <span className="inline-flex items-center gap-1">
                          <Button size="icon" variant="ghost" disabled={busy}
                            className="h-9 w-9 text-fg-2 hover:text-brand"
                            aria-label={`编辑用户 ${u.display_name}`} title="编辑" onClick={() => startEdit(u)}>
                            <Pencil className="h-3.5 w-3.5" />
                          </Button>
                          <Button size="icon" variant="ghost" disabled={isSelf || busy}
                            className="h-9 w-9 text-bad hover:bg-bad-soft"
                            aria-label={`删除用户 ${u.display_name}`} title={isSelf ? "不能删除自己" : "删除"}
                            onClick={() => void doDelete(u)}>
                            <Trash2 className="h-3.5 w-3.5" />
                          </Button>
                        </span>
                      )}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      </div>
    </Modal>
  );
}
