import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { AlertCircle, AlertTriangle, Search, X, ArrowUp, ArrowDown, FileText } from "lucide-react";
import { Modal, Button, Input, Badge, Callout, Hint } from "./ui";
import { CitationTooltip, type CitationApplyData, type CitationSel } from "./CitationTooltip";
import { CitationList } from "./CitationList";
import { CollaboratorPicker } from "./CollaboratorPicker";
import { CodebasePanel } from "./CodebasePanel";
import {
  RequirementDocImportButtons,
  mergeDocMarkdown,
  parseDocFiles,
  type DocImportMode,
} from "./RequirementDocUploader";
import { makeRefId, citationMarker } from "../lib/citations";
import type { Requirement, RequirementReference, User, CodebaseBinding } from "../lib/api";
import { cn } from "../lib/utils";

// 左侧需求列表「编辑」快速入口的弹窗：打开即直接进入编辑态（标题 + 原文 + 引用），
// 一步直达需求编辑界面，与「是否选中需求 / 是否专注模式」无关。保存走与面板一致的回写逻辑。
// 引用通过「正文中选中文字 → 浮动入口 → 填写地址」内联建立，标记 [文字](ref:<id>) 写入正文。
//
// 「关联代码库」也收敛在这里：原先独立弹窗 CodebaseDialog 的所有入口（导航条管理 / ⌘K 命令 /
// 评审卡绑定 / 侧栏放大预览 / 运行门禁引导）现在都指向本弹窗的同一块 CodebasePanel。
// 从这些入口进来时 initialCodebasesExpanded=true，区块默认展开且自动滚动到位。
// 注意 CodebasePanel 直接调后端 API 即时落库，不参与本弹窗的 dirty / 「保存修改」——
// 文案里必须写明，避免用户以为绑定没保存。
export function RequirementEditDialog({
  requirement, users, onClose, onSave, onUploadDoc,
  initialCodebasesExpanded = false,
  onCodebasesChanged,
  onCodebasesChange,
  onCloseRequirement,
  onReopenRequirement,
  onArchiveRequirement,
}: {
  requirement: Requirement | null;
  users?: User[];
  onClose: () => void;
  onSave: (
    id: string, title: string, content: string, references: RequirementReference[],
    collaborators?: string[],
    lifecycle?: { owner?: string; priority?: string; due?: string; status?: string; closed_reason?: string },
  ) => Promise<void>;
  /** 文档导入即时落盘（与 CodebasePanel 同一范式：不参与「保存修改」的 dirty 提交） */
  onUploadDoc: (id: string, markdown: string, sourceName: string) => Promise<void>;
  /** 从「关联代码库」入口打开时为 true：区块默认展开并自动滚动定位 */
  initialCodebasesExpanded?: boolean;
  /** 绑定增删改后按目标需求 id 刷新（CodebasePanel 即时落库，需外部刷新摘要 / 阶段 / 徽标） */
  onCodebasesChanged?: (requirementId: string) => void | Promise<void>;
  /** 同步系统胶囊；由调用方判断是否为当前选中需求，避免把别的需求的绑定灌进看板 */
  onCodebasesChange?: (requirementId: string, items: CodebaseBinding[]) => void;
  /** 关闭需求（status=closed，保留在列表） */
  onCloseRequirement?: (id: string, reason?: string) => Promise<void>;
  /** 重开需求（status=closed → open）：关闭必须可逆，否则是单行道 */
  onReopenRequirement?: (id: string) => Promise<void>;
  /** 归档需求（软删，从列表隐藏，可在回收站恢复） */
  onArchiveRequirement?: (id: string, reason?: string) => Promise<void>;
}) {
  const [title, setTitle] = useState("");
  const [content, setContent] = useState("");
  const [refs, setRefs] = useState<RequirementReference[]>([]);
  const [collaborators, setCollaborators] = useState<string[]>([]);
  const [owner, setOwner] = useState("");
  const [priority, setPriority] = useState("");
  const [due, setDue] = useState("");
  const [saving, setSaving] = useState(false);
  const [err, setErr] = useState("");
  // 文档导入：即时落盘 + 可撤销（保存导入前的正文快照，切需求时清掉）
  const [importing, setImporting] = useState(false);
  const [importInfo, setImportInfo] = useState<{
    names: string; mode: DocImportMode; prevContent: string;
  } | null>(null);
  const contentRef = useRef<HTMLTextAreaElement>(null);
  const codebaseSectionRef = useRef<HTMLDivElement>(null);

  // 从「关联代码库」入口进来时，代码库区块位于弹窗末尾（正文 textarea 很长），
  // 需要把它滚进视口，否则用户会以为入口点了没反应。只在该入口触发，普通编辑不抢滚动。
  useEffect(() => {
    if (!requirement || !initialCodebasesExpanded) return;
    const raf = requestAnimationFrame(() => {
      const el = codebaseSectionRef.current;
      // jsdom 不实现 scrollIntoView，测试环境需要这层保护
      if (el && typeof el.scrollIntoView === "function") el.scrollIntoView({ block: "start" });
    });
    return () => cancelAnimationFrame(raf);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [requirement?.id, initialCodebasesExpanded]);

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
      setOwner(requirement.owner ?? "");
      setPriority(requirement.priority ?? "");
      setDue(requirement.due ?? "");
      setErr("");
      setSaving(false);
      setImporting(false);
      setImportInfo(null);
      setSearchQuery("");
      setMatchIndex(-1);
    }
    // 只按 id 重置：文档导入会经父级 applyDocUpload 用 prev.map 重建 requirement 对象，
    // 若依赖整个对象，导入后 effect 会全量重置表单并清掉 importInfo（撤销入口必然消失、
    // 同弹窗内未保存的标题/引用/协作人也被吞掉）。切换需求仍由 id 变化触发重置。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [requirement?.id]);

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
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [requirement?.id]);

  const dirty =
    requirement
      ? title !== requirement.name ||
        content !== requirement.content ||
        JSON.stringify(refs) !== JSON.stringify(requirement.references || []) ||
        JSON.stringify(collaborators) !== JSON.stringify(requirement.collaborators || []) ||
        owner !== (requirement.owner ?? "") ||
        priority !== (requirement.priority ?? "") ||
        due !== (requirement.due ?? "")
      : false;

  // 文档导入：解析 → 合并正文 → 即时落盘（与 CodebasePanel 同一范式，不等待「保存修改」）。
  // 因此提示条必须写明「已即时保存」，并提供撤销把正文与落盘文件一起还原。
  const handleDocImport = async (mode: DocImportMode, files: File[]) => {
    if (!requirement) return;
    setImporting(true);
    setErr("");
    try {
      const parsed = await parseDocFiles(files);
      const md = mergeDocMarkdown(parsed);
      const prev = content;
      const next = mode === "replace"
        ? md
        : (prev.trim() ? `${prev.trimEnd()}\n\n---\n\n${md.trim()}\n` : md);
      const names = parsed.map((p) => p.name).join("、");
      await onUploadDoc(requirement.id, next, names);
      setContent(next);
      setImportInfo({ names, mode, prevContent: prev });
    } catch (e) {
      setErr("导入文档失败：" + (e instanceof Error ? e.message : String(e)));
    } finally {
      setImporting(false);
    }
  };

  const undoDocImport = async () => {
    // 空串是合法的撤销基线：需求原文为空时首次导入必须能撤回。
    // 旧实现用 prevContent.trim() 判空，导致空需求首次导入完全不可逆。
    if (!requirement || !importInfo) return;
    setImporting(true);
    setErr("");
    try {
      await onUploadDoc(requirement.id, importInfo.prevContent, "撤销导入");
      setContent(importInfo.prevContent);
      setImportInfo(null);
    } catch (e) {
      setErr("撤销导入失败：" + (e instanceof Error ? e.message : String(e)));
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
      await onSave(
        requirement.id, title.trim(), content, refs, collaborators,
        { owner: owner.trim() || undefined, priority: priority || undefined, due: due || undefined },
      );
      onClose();
    } catch (e) {
      setErr(e instanceof Error ? e.message : "保存失败");
    } finally {
      setSaving(false);
    }
  };

  const footer = (
    <>
      {/* 保存状态显式写出来：避免「即时落库」与「统一保存」两种语义混在一个按钮里 */}
      <span className="mr-auto text-[11px] text-fg-3" aria-live="polite">
        {dirty ? "有未保存的改动" : "内容已是最新"}
      </span>
      <Button variant="ghost" onClick={onClose} disabled={saving || importing}>取消</Button>
      <Button variant="primary" onClick={handleSave} disabled={saving || importing || !dirty}>
        {saving ? "保存中…" : "保存修改"}
      </Button>
    </>
  );

  return (
    <Modal
      open={!!requirement}
      onClose={onClose}
      title="编辑需求"
      description={requirement
        ? `${requirement.name} · 内容与属性统一保存；状态操作、文档导入与代码库绑定即时生效`
        : undefined}
      width="max-w-2xl"
      footer={footer}
    >
      {requirement && (
        <div className="space-y-5">
          {err && (
            <Callout tone="bad" icon={<AlertCircle className="h-3.5 w-3.5" aria-hidden="true" />}>
              {err}
            </Callout>
          )}

          {/* 顶部轻量元信息：进入弹窗即给出「在改哪个需求」的强锚点，随编辑实时更新 */}
          <div className="flex flex-wrap items-center gap-x-2 gap-y-1 rounded-lg border border-border bg-muted/30 px-3 py-2 text-[11px] leading-5">
            <span className="text-fg-3">需求 ID</span>
            <Badge tone="neutral" className="font-mono">{requirement.id.split(":").pop()}</Badge>
            <span className="text-border">·</span>
            <span className="text-fg-3">协作</span>
            <span className="font-medium text-foreground tabular-nums">{collaborators.length}</span>
            <span className="text-border">·</span>
            <span className="text-fg-3">引用</span>
            <span className="font-medium text-foreground tabular-nums">{refs.length}</span>
            <span className="text-border">·</span>
            <span className="text-fg-3">正文</span>
            <span className="font-medium text-foreground tabular-nums">{content.length} 字</span>
          </div>

          {/* 组 1 · 统一保存：这四块改动由底部「保存修改」一起提交 */}
          <section aria-labelledby="req-edit-save-group" className="space-y-4">
            <GroupHeading
              id="req-edit-save-group"
              title="需求内容"
              badge={<Badge tone="neutral">统一保存</Badge>}
              hint="下面的改动点「保存修改」后一起提交"
            />

            <Field label="需求标题" htmlFor="req-edit-title">
              <Input
                id="req-edit-title"
                value={title}
                onChange={(e) => setTitle(e.target.value)}
                placeholder="需求标题"
                autoFocus
              />
            </Field>

            <Field
              label="需求原文（支持 Markdown）"
              htmlFor="req-edit-content"
            hint="选中正文中的文字可建立引用。替换 / 追加文档会即时写回文件、不等「保存修改」，可用下方回执里的撤销还原。"
            >
              {/* 编辑器工具栏：检索 + 字数 + 文档导入整合到一行，下方直接接正文 */}
              <div className="mb-2 flex flex-wrap items-center gap-2">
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
                <span className="shrink-0 text-[11px] tabular-nums text-fg-3">{content.length} 字</span>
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
                  onChange={(e) => setContent(e.target.value)}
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
              <CitationList requirementId={requirement?.id || ""} references={refs} content={content} onChange={handleListChange} />
            </Field>

            <Field
              label="协作人员"
              count={collaborators.length}
              hint="关联到本需求的成员；在左侧需求列表会以头像展示。仅协作人（及 admin）能看见并操作本需求——取消勾选自己后，本需求将从你的列表中消失。"
            >
              <CollaboratorPicker
                users={users || []}
                selected={collaborators}
                onChange={setCollaborators}
              />
            </Field>

            {/* 属性组（随「保存修改」提交）：字段层只讲用户语义，不暴露存储格式——
                负责人从成员里选（值是 id，显示的是姓名），日期用原生 date 控件自带格式。 */}
            <div className="rounded-lg border border-border bg-muted/20 p-3">
              <div className="mb-3 flex flex-wrap items-center gap-x-2 gap-y-1">
                <span className="text-[12px] font-medium text-foreground">需求生命周期</span>
                <Badge tone="neutral">随「保存修改」提交</Badge>
                {/* 说明放在组标题这一行，而不是只挂在「负责人」一个字段下：
                    否则该字段多出一行 hint，同排三个控件的基线被撑歪（截图里负责人下拉明显低于另两个）。 */}
                <span className="text-[11px] text-fg-3">负责人可留空</span>
              </div>
              <div className="grid grid-cols-1 items-start gap-3 sm:grid-cols-3">
                <Field label="负责人" htmlFor="req-edit-owner">
                  {users && users.length > 0 ? (
                    <select
                      id="req-edit-owner"
                      value={owner}
                      onChange={(e) => setOwner(e.target.value)}
                      className={SELECT_CLASS}
                    >
                      <option value="">未指定</option>
                      {users.filter((u) => !u.disabled).map((u) => (
                        <option key={u.id} value={u.id}>{u.display_name || u.username}</option>
                      ))}
                      {/* 历史负责人可能已不在成员列表：保留原值，避免打开弹窗就被静默清空 */}
                      {owner && !users.some((u) => u.id === owner) && (
                        <option value={owner}>{owner}（历史记录）</option>
                      )}
                    </select>
                  ) : (
                    <Input
                      id="req-edit-owner"
                      value={owner}
                      onChange={(e) => setOwner(e.target.value)}
                      placeholder="负责人 ID"
                    />
                  )}
                </Field>
                <Field label="优先级" htmlFor="req-edit-priority">
                  <select
                    id="req-edit-priority"
                    value={priority}
                    onChange={(e) => setPriority(e.target.value)}
                    className={SELECT_CLASS}
                  >
                    <option value="">未指定</option>
                    <option value="low">低</option>
                    <option value="normal">普通</option>
                    <option value="high">高</option>
                    <option value="urgent">紧急</option>
                  </select>
                </Field>
                <Field label="截止日期" htmlFor="req-edit-due">
                  <Input
                    id="req-edit-due"
                    type="date"
                    value={due}
                    onChange={(e) => setDue(e.target.value)}
                  />
                </Field>
              </div>
            </div>

            {/* 状态组（即时生效）：与上方「保存」语义物理分开。
                只读状态用语义徽章；生命周期动作按破坏性分级——归档（从列表隐藏）
                用 destructive，关闭 / 重开用 outline，绝不再伪装成可点文字。 */}
            {(onCloseRequirement || onReopenRequirement || onArchiveRequirement) && (
              <div className="rounded-lg border border-border bg-muted/20 p-3">
                <div className="mb-3 flex flex-wrap items-center gap-x-2 gap-y-1">
                  <span className="text-[12px] font-medium text-foreground">状态与操作</span>
                  <Badge tone="info">即时生效</Badge>
                </div>
                <div className="flex flex-wrap items-center justify-between gap-3">
                  <div className="flex items-center gap-2 text-[12px] text-fg-3">
                    当前状态
                    <Badge tone={
                      requirement?.status === "closed" ? "warn"
                        : requirement?.status === "archived" ? "neutral" : "brand"
                    }>
                      {requirement?.status === "closed" ? "已关闭"
                        : requirement?.status === "archived" ? "已归档" : "进行中"}
                    </Badge>
                  </div>
                  <div className="flex flex-wrap items-center gap-2">
                    {onCloseRequirement && requirement?.status !== "closed" && (
                      <Button
                        variant="outline"
                        size="sm"
                        onClick={async () => {
                          const reason = window.prompt("关闭原因（可选）：");
                          if (reason === null) return;
                          setErr("");
                          try {
                            await onCloseRequirement(requirement!.id, reason || undefined);
                            onClose();
                          } catch (e) {
                            setErr(e instanceof Error ? e.message : "关闭失败");
                          }
                        }}
                      >
                        关闭需求
                      </Button>
                    )}
                    {onReopenRequirement && requirement?.status === "closed" && (
                      <Button
                        variant="outline"
                        size="sm"
                        onClick={async () => {
                          setErr("");
                          try {
                            await onReopenRequirement(requirement!.id);
                            onClose();
                          } catch (e) {
                            setErr(e instanceof Error ? e.message : "重开失败");
                          }
                        }}
                      >
                        重开需求
                      </Button>
                    )}
                    {onArchiveRequirement && (
                      <Button
                        variant="destructive"
                        size="sm"
                        title="从列表隐藏（关联数据保留，可在回收站恢复）"
                        onClick={async () => {
                          if (!window.confirm("归档需求将从列表隐藏（关联数据保留，可在回收站恢复）。确认归档？")) return;
                          setErr("");
                          try {
                            await onArchiveRequirement(requirement!.id);
                            onClose();
                          } catch (e) {
                            setErr(e instanceof Error ? e.message : "归档失败");
                          }
                        }}
                      >
                        归档
                      </Button>
                    )}
                  </div>
                </div>
              </div>
            )}

            {/* 保存副作用：只在真的攒了未保存改动时才提示——常驻警告等于没有警告。
                文案落到「本次改动 / 保存后」的因果上，用户改完即知后果。 */}
            {dirty && (
              <Callout tone="warn" icon={<AlertTriangle className="h-3.5 w-3.5" aria-hidden="true" />}>
                本次改动保存后，该需求所有已执行阶段会被标记为「需重新运行并确认」。
              </Callout>
            )}
          </section>

          {/* 组 2 · 即时落库：与上方内容物理分隔，避免用户以为这些改动也要点保存。
              注意 CodebasePanel 直接调后端即时落库，不参与 dirty / 「保存修改」。 */}
          <section aria-labelledby="req-edit-instant-group" className="space-y-3 border-t border-border pt-4">
            <GroupHeading
              id="req-edit-instant-group"
              title="即时生效的设置"
              badge={<Badge tone="info">无需点保存</Badge>}
              hint="以下改动直接写回服务端，不参与上方内容的 dirty 判断"
            />
            <div ref={codebaseSectionRef}>
              <CodebasePanel
                key={`${requirement.id}:${initialCodebasesExpanded ? "expanded" : "collapsed"}`}
                requirementId={requirement.id}
                users={users || []}
                defaultCollapsed={!initialCodebasesExpanded}
                onChanged={() => onCodebasesChanged?.(requirement.id)}
                onCodebasesChange={(items) => onCodebasesChange?.(requirement.id, items)}
              />
              <Hint className="mt-2">
                代码库的绑定 / 解绑 / 修改即时生效，不随下方「保存修改」提交；变更会使该需求已执行的阶段标记为需重跑。
              </Hint>
            </div>
          </section>
        </div>
      )}
    </Modal>
  );
}

/** 原生 select 与 Input 共用同一视觉契约：8px 圆角、语义 token、统一焦点环。 */
const SELECT_CLASS = "h-9 w-full rounded-lg border border-input bg-card px-3 text-sm text-foreground outline-none focus:border-brand focus-visible:ring-2 focus-visible:ring-ring transition-colors duration-150";

/** 分组标题：把一个长弹窗切成「保存语义」不同的两块，配一枚徽标点明各自提交方式。 */
function GroupHeading({ id, title, badge, hint }: {
  id: string; title: string; badge?: ReactNode; hint?: string;
}) {
  return (
    <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
      <h3 id={id} className="text-[13px] font-medium text-foreground">{title}</h3>
      {badge}
      {hint && <span className="text-[11px] text-fg-3">{hint}</span>}
    </div>
  );
}

/** 字段容器：统一的 label / 说明 / 右侧操作区，字号 12·11、字重仅 400·500。 */
function Field({ label, htmlFor, hint, action, count, children }: {
  label: string; htmlFor?: string; hint?: string; action?: ReactNode; count?: number; children: ReactNode;
}) {
  const heading = "text-[12px] font-medium text-foreground";
  return (
    <div>
      <div className="mb-1.5 flex flex-wrap items-center justify-between gap-x-3 gap-y-1.5">
        <div className="flex flex-wrap items-center gap-x-1.5 gap-y-1">
          {htmlFor
            ? <label htmlFor={htmlFor} className={heading}>{label}</label>
            : <span className={heading}>{label}</span>}
          {typeof count === "number" && (
            <Badge tone="neutral" className="tabular-nums">{count}</Badge>
          )}
        </div>
        {action && <div className="flex shrink-0 items-center gap-1.5">{action}</div>}
      </div>
      {hint && <Hint className="mb-1.5">{hint}</Hint>}
      {children}
    </div>
  );
}
