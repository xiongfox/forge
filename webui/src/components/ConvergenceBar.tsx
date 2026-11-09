import { Sparkles } from "lucide-react";
import { cn } from "../lib/utils";

// 反思闭环收敛进度条（F6）：展示本轮是第几次产出（iteration），并用历史每轮 unmet 条数
// 画一条收敛曲线（SVG sparkline）。unmet 单调下降 = 收敛中；两轮不降 = 触发「多轮未收敛」。
export function ConvergenceBar({
  iteration,
  history,
  stalled,
}: {
  iteration: number;
  history: { iteration?: number; unmet?: number; overall?: string; at?: string }[];
  stalled: boolean;
}) {
  // 取每轮 unmet（历史可能缺字段，兜底为 0）；至少画一个点
  const points = (history.length ? history : [{ iteration: 0, unmet: 0 }])
    .map((h) => Math.max(0, Number(h.unmet ?? 0)))
    .filter((_, i) => i === 0 || true); // 保留全部点
  const maxUnmet = Math.max(1, ...points);
  const w = 120;
  const h = 32;
  const stepX = points.length > 1 ? w / (points.length - 1) : 0;
  const coords = points.map((v, i) => ({
    x: points.length > 1 ? i * stepX : w / 2,
    y: h - 3 - (v / maxUnmet) * (h - 8),
    v,
  }));
  const path = coords.map((c, i) => `${i === 0 ? "M" : "L"}${c.x.toFixed(1)},${c.y.toFixed(1)}`).join(" ");
  const last = coords[coords.length - 1];
  // 整体趋势：首轮→末轮 unmet 变化
  const firstUnmet = points[0] ?? 0;
  const lastUnmet = last?.v ?? 0;
  const trendDown = lastUnmet < firstUnmet;
  const lastAt = history[history.length - 1]?.at;

  return (
    <div className="rounded-lg border border-border bg-muted/40 px-3 py-2 flex items-center gap-3">
      <div className="flex flex-col">
        <span className="text-[11px] font-bold text-foreground/80 flex items-center gap-1">
          <Sparkles className="h-3 w-3 text-brand" />
          收敛进度
        </span>
        <span className="text-[11px] text-muted-foreground">
          {iteration > 0 ? `第 ${iteration} 轮改进` : "首轮产出"}
        </span>
      </div>
      {/* SVG 收敛曲线：纵轴 = 该轮未达标条数，越低越好 */}
      <svg width={w} height={h} className="shrink-0" role="img" aria-label="收敛曲线">
        <line x1={0} y1={h - 3} x2={w} y2={h - 3} stroke="rgb(203 213 225)" strokeWidth={1} />
        <path d={path} fill="none" stroke={stalled ? "rgb(225 29 72)" : trendDown ? "rgb(16 185 129)" : "rgb(245 158 11)"} strokeWidth={1.6} />
        {coords.map((c, i) => (
          <circle key={i} cx={c.x} cy={c.y} r={1.8} fill={stalled ? "rgb(225 29 72)" : trendDown ? "rgb(16 185 129)" : "rgb(245 158 11)"} />
        ))}
        {last && (
          <text x={last.x} y={Math.max(10, last.y - 4)} fontSize={9} textAnchor="end" fill="rgb(100 116 139)">
            {last.v}
          </text>
        )}
      </svg>
      <div className="flex flex-col text-[11px]">
        <span className={cn("font-semibold", stalled ? "text-rose-600" : trendDown ? "text-emerald-600" : "text-amber-600")}>
          {stalled ? "多轮未收敛" : trendDown ? `已收敛（未达标 ${firstUnmet}→${lastUnmet}）` : `未达标 ${lastUnmet} 项`}
        </span>
        {lastAt && <span className="text-muted-foreground">末轮 {new Date(lastAt).toLocaleString("zh-CN")}</span>}
      </div>
    </div>
  );
}
