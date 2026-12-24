import { useEffect, useRef, useState } from "react";
import { AlertCircle } from "lucide-react";
import { Modal, Button, Badge, Callout } from "./ui";
import { RequirementMetaEditor } from "./RequirementMetaEditor";
import {
  RequirementStatePanel, type StatePanelHandle,
} from "./RequirementStatePanel";
import type { Requirement, CodebaseBinding, User } from "../lib/api";

// 「需求配置」独立入口的轻量弹窗：只放属性（协作人 / 负责人 / 优先级 / 截止）
// 与代码库绑定 / 状态操作，不再包含标题与正文。
//
// 内容编辑已独立为主区视图（RequirementContentWorkspace），两个入口各自只提交自己
// 负责的字段：本弹窗保存走 onSaveFields（只 PUT 配置字段），绝不传 title/content，
// 因此不会把主区视图里未保存的正文改动误清空。属性点「保存配置」提交；代码库绑定
// 与关闭/重开/归档仍是点击即写回（即时生效）。
//
// 局部态只有配置表单值与 dirty；代码库 / 状态操作的回滚与滚动定位内聚在 StatePanel。
export interface ConfigPatch {
  collaborators: string[];
  owner?: string;
  priority?: string;
  due?: string;
}

export function RequirementConfigDialog({
  requirement, users, onClose, onSaveFields,
  initialCodebasesExpanded = false,
  onCodebasesChanged, onCodebasesChange,
  onCloseRequirement, onReopenRequirement, onArchiveRequirement,
}: {
  requirement: Requirement | null;
  users?: User[];
  onClose: () => void;
  /** 只提交配置字段（协作人 / 负责人 / 优先级 / 截止），不触碰标题、正文、引用 */
  onSaveFields: (id: string, patch: ConfigPatch) => Promise<void>;
  initialCodebasesExpanded?: boolean;
  onCodebasesChanged?: (requirementId: string) => void | Promise<void>;
  onCodebasesChange?: (requirementId: string, items: CodebaseBinding[]) => void;
  onCloseRequirement?: (id: string, reason?: string) => Promise<void>;
  onReopenRequirement?: (id: string) => Promise<void>;
  onArchiveRequirement?: (id: string, reason?: string) => Promise<void>;
}) {
  const [collaborators, setCollaborators] = useState<string[]>([]);
  const [owner, setOwner] = useState("");
  const [priority, setPriority] = useState("");
  const [due, setDue] = useState("");
  const [saving, setSaving] = useState(false);
  const [err, setErr] = useState("");
  const statePanelRef = useRef<StatePanelHandle>(null);

  useEffect(() => {
    if (requirement) {
      setCollaborators(requirement.collaborators ? [...requirement.collaborators] : []);
      setOwner(requirement.owner ?? "");
      setPriority(requirement.priority ?? "");
      setDue(requirement.due ?? "");
      setErr("");
      setSaving(false);
    }
    // 只按 id 重置：代码库绑定变更会经父级刷新 requirement 对象（新建对象但同一 id），
    // 若依赖整个对象，配置弹窗里正在编辑但未保存的字段会被静默吞掉。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [requirement?.id]);

  // 「管理关联代码库」入口进来时滚到代码库区，否则用户以为入口没反应。
  useEffect(() => {
    if (!requirement || !initialCodebasesExpanded) return;
    const raf = requestAnimationFrame(() => statePanelRef.current?.scrollToCodebase());
    return () => cancelAnimationFrame(raf);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [requirement?.id, initialCodebasesExpanded]);

  const dirty = requirement
    ? JSON.stringify(collaborators) !== JSON.stringify(requirement.collaborators || []) ||
      owner !== (requirement.owner ?? "") ||
      priority !== (requirement.priority ?? "") ||
      due !== (requirement.due ?? "")
    : false;

  const handleSave = async () => {
    if (!requirement) return;
    setSaving(true);
    setErr("");
    try {
      await onSaveFields(requirement.id, { collaborators, owner: owner.trim() || undefined, priority: priority || undefined, due: due || undefined });
      onClose();
    } catch (e) {
      setErr(e instanceof Error ? e.message : "保存配置失败");
    } finally {
      setSaving(false);
    }
  };

  const footer = (
    <>
      <span className="mr-auto text-[11px] text-fg-3" aria-live="polite">
        {dirty ? "有未保存的配置改动" : "配置已是最新"}
      </span>
      <Button variant="ghost" onClick={onClose} disabled={saving}>取消</Button>
      <Button variant="primary" onClick={handleSave} disabled={saving || !dirty}>
        {saving ? "保存中…" : "保存配置"}
      </Button>
    </>
  );

  return (
    <Modal
      open={!!requirement}
      onClose={onClose}
      title="需求配置"
      description={requirement
        ? `${requirement.name} · 协作与属性点「保存配置」，代码库与状态操作即时生效`
        : undefined}
      width="max-w-2xl"
      footer={footer}
    >
      {requirement && (
        <div className="space-y-4">
          {err && (
            <Callout tone="bad" icon={<AlertCircle className="h-3.5 w-3.5" aria-hidden="true" />}>
              {err}
            </Callout>
          )}

          <div className="flex flex-wrap items-center gap-x-2 gap-y-1 rounded-lg border border-border bg-muted/30 px-3 py-2 text-[11px] leading-5">
            <span className="text-fg-3">需求 ID</span>
            <Badge tone="neutral" className="font-mono">{requirement.id.split(":").pop()}</Badge>
            <span className="text-border">·</span>
            <span className="text-fg-3">协作</span>
            <span className="font-medium text-foreground tabular-nums">{collaborators.length}</span>
            <span className="text-border">·</span>
            <span className="text-fg-3">正文编辑</span>
            <span className="text-fg-2">在列表中点「编辑内容」进入主区视图</span>
          </div>

          <RequirementMetaEditor
            users={users || []}
            collaborators={collaborators}
            owner={owner}
            priority={priority}
            due={due}
            onCollaboratorsChange={setCollaborators}
            onOwnerChange={setOwner}
            onPriorityChange={setPriority}
            onDueChange={setDue}
          />

          <div className="border-t border-border" />

          <RequirementStatePanel
            ref={statePanelRef}
            requirement={requirement}
            users={users || []}
            initialCodebasesExpanded={initialCodebasesExpanded}
            onCodebasesChanged={onCodebasesChanged}
            onCodebasesChange={onCodebasesChange}
            onCloseRequirement={onCloseRequirement}
            onReopenRequirement={onReopenRequirement}
            onArchiveRequirement={onArchiveRequirement}
            onClose={onClose}
            onError={setErr}
          />
        </div>
      )}
    </Modal>
  );
}
