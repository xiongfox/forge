import { useEffect, useState } from "react";
import { UserPlus, Pencil, Trash2, ShieldCheck } from "lucide-react";
import { Modal, Button, Input } from "./ui";
import { api, type User } from "../lib/api";

type Role = "admin" | "member";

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
  const [showCreate, setShowCreate] = useState(false);
  const [form, setForm] = useState({ username: "", display_name: "", password: "", role: "member" as Role });

  const [editing, setEditing] = useState<User | null>(null);
  const [editForm, setEditForm] = useState({ display_name: "", password: "", role: "member" as Role, disabled: false });

  const load = async () => {
    try {
      setUsers(await api.listUsers());
    } catch (e) {
      setErr(e instanceof Error ? e.message : "加载用户失败");
    }
  };

  useEffect(() => {
    if (open) {
      setErr("");
      setShowCreate(false);
      setEditing(null);
      load();
    }
  }, [open]);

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
      setForm({ username: "", display_name: "", password: "", role: "member" });
      await load();
      await onChanged();
    } catch (e) {
      setErr(e instanceof Error ? e.message : "创建失败");
    } finally {
      setBusy(false);
    }
  };

  const startEdit = (u: User) => {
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
    if (!window.confirm(`确认删除用户「${u.display_name}」？该操作不可撤销。`)) return;
    setBusy(true);
    setErr("");
    try {
      await api.deleteUser(u.id);
      await load();
      await onChanged();
    } catch (e) {
      setErr(e instanceof Error ? e.message : "删除失败");
    } finally {
      setBusy(false);
    }
  };

  const footer = (
    <Button variant="ghost" onClick={onClose}>关闭</Button>
  );

  return (
    <Modal open={open} onClose={onClose} title="用户管理" description="新增 / 编辑账号、分配角色（管理员 / 成员）、启用或禁用。" width="max-w-2xl" footer={footer}>
      <div className="space-y-4">
        {err && <div className="text-[12px] text-bad bg-bad-soft rounded-lg px-3 py-2">{err}</div>}

        {!showCreate && !editing && (
          <Button variant="outline" onClick={() => setShowCreate(true)}>
            <UserPlus className="h-4 w-4" /> 新建用户
          </Button>
        )}

        {/* 新建表单 */}
        {showCreate && (
          <div className="rounded-xl border border-border bg-muted/40 p-3 space-y-3">
            <div className="text-xs font-semibold text-foreground">新建用户</div>
            <div className="grid grid-cols-2 gap-3">
              <div>
                <label className="block text-[11px] font-semibold text-foreground mb-1">用户名 *</label>
                <Input value={form.username} onChange={(e) => setForm({ ...form, username: e.target.value })} placeholder="登录用户名" />
              </div>
              <div>
                <label className="block text-[11px] font-semibold text-foreground mb-1">显示名</label>
                <Input value={form.display_name} onChange={(e) => setForm({ ...form, display_name: e.target.value })} placeholder="展示名称" />
              </div>
              <div>
                <label className="block text-[11px] font-semibold text-foreground mb-1">密码 *</label>
                <Input type="password" value={form.password} onChange={(e) => setForm({ ...form, password: e.target.value })} placeholder="初始密码" />
              </div>
              <div>
                <label className="block text-[11px] font-semibold text-foreground mb-1">角色</label>
                <select
                  value={form.role}
                  onChange={(e) => setForm({ ...form, role: e.target.value as Role })}
                  className="h-9 w-full rounded-lg border border-input bg-card px-3 text-sm outline-none focus:border-brand"
                >
                  <option value="member">成员</option>
                  <option value="admin">管理员</option>
                </select>
              </div>
            </div>
            <div className="flex justify-end gap-2">
              <Button variant="ghost" onClick={() => setShowCreate(false)} disabled={busy}>取消</Button>
              <Button variant="primary" onClick={submitCreate} disabled={busy}>创建</Button>
            </div>
          </div>
        )}

        {/* 编辑表单 */}
        {editing && (
          <div className="rounded-xl border border-border bg-muted/40 p-3 space-y-3">
            <div className="text-xs font-semibold text-foreground">编辑用户：{editing.username}</div>
            <div className="grid grid-cols-2 gap-3">
              <div>
                <label className="block text-[11px] font-semibold text-foreground mb-1">显示名</label>
                <Input value={editForm.display_name} onChange={(e) => setEditForm({ ...editForm, display_name: e.target.value })} />
              </div>
              <div>
                <label className="block text-[11px] font-semibold text-foreground mb-1">新密码（留空不改）</label>
                <Input type="password" value={editForm.password} onChange={(e) => setEditForm({ ...editForm, password: e.target.value })} placeholder="不修改请留空" />
              </div>
              <div>
                <label className="block text-[11px] font-semibold text-foreground mb-1">角色</label>
                <select
                  value={editForm.role}
                  onChange={(e) => setEditForm({ ...editForm, role: e.target.value as Role })}
                  className="h-9 w-full rounded-lg border border-input bg-card px-3 text-sm outline-none focus:border-brand"
                >
                  <option value="member">成员</option>
                  <option value="admin">管理员</option>
                </select>
              </div>
              <div className="flex items-end">
                <label className="flex items-center gap-2 text-[12px] text-foreground cursor-pointer">
                  <input
                    type="checkbox"
                    checked={editForm.disabled}
                    onChange={(e) => setEditForm({ ...editForm, disabled: e.target.checked })}
                    className="h-4 w-4"
                  />
                  禁用该账号
                </label>
              </div>
            </div>
            <div className="flex justify-end gap-2">
              <Button variant="ghost" onClick={() => setEditing(null)} disabled={busy}>取消</Button>
              <Button variant="primary" onClick={submitEdit} disabled={busy}>保存</Button>
            </div>
          </div>
        )}

        {/* 用户列表 */}
        {!editing && (
          <div className="rounded-xl border border-border overflow-hidden">
            <table className="w-full text-[12px]">
              <thead className="bg-muted/60 text-muted-foreground">
                <tr>
                  <th className="text-left px-3 py-2 font-semibold">显示名</th>
                  <th className="text-left px-3 py-2 font-semibold">用户名</th>
                  <th className="text-left px-3 py-2 font-semibold">角色</th>
                  <th className="text-left px-3 py-2 font-semibold">状态</th>
                  <th className="text-right px-3 py-2 font-semibold">操作</th>
                </tr>
              </thead>
              <tbody>
                {users.map((u) => (
                  <tr key={u.id} className="border-t border-border">
                    <td className="px-3 py-2 text-foreground font-medium">
                      {u.display_name}
                      {u.id === currentUser?.id && <span className="ml-1 text-[10px] text-muted-foreground">(我)</span>}
                    </td>
                    <td className="px-3 py-2 text-muted-foreground">{u.username}</td>
                    <td className="px-3 py-2">
                      {u.role === "admin" ? (
                        <span className="inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[11px] font-semibold bg-brand/10 text-brand">
                          <ShieldCheck className="h-3 w-3" /> 管理员
                        </span>
                      ) : (
                        <span className="inline-flex items-center rounded-full px-2 py-0.5 text-[11px] font-semibold bg-muted text-muted-foreground">成员</span>
                      )}
                    </td>
                    <td className="px-3 py-2">
                      {u.disabled ? (
                        <span className="text-bad">已禁用</span>
                      ) : (
                        <span className="text-ok">正常</span>
                      )}
                    </td>
                    <td className="px-3 py-2 text-right whitespace-nowrap">
                      <button
                        onClick={() => startEdit(u)}
                        className="inline-flex items-center gap-1 text-muted-foreground hover:text-foreground mr-3"
                        title="编辑"
                      >
                        <Pencil className="h-3.5 w-3.5" />
                      </button>
                      <button
                        onClick={() => doDelete(u)}
                        disabled={u.id === currentUser?.id}
                        className="inline-flex items-center gap-1 text-bad hover:underline disabled:opacity-30 disabled:no-underline"
                        title={u.id === currentUser?.id ? "不能删除自己" : "删除"}
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                      </button>
                    </td>
                  </tr>
                ))}
                {users.length === 0 && (
                  <tr><td colSpan={5} className="px-3 py-6 text-center text-muted-foreground">暂无用户</td></tr>
                )}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </Modal>
  );
}
