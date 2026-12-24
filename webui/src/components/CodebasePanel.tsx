import { useEffect, useId, useState } from "react";
import { GitBranch, Plus, Trash2, Loader2, FolderGit2, ChevronDown, ChevronRight, Pencil, Check, X } from "lucide-react";
import { api, type CodebaseBinding, type CodebaseLocalState, type User } from "../lib/api";
import { Button, Input } from "./ui";
import { BuildEnvSection, BUILD_ENV_FIELDS } from "./BuildEnvSection";

// 需求 ↔ 代码库绑定面板：一个需求可绑定多个代码库（git 地址 + 分支 + 可选本地路径 + 负责人），
// Plan / Design 阶段把这些绑定作为「现状分析」素材；Build 阶段对有本地路径的库直接改码。
// 负责人（owner）用于团队协作：每个代码库（=系统）指定负责人，前端胶囊系统条据此展示
// 负责人头像、并作为 stale 通知的归属。
// 支持收起/展开：点头部整行切换；已绑定数量在收起时仍可见。

// 「本地就绪」必须是算出来的，不是「填了路径」的同义词：
// 真实案例（2026-11-17）绑定写 yas-master_yeshang、工作区停在 yas-master_jpy，界面却一片绿，
// 台账拿另一条分支的代码核验接口，全程没有痕迹。这里只显示后端算出的实况。
function localBadge(st?: CodebaseLocalState): { label: string; cls: string; title: string } | null {
  if (!st || st.state === "no_path") return null;
  const path = st.path || "";
  switch (st.state) {
    case "ready":
      return {
        label: "本地就绪",
        cls: "text-ok bg-ok-soft",
        title: st.local_branch ? `${path}\n检出分支：${st.local_branch}` : path,
      };
    case "branch_mismatch":
      return {
        label: `分支不一致 · ${st.local_branch || "?"}`,
        cls: "text-amber-700 bg-amber-100",
        title: `${st.note || ""}\n绑定写的是 ${st.bound_branch || "（未指定）"}，工作区停在 ${st.local_branch || "?"}。\n`
          + `台账的接口核验读的是工作区文件——这份代码不是绑定分支的，结论不可信。\n\n`
          + `修正：git -C ${path} checkout ${st.bound_branch || "<分支>"}（或把绑定分支改成 ${st.local_branch || "当前分支"}）`,
      };
    case "branch_missing":
      return {
        label: "分支不存在",
        cls: "text-bad bg-bad/10",
        title: `${st.note || ""}\n绑定分支在本地与 origin 都找不到，分支名可能写错。`,
      };
    case "missing":
      return { label: "路径不存在", cls: "text-bad bg-bad/10", title: st.note || `本地路径不存在：${path}` };
    case "not_git":
      return { label: "非 git 仓库", cls: "text-amber-700 bg-amber-100", title: st.note || "目录在，但不是 git 仓库" };
    case "detached":
      return { label: "游离 HEAD", cls: "text-amber-700 bg-amber-100", title: st.note || "HEAD 不在任何分支上" };
    default:
      return null;
  }
}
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
  // 构建环境约定（选填）：新增态与编辑态各自记忆展开状态，互不串台
  const [showEnv, setShowEnv] = useState(false);
  const [editShowEnv, setEditShowEnv] = useState(false);
  const envId = useId();
  const [setup, setSetup] = useState("");
  const [verify, setVerify] = useState("");
  const [needs, setNeeds] = useState("");
  const [err, setErr] = useState("");
  const [collapsed, setCollapsed] = useState(defaultCollapsed);
  // 行内编辑：editingId 指向正在编辑的绑定；editForm 为预填的表单副本（改了不点保存不落库）
  const [editingId, setEditingId] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [editForm, setEditForm] = useState<{
    name: string; git_url: string; branch: string; local_path: string; owner: string;
    setup: string; verify: string; needs: string;
  }>({ name: "", git_url: "", branch: "", local_path: "", owner: "", setup: "", verify: "", needs: "" });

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
        setup: setup.trim(), verify: verify.trim(), needs: needs.trim(),
      });
      setGitUrl(""); setBranch(""); setName(""); setLocalPath(""); setOwner("");
      setSetup(""); setVerify(""); setNeeds(""); setShowEnv(false);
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
    // 已配置过环境约定的绑定默认展开，避免用户以为「没有这项功能」
    setEditShowEnv(!!(cb.setup || cb.verify || cb.needs));
    setEditForm({
      name: cb.name ?? "",
      git_url: cb.git_url ?? "",
      branch: cb.branch ?? "",
      local_path: cb.local_path ?? "",
      owner: cb.owner ?? "",
      setup: cb.setup ?? "",
      verify: cb.verify ?? "",
      needs: cb.needs ?? "",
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
        setup: editForm.setup.trim(), verify: editForm.verify.trim(), needs: editForm.needs.trim(),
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
                    className="h-8 flex-1 min-w-[140px] text-[13px]"
                  />
                  <Input
                    value={editForm.git_url}
                    onChange={(e) => setEditForm({ ...editForm, git_url: e.target.value })}
                    placeholder="git 地址"
                    className="h-8 flex-[2] min-w-[220px] text-[13px] font-mono"
                  />
                  <Input
                    value={editForm.branch}
                    onChange={(e) => setEditForm({ ...editForm, branch: e.target.value })}
                    placeholder="分支（选填）"
                    className="h-8 w-[130px] text-[13px]"
                  />
                  <Input
                    value={editForm.local_path}
                    onChange={(e) => setEditForm({ ...editForm, local_path: e.target.value })}
                    placeholder="本地路径（选填，供 Build 改码）"
                    className="h-8 flex-1 min-w-[180px] text-[13px] font-mono"
                  />
                  <select
                    value={editForm.owner}
                    onChange={(e) => setEditForm({ ...editForm, owner: e.target.value })}
                    className="h-8 px-2 rounded-lg border border-border bg-card text-[13px] outline-none focus:border-brand focus-visible:ring-2 focus-visible:ring-ring min-w-[120px]"
                    title="系统负责人"
                  >
                    <option value="">负责人（选填）</option>
                    {users.map((u) => (
                      <option key={u.id} value={u.id}>{u.display_name}{u.role === "admin" ? "（管理员）" : ""}</option>
                    ))}
                  </select>
                </div>
                <BuildEnvSection
                  requirementId={requirementId}
                  ariaLabel="编辑：构建环境约定"
                  value={{ setup: editForm.setup, verify: editForm.verify, needs: editForm.needs }}
                  onChange={(key, val) => setEditForm((f) => ({ ...f, [key]: val }))}
                  open={editShowEnv}
                  onToggle={() => setEditShowEnv((v) => !v)}
                  idPrefix={`${envId}-edit`}
                  localPath={editForm.local_path}
                />
                <div className="flex flex-wrap items-center gap-2">
                  <Button size="sm" variant="primary" onClick={doSaveEdit} disabled={saving}>
                    {saving ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Check className="h-3.5 w-3.5" />}
                    保存
                  </Button>
                  <Button size="sm" variant="ghost" onClick={() => setEditingId(null)}>
                    <X className="h-3.5 w-3.5" /> 取消
                  </Button>
                  {(() => {
                    // 只有绑定内容变化才标 stale（后端同判据）；仅改构建环境约定不作废已有产出
                    const contentChanged =
                      editForm.name.trim() !== (cb.name ?? "").trim() ||
                      editForm.git_url.trim() !== (cb.git_url ?? "").trim() ||
                      editForm.branch.trim() !== (cb.branch ?? "").trim() ||
                      editForm.local_path.trim() !== (cb.local_path ?? "").trim() ||
                      (editForm.owner || "") !== (cb.owner || "");
                    const envChanged =
                      editForm.setup.trim() !== (cb.setup ?? "").trim() ||
                      editForm.verify.trim() !== (cb.verify ?? "").trim() ||
                      editForm.needs.trim() !== (cb.needs ?? "").trim();
                    if (!contentChanged && !envChanged) return null;
                    return (
                      <span className="text-[11px] text-muted-foreground">
                        {contentChanged
                          ? "绑定内容变化：保存后已执行阶段会被标记为待重跑（stale）"
                          : "仅调整构建环境约定：不会作废已有阶段产出，下次构建验证生效"}
                      </span>
                    );
                  })()}
                </div>
              </div>
            );
          }
          return (
          <div key={cb.id} className="flex items-center gap-2 rounded-lg border border-border bg-muted/40 px-3 py-2">
            <GitBranch className="h-3.5 w-3.5 text-muted-foreground shrink-0" />
            <span className="text-[13px] font-semibold text-foreground shrink-0">{cb.name}</span>
            <span className="text-[12px] text-muted-foreground truncate flex-1 font-mono">{cb.git_url}</span>
            {(() => {
              const lb = localBadge(cb.local_state);
              if (!lb) return null;
              return (
                <span
                  className={`text-[11px] font-bold rounded-full px-2 py-0.5 shrink-0 ${lb.cls}`}
                  title={lb.title}
                >
                  {lb.label}
                </span>
              );
            })()}
            {(() => {
              const configured = BUILD_ENV_FIELDS.filter((f) => (cb[f.key] || "").trim());
              if (!configured.length) return null;
              return (
                <span
                  className="text-[11px] font-medium text-muted-foreground bg-muted rounded-full px-2 py-0.5 shrink-0"
                  aria-label={`环境约定 ${configured.length} 项：${configured.map((f) => f.label).join("、")}`}
                  title={configured.map((f) => `${f.label}（${f.key}）：${cb[f.key]}`).join("\n")}
                >
                  环境约定 · {configured.length}
                </span>
              );
            })()}
            {cb.branch ? (
              <span className="text-[11px] font-bold text-brand bg-brand/10 rounded-full px-2 py-0.5 shrink-0">
                {cb.branch}
              </span>
            ) : (
              <span className="text-[11px] text-muted-foreground shrink-0">默认分支</span>
            )}
            {cb.owner ? (
              <span className="text-[11px] font-semibold text-foreground bg-muted rounded-full px-2 py-0.5 shrink-0" title={`负责人：${ow?.display_name ?? cb.owner}`}>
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
            className="h-8 flex-1 min-w-[140px] text-[13px]"
          />
          <Input
            value={gitUrl}
            onChange={(e) => setGitUrl(e.target.value)}
            placeholder="git 地址，如 git@github.com:org/repo.git"
            className="h-8 flex-[2] min-w-[220px] text-[13px] font-mono"
            onKeyDown={(e) => e.key === "Enter" && doAdd()}
          />
          <Input
            value={branch}
            onChange={(e) => setBranch(e.target.value)}
            placeholder="分支（选填）"
            className="h-8 w-[130px] text-[13px]"
            onKeyDown={(e) => e.key === "Enter" && doAdd()}
          />
          <Input
            value={localPath}
            onChange={(e) => setLocalPath(e.target.value)}
            placeholder="本地路径（选填，供 Build 改码）"
            className="h-8 flex-1 min-w-[180px] text-[13px] font-mono"
            onKeyDown={(e) => e.key === "Enter" && doAdd()}
          />
          <select
            value={owner}
            onChange={(e) => setOwner(e.target.value)}
            className="h-8 px-2 rounded-lg border border-border bg-card text-[13px] outline-none focus:border-brand focus-visible:ring-2 focus-visible:ring-ring min-w-[120px]"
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
        <BuildEnvSection
          requirementId={requirementId}
          ariaLabel="新增：构建环境约定"
          value={{ setup, verify, needs }}
          onChange={(key, val) => {
            if (key === "setup") setSetup(val);
            else if (key === "verify") setVerify(val);
            else setNeeds(val);
          }}
          open={showEnv}
          onToggle={() => setShowEnv((v) => !v)}
          idPrefix={`${envId}-add`}
          localPath={localPath}
        />
        {err && <p className="text-[12px] text-bad font-semibold">{err}</p>}
        </div>
      )}
    </div>
  );
}
