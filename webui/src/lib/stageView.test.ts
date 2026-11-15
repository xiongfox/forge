import { describe, it, expect } from "vitest";
import {
  pickCurrentStage,
  pickActiveStage,
  stageNeighbors,
  buildSystemStatuses,
  isScopeMismatch,
} from "./stageView.ts";
import type { StageInfo, CodebaseBinding } from "./api.ts";

// 阶段 / 代码库的最小可用样本：只声明被测函数会读到的字段，其余给中性默认值。
function mkStage(over: Partial<StageInfo> & { id: string }): StageInfo {
  return {
    order: 1,
    name: over.id,
    kind: "doc",
    roles: [],
    acceptance: [],
    input_doc_types: [],
    status: "pending",
    has_draft: false,
    runnable: true,
    gate_missing: [],
    ...over,
  } as StageInfo;
}

function mkCb(id: string): CodebaseBinding {
  return { id, name: id, git_url: "" } as CodebaseBinding;
}

describe("pickCurrentStage", () => {
  it("取第一个未确认阶段", () => {
    const stages = [
      mkStage({ id: "research", order: 1, status: "confirmed" }),
      mkStage({ id: "plan", order: 2, status: "draft" }),
      mkStage({ id: "design", order: 3, status: "pending" }),
    ];
    expect(pickCurrentStage(stages)?.id).toBe("plan");
  });

  it("全部确认时落到最后阶段", () => {
    const stages = [
      mkStage({ id: "research", order: 1, status: "confirmed" }),
      mkStage({ id: "test", order: 2, status: "confirmed" }),
    ];
    expect(pickCurrentStage(stages)?.id).toBe("test");
  });

  it("已确认但 stale（需重跑）不算完成：当前环节回落到它，而不是跳到下游", () => {
    const stages = [
      mkStage({ id: "research", order: 1, status: "confirmed" }),
      mkStage({ id: "plan", order: 2, status: "confirmed", stale: true }),
      mkStage({ id: "design", order: 3, status: "pending" }),
    ];
    expect(pickCurrentStage(stages)?.id).toBe("plan");
  });

  it("已驳回阶段同样不算完成", () => {
    const stages = [
      mkStage({ id: "research", order: 1, status: "confirmed" }),
      mkStage({ id: "plan", order: 2, status: "rejected" }),
      mkStage({ id: "design", order: 3, status: "pending" }),
    ];
    expect(pickCurrentStage(stages)?.id).toBe("plan");
  });

  it("全部 status=confirmed 但含 stale 时，落到第一个需重跑阶段而非最后阶段", () => {
    const stages = [
      mkStage({ id: "research", order: 1, status: "confirmed" }),
      mkStage({ id: "plan", order: 2, status: "confirmed", stale: true }),
      mkStage({ id: "test", order: 3, status: "confirmed" }),
    ];
    expect(pickCurrentStage(stages)?.id).toBe("plan");
  });

  it("无阶段返回 null", () => {
    expect(pickCurrentStage([])).toBe(null);
  });
});

describe("pickActiveStage", () => {
  it("显式选择优先于当前环节", () => {
    const stages = [
      mkStage({ id: "research", status: "confirmed" }),
      mkStage({ id: "plan", status: "draft" }),
      mkStage({ id: "design", status: "pending" }),
    ];
    expect(pickActiveStage(stages, "design", "plan")?.id).toBe("design");
  });

  it("未手动选择时落到当前环节", () => {
    const stages = [
      mkStage({ id: "research", status: "confirmed" }),
      mkStage({ id: "plan", status: "draft" }),
    ];
    expect(pickActiveStage(stages, null, "plan")?.id).toBe("plan");
  });

  it("选择失效 / 无阶段时兜底", () => {
    const stages = [mkStage({ id: "research" })];
    // viewingStage 指向已不存在的阶段 → 兜底第一阶段
    expect(pickActiveStage(stages, "ghost", null)?.id).toBe("research");
    expect(pickActiveStage([], "ghost", null)).toBe(null);
  });
});

describe("stageNeighbors", () => {
  it("首尾与中间环节的相邻关系", () => {
    const stages = [mkStage({ id: "a" }), mkStage({ id: "b" }), mkStage({ id: "c" })];
    const first = stageNeighbors(stages, stages[0]);
    expect([first.activeIdx, first.prevStage, first.nextStage?.id]).toEqual([0, null, "b"]);

    const mid = stageNeighbors(stages, stages[1]);
    expect([mid.activeIdx, mid.prevStage?.id, mid.nextStage?.id]).toEqual([1, "a", "c"]);

    const last = stageNeighbors(stages, stages[2]);
    expect([last.activeIdx, last.prevStage?.id, last.nextStage]).toEqual([2, "b", null]);

    // 无 activeStage：idx=-1，两侧均无
    const none = stageNeighbors(stages, null);
    expect([none.activeIdx, none.prevStage, none.nextStage]).toEqual([-1, null, null]);
  });
});

describe("buildSystemStatuses", () => {
  it("后端给出的进度优先", () => {
    const out = buildSystemStatuses({
      codebases: [mkCb("order")],
      codebaseStatuses: { order: "done" },
      stages: [mkStage({ id: "research", status: "draft", codebase_id: "order" })],
      runningStage: null,
      currentCodebaseId: "order",
    });
    expect(out.order).toBe("done");
  });

  it("后端缺省时按本系统阶段粗算", () => {
    const codebases = [mkCb("order"), mkCb("pay"), mkCb("empty")];
    const out = buildSystemStatuses({
      codebases,
      codebaseStatuses: {},
      stages: [
        mkStage({ id: "research", status: "confirmed", codebase_id: "order" }),
        mkStage({ id: "plan", status: "confirmed", codebase_id: "order" }),
        mkStage({ id: "research", status: "draft", codebase_id: "pay" }),
      ],
      runningStage: null,
      currentCodebaseId: "order",
    });
    expect(out.order).toBe("done");
    expect(out.pay).toBe("running");
    expect(out.empty).toBe("waiting");
  });

  it("已确认但被标记 stale 不算完成", () => {
    const out = buildSystemStatuses({
      codebases: [mkCb("order")],
      codebaseStatuses: {},
      stages: [mkStage({ id: "research", status: "confirmed", stale: true, codebase_id: "order" })],
      runningStage: null,
      currentCodebaseId: "order",
    });
    expect(out.order).toBe("running");
  });

  it("正在运行且作用域命中时，waiting 提升为 running", () => {
    const out = buildSystemStatuses({
      codebases: [mkCb("order"), mkCb("pay")],
      codebaseStatuses: {},
      stages: [],
      runningStage: "research",
      currentCodebaseId: "pay",
    });
    expect(out.pay).toBe("running");
    // 非当前作用域的系统不受提升影响
    expect(out.order).toBe("waiting");
  });
});

describe("isScopeMismatch", () => {
  it("仅在产出明确归属另一系统时为真", () => {
    const orderStage = mkStage({ id: "research", codebase_id: "order" });
    const sharedStage = mkStage({ id: "research", codebase_id: null });
    expect(isScopeMismatch("pay", orderStage)).toBe(true);
    expect(isScopeMismatch("order", orderStage)).toBe(false);
    // 无归属的共享记录不清空（升级前的既有产出不能凭空消失）
    expect(isScopeMismatch("pay", sharedStage)).toBe(false);
    // 未选系统时永不清空
    expect(isScopeMismatch(null, orderStage)).toBe(false);
    expect(isScopeMismatch("pay", null)).toBe(false);
  });
});
