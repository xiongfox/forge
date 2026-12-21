/**
 * 自定义阶段治理台（从 StageTemplateAdminDialog 拆出）。
 *
 * 完全自包含：自带列表 / 表单展开 / 增删改状态，只通过 props 接收供应商清单与
 * 当前需求上下文。与「需求 → 流程编排」共用 CustomStageForm 一张表单。独立成文件
 * 让「内置阶段模板编辑」与「跨需求自定义阶段治理」两个职责分离（审查清单第 8 条）。
 */
import { useCallback, useEffect, useState } from "react";
import {
  Plus, Pencil, Trash2, ChevronDown, ChevronRight, AlertTriangle, Layers,
} from "lucide-react";
import { Button, Callout, Hint, Spinner, ShareScopeBadge } from "./ui";
import {
  api, type CustomStageDef,
  type ProviderInfo, type Requirement,
} from "../lib/api";
import {
  CustomStageForm,
  type CustomStageFormSeed, type CustomStageFormSubmit,
} from "./CustomStageForm";
import { AcceptanceListEditor } from "./AcceptanceListEditor";
import { executorLabel } from "../lib/stageForm";

export function CustomStagePanel({
  providers, currentRequirementId = "", currentRequirementName,
}: {
  providers: ProviderInfo[];
  currentRequirementId?: string;
  currentRequirementName?: string;
}) {
  const [defs, setDefs] = useState<CustomStageDef[] | null>(null);
  const [loading, setLoading] = useState(false);
  const [err, setErr] = useState("");
  const [selected, setSelected] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);

  /** 新建 / 编辑共用一张表单卡片（mode=null 即收起）。formKey 每次打开递增，
   *  换一条定义编辑或改成「关联副本」时组件重新挂载，不会残留上一次的输入。 */
  const [formMode, setFormMode] = useState<"create" | "edit" | null>(null);
  const [formKey, setFormKey] = useState(0);
  const [formSeed, setFormSeed] = useState<CustomStageFormSeed | undefined>();
  const [editingDef, setEditingDef] = useState<CustomStageDef | null>(null);
  // 宿主需求清单按需拉取（仅当没有当前选中需求时兜底），避免打开治理台就多一个请求
  const [reqs, setReqs] = useState<Requirement[]>([]);
  const [reqsLoading, setReqsLoading] = useState(false);
  /** 请求路径上的需求 id：优先当前选中需求，否则用列表首项作宿主（不暴露给表单）。 */
  const hostRequirementId = currentRequirementId || reqs[0]?.id || "";

  const load = useCallback(async () => {
    setLoading(true);
    setErr("");
    try {
      setDefs(await api.listCustomStageDefs());
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setLoading(false);
    }
  }, []);
  useEffect(() => { void load(); }, [load]);

  const closeForm = () => {
    setFormMode(null);
    setFormSeed(undefined);
    setEditingDef(null);
    setErr("");
  };

  const openCreate = () => {
    setFormSeed(undefined);
    setEditingDef(null);
    setFormKey((k) => k + 1);
    setFormMode("create");
    setSelected(null);
    setErr("");
    setReqsLoading(true);
    void (async () => {
      try {
        setReqs(await api.listRequirements());
      } catch {
        setReqs([]);
        setErr("需求列表加载失败，请在左侧选中一个需求后重试");
      } finally {
        setReqsLoading(false);
      }
    })();
  };

  const startEdit = (d: CustomStageDef) => {
    const def = d.definition || {};
    setFormSeed({
      id: d.id,
      name: def.name || d.name || "",
      order: def.order ?? 999,
      kind: def.kind || d.kind || "doc",
      execution_mode: def.execution_mode || "",
      provider: def.provider || d.provider || "",
      model: def.model || d.model || "",
      prompt: def.prompt || "",
      acceptance: def.acceptance || [],
      skills: def.skills || [],
      // 多角色能力已下线：子阶段不再回填，只传数量用于「保存后收敛为单文档」警示
      legacyPhaseCount: ((def.phases || []) as unknown[]).length,
      // 顶层 scope 是治理台列表的主口径，definition 里的只是副本（旧数据可能缺失）
      shared: def.shared ?? d.shared,
      shared_scope: def.shared_scope ?? d.shared_scope,
    });
    setEditingDef(d);
    setFormKey((k) => k + 1);
    setFormMode("edit");
    setSelected(null);
    setErr("");
  };

  /** 表单只产出 payload，写库 / 刷新由治理台决定：创建 = 写入当前需求上下文（无则取首个
   *  需求作宿主，仅是实现细节、不暴露给用户），编辑 = 写回该定义的源需求。 */
  const submitForm = async (v: CustomStageFormSubmit) => {
    if (formMode === "create" && !hostRequirementId) {
      setErr("未找到可绑定的需求，请先在左侧选中一个需求后重试");
      return;
    }
    setSaving(true);
    setErr("");
    try {
      if (formMode === "edit" && editingDef) {
        await api.updateCustomStage(editingDef.requirement_id, editingDef.id, v.payload);
      } else {
        await api.createCustomStage(hostRequirementId, v.payload);
      }
      closeForm();
      await load();
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setSaving(false);
    }
  };

  const remove = async (d: CustomStageDef) => {
    if (!window.confirm(
      `确定删除需求「${d.source_requirement_name}」下的自定义阶段「${d.name}」？\n` +
      `该定义会被移除（已有产出文档保留）；仅创建人可执行。`
    )) return;
    try {
      await api.deleteCustomStage(d.requirement_id, d.id);
      if (selected === d.id) setSelected(null);
      await load();
    } catch (e) {
      setErr((e as Error).message);
    }
  };

  /** 一级入口常驻：空库时更要能新建，所以工具条与表单不随列表空态一起消失。
   *  表单与流程编排页共用 CustomStageForm，展开位置、字段、文案完全一致。 */
  const formSection = (
    <>
      <div className="flex flex-wrap items-center gap-2">
        <Button size="sm" variant="primary" onClick={openCreate} disabled={!!formMode}>
          <Plus className="h-3.5 w-3.5" /> 新建阶段
        </Button>
        <span className="text-[11px] text-fg-3">
          归属按当前需求自动绑定；私有 / 共享定义可在任意需求的「复用阶段」复制选用
        </span>
        {defs && defs.length > 0 && (
          <span className="ml-auto text-[11px] text-fg-3">共 {defs.length} 个定义</span>
        )}
      </div>

      {formMode && (
        <CustomStageForm
          key={formKey}
          mode={formMode}
          requirementId={currentRequirementId}
          requirementName={currentRequirementName}
          hasCurrentRequirement={!!currentRequirementId}
          providers={providers}
          defaultOrder={999}
          seed={formSeed}
          busy={saving || (!currentRequirementId && reqsLoading)}
          error={err}
          onCancel={closeForm}
          onSubmit={(v) => void submitForm(v)}
        />
      )}
    </>
  );


  return (
    <div className="space-y-3">
      {/* 表单打开时错误显示在表单内部（紧挨提交按钮），列表加载错误才落在顶部 */}
      {err && !formMode && <Callout tone="bad" icon={<AlertTriangle className="h-4 w-4" />}>{err}</Callout>}
      {formSection}
      {loading ? (
        <div className="flex items-center gap-2 py-4 text-[12px] text-fg-3" role="status">
          <Spinner /> 加载自定义阶段…
        </div>
      ) : defs && defs.length === 0 ? (
        <Callout tone="info" icon={<Layers className="h-4 w-4" />}>
          暂无自定义阶段。点上方「新建阶段」创建；在需求的流程编排页也有同一个入口、同一张表单。
        </Callout>
      ) : (
        <div className="space-y-2">
          {defs?.map((d) => {
        const def = d.definition || {};
        const phases = (def.phases || []) as Array<{ role?: string; label?: string }>;
        return (
          <div key={`${d.requirement_id}:${d.id}`} className="rounded-xl border border-border bg-card shadow-sm">
            <div className="flex flex-wrap items-center gap-2 px-3 py-2">
              <span className="truncate text-[13px] font-medium text-foreground">{d.name}</span>
              <ShareScopeBadge value={d} />
              <span className="ml-auto min-w-0 truncate text-[11px] text-fg-3"
                title={`${d.created_by || "—"} · ${d.source_requirement_name}`}>
                {d.created_by || "—"} · {d.source_requirement_name}
              </span>
              <div className="flex shrink-0 items-center gap-0.5">
                <Button size="sm" variant="ghost" title={selected === d.id ? "收起详情" : "查看详情"}
                  aria-label={selected === d.id ? `收起 ${d.name} 详情` : `查看 ${d.name} 详情`}
                  aria-expanded={selected === d.id}
                  onClick={() => setSelected(selected === d.id ? null : d.id)}>
                  {selected === d.id
                    ? <ChevronDown className="h-3.5 w-3.5" />
                    : <ChevronRight className="h-3.5 w-3.5" />}
                </Button>
                <Button size="sm" variant="ghost" title="编辑" aria-label={`编辑 ${d.name}`}
                  onClick={() => startEdit(d)}>
                  <Pencil className="h-3.5 w-3.5" />
                </Button>
                <Button size="sm" variant="ghost" title="删除" aria-label={`删除 ${d.name}`}
                  onClick={() => void remove(d)}>
                  <Trash2 className="h-3.5 w-3.5 text-bad-text" />
                </Button>
              </div>
            </div>

            {selected === d.id && (

              <div className="space-y-2.5 border-t border-border px-3 py-3 text-[12px] leading-relaxed text-fg-2">
                <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-fg-3">
                  <span>
                    执行器：
                    {executorLabel({
                      kind: d.kind,
                      execution_mode: d.definition?.execution_mode,
                      shell_cli: d.definition?.shell_cli,
                    })}
                  </span>
                  {d.provider && <span>模型：{d.provider}{d.model ? `/${d.model}` : ""}</span>}
                  {phases.length > 0 && (
                    <span className="text-warn-text">
                      存量多角色（{phases.length} 个子阶段）· 编辑保存后收敛为单文档
                    </span>
                  )}
                </div>
                <div>
                  <div className="mb-1 text-[11px] font-medium text-fg-2">阶段提示词</div>
                  {def.prompt ? (
                    <pre className="max-h-40 overflow-auto whitespace-pre-wrap rounded bg-muted/60 p-2 font-mono text-[11px]">
                      {def.prompt}
                    </pre>
                  ) : <Hint>无主提示词（多角色阶段的正文写在子阶段里）</Hint>}
                </div>
                {/* 只读结构化展示：不再把多条条款用分号挤成一行，序号与条数一眼可见 */}
                <div className="border-t border-border pt-2">
                  <AcceptanceListEditor
                    value={(def.acceptance as string[]) || []}
                    compact
                  />
                </div>
                {def.skills?.length ? (
                  <div className="text-[11px] text-fg-3">
                    关联技能：{(def.skills as string[]).join("、")}
                  </div>
                ) : null}
              </div>
            )}
          </div>
          );
          })}
        </div>
      )}
    </div>
  );
}
