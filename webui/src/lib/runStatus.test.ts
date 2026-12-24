// 运行结果展示口径（失败信息落地的前端唯一入口）。
//
// 锁住三件事：
// 1. 只认后端归一化的 result——前端不自行组合 status/outcome；
// 2. 失败 / 中断 / 被拦截 → 有留痕；成功 / 运行中 → 不打扰；
// 3. 归因文案（failure_reason → 中文）与次数、耗时都如实呈现，不猜不填。
import { describe, it, expect } from "vitest";
import { runNotice, fmtDuration, failureReasonLabel } from "./runStatus";
import type { RunSummary } from "./api";

function mkRun(over: Partial<RunSummary> = {}): RunSummary {
  return {
    result: "failed",
    attempts: 1,
    // 耗时由后端 summarize_run 算出（前端不自己算，避免两套口径）
    duration_ms: 134_000,
    started_at: "2026-11-18T12:00:00",
    finished_at: "2026-11-18T12:02:14",
    ...over,
  };
}

describe("runStatus · 运行留痕", () => {
  it("失败：给出中文归因 + 次数 + 耗时", () => {
    const n = runNotice(mkRun({ failure_reason: "timeout" }));
    expect(n).not.toBeNull();
    expect(n!.tone).toBe("bad");
    expect(n!.label).toBe("运行失败");
    expect(n!.title).toBe("运行失败：执行超时");
    expect(n!.detail).toContain("第 1 次尝试");
    expect(n!.detail).toContain("耗时 2m14s");
  });

  it("成功 / 运行中 / 未知状态：不留痕（不打扰）", () => {
    expect(runNotice(mkRun({ result: "success" }))).toBeNull();
    expect(runNotice(mkRun({ result: "running" }))).toBeNull();
    expect(runNotice(mkRun({ result: "unknown" }))).toBeNull();
    expect(runNotice(null)).toBeNull();
    expect(runNotice(undefined)).toBeNull();
  });

  it("中断：琥珀色告警，且不把原因写成 failure_reason", () => {
    const n = runNotice(mkRun({ result: "interrupted", reason_detail: "进程重启：运行任务已随进程结束" }));
    expect(n!.tone).toBe("warn");
    expect(n!.label).toBe("已中断");
    expect(n!.title).toBe("运行已中断");
    expect(n!.detail).toContain("进程重启");
  });

  it("被拦截 / 已取消 / 降级 / 部分完成：各自有独立文案", () => {
    expect(runNotice(mkRun({ result: "blocked" }))!.title).toBe("运行被拦截");
    expect(runNotice(mkRun({ result: "cancelled" }))!.title).toBe("运行已取消");
    expect(runNotice(mkRun({ result: "degraded" }))!.title).toBe("运行降级完成");
    expect(runNotice(mkRun({ result: "partial" }))!.title).toBe("运行部分完成");
  });

  it("构建副本待处理：拦截标题说清原因，并带可定位到副本面板的入口标记", () => {
    const n = runNotice(mkRun({
      result: "blocked",
      blocked_type: "build_sandbox_pending",
      reason_detail: "⛔ 构建副本待处理：上次构建的隔离副本中还有未合入的改动（支付系统）",
    }));
    expect(n!.title).toBe("运行被拦截：构建副本待处理");
    expect(n!.kind).toBe("build_sandbox");
    expect(n!.detail).toContain("构建副本待处理");
    // 其它拦截类型不受影响：仍走通用标题、不带构建副本入口
    const other = runNotice(mkRun({ result: "blocked", blocked_type: "binding_untrusted" }));
    expect(other!.title).toBe("运行被拦截");
    expect(other!.kind).toBeUndefined();
  });

  it("多次尝试：短文案带出次数（窄栏用）", () => {
    const n = runNotice(mkRun({ attempts: 3, failure_reason: "timeout" }));
    expect(n!.short).toBe("运行失败 · 第 3 次");
  });

  it("未知归因码原样透出（不吞、不猜）", () => {
    expect(failureReasonLabel("weird_code")).toBe("weird_code");
    expect(failureReasonLabel(null)).toBe("");
    expect(runNotice(mkRun({ failure_reason: "weird_code" }))!.title).toBe("运行失败：weird_code");
  });

  it("reason_detail 与归因码相同时不重复展示（不出现「… · upstream_error」）", () => {
    const n = runNotice(mkRun({ failure_reason: "upstream_error", reason_detail: "upstream_error" }));
    expect(n!.detail).not.toContain("upstream_error");
    expect(n!.detail).toContain("第 1 次尝试");
  });

  it("错误正文过长时截断展示，全文留在 tooltip", () => {
    const long = "x".repeat(400);
    const n = runNotice(mkRun({ failure_reason: "timeout", reason_detail: long }));
    expect(n!.detail.length).toBeLessThan(200);
    expect(n!.detail.endsWith("…")).toBe(true);
    expect(n!.tooltip).toContain(long);
  });

  it("成功但有产出冲突：必须留痕（否则就是静默失败）", () => {
    const n = runNotice(mkRun({ result: "success", result_conflicts: 2 }));
    expect(n).not.toBeNull();
    expect(n!.tone).toBe("warn");
    expect(n!.kind).toBe("conflict");
    expect(n!.label).toBe("产出待决");
    // 数字如实：说「有 2 条」而不是含糊的「有产出冲突」
    expect(n!.detail).toContain("2 条");
    expect(n!.detail).toContain("历史版本");
  });

  it("成功且无冲突：不打扰（保持原口径）", () => {
    expect(runNotice(mkRun({ result: "success", result_conflicts: 0 }))).toBeNull();
    // 老记录没有这个字段，按 0 处理
    expect(runNotice(mkRun({ result: "success" }))).toBeNull();
  });

  it("失败且同时有冲突：两条事实都要说，不吞冲突计数", () => {
    const n = runNotice(mkRun({ result: "failed", failure_reason: "timeout", result_conflicts: 3 }));
    expect(n!.tone).toBe("bad");
    expect(n!.title).toContain("执行超时");
    expect(n!.detail).toContain("3 条产出未生效");
  });

  it("耗时格式化：缺值给空串，不编造 0", () => {
    expect(fmtDuration(820)).toBe("820ms");
    expect(fmtDuration(12400)).toBe("12.4s");
    expect(fmtDuration(134000)).toBe("2m14s");
    expect(fmtDuration(null)).toBe("");
    expect(fmtDuration(undefined)).toBe("");
  });
});
