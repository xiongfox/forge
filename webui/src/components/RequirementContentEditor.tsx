import { forwardRef, useEffect, useImperativeHandle, useMemo, useRef, useState, type ReactNode } from "react";
import { Search, ArrowUp, ArrowDown, X, FileText } from "lucide-react";
import { Input, Callout } from "./ui";
import { CitationTooltip, type CitationApplyData, type CitationSel } from "./CitationTooltip";
import { CitationList } from "./CitationList";
import {
  RequirementDocImportButtons, mergeDocMarkdown, parseDocFiles, type DocImportMode,
} from "./RequirementDocUploader";
import { Field } from "./RequirementEditFields";
import { makeRefId, citationMarker } from "../lib/citations";
import type { RequirementReference } from "../lib/api";
import { cn } from "../lib/utils";

// 左栏「编辑内容」自治组件：标题 + 正文 + 引用的全部交互都收在这里——
// 正文检索（命中高亮 / 上下条跳转 / ⌘F）、文档导入撤销、引用浮层，状态全部内聚，
// 编排层只持有「待保存的表单值」和 dirty 判断。对外通过 ref 暴露 focusSearch，
// 让编排层的全局 ⌘F 快捷键能把焦点送进检索框（无论此刻在哪一栏）。
export interface ContentEditorHandle {
  focusSearch: () => void;
}

export interface ContentEditorProps {
  requirementId: string;
  title: string;
  content: string;
  refs: RequirementReference[];
  onTitleChange: (v: string) => void;
  onContentChange: (v: string) => void;
  onListChange: (refs: RequirementReference[], content: string) => void;
  onUploadDoc: (id: string, markdown: string, sourceName: string) => Promise<void>;
  onError: (msg: string) => void;
}

export const RequirementContentEditor = forwardRef<ContentEditorHandle, ContentEditorProps>(
  function RequirementContentEditor({
    requirementId, title, content, refs, onTitleChange, onContentChange, onListChange, onUploadDoc, onError,
  }, ref) {
    const [searchQuery, setSearchQuery] = useState("");
    const [matchIndex, setMatchIndex] = useState(-1);
    const [importing, setImporting] = useState(false);
    const [importInfo, setImportInfo] = useState<{
      names: string; mode: DocImportMode; prevContent: string;
    } | null>(null);
    const contentRef = useRef<HTMLTextAreaElement>(null);
    const highlightRef = useRef<HTMLDivElement>(null);
    const searchInputRef = useRef<HTMLInputElement>(null);

    useImperativeHandle(ref, () => ({
      focusSearch: () => searchInputRef.current?.focus(),
    }), []);

    // requirement 切换（id 变化）时清掉检索与导入回执——这些是本需求内的临时态，
    // 不能带到下一个需求。正文/标题/引用由编排层按 id 重置，这里不重复持有。
    useEffect(() => {
      setSearchQuery("");
      setMatchIndex(-1);
      setImportInfo(null);
      setImporting(false);
    }, [requirementId]);

    const matches = useMemo(() => {
      const q = searchQuery.trim().toLowerCase();
      if (!q) return [];
      const hay = content.toLowerCase();
      const res: number[] = [];
      let from = 0;
      for (;;) {
        const idx = hay.indexOf(q, from);
        if (idx === -1) break;
        res.push(idx);
        from = idx + q.length;
      }
      return res;
    }, [searchQuery, content]);

    useEffect(() => {
      setMatchIndex((i) => (matches.length > 0 ? (i >= 0 && i < matches.length ? i : 0) : -1));
    }, [matches]);

    const handleScroll = () => {
      const ta = contentRef.current;
      const hl = highlightRef.current;
      if (ta && hl) {
        hl.scrollTop = ta.scrollTop;
        hl.scrollLeft = ta.scrollLeft;
      }
    };

    const gotoMatch = (idx: number) => {
      if (matches.length === 0) return;
      const n = matches.length;
      const clamped = ((idx % n) + n) % n;
      setMatchIndex(clamped);
      const q = searchQuery.trim();
      const start = matches[clamped];
      const end = start + q.length;
      const ta = contentRef.current;
      if (ta) {
        // 仅设置选区 + 滚动定位，不抢焦点：使检索框回车可连续跳下一条而不丢失输入焦点。
        ta.setSelectionRange(start, end);
        const line = content.slice(0, start).split("\n").length;
        ta.scrollTop = Math.max(0, (line - 3) * 21);
        handleScroll();
      }
    };

    // 正文高亮：把命中片段渲染为 <mark>（当前命中橙色、其余黄色），叠在 textarea 后层，
    // 不干扰编辑；通过同步 scrollTop/scrollLeft 与 textarea 对齐，实现「匹配处高亮标示」。
    const highlightNodes = useMemo<ReactNode>(() => {
      const q = searchQuery.trim();
      if (!q || matches.length === 0) return content;
      const nodes: ReactNode[] = [];
      let cursor = 0;
      matches.forEach((start, i) => {
        const end = start + q.length;
        if (start > cursor) nodes.push(content.slice(cursor, start));
        nodes.push(
          <mark
            key={i}
            className={i === matchIndex ? "bg-warn-line/75 text-transparent rounded-[2px]" : "bg-brand/30 text-transparent rounded-[2px]"}
          >
            {content.slice(start, end)}
          </mark>,
        );
        cursor = end;
      });
      if (cursor < content.length) nodes.push(content.slice(cursor));
      return nodes;
    }, [searchQuery, content, matches, matchIndex]);

    // 文档导入：解析 → 合并正文 → 即时落盘（与 CodebasePanel 同一范式，不等待「保存修改」）。
    // 因此提示条必须写明「已即时保存」，并提供撤销把正文与落盘文件一起还原。
    const handleDocImport = async (mode: DocImportMode, files: File[]) => {
      setImporting(true);
      onError("");
      try {
        const parsed = await parseDocFiles(files);
        const md = mergeDocMarkdown(parsed);
        const prev = content;
        const next = mode === "replace"
          ? md
          : (prev.trim() ? `${prev.trimEnd()}\n\n---\n\n${md.trim()}\n` : md);
        const names = parsed.map((p) => p.name).join("、");
        await onUploadDoc(requirementId, next, names);
        onContentChange(next);
        setImportInfo({ names, mode, prevContent: prev });
      } catch (e) {
        onError("导入文档失败：" + (e instanceof Error ? e.message : String(e)));
      } finally {
        setImporting(false);
      }
    };

    const undoDocImport = async () => {
      // 空串是合法的撤销基线：需求原文为空时首次导入必须能撤回。
      if (!importInfo) return;
      setImporting(true);
      onError("");
      try {
        await onUploadDoc(requirementId, importInfo.prevContent, "撤销导入");
        onContentChange(importInfo.prevContent);
        setImportInfo(null);
      } catch (e) {
        onError("撤销导入失败：" + (e instanceof Error ? e.message : String(e)));
      } finally {
        setImporting(false);
      }
    };

    // 选中文字 → 填写地址 → 在正文插入 [文字](ref:<id>) 并登记引用
    const handleApply = (sel: CitationSel, data: CitationApplyData) => {
      const id = makeRefId();
      const ref: RequirementReference = {
        id,
        name: data.name,
        kind: data.kind,
        description: data.description,
        ...(data.kind === "url" ? { url: data.address } : { path: data.address }),
      };
      const next = content.slice(0, sel.start) + citationMarker(sel.text, id) + content.slice(sel.end);
      onListChange([...refs, ref], next);
    };

    return (
      <div className="space-y-4">
        <Field
          label="需求标题"
          htmlFor="req-edit-title"
          hint="标题 / 原文 / 引用在顶部「保存内容」后一起提交"
        >
          <Input
            id="req-edit-title"
            value={title}
            onChange={(e) => onTitleChange(e.target.value)}
            placeholder="需求标题"
            autoFocus
          />
        </Field>

        <Field
          label="需求原文（支持 Markdown）"
          htmlFor="req-edit-content"
          hint="选中正文中的文字可建立引用。替换 / 追加文档会即时写回文件、不等「保存内容」，可用下方回执里的撤销还原。"
        >
          {/* 编辑器工具栏：检索独占一行，字数与文档导入放第二行，不再三者挤在一起 */}
          <div className="mb-2 flex items-center gap-2">
            <div className={cn(
              "flex min-w-[200px] flex-1 items-center gap-1.5 rounded-lg border bg-card px-2 py-1 transition focus-within:ring-2 focus-within:ring-brand/20",
              matches.length === 0 && searchQuery.trim() ? "border-bad-line/60" : "border-input focus-within:border-brand",
            )}>
              <Search className="h-3.5 w-3.5 shrink-0 text-fg-3" aria-hidden="true" />
              <input
                ref={searchInputRef}
                aria-label="检索需求正文"
                value={searchQuery}
                onChange={(e) => setSearchQuery(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter") {
                    e.preventDefault();
                    gotoMatch(matchIndex + (e.shiftKey ? -1 : 1));
                  } else if (e.key === "Escape") {
                    setSearchQuery("");
                  }
                }}
                placeholder="检索正文，快速定位…（⌘/Ctrl+F）"
                className="flex-1 bg-transparent text-[12px] text-foreground outline-none focus-visible:outline-none placeholder:text-fg-3"
              />
              {searchQuery.trim() && (
                <span aria-live="polite" className={cn("text-[11px] whitespace-nowrap", matches.length ? "text-fg-3" : "text-bad-text")}>
                  {matches.length ? `${matchIndex + 1}/${matches.length}` : "无匹配"}
                </span>
              )}
              {searchQuery.trim() && (
                <>
                  <button type="button" onMouseDown={(e) => e.preventDefault()}
                    onClick={() => gotoMatch(matchIndex - 1)}
                    aria-label="上一条匹配" title="上一条（Shift+Enter）"
                    className="rounded p-1 text-fg-2 transition-colors hover:bg-muted hover:text-foreground">
                    <ArrowUp className="h-3.5 w-3.5" />
                  </button>
                  <button type="button" onMouseDown={(e) => e.preventDefault()}
                    onClick={() => gotoMatch(matchIndex + 1)}
                    aria-label="下一条匹配" title="下一条（Enter）"
                    className="rounded p-1 text-fg-2 transition-colors hover:bg-muted hover:text-foreground">
                    <ArrowDown className="h-3.5 w-3.5" />
                  </button>
                  <button type="button"
                    onClick={() => { setSearchQuery(""); searchInputRef.current?.focus(); }}
                    aria-label="清空检索" title="清空检索"
                    className="rounded p-1 text-fg-2 transition-colors hover:bg-muted hover:text-foreground">
                    <X className="h-3.5 w-3.5" />
                  </button>
                </>
              )}
            </div>
          </div>
          <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
            <span className="text-[11px] tabular-nums text-fg-3">{content.length} 字</span>
            <RequirementDocImportButtons onImport={handleDocImport} busy={importing} />
          </div>
          <div className="relative rounded-lg border border-input bg-card">
            <div
              ref={highlightRef}
              aria-hidden
              className="pointer-events-none absolute inset-0 overflow-hidden [scrollbar-gutter:stable] px-3 py-2 text-[13px] leading-relaxed font-mono whitespace-pre-wrap break-words text-transparent"
            >
              {highlightNodes}
            </div>
            <textarea
              id="req-edit-content"
              ref={contentRef}
              aria-label="需求原文"
              value={content}
              onChange={(e) => onContentChange(e.target.value)}
              onScroll={handleScroll}
              rows={16}
              spellCheck={false}
              className="relative block w-full resize-y rounded-lg bg-transparent [scrollbar-gutter:stable] px-3 py-2 text-[13px] leading-relaxed font-mono text-foreground outline-none focus-visible:ring-2 focus-visible:ring-ring transition"
            />
          </div>
          <CitationTooltip textareaRef={contentRef} onApply={handleApply} />
          {importInfo && (
            <Callout
              tone="ok"
              className="mt-2"
              icon={<FileText className="h-3.5 w-3.5" aria-hidden="true" />}
              action={(
                <button
                  type="button"
                  disabled={importing}
                  className="rounded font-medium hover:underline disabled:opacity-50"
                  onClick={undoDocImport}
                >
                  撤销本次导入
                </button>
              )}
            >
              <span className="block truncate" title={importInfo.names}>
                已{importInfo.mode === "replace" ? "替换" : "追加"}文档：{importInfo.names} · 已即时保存
              </span>
            </Callout>
          )}
        </Field>

        <Field label="引用列表" count={refs.length}>
          <CitationList requirementId={requirementId} references={refs} content={content} onChange={onListChange} />
        </Field>
      </div>
    );
  },
);
