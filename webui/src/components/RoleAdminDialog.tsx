/**
 * 角色人格管理（仅管理员入口，由父组件按 authUser.role 控制是否渲染/可达）。
 *
 * 内置角色的人格是**质量地板**：输出模板、防幻觉纪律、子阶段分工都在里面。
 * 本对话框让管理员在 UI 里维护它：写服务端角色库（`roles` 表）+ 递增版本 + 后端热重载，
 * 无需 ssh/重启。agents.yaml 已降级为「首启种子 + 导出产物」，改它不会生效。
 *
 * 铁律：只能改人格文本，不能改角色 id——id 是提示词文件名 / 覆盖键 / 依赖图键。
 * 复用既有 UI 空态/提示骨架与 Button/Modal/Callout，不自造视觉语言。
 */
import { useCallback, useEffect, useState } from "react";
import { ShieldCheck, UserRound } from "lucide-react";
import { api, type RoleInfo } from "../lib/api";
import { Badge, Button, Callout, Modal, Spinner } from "./ui";
import { cn } from "../lib/utils";

const EDIT_BOX =
  "w-full rounded-lg border border-input bg-card p-3 font-mono text-[12px] leading-5 " +
  "outline-none focus:border-brand focus-visible:ring-2 focus-visible:ring-ring resize-y min-h-[280px]";

export function RoleAdminDialog({ open, onClose }: { open: boolean; onClose: () => void }) {
  const [roles, setRoles] = useState<RoleInfo[]>([]);
  const [selected, setSelected] = useState<string | null>(null);
  const [draft, setDraft] = useState("");
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [err, setErr] = useState("");
  const [saved, setSaved] = useState(false);

  const load = useCallback(async (keepSelected?: string) => {
    setLoading(true);
    setErr("");
    try {
      const d = await api.getRoles();
      setRoles(d.roles || []);
      const target = keepSelected && (d.roles || []).some((r) => r.name === keepSelected)
        ? keepSelected
        : (d.roles || [])[0]?.name ?? null;
      setSelected(target);
      setDraft((d.roles || []).find((r) => r.name === target)?.system_prompt || "");
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    if (open) void load();
  }, [open, load]);

  const pick = (name: string) => {
    setSelected(name);
    setDraft(roles.find((r) => r.name === name)?.system_prompt || "");
    setSaved(false);
    setErr("");
  };

  const current = roles.find((r) => r.name === selected);
  const dirty = !!current && draft !== current.system_prompt;

  const doSave = async () => {
    if (!selected || !dirty) return;
    setSaving(true);
    setErr("");
    try {
      await api.updateRolePrompt(selected, draft);
      await load(selected);   // 重新拉取：以库 + 内存一致后的值为准（版本号也随之更新）
      setSaved(true);
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setSaving(false);
    }
  };

  const footer = (
    <div className="flex flex-wrap items-center gap-2">
      <span className="mr-auto text-[11px] text-fg-3">
        {dirty ? "有未保存的人格改动" : saved ? "已保存并即时生效" : ""}
      </span>
      <Button size="sm" variant="ghost" onClick={onClose}>关闭</Button>
      <Button size="sm" variant="primary" disabled={saving || !dirty} onClick={doSave}>
        {saving && <Spinner className="mr-1 h-3.5 w-3.5" />}保存人格
      </Button>
    </div>
  );

  return (
    <Modal
      open={open}
      onClose={onClose}
      title="角色人格管理"
      description="内置角色的人格（system_prompt）决定各阶段的产出格式、质量底线与子阶段分工；保存后写入服务端角色库并立即生效，无需重启。角色 id 不可改，只能编辑人格文本。"
      width="max-w-5xl"
      footer={footer}
    >
      <div className="space-y-3">
        <Callout tone="info" icon={<ShieldCheck className="h-4 w-4" />}>
          <Badge tone="brand">仅管理员</Badge>
          <span className="ml-2">此处修改影响所有引用该角色的阶段。自定义阶段可按需在表单里用「人格覆盖」覆盖本处定义。</span>
        </Callout>

        {loading ? (
          <div className="flex items-center justify-center gap-2 py-10 text-muted-foreground" role="status">
            <Spinner /> 加载角色…
          </div>
        ) : roles.length === 0 ? (
          <div className="rounded-xl border border-dashed border-border bg-card px-5 py-10 text-center text-[12px] text-muted-foreground">
            角色注册表为空。首次启动会从 agents.yaml 播种；若仍为空，请检查该文件是否存在且格式正确。
          </div>
        ) : (
          <div className="grid gap-3 md:grid-cols-[220px_minmax(0,1fr)]">
            {/* 角色清单 */}
            <div className="space-y-1 md:sticky md:top-0">
              <div className="px-1 text-[11px] font-medium text-fg-3">内置角色（{roles.length}）</div>
              {roles.map((r) => (
                <button
                  key={r.name}
                  type="button"
                  aria-pressed={selected === r.name}
                  onClick={() => pick(r.name)}
                  className={cn(
                    "flex w-full items-start gap-2 rounded-md border px-2 py-1.5 text-left transition-colors",
                    selected === r.name
                      ? "border-brand bg-brand/10 text-brand"
                      : "border-transparent bg-card text-fg-2 hover:border-border",
                  )}
                >
                  <UserRound className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                  {/* 两行布局：中文名全显为主，英文 id 换行小字体辅助（label 缺失时后端已回落为 name） */}
                  <span className="min-w-0 flex-1">
                    <span className="block truncate text-[12px] leading-tight">{r.label || r.name}</span>
                    {r.label && r.label !== r.name && (
                      <span className="block truncate font-mono text-[11px] leading-tight text-fg-3">{r.name}</span>
                    )}
                  </span>
                  {r.used_by_stages.length > 0 && (
                    <span className="shrink-0 text-[11px] text-fg-3">{r.used_by_stages.length}</span>
                  )}
                </button>
              ))}
            </div>

            {/* 人格编辑 */}
            <div className="space-y-2">
              {current && (
                <>
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="text-[13px] font-medium text-foreground">{current.label || current.name}</span>
                    {current.label && current.label !== current.name && (
                      <span className="font-mono text-[11px] text-fg-3">{current.name}</span>
                    )}
                    <Badge tone={current.has_persona ? "ok" : "warn"}>
                      {current.has_persona ? "已配置人格" : "无 system_prompt"}
                    </Badge>
                    {/* 版本号随每次人格变更递增，并进 config_version 指纹：据此能回答
                        「这次产出用的是哪版人格」，所以要在编辑页直接可见 */}
                    <span className="font-mono text-[11px] text-fg-3" title="人格版本号（每次修改递增）">
                      v{current.version}
                    </span>
                    {current.used_by_stages.length > 0 && (
                      <span className="text-[11px] text-fg-3">
                        引用：{current.used_by_stages.join("、")}
                      </span>
                    )}
                  </div>
                  {current.allowed_tools && current.allowed_tools.length > 0 && (
                    <p className="text-[11px] text-fg-3">
                      工具白名单：{current.allowed_tools.join("、")}（此角色走 CLI，人格文本不参与产出）
                    </p>
                  )}
                  <textarea
                    className={EDIT_BOX}
                    value={draft}
                    spellCheck={false}
                    aria-label={`${current.name} 人格`}
                    placeholder="输入该角色的 system_prompt…"
                    onChange={(e) => { setDraft(e.target.value); setSaved(false); }}
                  />
                </>
              )}
            </div>
          </div>
        )}

        {err && <Callout tone="bad">{err}</Callout>}
      </div>
    </Modal>
  );
}
