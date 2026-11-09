import { useState, useEffect, useRef } from "react";
import { ChevronDown, ChevronUp, Maximize2, FileText, Pencil, Check, Upload, FileDown, Loader2 } from "lucide-react";
import { cn } from "../lib/utils";
import { MarkdownView } from "./MarkdownView";
import { Button, Modal } from "./ui";
import { CitationTooltip, type CitationApplyData, type CitationSel } from "./CitationTooltip";
import { CitationList } from "./CitationList";
import { makeRefId, citationMarker } from "../lib/citations";
import { splitPendingSection } from "../lib/pendingDisplay";
import type { RequirementReference } from "../lib/api";

// 常驻「需求原文」面板：解决「需求内容大」——单独的可滚动阅读区，
// 跑管道时随时回看原始需求，并支持全屏沉浸式阅读。
// 支持原地编辑 + 保存：进入编辑态后标题与原文均可改，保存回写后端。
// 支持「上传文档」：把 docx/pdf/md 等转换为 Markdown 落盘为 <需求名称>.md，文件名随需求名称联动。
// 引用：在正文编辑器中选中文字 → 浮动「引用」入口 → 填入本地路径 / 外部链接，即在正文中建立 [文字](ref:<id>) 关系。
export function RequirementPanel({
  requirementId, title, content, docName, references, onFullscreen, onSave, onUploadDoc, defaultOpen = true,
}: {
  requirementId: string;
  title: string;
  content: string;
  docName?: string | null;
  references?: RequirementReference[];
  onFullscreen: () => void;
  onSave: (title: string, content: string, references?: RequirementReference[]) => Promise<void>;
  onUploadDoc: (file: File) => Promise<void>;
  defaultOpen?: boolean;   // 看板默认收起，让位给「当前阶段产出」
}) {
  const [open, setOpen] = useState(defaultOpen);
  const [editing, setEditing] = useState(false);
  const [draftTitle, setDraftTitle] = useState(title);
  const [draftContent, setDraftContent] = useState(content);
  const [draftRefs, setDraftRefs] = useState<RequirementReference[]>(references || []);
  const [saving, setSaving] = useState(false);
  const [err, setErr] = useState("");
  const [fsEdit, setFsEdit] = useState(false);   // 全屏编辑态（建议模式）
  const [uploading, setUploading] = useState(false);
  const [upErr, setUpErr] = useState("");
  const docRef = useRef<HTMLInputElement>(null);
  const fsContentRef = useRef<HTMLTextAreaElement>(null);

  // 外部选中需求切换时，同步本地草稿（避免残留上一条需求的编辑态）
  useEffect(() => {
    setEditing(false);
    setErr("");
    setDraftTitle(title);
    setDraftContent(content);
  }, [requirementId, title, content]);

  // 引用随需求切换同步（全屏编辑未打开时，以最新需求引用为准）
  useEffect(() => {
    if (!fsEdit) setDraftRefs(references || []);
  }, [requirementId, references, fsEdit]);

  const words = editing || fsEdit ? draftContent.length : content.length;

  const openFsEdit = () => {
    setDraftTitle(title);
    setDraftContent(content);
    setDraftRefs(references ? [...references] : []);
    setErr("");
    setEditing(true);
    setFsEdit(true);
  };

  const cancel = () => {
    setDraftTitle(title);
    setDraftContent(content);
    setDraftRefs(references || []);
    setErr("");
    setEditing(false);
    setFsEdit(false);
  };

  const save = async () => {
    if (!draftTitle.trim()) {
      setErr("标题不能为空");
      return;
    }
    setSaving(true);
    setErr("");
    try {
      await onSave(draftTitle.trim(), draftContent, draftRefs);
      setEditing(false);
      setFsEdit(false);
    } catch (e) {
      setErr(e instanceof Error ? e.message : "保存失败");
    } finally {
      setSaving(false);
    }
  };

  const dirty =
    editing &&
    (draftTitle !== title || draftContent !== content || JSON.stringify(draftRefs) !== JSON.stringify(references || []));

  // 上传需求文档：转换 + 落盘（文件名按需求名称）由父级 onUploadDoc 统一处理
  const onPickDoc = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const f = e.target.files?.[0];
    if (!f) return;
    setUploading(true); setUpErr("");
    try {
      await onUploadDoc(f);
    } catch (ex) {
      setUpErr(ex instanceof Error ? ex.message : "上传失败");
    } finally {
      setUploading(false);
      if (docRef.current) docRef.current.value = "";
    }
  };

  // 下载当前需求文档（Markdown）：以后端记录的文件名落盘
  const downloadDoc = () => {
    if (!docName) return;
    // 与阶段产出一致：落盘前把「待确认事项」章节按勾选状态分成两类
    const blob = new Blob([splitPendingSection(content || "")], { type: "text/markdown;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = docName;
    a.click();
    URL.revokeObjectURL(url);
  };

  // 全屏编辑器：选中文字 → 浮动入口 → 插入 [文字](ref:<id>) 并登记引用
  const handleFsApply = (sel: CitationSel, data: CitationApplyData) => {
    const id = makeRefId();
    const ref: RequirementReference = {
      id,
      name: data.name,
      kind: data.kind,
      description: data.description,
      ...(data.kind === "url" ? { url: data.address } : { path: data.address }),
    };
    const next = draftContent.slice(0, sel.start) + citationMarker(sel.text, id) + draftContent.slice(sel.end);
    setDraftContent(next);
    setDraftRefs((prev) => [...prev, ref]);
  };

  const handleFsListChange = (nextRefs: RequirementReference[], nextContent: string) => {
    setDraftRefs(nextRefs);
    setDraftContent(nextContent);
  };

  return (
    <div className="rounded-xl border border-border bg-card shadow-sm">
      <div className="flex items-center gap-2 px-4 py-2.5 border-b border-border">
        <FileText className="h-4 w-4 text-brand" />
        <span className="text-[13px] font-bold text-foreground">需求原文</span>
        <span className="text-[11px] text-muted-foreground truncate max-w-[28%]">
          {editing || fsEdit ? draftTitle : title}
        </span>
        <span className="text-[11px] text-muted-foreground ml-1">· {words} 字</span>
        {dirty && <span className="text-[11px] text-amber-600 font-medium">· 未保存</span>}
        <div className="ml-auto flex items-center gap-1">
          <input ref={docRef} type="file" accept=".md,.markdown,.txt,.csv,.json,.docx,.pdf" className="hidden" onChange={onPickDoc} />
          <Button size="sm" variant="ghost" onClick={() => docRef.current?.click()} disabled={uploading} title="上传需求文档（自动转换为 Markdown，文件名按需求名称）">
            {uploading ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Upload className="h-3.5 w-3.5" />} 上传文档
          </Button>
          <Button size="sm" variant="ghost" onClick={onFullscreen} title="全屏阅读">
            <Maximize2 className="h-3.5 w-3.5" /> 全屏
          </Button>
          <Button size="sm" variant="ghost" onClick={openFsEdit} title="编辑需求原文（全屏）">
            <Pencil className="h-3.5 w-3.5" /> 编辑
          </Button>
          <Button size="sm" variant="ghost" onClick={() => setOpen(!open)}>
            {open ? <ChevronUp className="h-4 w-4" /> : <ChevronDown className="h-4 w-4" />}
            {open ? "收起" : "展开"}
          </Button>
        </div>
      </div>

      {err && (
        <div className="px-4 py-1.5 text-[12px] text-bad bg-bad/10 border-b border-bad/20">{err}</div>
      )}

      {docName && (
        <div className="flex items-center gap-2 px-4 py-1.5 text-[11px] text-muted-foreground bg-muted/50 border-b border-border">
          <FileDown className="h-3.5 w-3.5 text-brand shrink-0" />
          <span className="font-medium text-foreground/90 truncate">{docName}</span>
          <span className="text-muted-foreground/80">· Markdown 文档（文件名随需求名称联动）</span>
          <button onClick={downloadDoc} className="ml-auto flex items-center gap-1 text-brand hover:underline shrink-0">
            <FileDown className="h-3 w-3" /> 下载
          </button>
        </div>
      )}
      {upErr && (
        <div className="px-4 py-1.5 text-[12px] text-bad bg-bad/10 border-b border-bad/20">{upErr}</div>
      )}

      {open && (
        <div className={cn("overflow-y-auto thin-scroll px-5 py-3 bg-muted/40")} style={{ maxHeight: 280 }}>
          {content.trim() ? (
            <MarkdownView content={content} references={references} />
          ) : (
            <p className="text-xs text-muted-foreground">（该需求暂无原文内容，点「编辑」补充）</p>
          )}
        </div>
      )}

      {/* 全屏编辑：点编辑直接全屏大视野编辑需求原文，保存即回写看板 */}
      {fsEdit && (
        <Modal
          open
          onClose={() => { setFsEdit(false); cancel(); }}
          title={`全屏编辑 · ${editing ? draftTitle : title}`}
          description="大视野编辑需求原文，保存后回到看板"
          width="max-w-4xl"
        >
          <div className="flex flex-col gap-2">
            <input
              value={draftTitle}
              onChange={(e) => setDraftTitle(e.target.value)}
              placeholder="需求标题"
              className="w-full rounded-md border border-border bg-background px-3 py-2 text-[14px] font-semibold text-foreground outline-none focus:border-brand"
            />
            <p className="text-[11px] text-muted-foreground">
              选中正文中的文字会浮出「引用」入口，填入本地文件路径或外部链接即可在正文中建立引用关系。
            </p>
            <textarea
              ref={fsContentRef}
              value={draftContent}
              onChange={(e) => setDraftContent(e.target.value)}
              placeholder="原始需求记录 / PRD 内容…（支持 Markdown）"
              spellCheck={false}
              className="min-h-[52vh] w-full resize-y rounded-md border border-border bg-background px-3 py-2 text-[13px] leading-relaxed text-foreground font-mono outline-none focus:border-brand"
            />
            <CitationTooltip textareaRef={fsContentRef} onApply={handleFsApply} />
            <div>
              <label className="block text-xs font-semibold text-foreground mb-1.5">引用列表</label>
              <CitationList requirementId={requirementId} references={draftRefs} content={draftContent} onChange={handleFsListChange} />
            </div>
          </div>
          <div className="flex items-center gap-2 pt-3 border-t border-border mt-3">
            <Button size="sm" variant="primary" onClick={() => { void save().finally(() => setFsEdit(false)); }} disabled={saving}>
              <Check className="h-3.5 w-3.5" /> {saving ? "保存中…" : "保存"}
            </Button>
            <Button size="sm" variant="ghost" onClick={() => { setFsEdit(false); cancel(); }} disabled={saving}>取消</Button>
          </div>
        </Modal>
      )}
    </div>
  );
}
