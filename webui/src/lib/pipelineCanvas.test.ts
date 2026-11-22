import { describe, it, expect } from "vitest";
import { buildCanvasModel } from "./pipelineCanvas";
import type { StageInfo } from "./api";

/**
 * 画布模型层的行为契约：
 * ① 依赖边来自 input_doc_types（上游阶段 id）；
 * ② 运行失败 → 回流边（红色虚线，指向可返工的上游）；
 * ③ 上游门禁拦截 → 打回边（琥珀虚线）；
 * ④ 两类边语义互斥，不得合并成一种「失败」；
 * ⑤ 状态不能只靠颜色 → 节点标签必须带符号标记。
 */
function stage(over: Partial<StageInfo> & { id: string }): StageInfo {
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

describe("buildCanvasModel", () => {
  it("把上游依赖原样带进节点（供依赖边使用）", () => {
    const m = buildCanvasModel([
      stage({ id: "a", name: "需求调研", order: 1 }),
      stage({ id: "b", name: "方案设计", order: 2, input_doc_types: ["a"] }),
    ]);
    expect(m.nodes.map((n) => n.id)).toEqual(["a", "b"]);
    expect(m.nodes[1].upstream).toEqual(["a"]);
  });

  it("运行失败的阶段向上游画「回流」边（不是打回）", () => {
    const m = buildCanvasModel([
      stage({ id: "a", name: "需求调研", order: 1 }),
      stage({
        id: "b", name: "方案设计", order: 2, input_doc_types: ["a"],
        last_run: { result: "failed", failure_reason: "timeout", attempts: 1, reason_detail: "超时" },
      }),
    ]);
    expect(m.semanticEdges).toEqual([{ from: "b", to: "a", kind: "rerun" }]);
    expect(m.rerunNodes).toEqual(["b"]);
    expect(m.gateNodes).toEqual([]);
  });

  it("被上游门禁拦住的阶段向上游画「打回」边", () => {
    const m = buildCanvasModel([
      stage({ id: "a", name: "需求调研", order: 1, status: "draft" }),
      stage({
        id: "b", name: "方案设计", order: 2, input_doc_types: ["a"],
        runnable: false, gate_missing: ["a"],
      }),
    ]);
    expect(m.semanticEdges).toEqual([{ from: "b", to: "a", kind: "gate" }]);
    expect(m.gateNodes).toEqual(["b"]);
    expect(m.rerunNodes).toEqual([]);
  });

  it("失败与门禁同时存在时两类边并存，不合并", () => {
    const m = buildCanvasModel([
      stage({ id: "a", name: "调研", order: 1 }),
      stage({ id: "b", name: "设计", order: 2, input_doc_types: ["a"] }),
      stage({
        id: "c", name: "评审", order: 3, input_doc_types: ["b"],
        runnable: false, gate_missing: ["b"],
      }),
      stage({
        id: "d", name: "构建", order: 4, input_doc_types: ["c"],
        last_run: { result: "interrupted", attempts: 1 },
      }),
    ]);
    // 边按阶段顺序产出（c 在 d 之前），两类边并存不合并
    expect(m.semanticEdges).toEqual([
      { from: "c", to: "b", kind: "gate" },
      { from: "d", to: "c", kind: "rerun" },
    ]);
  });

  it("节点标签带符号标记：颜色之外的第二编码", () => {
    const m = buildCanvasModel([
      stage({ id: "a", name: "已确认阶段", status: "confirmed" }),
      stage({ id: "b", name: "待上游阶段", runnable: false, gate_missing: ["a"] }),
      stage({ id: "c", name: "失败阶段", last_run: { result: "failed", attempts: 1 } }),
    ]);
    const byId = Object.fromEntries(m.nodes.map((n) => [n.id, n]));
    expect(byId.a.marker).toBe("✓");
    expect(byId.b.marker).toBe("⛔");
    expect(byId.c.marker).toBe("⚠");
    // 标记必须体现在标签里，否则图上看不出区别
    expect(byId.c.label).toContain("⚠");
    expect(byId.c.label).toContain("失败阶段");
  });

  it("自指上游被剔除（不画自环）", () => {
    const m = buildCanvasModel([
      stage({ id: "a", name: "自指", input_doc_types: ["a"] }),
    ]);
    expect(m.nodes[0].upstream).toEqual([]);
  });
});
