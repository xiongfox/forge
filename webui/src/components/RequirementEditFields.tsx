import type { ReactNode } from "react";
import { Badge, Hint } from "./ui";

/** 原生 select 与 Input 共用同一视觉契约：8px 圆角、语义 token、统一焦点环。 */
export const SELECT_CLASS = "h-9 w-full rounded-lg border border-input bg-card px-3 text-sm text-foreground outline-none focus:border-brand focus-visible:ring-2 focus-visible:ring-ring transition-colors duration-150";

/** 分组标题：把一个分区内的字段切成有语义的组，配一枚徽标点明提交方式。 */
export function GroupHeading({ id, title, badge, hint }: {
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
export function Field({ label, htmlFor, hint, action, count, children }: {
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
