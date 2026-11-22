import { describe, it, expect } from "vitest";
import {
  deriveStageState, countConfirmed, stageProgress, isStageDone,
  stageStateTooltip, deriveRequirementExec,
  type StageStateInput,
} from "./stageState.ts";
import { fmtDate } from "./utils.ts";

function mk(over: Partial<StageStateInput> = {}): StageStateInput {
  return { id: "research", status: "pending", runnable: true, gate_missing: [], ...over };
}

describe("deriveStageState · 8 态互斥", () => {
  it("默认待运行", () => {
    const st = deriveStageState(mk());
    expect(st.key).toBe("pending_run");
    expect(st.label).toBe("待运行");
    expect(st.tone).toBe("neutral");
    expect(st.isDone).toBe(false);
  });

  it("八态各自命中且文案 / 色档唯一", () => {
    const cases: Array<[StageStateInput, ReturnType<typeof deriveStageState>["key"], string]> = [
      [mk({ status: "pending" }), "pending_run", "待运行"],
      [mk({ status: "confirmed" }), "confirmed", "已确认"],
      [mk({ status: "draft" }), "pending_confirm", "草稿待确认"],
      [mk({ status: "rejected" }), "rejected", "已驳回"],
      [mk({ status: "confirmed", stale: true }), "stale", "需重跑"],
      [mk({ status: "pending", runnable: false, gate_missing: ["design"] }), "blocked_upstream", "待上游"],
      [mk({ status: "pending" }), "running", "运行中"],
      [mk({ status: "pending" }), "disabled", "已停用"],
    ];
    // 运行中 / 已停用由上下文给出，单独覆盖
    const ctxs: Array<Parameters<typeof deriveStageState>[1]> = [
      {}, {}, {}, {}, {}, {},
      { runningStageId: "research" },
      { disabled: true },
    ];
    cases.forEach(([input, key, label], i) => {
      const st = deriveStageState(input, ctxs[i]);
      expect(st.key).toBe(key);
      expect(st.label).toBe(label);
      expect(st.shortLabel.length).toBeGreaterThan(0);
      expect(st.badgeCls.length).toBeGreaterThan(0);
      expect(st.nodeCls.length).toBeGreaterThan(0);
    });
  });

  it("色档只用五档，且只有已确认算完成 / 画绿线", () => {
    const all = [
      deriveStageState(mk()),
      deriveStageState(mk({ status: "draft" })),
      deriveStageState(mk({ status: "confirmed" })),
      deriveStageState(mk({ status: "rejected" })),
      deriveStageState(mk({ status: "confirmed", stale: true })),
      deriveStageState(mk({ runnable: false })),
      deriveStageState(mk(), { runningStageId: "research" }),
      deriveStageState(mk(), { disabled: true }),
    ];
    expect(new Set(all.map((s) => s.tone))).toEqual(new Set(["neutral", "blue", "green", "amber", "red"]));
    expect(all.filter((s) => s.isDone).map((s) => s.key)).toEqual(["confirmed"]);
    expect(all.filter((s) => s.lineDone).map((s) => s.key)).toEqual(["confirmed"]);
    expect(all.filter((s) => s.countsAsConfirmed).map((s) => s.key)).toEqual(["confirmed"]);
  });

  it("优先级命中即停：停用 > 需重跑 > 已驳回 > 运行中 > 待确认 > 待上游", () => {
    const full = mk({ status: "rejected", stale: true, runnable: false, gate_missing: ["design"] });
    expect(deriveStageState(full, { disabled: true, runningStageId: "research" }).key).toBe("disabled");
    expect(deriveStageState(full, { runningStageId: "research" }).key).toBe("stale");
    expect(deriveStageState({ ...full, stale: false }, { runningStageId: "research" }).key).toBe("rejected");
    expect(deriveStageState(mk({ status: "draft" }), { runningStageId: "research" }).key).toBe("running");
    expect(deriveStageState(mk({ status: "draft", runnable: false })).key).toBe("pending_confirm");
    expect(deriveStageState(mk({ status: "pending", runnable: false })).key).toBe("blocked_upstream");
    // running 只作用于指定阶段，别的系统 / 别的阶段不受影响
    expect(deriveStageState(mk({ id: "plan" }), { runningStageId: "research" }).key).toBe("pending_run");
  });

  it("待上游以 runnable=false 为准：gate_missing 为空也算（如 review 范围未确认）", () => {
    expect(deriveStageState(mk({ status: "pending", runnable: false, gate_missing: [] })).key)
      .toBe("blocked_upstream");
  });
});

describe("阶段级 / 系统级聚合", () => {
  const stages = [
    mk({ id: "research", status: "confirmed" }),
    mk({ id: "plan", status: "confirmed", stale: true }),
    mk({ id: "design", status: "draft" }),
    mk({ id: "build", status: "rejected" }),
    mk({ id: "review", status: "pending" }),
  ];

  it("n/total 的分子只数已确认，分母仍是生效管道长度", () => {
    expect(countConfirmed(stages)).toBe(1);
    expect(stageProgress(stages)).toEqual({ confirmed: 1, total: 5, pct: 20 });
  });

  it("stale / 驳回 / 待确认都不是完成态", () => {
    expect(stages.map(isStageDone)).toEqual([true, false, false, false, false]);
    expect(stageProgress([])).toEqual({ confirmed: 0, total: 0, pct: 0 });
  });

  it("运行中不计入完成，但也不改写其它阶段的计数", () => {
    const ctx = { runningStageId: "review" };
    expect(countConfirmed(stages, ctx)).toBe(1);
    expect(deriveStageState(stages[4], ctx).key).toBe("running");
  });
});

describe("修饰信息层", () => {
  it("tooltip 只补原因，不改写主状态名", () => {
    expect(stageStateTooltip(mk({ status: "confirmed", stale: true, stale_reason: "设计已变更。请重跑" })))
      .toContain("需重跑 · 设计已变更");
    expect(stageStateTooltip(mk({ runnable: false, gate_missing: ["design", "plan"] })))
      .toContain("待上游 · 需先确认上游：design、plan");
    // 后端 confirmed_at 是 ISO 8601（含微秒），tooltip 必须与可见正文一样经 fmtDate 格式化
    const iso = "2026-11-12T18:00:00.123456";
    const tooltip = stageStateTooltip(mk({ status: "confirmed", confirmed_at: iso }));
    expect(tooltip).toBe(`已确认 · 确认于 ${fmtDate(iso)}`);
    expect(tooltip).not.toContain("T18:00:00.123456");
    expect(stageStateTooltip(mk())).toBe("待运行");
  });
});

describe("deriveRequirementExec · 需求级四态", () => {
  const base = { total: 6, confirmed: 0 };
  it("异常优先于完成", () => {
    expect(deriveRequirementExec({ ...base, confirmed: 6, stale_count: 1 }).label).toBe("需重跑");
    expect(deriveRequirementExec({ ...base, confirmed: 6, last_status: "rejected" }).label).toBe("已驳回");
  });
  it("完成 / 进行中 / 未开始", () => {
    expect(deriveRequirementExec({ ...base, confirmed: 6 }).key).toBe("done");
    expect(deriveRequirementExec({ ...base, confirmed: 2 }).key).toBe("doing");
    expect(deriveRequirementExec({ ...base, in_progress: true }).key).toBe("doing");
    expect(deriveRequirementExec(base).key).toBe("todo");
  });
});
