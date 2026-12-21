// 门禁有效性卡（仅管理员可见）：把后端已完成的效果度量接到产品内。
//
// 背景（2026-12-01 产品拍板）：优先级围绕「采纳断点 / 门禁有效性」，验证口径是
// POST /api/effect-metrics/baseline 打基线后看 comparison.since_baseline——
// **不许拿历史累计冒充效果**（累计 gate_hit 是上线以来的总和，不是改动带来的变化）。
// 本卡如实呈现三件事：① 未打基线时明确说「无法证明效果」并给一键打基线；
// ② 基线未满 30 分钟标 window_immature（观察窗未闭合，不作结论）；
// ③ 样本 < 5 标 low_sample（三条运行的 66% 不是结论）。
//
// 设计（对齐全站 token）：语义色只用 warn/ok/bad/brand；「计数 0 不用警示色」；
// 分母 0（value=null）显示「—」而不是 0%。

import { useCallback, useEffect, useState } from "react";
import { Activity, Loader2, RefreshCw, Flag } from "lucide-react";
import { Badge, Button, Card } from "./ui";
import { api, type EffectMetric, type EffectMetricsReport } from "../lib/api";

function fmtPct(m: EffectMetric | undefined): string {
  if (!m || m.value === null || m.value === undefined) return "—"; // 分母 0：如实「无样本」
  return `${Math.round(m.value * 100)}%`;
}

function MetricRow({ m, extra }: { m: EffectMetric | undefined; extra?: string }) {
  if (!m) return null;
  return (
    <div className="flex items-baseline gap-2">
      <span className="w-24 shrink-0 text-[11px] text-fg-3">{m.label}</span>
      <span className="text-[18px] font-medium tabular-nums text-foreground">{fmtPct(m)}</span>
      <span className="text-[11px] text-fg-3">
        {`${m.numerator}/${m.denominator}${extra ? ` · ${extra}` : ""}`}
      </span>
      {m.low_sample && <Badge tone="neutral">样本不足</Badge>}
    </div>
  );
}

export function GateMetricsCard() {
  const [report, setReport] = useState<EffectMetricsReport | null>(null);
  const [loading, setLoading] = useState(true);
  const [settingBaseline, setSettingBaseline] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      setReport(await api.getEffectMetrics());
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { void load(); }, [load]);

  const setBaseline = useCallback(async () => {
    setSettingBaseline(true);
    try {
      await api.setEffectMetricsBaseline();
      await load();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setSettingBaseline(false);
    }
  }, [load]);

  const cmp = report?.comparison;
  const since = cmp?.since_baseline ?? {};
  const mIntercept = report?.metrics?.gate_intercept;
  const mHit = report?.metrics?.gate_hit;
  const mFirstPass = report?.metrics?.stage_first_pass;

  return (
    <Card role="region" aria-labelledby="wb-gate-metrics-title">
      <div className="flex items-center gap-2 border-b border-border px-3.5 py-2.5">
        <Activity className="h-3.5 w-3.5 text-brand" aria-hidden="true" />
        <h3 id="wb-gate-metrics-title" className="text-[13px] font-medium text-foreground">门禁有效性</h3>
        {cmp?.window_immature && <Badge tone="warn">观察窗未闭合</Badge>}
        <Button size="sm" variant="ghost" className="ml-auto" onClick={() => void load()}
          title="重新拉取效果度量" disabled={loading}>
          {loading ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <RefreshCw className="h-3.5 w-3.5" />}
        </Button>
      </div>
      <div className="space-y-2 px-3.5 py-3">
        {error && (
          <p className="text-[12px] text-bad">{`效果度量读取失败：${error}`}</p>
        )}
        {mFirstPass && <MetricRow m={mFirstPass} />}
        {mIntercept && <MetricRow m={mIntercept} />}
        {mHit && <MetricRow m={mHit} extra="全期累计" />}
        {/* 基线对比：only since_baseline 能说明「改动有没有用」 */}
        <div className="mt-1 border-t border-border pt-2">
          {cmp && !cmp.available && (
            <div className="flex items-center gap-2">
              <p className="min-w-0 flex-1 text-[11px] leading-5 text-fg-3">
                尚未设置基线：当前只有历史累计值，无法证明任何改动的效果。
              </p>
              <Button size="sm" variant="outline" disabled={settingBaseline}
                onClick={() => void setBaseline()}
                title="把当前累计指标记为基线；之后的拦截→重跑闭环效果按基线后窗口计算">
                {settingBaseline ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Flag className="h-3.5 w-3.5" />}
                打基线
              </Button>
            </div>
          )}
          {cmp?.available && (
            <div className="space-y-1.5">
              <p className="text-[11px] text-fg-3">
                基线以来（{cmp.baseline_at?.slice(0, 16).replace("T", " ") || "—"} 起，重算非快照相减）：
              </p>
              <MetricRow m={since.gate_intercept} extra="拦截率" />
              <MetricRow m={since.gate_hit} extra="拦截命中率" />
              {cmp.window_immature && (
                <p className="text-[11px] leading-5 text-warn-line">
                  基线设置未满 30 分钟：观察窗尚未闭合，since_baseline 数字偏低，此时不作结论。
                </p>
              )}
            </div>
          )}
        </div>
        <p className="text-[11px] leading-5 text-fg-3">
          指标仅供归因与调参，不进考核；拦截率调严阈值即可刷高，别当 KPI。
        </p>
      </div>
    </Card>
  );
}
