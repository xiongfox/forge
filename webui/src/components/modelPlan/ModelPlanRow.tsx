import type { ReactNode } from "react";

/**
 * 展开后的单行配置容器（执行 / 验收各一行）。
 *
 * 只负责「一行的壳」：标签、图标、色调、行尾提示；具体的 select 与联动逻辑
 * 仍留在 StageCard，避免把一个 200 行的领域组件拆成跨文件跳转的状态机。
 */
export interface ModelPlanRowProps {
  label: string;
  icon: ReactNode;
  tone: "exec" | "review";
  /** 行尾信息（来源 / 独立性 / 复位入口等） */
  trailing?: ReactNode;
  children: ReactNode;
}

export function ModelPlanRow({ label, icon, tone, trailing, children }: ModelPlanRowProps) {
  const palette = tone === "exec"
    ? "bg-info-soft/40 border-info-line/20"
    : "bg-emerald-500/[0.06] border-emerald-500/20";
  const labelCls = tone === "exec"
    ? "text-info-text"
    : "text-emerald-700 dark:text-emerald-400";
  return (
    <div className={`flex flex-wrap items-center gap-1.5 rounded-lg border px-2 py-1 text-[11px] text-fg-2 ${palette}`}>
      <span className={`shrink-0 ${labelCls}`} aria-hidden="true">{icon}</span>
      <span className={`shrink-0 text-[10px] font-bold tracking-wide ${labelCls}`}>{label}</span>
      {children}
      {trailing && <div className="ml-auto flex flex-wrap items-center gap-1">{trailing}</div>}
    </div>
  );
}
