// 需求文档上传：共用的「解析 + 拖拽 + 来源列表」层。
// 新建需求用它做大拖拽区；编辑需求用 RequirementDocImportButtons 做替换 / 追加。
// 转换仍在浏览器侧完成（docx/pdf → Markdown），后端只收纯文本；格式与大小口径
// 必须与后端 forge/api/requirements.py::_read_requirement_markdown 保持一致。
import { useRef, useState } from "react";
import { Upload, FileText, X, Loader2, Plus } from "lucide-react";
import { Button } from "./ui";
import { cn, fmtSize } from "../lib/utils";
import { fileToMarkdown, getExt } from "../lib/docConvert";

export const DOC_ACCEPT = ".md,.markdown,.txt,.csv,.json,.jsonc,.docx,.pdf";
export const DOC_MAX_BYTES = 20 * 1024 * 1024;
const ALLOWED_EXT = new Set(["md", "markdown", "txt", "csv", "json", "jsonc", "docx", "pdf"]);
const MAX_FILES = 8;

export interface DocSource {
  name: string;
  size: number;
  markdown: string;
}

/** 多份文档按选择顺序合并。单份原样保留，多份加来源注释 + 分隔线，便于追溯。 */
export function mergeDocMarkdown(sources: DocSource[]): string {
  if (!sources.length) return "";
  if (sources.length === 1) return sources[0].markdown;
  return (
    sources
      .map((s) => `<!-- 来源：${s.name} -->\n\n${s.markdown.trim()}`)
      .join("\n\n---\n\n") + "\n"
  );
}

/** 文件 → 结构化来源。格式 / 大小 / 解析结果为空都在此拦下，不把坏数据交给后端。 */
export async function parseDocFiles(files: File[]): Promise<DocSource[]> {
  const out: DocSource[] = [];
  for (const f of files) {
    const ext = getExt(f.name);
    if (!ALLOWED_EXT.has(ext)) {
      throw new Error(`不支持的文件格式：${f.name}（.${ext || "?"}）`);
    }
    if (f.size > DOC_MAX_BYTES) {
      throw new Error(`文件 ${f.name} 超过 20MB，请拆分后再上传`);
    }
    const md = await fileToMarkdown(f);
    if (!md.trim()) {
      throw new Error(`文件 ${f.name} 解析结果为空，请确认文档内容`);
    }
    out.push({ name: f.name, size: f.size, markdown: md });
  }
  return out;
}

function HiddenDocInput({
  inputRef, multiple, onFiles,
}: {
  inputRef: React.RefObject<HTMLInputElement>;
  multiple?: boolean;
  onFiles: (files: File[]) => void;
}) {
  return (
    <input
      ref={inputRef}
      type="file"
      accept={DOC_ACCEPT}
      multiple={multiple}
      className="hidden"
      onChange={(e) => {
        onFiles(Array.from(e.target.files || []).slice(0, multiple ? MAX_FILES : 1));
        // 允许连续选同一个文件（否则 onChange 不会再触发）
        e.target.value = "";
      }}
    />
  );
}

/** 新建需求用：一等公民的大拖拽区 + 已解析来源列表（可单个移除）。 */
export function RequirementDocDropzone({
  onPick, onRemove, sources, busy,
}: {
  onPick: (files: File[]) => void;
  onRemove: (index: number) => void;
  sources: DocSource[];
  busy?: boolean;
}) {
  const inputRef = useRef<HTMLInputElement>(null);
  const [dragging, setDragging] = useState(false);
  const take = (files: File[]) => {
    const picked = files.slice(0, MAX_FILES);
    if (picked.length && !busy) onPick(picked);
  };

  return (
    <div>
      <div
        role="button"
        tabIndex={0}
        aria-label="上传需求文档"
        onDragOver={(e) => { e.preventDefault(); if (!busy) setDragging(true); }}
        onDragLeave={(e) => { e.preventDefault(); setDragging(false); }}
        onDrop={(e) => { e.preventDefault(); setDragging(false); take(Array.from(e.dataTransfer.files || [])); }}
        onClick={() => { if (!busy) inputRef.current?.click(); }}
        onKeyDown={(e) => {
          if ((e.key === "Enter" || e.key === " ") && !busy) {
            e.preventDefault();
            inputRef.current?.click();
          }
        }}
        className={cn(
          "flex flex-col items-center justify-center gap-2 rounded-xl border-2 border-dashed px-4 py-7 text-center transition cursor-pointer",
          dragging
            ? "border-brand bg-brand/5"
            : "border-border bg-muted/30 hover:border-brand/60 hover:bg-muted/60",
          busy && "opacity-60 cursor-wait",
        )}
      >
        {busy
          ? <Loader2 className="h-7 w-7 animate-spin text-brand" />
          : <Upload className="h-7 w-7 text-brand" />}
        <div className="text-sm font-semibold text-foreground">
          {busy ? "正在解析文档…" : "拖拽 PRD / 文档到这里，或点击选择"}
        </div>
        <div className="text-[11px] leading-5 text-muted-foreground">
          支持 .md / .txt / .csv / .json / .docx / .pdf · 单文件 ≤ 20MB · 可多选（按选择顺序合并）
        </div>
        <HiddenDocInput inputRef={inputRef} multiple onFiles={take} />
      </div>
      {sources.length > 0 && (
        <div className="mt-2 space-y-1.5">
          {sources.map((s, i) => (
            <div
              key={`${s.name}-${i}`}
              className="flex items-center gap-2 rounded-lg border border-border bg-card px-2.5 py-1.5 text-[11px]"
            >
              <FileText className="h-3.5 w-3.5 shrink-0 text-brand" />
              <span className="truncate font-medium text-foreground" title={s.name}>{s.name}</span>
              <span className="shrink-0 text-muted-foreground">
                {fmtSize(s.size)} · 解析 {s.markdown.length} 字
              </span>
              <button
                type="button"
                className="ml-auto text-bad hover:underline"
                aria-label={`移除 ${s.name}`}
                onClick={() => onRemove(i)}
              >
                <X className="h-3 w-3" />
              </button>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

export type DocImportMode = "replace" | "append";

/** 编辑需求用：小按钮组。替换 = 覆盖原文；追加 = 接到原文末尾。 */
export function RequirementDocImportButtons({
  onImport, busy,
}: {
  onImport: (mode: DocImportMode, files: File[]) => void;
  busy?: boolean;
}) {
  const replaceRef = useRef<HTMLInputElement>(null);
  const appendRef = useRef<HTMLInputElement>(null);
  return (
    <>
      <HiddenDocInput
        inputRef={replaceRef}
        onFiles={(files) => onImport("replace", files)}
      />
      <HiddenDocInput
        inputRef={appendRef}
        onFiles={(files) => onImport("append", files)}
      />
      <Button
        size="sm" variant="ghost" disabled={busy}
        title="替换会覆盖当前需求原文（可撤销），即时保存到文件"
        onClick={() => replaceRef.current?.click()}
      >
        <Upload className="h-3.5 w-3.5" /> 替换文档
      </Button>
      <Button
        size="sm" variant="outline" disabled={busy}
        title="把文档内容追加到当前需求原文末尾，即时保存到文件"
        onClick={() => appendRef.current?.click()}
      >
        <Plus className="h-3.5 w-3.5" /> 追加
      </Button>
    </>
  );
}
