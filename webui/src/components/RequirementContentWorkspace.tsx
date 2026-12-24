import { useEffect, useRef, useState } from "react";
import { AlertCircle, AlertTriangle, ArrowLeft, Settings2 } from "lucide-react";
import { Button, Badge, Callout } from "./ui";
import {
  RequirementContentEditor, type ContentEditorHandle,
} from "./RequirementContentEditor";
import type { Requirement, RequirementReference } from "../lib/api";

// 主区「内容编辑」视图：占据主区中间栏（侧栏列表与右侧节点保留），只编辑
// 标题 + 正文 + 引用——这是需求写作的高频主任务，需要大空间与连续上下文。
//
// 与「配置」轻量弹窗的职责边界：本视图只提交 title/content/references，
// 配置字段（协作/负责人/优先级/截止）由独立弹窗提交，两边互不覆盖对方的未保存改动。
// 保存走 onSaveFields（只 PUT 内容字段）；文档导入仍即时落盘（与后端镜像文件一致）。
// 退出时用 window.confirm 保护未保存改动——主区没有弹窗遮罩，切需求是很容易误触的动作。
export function RequirementContentWorkspace({
  requirement, onBack, onSaveFields, onUploadDoc, onOpenConfig,
}: {
  requirement: Requirement;
  onBack: () => void;
  /** 只提交内容字段（标题 / 正文 / 引用），不碰配置字段 */
  onSaveFields: (
    id: string, title: string, content: string, refs: RequirementReference[],
  ) => Promise<void>;
  onUploadDoc: (id: string, markdown: string, sourceName: string) => Promise<void>;
  /** 打开「需求配置」弹窗（同一需求），供写作中顺手改协作 / 属性 */
  onOpenConfig?: () => void;
}) {
  const [title, setTitle] = useState("");
  const [content, setContent] = useState("");
  const [refs, setRefs] = useState<RequirementReference[]>([]);
  const [saving, setSaving] = useState(false);
  const [err, setErr] = useState("");
  const contentEditorRef = useRef<ContentEditorHandle>(null);

  useEffect(() => {
    setTitle(requirement.name);
    setContent(requirement.content ?? "");
    setRefs(requirement.references ? [...requirement.references] : []);
    setErr("");
    setSaving(false);
    // 只按 id 重置：文档导入会经父级 applyDocUpload 重建 requirement 对象，
    // 若依赖整个对象，导入后 effect 会全量重置表单并清掉分区内的导入回执。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [requirement.id]);

  // ⌘/Ctrl + F 聚焦正文检索框（覆盖浏览器默认查找）。
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "f") {
        e.preventDefault();
        contentEditorRef.current?.focusSearch();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  const dirty =
    title !== requirement.name ||
    content !== requirement.content ||
    JSON.stringify(refs) !== JSON.stringify(requirement.references || []);

  // 退出保护：主区切换需求很容易误触，有未保存改动时先确认，避免静默丢失正文。
  const requestBack = () => {
    if (dirty && !window.confirm("有未保存的内容改动，离开将丢失。确定离开吗？")) return;
    onBack();
  };

  const handleSave = async () => {
    if (!title.trim()) { setErr("标题不能为空"); return; }
    setSaving(true);
    setErr("");
    try {
      await onSaveFields(requirement.id, title.trim(), content, refs);
      onBack();
    } catch (e) {
      setErr(e instanceof Error ? e.message : "保存失败");
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="flex min-h-full flex-col gap-4">
      {/* 顶部工具条：返回看板 + 保存状态 + 配置入口 + 保存修改。
          常驻在编辑视图顶部，不随正文滚动消失。 */}
      <div className="sticky top-0 z-10 flex flex-wrap items-center gap-2 rounded-xl border border-border bg-card px-3 py-2">
        <Button variant="ghost" size="sm" onClick={requestBack} title="返回阶段看板">
          <ArrowLeft className="h-3.5 w-3.5" /> 返回看板
        </Button>
        <Badge tone="neutral">{requirement.name}</Badge>
        <span className="mr-auto text-[11px] text-fg-3" aria-live="polite">
          {dirty ? "有未保存的内容改动" : "内容已是最新"}
        </span>
        {onOpenConfig && (
          <Button variant="outline" size="sm" onClick={onOpenConfig} title="打开需求配置（协作人 / 属性 / 代码库 / 状态）">
            <Settings2 className="h-3.5 w-3.5" /> 配置
          </Button>
        )}
        <Button variant="primary" size="sm" onClick={handleSave} disabled={saving || !dirty}>
          {saving ? "保存中…" : "保存内容"}
        </Button>
      </div>

      {err && (
        <Callout tone="bad" icon={<AlertCircle className="h-3.5 w-3.5" aria-hidden="true" />}>
          {err}
        </Callout>
      )}

      {dirty && (
        <Callout tone="warn" icon={<AlertTriangle className="h-3.5 w-3.5" aria-hidden="true" />}>
          本次改动保存后，该需求所有已执行阶段会被标记为「需重新运行并确认」。
        </Callout>
      )}

      {/* 写作主区：标题 + 正文 + 引用，占满主区宽度，不再受窄侧栏弹窗限制。 */}
      <section
        aria-label="编辑内容"
        className="rounded-xl border border-border bg-muted/10 p-4 sm:p-6"
      >
        <RequirementContentEditor
          ref={contentEditorRef}
          requirementId={requirement.id}
          title={title}
          content={content}
          refs={refs}
          onTitleChange={setTitle}
          onContentChange={setContent}
          onListChange={(nextRefs, nextContent) => { setRefs(nextRefs); setContent(nextContent); }}
          onUploadDoc={onUploadDoc}
          onError={setErr}
        />
      </section>
    </div>
  );
}
