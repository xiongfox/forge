import { useState } from "react";
import { FileText, Loader2, Clipboard, UploadCloud } from "lucide-react";
import { Modal, Button, Input, Textarea } from "./ui";
import { CollaboratorPicker } from "./CollaboratorPicker";
import {
  RequirementDocDropzone,
  mergeDocMarkdown,
  parseDocFiles,
  type DocSource,
} from "./RequirementDocUploader";
import type { User } from "../lib/api";
import { cn } from "../lib/utils";

type CreateMode = "paste" | "upload";

// 「上传文档」与「粘贴文本」各自持有正文，切换模式不丢已输入 / 已解析的内容。
// 上传模式走一步式 POST /api/requirements/from-doc：创建主记录与文档落盘原子完成，
// 不再有「需求已创建但文档没落盘」的中间态，失败时弹窗保持打开、错误可见。
export function CreateRequirementDialog({
  open, onClose, users, onCreate, onCreateFromDoc, onCreated,
}: {
  open: boolean;
  onClose: () => void;
  users?: User[];
  /** 粘贴文本方式创建（不带文档文件） */
  onCreate: (title: string, content: string, collaborators?: string[]) => Promise<{ id: string }>;
  /** 上传文档方式创建：一步式，sourceNames 仅用于标题兜底与日志 */
  onCreateFromDoc: (
    title: string, markdown: string, collaborators: string[], sourceNames: string[],
  ) => Promise<{ id: string }>;
  onCreated: (id: string) => void;
}) {
  const [mode, setMode] = useState<CreateMode>("paste");
  const [title, setTitle] = useState("");
  const [pasteContent, setPasteContent] = useState("");
  const [uploadContent, setUploadContent] = useState("");
  const [sources, setSources] = useState<DocSource[]>([]);
  const [collaborators, setCollaborators] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");

  const content = mode === "paste" ? pasteContent : uploadContent;
  const setContent = mode === "paste" ? setPasteContent : setUploadContent;

  const reset = () => {
    setMode("paste");
    setTitle("");
    setPasteContent("");
    setUploadContent("");
    setSources([]);
    setCollaborators([]);
    setErr("");
    setBusy(false);
  };

  const onPick = async (files: File[]) => {
    setBusy(true);
    setErr("");
    try {
      const parsed = await parseDocFiles(files);
      const next = [...sources, ...parsed].slice(0, 8);
      setSources(next);
      setUploadContent(mergeDocMarkdown(next));
      if (!title.trim() && next.length) {
        setTitle(next[0].name.replace(/\.[^.]+$/, ""));
      }
    } catch (ex) {
      setErr("解析文档失败：" + (ex instanceof Error ? ex.message : String(ex)));
    } finally {
      setBusy(false);
    }
  };

  const onRemove = (index: number) => {
    const next = sources.filter((_, i) => i !== index);
    setSources(next);
    setUploadContent(next.length ? mergeDocMarkdown(next) : "");
  };

  const submit = async () => {
    if (!title.trim() || !content.trim()) {
      setErr("标题与需求内容均不能为空");
      return;
    }
    if (mode === "upload" && !sources.length) {
      setErr("请先上传至少一份文档，或切换到「粘贴文本」");
      return;
    }
    setBusy(true);
    setErr("");
    try {
      const m = mode === "upload"
        ? await onCreateFromDoc(title.trim(), content, collaborators, sources.map((s) => s.name))
        : await onCreate(title.trim(), content, collaborators);
      reset();
      onCreated(m.id);
      onClose();
    } catch (ex) {
      // 一步式提交失败时保持弹窗打开：内容还在，改完可直接重试。
      setErr(ex instanceof Error ? ex.message : String(ex));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Modal
      open={open}
      onClose={onClose}
      title="新建需求"
      description={
        mode === "upload"
          ? "上传 PRD / 文档，浏览器侧转换为 Markdown；解析结果可在下方直接修改。"
          : "粘贴需求原文，或切换到「上传文档」直接导入 PRD / 文档。"
      }
      width="max-w-2xl"
      footer={
        <>
          <Button variant="ghost" onClick={() => { reset(); onClose(); }}>取消</Button>
          <Button variant="primary" onClick={submit} disabled={busy}>
            {busy ? <Loader2 className="h-4 w-4 animate-spin" /> : <FileText className="h-4 w-4" />}
            创建并进入
          </Button>
        </>
      }
    >
      <div className="space-y-3">
        <div className="inline-flex rounded-lg border border-border bg-muted/40 p-0.5 text-xs">
          {([
            { key: "paste" as const, label: "粘贴文本", Icon: Clipboard },
            { key: "upload" as const, label: "上传文档", Icon: UploadCloud },
          ]).map(({ key, label, Icon }) => (
            <button
              key={key}
              type="button"
              onClick={() => { setMode(key); setErr(""); }}
              className={cn(
                "inline-flex items-center gap-1.5 rounded-md px-3 py-1.5 font-semibold transition",
                mode === key
                  ? "bg-brand text-white shadow-sm"
                  : "text-muted-foreground hover:text-foreground",
              )}
            >
              <Icon className="h-3.5 w-3.5" /> {label}
            </button>
          ))}
        </div>

        <Input
          value={title}
          onChange={(e) => setTitle(e.target.value)}
          placeholder="需求标题，如：订单导出性能优化（上传文档后自动按文件名预填）"
        />

        {mode === "upload" && (
          <RequirementDocDropzone
            onPick={onPick}
            onRemove={onRemove}
            sources={sources}
            busy={busy}
          />
        )}

        <div>
          <label className="mb-1.5 block text-xs font-semibold text-foreground">
            {mode === "upload" ? "解析结果（可直接修改）" : "需求原文（支持 Markdown）"}
          </label>
          <Textarea
            value={content}
            onChange={(e) => setContent(e.target.value)}
            placeholder={mode === "upload"
              ? "上传文档后，这里会显示转换出的 Markdown，可直接修改再创建…"
              : "原始需求记录 / PRD 内容…\n\n支持 Markdown。内容较大也没关系，可在右侧「需求原文」面板分段阅读。"}
            className="min-h-[280px] font-mono text-[12.5px] leading-6"
          />
        </div>

        <div>
          <label className="block text-xs font-semibold text-foreground mb-1.5">协作人员</label>
          <CollaboratorPicker users={users || []} selected={collaborators} onChange={setCollaborators} />
          <p className="mt-1.5 text-[11px] text-muted-foreground">
            创建者（你）会自动加入协作人；只有被选中的成员才能在各自的需求列表中看到并参与本需求。
          </p>
        </div>

        <div className="flex items-center justify-between text-[11px] text-muted-foreground">
          <span>
            {content.length} 字
            {mode === "upload" && sources.length > 0 && ` · ${sources.length} 份文档`}
          </span>
          {busy && (
            <span className="flex items-center gap-1">
              <Loader2 className="h-3 w-3 animate-spin" />处理中…
            </span>
          )}
        </div>
        {err && <div className="text-[12px] text-bad bg-bad-soft rounded-lg px-3 py-2">{err}</div>}
      </div>
    </Modal>
  );
}
