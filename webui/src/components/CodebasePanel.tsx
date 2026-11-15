import { useEffect, useState } from "react";
import { GitBranch, Plus, Trash2, Loader2, FolderGit2, ChevronDown, ChevronRight, Pencil, Check, X } from "lucide-react";
import { api, type CodebaseBinding, type User } from "../lib/api";
import { Button, Input } from "./ui";

// 需求 ↔ 代码库绑定面板：一个需求可绑定多个代码库（git 地址 + 分支 + 可选本地路径 + 负责人），
// Plan / Design 阶段把这些绑定作为「现状分析」素材；Build 阶段对有本地路径的库直接改码。
// 负责人（owner）用于团队协作：每个代码库（=系统）指定负责人，前端胶囊系统条据此展示
// 负责人头像、并作为 stale 通知的归属。
// 支持收起/展开：点头部整行切换；已绑定数量在收起时仍可见。
export function CodebasePanel({ requirementId, defaultCollapsed = false, onChanged, onCodebasesChange, users = [] }: {
  requirementId: string; defaultCollapsed?: boolean;
  onChanged?: () => void | Promise<void>;
  onCodebasesChange?: (items: CodebaseBinding[]) => void;
  users?: User[];
}) {
  const [items, setItems] = useState<CodebaseBinding[]>([]);
  const [loading, setLoading] = useState(false);
  const [adding, setAdding] = useState(false);
  const [gitUrl, setGitUrl] = useState("");
  const [branch, setBranch] = useState("");
  const [name, setName] = useState("");
  const [localPath, setLocalPath] = useState("");
  const [owner, setOwner] = useState("");
  const [err, setErr] = useState("");
  const [collapsed, setCollapsed] = useState(defaultCollapsed);
  // 行内编辑：editingId 指向正在编辑的绑定；editForm 为预填的表单副本（改了不点保存不落库）
  const [editingId, setEditingId] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [editForm, setEditForm] = useState<{
    name: string; git_url: string; branch: string; local_path: string; owner: string;
  }>({ name: "", git_url: "", branch: "", local_path: "", owner: "" });

  const refresh = async () => {
    if (!requirementId) return;
    setLoading(true);
    try {
      const list = await api.listCodebases(requirementId);
      setItems(list);
      if (onCodebasesChange) onCodebasesChange(list);
    } catch {
      /* ignore */
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => { refresh(); }, [requirementId]);

  const doAdd = async () => {
    setErr("");
    if (!gitUrl.trim()) { setErr("git 地址不能为空"); return; }
    setAdding(true);
    try {
      await api.addCodebase(requirementId, {
        name: name.trim(), git_url: gitUrl.trim(), branch: branch.trim(),
        local_path: localPath.trim(), owner: owner || undefined,
      });
      setGitUrl(""); setBranch(""); setName(""); setLocalPath(""); setOwner("");
      await refresh();
      // 代码库绑定变化 → 后端已将所有已执行阶段标记为 stale，通知看板刷新展示
      if (onChanged) await onChanged();
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setAdding(false);
    }
  };

  const doDelete = async (id: string) => {
    // 解绑属于破坏性操作：确认后执行，避免误触丢失绑定配置
    if (!window.confirm("确定解绑该代码库？解绑后 Plan 现状分析 / Design / Build 改码将不再覆盖它（可随时重新绑定）。")) return;
    try {
      await api.deleteCodebase(requirementId, id);
      await refresh();
      // 代码库绑定变化 → 后端已将所有已执行阶段标记为 stale，通知看板刷新展示
      if (onChanged) await onChanged();
    } catch (e) {
      setErr((e as Error).message);
    }
  };

  // 进入编辑：把该绑定当前值预填进表单，避免误以为改了没保存
  const startEdit = (cb: CodebaseBinding) => {
    setErr("");
    setEditingId(cb.id);
    setEditForm({
      name: cb.name ?? "",
      git_url: cb.git_url ?? "",
      branch: cb.branch ?? "",
      local_path: cb.local_path ?? "",
      owner: cb.owner ?? "",
    });
  };

  const doSaveEdit = async () => {
    setErr("");
    if (!editForm.git_url.trim()) { setErr("git 地址不能为空"); return; }
    if (!editingId) return;
    setSaving(true);
    try {
      await api.updateCodebase(requirementId, editingId, {
        name: editForm.name.trim(), git_url: editForm.git_url.trim(),
        branch: editForm.branch.trim(), local_path: editForm.local_path.trim(),
        owner: editForm.owner || undefined,
      });
      setEditingId(null);
      await refresh();
      // 代码库绑定变化 → 后端已将所有已执行阶段标记为 stale，通知看板刷新展示
      if (onChanged) await onChanged();
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="rounded-xl border border-border bg-card shadow-sm">
      {/* 头部：整行可点击切换收起/展开 */}
      <button
        type="button"
        onClick={() => setCollapsed((c) => !c)}
        className="w-full flex items-center gap-2 px-4 py-2.5 border-b border-border text-left hover:bg-muted/40 transition"
        title={collapsed ? "展开" : "收起"}
      >
        {collapsed
          ? <ChevronRight className="h-4 w-4 text-muted-foreground shrink-0" />
          : <ChevronDown className="h-4 w-4 text-muted-foreground shrink-0" />}
        <FolderGit2 className="h-4 w-4 text-brand shrink-0" />
        <span className="text-[13px] font-bold text-foreground shrink-0">关联代码库</span>
        <span className="text-[11px] text-muted-foreground truncate">
          {items.length > 0
            ? `${items.length} 个${collapsed ? " · 已收起" : " · 供 Plan 现状分析与 Build 改码"}`
            : collapsed ? "未绑定" : "绑定后规划阶段会先分析代码库现状"}
        </span>
        {!collapsed && (
          <span className="ml-auto text-[11px] text-muted-foreground shrink-0">git 地址 + 分支，可绑定多个</span>
        )}
      </button>

      {!collapsed && (
        <div className="px-4 py-3 space-y-2">
        {loading && <div className="text-xs text-muted-foreground py-1">加载中…</div>}

        {items.map((cb) => {
          const ow = users.find((u) => u.id === cb.owner || u.username === cb.owner || u.display_name === cb.owner);
          // 编辑态：同一行就地展开为表单，保存前不落库
          if (editingId === cb.id) {
            return (
              <div key={cb.id} className="rounded-lg border border-brand/50 bg-brand/5 px-3 py-2 space-y-2">
                <div className="flex flex-wrap items-center gap-2">
                  <Input
                    value={editForm.name}
                    onChange={(e) => setEditForm({ ...editForm, name: e.target.value })}
                    placeholder="名称（留空默认取仓库名）"
                    className="h-8 flex-1 min-w-[140px] text-[12.5px]"
                  />
                  <Input
                    value={editForm.git_url}
                    onChange={(e) => setEditForm({ ...editForm, git_url: e.target.value })}
                    placeholder="git 地址"
                    className="h-8 flex-[2] min-w-[220px] text-[12.5px] font-mono"
                  />
                  <Input
                    value={editForm.branch}
                    onChange={(e) => setEditForm({ ...editForm, branch: e.target.value })}
                    placeholder="分支（选填）"
                    className="h-8 w-[130px] text-[12.5px]"
                  />
                  <Input
                    value={editForm.local_path}
                    onChange={(e) => setEditForm({ ...editForm, local_path: e.target.value })}
                    placeholder="本地路径（选填，供 Build 改码）"
                    className="h-8 flex-1 min-w-[180px] text-[12.5px] font-mono"
                  />
                  <select
                    value={editForm.owner}
                    onChange={(e) => setEditForm({ ...editForm, owner: e.target.value })}
                    className="h-8 px-2 rounded-lg border border-border bg-card text-[12.5px] outline-none focus:border-brand focus-visible:ring-2 focus-visible:ring-ring min-w-[120px]"
                    title="系统负责人"
                  >
                    <option value="">负责人（选填）</option>
                    {users.map((u) => (
                      <option key={u.id} value={u.id}>{u.display_name}{u.role === "admin" ? "（管理员）" : ""}</option>
                    ))}
                  </select>
                </div>
                <div className="flex items-center gap-2">
                  <Button size="sm" variant="primary" onClick={doSaveEdit} disabled={saving}>
                    {saving ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Check className="h-3.5 w-3.5" />}
                    保存
                  </Button>
                  <Button size="sm" variant="ghost" onClick={() => setEditingId(null)}>
                    <X className="h-3.5 w-3.5" /> 取消
                  </Button>
                  <span className="text-[11px] text-muted-foreground">
                    保存后已执行的阶段会被标记为待重跑（stale）
                  </span>
                </div>
              </div>
            );
          }
          return (
          <div key={cb.id} className="flex items-center gap-2 rounded-lg border border-border bg-muted/40 px-3 py-2">
            <GitBranch className="h-3.5 w-3.5 text-muted-foreground shrink-0" />
            <span className="text-[12.5px] font-semibold text-foreground shrink-0">{cb.name}</span>
            <span className="text-[11.5px] text-muted-foreground truncate flex-1 font-mono">{cb.git_url}</span>
            {cb.local_path ? (
              <span className="text-[10.5px] font-bold text-ok bg-ok-soft rounded-full px-2 py-0.5 shrink-0" title={cb.local_path}>
                本地就绪
              </span>
            ) : null}
            {cb.branch ? (
              <span className="text-[10.5px] font-bold text-brand bg-brand/10 rounded-full px-2 py-0.5 shrink-0">
                {cb.branch}
              </span>
            ) : (
              <span className="text-[10.5px] text-muted-foreground shrink-0">默认分支</span>
            )}
            {cb.owner ? (
              <span className="text-[10.5px] font-semibold text-foreground bg-muted rounded-full px-2 py-0.5 shrink-0" title={`负责人：${ow?.display_name ?? cb.owner}`}>
                负责：{ow?.display_name ?? cb.owner}
              </span>
            ) : null}
            <Button size="icon" variant="ghost" className="text-muted-foreground hover:text-brand shrink-0" onClick={() => startEdit(cb)} title="编辑该代码库绑定">
              <Pencil className="h-3.5 w-3.5" />
            </Button>
            <Button size="icon" variant="ghost" className="text-bad hover:text-bad shrink-0" onClick={() => doDelete(cb.id)} title="解绑">
              <Trash2 className="h-3.5 w-3.5" />
            </Button>
          </div>
          );
        })}

        {!loading && items.length === 0 && (
          <p className="text-[12px] text-muted-foreground py-1">
            尚未绑定代码库。绑定后，Plan 阶段会先做现状分析再规划，Design/Build 会以这些库为改动目标。
          </p>
        )}

        {/* 添加表单：单行紧凑 */}
        <div className="flex flex-wrap items-center gap-2 pt-1">
          <Input
            value={name}
            onChange={(e) => setName(e.target.value)}
            placeholder="名称（选填，默认取仓库名）"
            className="h-8 flex-1 min-w-[140px] text-[12.5px]"
          />
          <Input
            value={gitUrl}
            onChange={(e) => setGitUrl(e.target.value)}
            placeholder="git 地址，如 git@github.com:org/repo.git"
            className="h-8 flex-[2] min-w-[220px] text-[12.5px] font-mono"
            onKeyDown={(e) => e.key === "Enter" && doAdd()}
          />
          <Input
            value={branch}
            onChange={(e) => setBranch(e.target.value)}
            placeholder="分支（选填）"
            className="h-8 w-[130px] text-[12.5px]"
            onKeyDown={(e) => e.key === "Enter" && doAdd()}
          />
          <Input
            value={localPath}
            onChange={(e) => setLocalPath(e.target.value)}
            placeholder="本地路径（选填，供 Build 改码）"
            className="h-8 flex-1 min-w-[180px] text-[12.5px] font-mono"
            onKeyDown={(e) => e.key === "Enter" && doAdd()}
          />
          <select
            value={owner}
            onChange={(e) => setOwner(e.target.value)}
            className="h-8 px-2 rounded-lg border border-border bg-card text-[12.5px] outline-none focus:border-brand focus-visible:ring-2 focus-visible:ring-ring min-w-[120px]"
            title="系统负责人（选填，团队协作场景指定该代码库的负责人）"
          >
            <option value="">负责人（选填）</option>
            {users.map((u) => (
              <option key={u.id} value={u.id}>{u.display_name}{u.role === "admin" ? "（管理员）" : ""}</option>
            ))}
          </select>
          <Button size="sm" variant="primary" onClick={doAdd} disabled={adding}>
            {adding ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Plus className="h-3.5 w-3.5" />}
            绑定
          </Button>
        </div>
        {err && <p className="text-[11.5px] text-bad font-semibold">{err}</p>}
        </div>
      )}
    </div>
  );
}
