import React, { useState, useCallback, type ReactNode } from "react";
import { cn } from "../lib/utils";
import { X } from "lucide-react";

// ---------- Button ----------
type BtnVariant = "primary" | "outline" | "ghost" | "destructive" | "ok";
type BtnSize = "sm" | "md" | "icon";

const BTN_VARIANT: Record<BtnVariant, string> = {
  primary: "bg-brand text-brand-foreground hover:opacity-90 shadow-sm",
  outline: "border border-border bg-card hover:bg-muted text-foreground",
  ghost: "hover:bg-muted text-muted-foreground",
  destructive: "bg-bad text-white hover:opacity-90 shadow-sm",
  ok: "bg-ok text-white hover:opacity-90 shadow-sm",
};
const BTN_SIZE: Record<BtnSize, string> = {
  sm: "h-8 px-3 text-xs",
  md: "h-9 px-4 text-sm",
  icon: "h-8 w-8 p-0",
};

export function Button({
  variant = "outline", size = "md", className, disabled, children, ...rest
}: {
  variant?: BtnVariant; size?: BtnSize; className?: string; disabled?: boolean;
  children: ReactNode;
} & React.ButtonHTMLAttributes<HTMLButtonElement>) {
  return (
    <button
      className={cn(
        "inline-flex items-center justify-center gap-1.5 rounded-lg font-semibold transition-all disabled:opacity-45 disabled:cursor-not-allowed active:scale-[.98]",
        BTN_VARIANT[variant], BTN_SIZE[size], className
      )}
      disabled={disabled} {...rest}
    >
      {children}
    </button>
  );
}

// ---------- Card ----------
export function Card({ className, children }: { className?: string; children: ReactNode }) {
  return <div className={cn("rounded-xl border border-border bg-card shadow-sm", className)}>{children}</div>;
}
export function CardHeader({ className, children }: { className?: string; children: ReactNode }) {
  return <div className={cn("px-4 py-3 border-b border-border", className)}>{children}</div>;
}
export function CardBody({ className, children }: { className?: string; children: ReactNode }) {
  return <div className={cn("p-4", className)}>{children}</div>;
}

// ---------- Badge ----------
export function Badge({ className, children }: { className?: string; children: ReactNode }) {
  return (
    <span className={cn("inline-flex items-center rounded-full px-2 py-0.5 text-[11px] font-semibold", className)}>
      {children}
    </span>
  );
}

// ---------- Input / Textarea ----------
export function Input({ className, ...rest }: { className?: string } & React.InputHTMLAttributes<HTMLInputElement>) {
  return (
    <input
      className={cn(
        "h-9 w-full rounded-lg border border-input bg-card px-3 text-sm outline-none focus:border-brand focus:ring-2 focus:ring-brand/20 transition",
        className
      )}
      {...rest}
    />
  );
}
export function Textarea({ className, ...rest }: { className?: string } & React.TextareaHTMLAttributes<HTMLTextAreaElement>) {
  return (
    <textarea
      className={cn(
        "w-full rounded-lg border border-input bg-card px-3 py-2 text-sm outline-none focus:border-brand focus:ring-2 focus:ring-brand/20 transition resize-y",
        className
      )}
      {...rest}
    />
  );
}

// ---------- Spinner ----------
export function Spinner({ className }: { className?: string }) {
  return <span className={cn("inline-block h-4 w-4 animate-spin rounded-full border-2 border-brand border-t-transparent", className)} />;
}

// ---------- Modal ----------
export function Modal({
  open, onClose, title, description, children, footer, actions, width = "max-w-lg",
}: {
  open: boolean; onClose: () => void; title: string; description?: string;
  children: ReactNode; footer?: ReactNode;
  actions?: ReactNode;   // 头部右侧操作区（关闭按钮左侧），如「下载」按钮
  width?: string;
}) {
  if (!open) return null;
  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 backdrop-blur-sm p-4 animate-[fadeIn_.15s_ease]">
      <div className={cn("w-full rounded-2xl border border-border bg-card shadow-2xl flex flex-col max-h-[90vh]", width)}>
        <div className="flex items-start justify-between px-5 pt-4 pb-3 border-b border-border">
          <div>
            <h3 className="text-base font-bold text-foreground">{title}</h3>
            {description && <p className="text-xs text-muted-foreground mt-1">{description}</p>}
          </div>
          <div className="flex items-center gap-1 shrink-0">
            {actions}
            <button onClick={onClose} className="text-muted-foreground hover:text-foreground p-1 -mr-1">
              <X className="h-4 w-4" />
            </button>
          </div>
        </div>
        <div className="px-5 py-4 overflow-auto thin-scroll flex-1">{children}</div>
        {footer && <div className="px-5 py-3 border-t border-border flex justify-end gap-2">{footer}</div>}
      </div>
    </div>
  );
}

// ---------- Toast ----------
export function useToast() {
  const [toasts, setToasts] = useState<{ id: number; msg: string; type: "ok" | "err" | "info" }[]>([]);
  // push 必须引用稳定（useCallback 空依赖），否则依赖它的 useEffect/useCallback 会无限重建
  const push = useCallback((msg: string, type: "ok" | "err" | "info" = "info") => {
    const id = Date.now() + Math.random();
    setToasts((t) => [...t, { id, msg, type }]);
    setTimeout(() => setToasts((t) => t.filter((x) => x.id !== id)), 3000);
  }, []);
  const node = (
    <div className="fixed top-4 left-1/2 -translate-x-1/2 z-[100] flex flex-col gap-2">
      {toasts.map((t) => (
        <div
          key={t.id}
          className={cn(
            "px-4 py-2 rounded-lg shadow-lg text-sm font-medium text-white animate-[fadeIn_.2s_ease]",
            t.type === "err" ? "bg-bad" : t.type === "ok" ? "bg-ok" : "bg-slate-800"
          )}
        >
          {t.msg}
        </div>
      ))}
    </div>
  );
  return { push, node };
}
