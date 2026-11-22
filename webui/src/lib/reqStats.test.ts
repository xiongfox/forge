import { describe, it, expect } from "vitest";
import { summarizeRequirements, bucketOf } from "./reqStats";
import { deriveRequirementExec } from "./stageState";
import type { RequirementSummary } from "./api";

function req(over: Partial<RequirementSummary> = {}): RequirementSummary {
  return {
    id: "r1", name: "需求甲", confirmed: 0, total: 6, last_status: "pending", ...over,
  } as RequirementSummary;
}

describe("reqStats · 需求分桶", () => {
  it("分桶结论与需求级唯一判据源 deriveRequirementExec 完全一致", () => {
    const cases: RequirementSummary[] = [
      req({ id: "a" }),
      req({ id: "b", confirmed: 2, in_progress: true }),
      req({ id: "c", confirmed: 6, total: 6 }),
      req({ id: "d", last_status: "rejected" }),
      req({ id: "e", stale_count: 2 }),
      req({ id: "f", confirmed: 0, total: 0 }),
      req({ id: "g", confirmed: 3, total: 0 }),
    ];
    for (const s of cases) {
      expect(bucketOf(s)).toBe(deriveRequirementExec(s).key);
    }
  });

  it("进行中含异常（需重跑 / 已驳回）：与顶栏摘要口径一致", () => {
    const b = summarizeRequirements([
      req({ id: "a" }),                              // 未开始
      req({ id: "b", confirmed: 2, in_progress: true }), // 进行中
      req({ id: "c", confirmed: 6, total: 6 }),      // 已完成
      req({ id: "d", stale_count: 1 }),              // 需重跑 → 异常
      req({ id: "e", last_status: "rejected" }),     // 已驳回 → 异常
    ]);
    expect(b.total).toBe(5);
    expect(b.todo).toBe(1);
    expect(b.done).toBe(1);
    expect(b.error).toBe(2);
    expect(b.doing).toBe(3); // doing 1 + error 2
  });

  it("total=0（无生效阶段）不算已完成", () => {
    const b = summarizeRequirements([req({ id: "a", confirmed: 0, total: 0 })]);
    expect(b.done).toBe(0);
    expect(b.todo).toBe(1);
  });

  it("空列表不编数：全 0、总数 0", () => {
    expect(summarizeRequirements([])).toEqual({ total: 0, todo: 0, doing: 0, done: 0, error: 0 });
  });
});
