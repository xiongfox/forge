import { useEffect, useRef, useState } from "react";
import { Link2, FolderOpen } from "lucide-react";
import { Button } from "./ui";
import { cn } from "../lib/utils";
import { getCaretCoordinates } from "../lib/caret";
import { detectKind, defaultName, type CitationKind } from "../lib/citations";

export interface CitationSel {
  start: number;
  end: number;
  text: string;
}

export interface CitationApplyData {
  kind: CitationKind;
  address: string;
  name: string;
  description?: string;
}

// 编辑器内选中文字后浮出的「引用」入口（tips 形式）：
// 选区非空时在选区末尾显示一个小按钮；点击展开一个轻量表单，填写「引用地址（本地路径或外部链接）」，
// 确认后由父级把 [选中文字](ref:<id>) 插入正文并建立引用关系。
export function CitationTooltip({
  textareaRef,
  onApply,
}: {
  textareaRef: React.RefObject<HTMLTextAreaElement>;
  onApply: (sel: CitationSel, data: CitationApplyData) => void;
}) {
  const [pos, setPos] = useState<{ x: number; y: number } | null>(null);
  const [sel, setSel] = useState<CitationSel | null>(null);
  const [open, setOpen] = useState(false);
  const [address, setAddress] = useState("");
  const [kind, setKind] = useState<CitationKind>("url");
  const [name, setName] = useState("");
  const [desc, setDesc] = useState("");
  const [err, setErr] = useState("");
  const popRef = useRef<HTMLDivElement>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);

  // 本地文件选择：浏览器安全限制无法取得文件的「完整本地路径」，仅能拿到文件名；
  // 故选中后把文件名填入地址，用户再按需补全为完整路径（/Users/x/y.md 或 ./docs/y.md）。
  const onPickFile = (e: React.ChangeEvent<HTMLInputElement>) => {
    const f = e.target.files?.[0];
    if (f) {
      setKind("file");
      setAddress(f.name);
    }
    if (e.target) e.target.value = "";
  };

  // 选区变化时重新定位「引用」按钮（弹窗打开期间不重定位）
  useEffect(() => {
    const ta = textareaRef.current;
    if (!ta) return;
    const update = () => {
      if (open) return;
      const s = ta.selectionStart;
      const e = ta.selectionEnd;
      const text = ta.value.slice(s, e);
      if (s !== e && text.trim().length > 0) {
        const c = getCaretCoordinates(ta, e);
        const rect = ta.getBoundingClientRect();
        setSel({ start: s, end: e, text });
        setPos({ x: rect.left + c.left - ta.scrollLeft, y: rect.top + c.top - ta.scrollTop });
      } else {
        setPos(null);
        setSel(null);
      }
    };
    ta.addEventListener("mouseup", update);
    ta.addEventListener("keyup", update);
    ta.addEventListener("select", update);
    return () => {
      ta.removeEventListener("mouseup", update);
      ta.removeEventListener("keyup", update);
      ta.removeEventListener("select", update);
    };
  }, [textareaRef, open]);

  // 点击弹窗外区域关闭（点在 textarea 上重新选区时不关闭）
  useEffect(() => {
    if (!open) return;
    const onDoc = (ev: MouseEvent) => {
      const t = ev.target as Node;
      if (popRef.current && popRef.current.contains(t)) return;
      if (textareaRef.current && textareaRef.current.contains(t)) return;
      setOpen(false);
      setPos(null);
      setSel(null);
    };
    document.addEventListener("mousedown", onDoc);
    return () => document.removeEventListener("mousedown", onDoc);
  }, [open, textareaRef]);

  const openPopover = () => {
    if (!sel) return;
    setAddress("");
    setKind("url");
    setName("");
    setDesc("");
    setErr("");
    setOpen(true);
  };

  const confirm = () => {
    if (!sel) return;
    const addr = address.trim();
    if (!addr) {
      setErr("请填写引用地址（本地路径或外部链接）");
      return;
    }
    const k = kind;
    const nm = name.trim() || defaultName(addr, k);
    onApply(sel, { kind: k, address: addr, name: nm, description: desc.trim() || undefined });
    setOpen(false);
    setPos(null);
    setSel(null);
  };

  if (!pos && !open) return null;

  return (
    <>
      {pos && !open && (
        <button
          type="button"
          onMouseDown={(e) => e.preventDefault()}
          onClick={openPopover}
          style={{ position: "fixed", left: pos.x, top: pos.y - 32, zIndex: 60 }}
          className="flex items-center gap-1 rounded-md bg-brand px-2 py-1 text-[11px] font-medium text-brand-foreground shadow-lg hover:opacity-90"
          title="为选中文字添加引用"
        >
          <Link2 className="h-3 w-3" /> 引用
        </button>
      )}

      {open && pos && (
        <div
          ref={popRef}
          style={{
            position: "fixed",
            left: Math.max(8, Math.min(pos.x, window.innerWidth - 320)),
            top: pos.y + 6,
            zIndex: 70,
            width: 300,
          }}
          className="rounded-lg border border-border bg-card p-3 shadow-xl"
          onMouseDown={(e) => e.stopPropagation()}
        >
          <div className="mb-2 text-[12px] font-semibold text-foreground">添加引用</div>
          <div className="mb-2 flex items-center gap-1 text-[11px] text-muted-foreground">
            选中：
            <span className="truncate font-medium text-foreground">“{sel?.text}”</span>
          </div>
          <div className="mb-2 flex gap-1">
            <KindBtn active={kind === "url"} onClick={() => setKind("url")}>
              外部链接
            </KindBtn>
            <KindBtn active={kind === "file"} onClick={() => setKind("file")}>
              本地文件
            </KindBtn>
          </div>
          <div className="mb-2 flex items-center gap-1">
            <input
              value={address}
              onChange={(e) => {
                const v = e.target.value;
                setAddress(v);
                setKind(detectKind(v));
              }}
              placeholder={kind === "url" ? "https://example.com/doc" : "/path/to/local/file.md"}
              className="min-w-0 flex-1 rounded border border-border bg-background px-2 py-1 text-[12px] text-foreground outline-none focus:border-brand"
              autoFocus
            />
            <input
              ref={fileInputRef}
              type="file"
              accept=".md,.markdown,.txt,.csv,.json,.docx,.pdf,.xlsx,.xls,.png,.jpg,.jpeg,.html,.htm"
              className="hidden"
              onChange={onPickFile}
            />
            <Button
              size="sm"
              variant="outline"
              onClick={() => fileInputRef.current?.click()}
              title="从本机选择文件，自动填入文件名（完整路径请手动补全）"
            >
              <FolderOpen className="h-3.5 w-3.5" /> 选择文件
            </Button>
          </div>
          {kind === "file" && (
            <p className="mb-2 -mt-1 text-[11px] text-muted-foreground/80">
              浏览器安全限制无法读取完整本地路径；已填入文件名，请按需补全为完整路径（如 /Users/用户名/文档/x.md 或 ./docs/x.md）。
            </p>
          )}
          <input
            value={name}
            onChange={(e) => setName(e.target.value)}
            placeholder="引用名称（可选，默认取地址）"
            className="mb-2 w-full rounded border border-border bg-background px-2 py-1 text-[12px] text-foreground outline-none focus:border-brand"
          />
          <input
            value={desc}
            onChange={(e) => setDesc(e.target.value)}
            placeholder="补充说明（可选）"
            className="mb-2 w-full rounded border border-border bg-background px-2 py-1 text-[12px] text-foreground outline-none focus:border-brand"
          />
          {err && <div className="mb-2 text-[11px] text-bad">{err}</div>}
          <div className="flex items-center gap-2">
            <Button size="sm" variant="primary" onClick={confirm}>
              确认引用
            </Button>
            <Button size="sm" variant="ghost" onClick={() => { setOpen(false); setPos(null); setSel(null); }}>
              取消
            </Button>
          </div>
        </div>
      )}
    </>
  );
}

function KindBtn({
  active, onClick, children,
}: { active: boolean; onClick: () => void; children: React.ReactNode }) {
  return (
    <button
      type="button"
      onClick={onClick}
      className={cn(
        "flex-1 rounded border px-2 py-1 text-[11px] font-medium",
        active ? "border-brand bg-brand/10 text-brand" : "border-border text-muted-foreground hover:border-foreground/30",
      )}
    >
      {children}
    </button>
  );
}
