// 效果度量（机制有效性）与运行明细的 API 域。
// 后端口径见 forge/effect_metrics.py：分母 0 → null（不是 0）、样本 < 5 标 low_sample、
// 「基线以来」对基线后启动的运行重算（不做累计快照相减）。仅供归因，不进考核。

import { jget, jreq } from "./http";

/** 单个指标的三件套（与后端 _metric 同形，只取前端要用的字段）。 */
export interface EffectMetric {
  name: string;
  label: string;
  definition: string;
  numerator: number;
  denominator: number;
  value: number | null;
  low_sample?: boolean;
}

export interface EffectMetricsReport {
  generated_at: string;
  scope?: Record<string, unknown>;
  metrics: Record<string, EffectMetric>;
  notes?: string[];
  comparison?: {
    available: boolean;
    reason?: string;
    baseline_at?: string;
    window_immature?: boolean;
    notes?: string[];
    cumulative_at_baseline?: Record<string, EffectMetric>;
    cumulative_now?: Record<string, EffectMetric>;
    since_baseline?: Record<string, EffectMetric>;
  };
}

export const metricsApi = {
  /** 机制效果度量（仅 admin）：一次通过率 / 拦截命中率 / 返工积压 / 契约核实。 */
  getEffectMetrics: () =>
    jget("/api/effect-metrics").then((d) => d as EffectMetricsReport),
  /** 打基线（仅 admin）：把当前累计快照记为基线，之后看 comparison.since_baseline。 */
  setEffectMetricsBaseline: () =>
    jreq("POST", "/api/effect-metrics/baseline").then(
      (d) => d as { success?: boolean; baseline?: unknown },
    ),
};
