import { useState, useRef } from "react";
import { Upload, FileText, X, Loader2 } from "lucide-react";
import { Modal, Button, Input, Textarea } from "./ui";
import { fmtSize } from "../lib/utils";
import { fileToMarkdown } from "../lib/docConvert";
import { CollaboratorPicker } from "./CollaboratorPicker";
import type { User } from "../lib/api";

const ACCEPT = ".md,.markdown,.txt,.csv,.json,.docx,.pdf";

export function CreateRequirementDialog({
  open, onClose, users, onCreate, onCreated, onUploadDoc,
}: {
  open: boolean; onClose: () => void;
  users?: User[];
  onCreate: (title: string, content: string, collaborators?: string[]) => Promise<{ id: string }>;
  onCreated: (id: string) => void;
  // 创建成功后，若上传了文档则把 Markdown 落盘为 <需求名称>.md
  onUploadDoc?: (id: string, markdown: string, originalName: string) => Promise<void>;
}) {
  const [title, setTitle] = useState("");
  const [content, setContent] = useState("");
  const [collaborators, setCollaborators] = useState<string[]>([]);
  const [fileName, setFileName] = useState("");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");
  const fileRef = useRef<HTMLInputElement>(null);

  const reset = () => { setTitle(""); setContent(""); setCollaborators([]); setFileName(""); setErr(""); setBusy(false); };

  const onPick = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const f = e.target.files?.[0];
    if (!f) return;
    setBusy(true); setErr("");
    try {
      const md = await fileToMarkdown(f);
      setFileName(`${f.name}（${fmtSize(f.size)}）`);
      setContent(md);
      if (!title) setTitle(f.name.replace(/\.[^.]+$/, ""));
    } catch (ex) {
      setErr("解析文件失败：" + (ex instanceof Error ? ex.message : String(ex)));
    } finally {
      setBusy(false);
    }
  };

  const submit = async () => {
    if (!title.trim() || !content.trim()) { setErr("标题与需求内容均不能为空"); return; }
    setBusy(true); setErr("");
    try {
      const m = await onCreate(title.trim(), content, collaborators);
      // 若上传了文档，把当前（可能为编辑后的）Markdown 落盘为需求文档文件
      if (onUploadDoc && fileName) {
        try {
          await onUploadDoc(m.id, content, fileName);
        } catch (ex) {
          setErr("需求已创建，但文档落盘失败：" + (ex instanceof Error ? ex.message : String(ex)));
        }
      }
      reset();
      onCreated(m.id);
      onClose();
    } catch (ex) {
      setErr(ex instanceof Error ? ex.message : String(ex));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Modal
      open={open} onClose={onClose}
      title="新建需求" description="粘贴需求，或上传 PRD / 文档（.md/.txt/.csv/.docx/.pdf）。"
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
        <div className="flex items-center gap-2">
          <Input
            value={title}
            onChange={(e) => setTitle(e.target.value)}
            placeholder="需求标题，如：订单导出性能优化"
            className="flex-1"
          />
          <input ref={fileRef} type="file" accept={ACCEPT} className="hidden" onChange={onPick} />
          <Button variant="outline" onClick={() => fileRef.current?.click()} disabled={busy}>
            <Upload className="h-4 w-4" /> 上传
          </Button>
        </div>
        {fileName && (
          <div className="flex items-center gap-2 text-[11px] text-muted-foreground bg-muted rounded-lg px-2.5 py-1.5">
            <FileText className="h-3.5 w-3.5" /> {fileName}
            <button onClick={() => { setFileName(""); setContent(""); }} className="ml-auto text-bad hover:underline">
              <X className="h-3 w-3" />
            </button>
          </div>
        )}
        <Textarea
          value={content}
          onChange={(e) => setContent(e.target.value)}
          placeholder={"原始需求记录 / PRD 内容…\n\n支持 Markdown。内容较大也没关系，可在右侧「需求原文」面板分段阅读。"}
          className="min-h-[320px] font-mono text-[12.5px] leading-6"
        />
        <div>
          <label className="block text-xs font-semibold text-foreground mb-1.5">协作人员</label>
          <CollaboratorPicker users={users || []} selected={collaborators} onChange={setCollaborators} />
          <p className="mt-1.5 text-[11px] text-muted-foreground">
            创建者（你）会自动加入协作人；只有被选中的成员才能在各自的需求列表中看到并参与本需求。
          </p>
        </div>
        <div className="flex items-center justify-between text-[11px] text-muted-foreground">
          <span>{content.length} 字</span>
          {busy && <span className="flex items-center gap-1"><Loader2 className="h-3 w-3 animate-spin" />处理中…</span>}
        </div>
        {err && <div className="text-[12px] text-bad bg-bad-soft rounded-lg px-3 py-2">{err}</div>}
      </div>
    </Modal>
  );
}
