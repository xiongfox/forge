import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { Pencil, Search, X, ArrowUp, ArrowDown } from "lucide-react";
import { Modal, Button, Input } from "./ui";
import { CitationTooltip, type CitationApplyData, type CitationSel } from "./CitationTooltip";
import { CitationList } from "./CitationList";
import { CollaboratorPicker } from "./CollaboratorPicker";
import { makeRefId, citationMarker } from "../lib/citations";
import type { Requirement, RequirementReference, User } from "../lib/api";
import { cn } from "../lib/utils";

// 左侧需求列表「编辑」快速入口的弹窗：打开即直接进入编辑态（标题 + 原文 + 引用），
// 一步直达需求编辑界面，与「是否选中需求 / 是否专注模式」无关。保存走与面板一致的回写逻辑。
// 引用通过「正文中选中文字 → 浮动入口 → 填写地址」内联建立，标记 [文字](ref:<id>) 写入正文。
export function RequirementEditDialog({
  requirement, users, onClose, onSave,
}: {
  requirement: Requirement | null;
  users?: User[];
  onClose: () => void;
  onSave: (id: string, title: string, content: string, references: RequirementReference[], collaborators?: string[]) => Promise<void>;
}) {
  const [title, setTitle] = useState("");
  const [content, setContent] = useState("");
  const [refs, setRefs] = useState<RequirementReference[]>([]);
  const [collaborators, setCollaborators] = useState<string[]>([]);
  const [saving, setSaving] = useState(false);
  const [err, setErr] = useState("");
  const contentRef = useRef<HTMLTextAreaElement>(null);

  // 正文检索（快速定位）：在长篇需求原文里查找文字，支持上/下一条跳转。
  const [searchQuery, setSearchQuery] = useState("");
  const [matchIndex, setMatchIndex] = useState(-1);
  const searchInputRef = useRef<HTMLInputElement>(null);
  const highlightRef = useRef<HTMLDivElement>(null);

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
          className={i === matchIndex ? "bg-orange-400/80 text-transparent rounded-[2px]" : "bg-yellow-300/70 text-transparent rounded-[2px]"}
        >
          {content.slice(start, end)}
        </mark>,
      );
      cursor = end;
    });
    if (cursor < content.length) nodes.push(content.slice(cursor));
    return nodes;
  }, [searchQuery, content, matches, matchIndex]);

  const handleScroll = () => {
    const ta = contentRef.current;
    const hl = highlightRef.current;
    if (ta && hl) {
      hl.scrollTop = ta.scrollTop;
      hl.scrollLeft = ta.scrollLeft;
    }
  };
  useEffect(() => {
    if (requirement) {
      setTitle(requirement.name);
      setContent(requirement.content ?? "");
      setRefs(requirement.references ? [...requirement.references] : []);
      setCollaborators(requirement.collaborators ? [...requirement.collaborators] : []);
      setErr("");
      setSaving(false);
      setSearchQuery("");
      setMatchIndex(-1);
    }
  }, [requirement]);

  // Cmd/Ctrl + F 在弹窗内快捷聚焦检索框（覆盖浏览器默认查找）
  useEffect(() => {
    if (!requirement) return;
    const onKey = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "f") {
        e.preventDefault();
        searchInputRef.current?.focus();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [requirement]);

  const dirty =
    requirement
      ? title !== requirement.name ||
        content !== requirement.content ||
        JSON.stringify(refs) !== JSON.stringify(requirement.references || []) ||
        JSON.stringify(collaborators) !== JSON.stringify(requirement.collaborators || [])
      : false;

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
    setContent(next);
    setRefs((prev) => [...prev, ref]);
  };

  const handleListChange = (nextRefs: RequirementReference[], nextContent: string) => {
    setRefs(nextRefs);
    setContent(nextContent);
  };

  const handleSave = async () => {
    if (!requirement) return;
    if (!title.trim()) { setErr("标题不能为空"); return; }
    setSaving(true);
    setErr("");
    try {
      await onSave(requirement.id, title.trim(), content, refs, collaborators);
      onClose();
    } catch (e) {
      setErr(e instanceof Error ? e.message : "保存失败");
    } finally {
      setSaving(false);
    }
  };

  const footer = (
    <>
      <Button variant="ghost" onClick={onClose} disabled={saving}>取消</Button>
      <Button variant="primary" onClick={handleSave} disabled={saving || !dirty}>
        {saving ? "保存中…" : "保存修改"}
      </Button>
    </>
  );

  return (
    <Modal
      open={!!requirement}
      onClose={onClose}
      title="编辑需求"
      description={requirement ? requirement.name : undefined}
      width="max-w-2xl"
      footer={footer}
    >
      {requirement && (
        <div className="space-y-4">
          {err && <div className="text-xs font-medium text-bad">{err}</div>}
          <div>
            <label className="block text-xs font-semibold text-foreground mb-1.5">需求标题</label>
            <Input
              value={title}
              onChange={(e) => setTitle(e.target.value)}
              placeholder="需求标题"
              autoFocus
            />
          </div>
          <div>
            <label className="block text-xs font-semibold text-foreground mb-1.5">
              需求原文（支持 Markdown）
            </label>
            <p className="mb-1.5 text-[11px] text-muted-foreground">
              选中正文中的文字，会浮出「引用」入口；填入本地文件路径或外部链接即可在正文中建立引用关系。
            </p>
            <div className="flex items-center gap-2 mb-1.5">
              <div className={cn(
                "flex flex-1 items-center gap-1.5 rounded-md border bg-card px-2 py-1 transition focus-within:ring-2 focus-within:ring-brand/20",
                matches.length === 0 && searchQuery.trim() ? "border-bad/50" : "border-input focus-within:border-brand",
              )}>
                <Search className="h-3.5 w-3.5 text-muted-foreground shrink-0" />
                <input
                  ref={searchInputRef}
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
                  className="flex-1 bg-transparent text-[12px] text-foreground outline-none placeholder:text-muted-foreground"
                />
                {searchQuery.trim() && (
                  <span className={cn("text-[11px] whitespace-nowrap", matches.length ? "text-muted-foreground" : "text-bad")}>
                    {matches.length ? `${matchIndex + 1}/${matches.length}` : "0/0"}
                  </span>
                )}
                {searchQuery.trim() && (
                  <>
                    <button onMouseDown={(e) => e.preventDefault()} onClick={() => gotoMatch(matchIndex - 1)} className="text-muted-foreground hover:text-foreground" title="上一条（Shift+Enter）">
                      <ArrowUp className="h-3.5 w-3.5" />
                    </button>
                    <button onMouseDown={(e) => e.preventDefault()} onClick={() => gotoMatch(matchIndex + 1)} className="text-muted-foreground hover:text-foreground" title="下一条（Enter）">
                      <ArrowDown className="h-3.5 w-3.5" />
                    </button>
                    <button onClick={() => { setSearchQuery(""); searchInputRef.current?.focus(); }} className="text-muted-foreground hover:text-foreground" title="清空检索">
                      <X className="h-3.5 w-3.5" />
                    </button>
                  </>
                )}
              </div>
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
                ref={contentRef}
                value={content}
                onChange={(e) => setContent(e.target.value)}
                onScroll={handleScroll}
                rows={16}
                spellCheck={false}
                className="relative block w-full resize-y rounded-lg bg-transparent [scrollbar-gutter:stable] px-3 py-2 text-[13px] leading-relaxed font-mono text-foreground outline-none focus:ring-2 focus:ring-brand/20 transition"
              />
            </div>
            <CitationTooltip textareaRef={contentRef} onApply={handleApply} />
          </div>
          <div>
            <label className="block text-xs font-semibold text-foreground mb-1.5">引用列表</label>
            <CitationList requirementId={requirement?.id || ""} references={refs} content={content} onChange={handleListChange} />
          </div>
          <div>
            <label className="block text-xs font-semibold text-foreground mb-1.5">协作人员</label>
            <p className="mb-1.5 text-[11px] text-muted-foreground">
              关联到本需求的成员；在左侧需求列表会以头像展示。仅协作人（及 admin）能看见并操作本需求——
              取消勾选自己后，本需求将从你的列表中消失。
            </p>
            <CollaboratorPicker
              users={users || []}
              selected={collaborators}
              onChange={setCollaborators}
            />
          </div>
          <p className="flex items-center gap-1.5 text-[11px] text-muted-foreground">
            <Pencil className="h-3 w-3" />
            保存后，对应需求的所有已执行阶段会被标记为「需重新运行并确认」。
          </p>
        </div>
      )}
    </Modal>
  );
}
