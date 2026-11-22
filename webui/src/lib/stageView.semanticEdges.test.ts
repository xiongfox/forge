import { describe, it, expect } from "vitest";
import { buildPipelineFlowchart, SEMANTIC_EDGE_LABEL } from "./stageView";

/**
 * 语义边（回流 / 打回）的源码契约。
 *
 * 关键约束：**linkStyle 的下标必须对得上链接的声明顺序**。mermaid 11 在解析期
 * 就按数组下标取边（updateLink 里 `pos >= edges.length` 直接抛错），所以
 * 语义边必须声明在依赖边之后、隐形链之前，编号基准 = 依赖边条数。
 * 这条约束一旦被破坏，渲染时直接抛 "index for linkStyle is out of bounds"。
 */
describe("buildPipelineFlowchart · 语义边", () => {
  const stages = [
    { id: "a", label: "调研", status: "confirmed" as const },
    { id: "b", label: "设计", status: "draft" as const, input_doc_types: ["a"] },
  ];

  it("默认不画语义边（编排弹窗的既有行为不变）", () => {
    const { chart } = buildPipelineFlowchart(stages);
    expect(chart).not.toContain("-.->");
    expect(chart).not.toContain("回流");
  });

  it("语义边用虚线带标签，且标签可覆盖", () => {
    const { chart, keyById } = buildPipelineFlowchart(stages, {
      semanticEdges: [{ from: "b", to: "a", kind: "rerun" }],
    });
    // 边上用的是 mermaid 节点 key（n0 / n1 …），不是阶段 id
    expect(chart).toContain(`${keyById.b} -.->|${SEMANTIC_EDGE_LABEL.rerun}| ${keyById.a}`);
  });

  it("语义边不参与传递约简（不会被当成冗余直连边删掉）", () => {
    // a→b 存在，若语义边被约简逻辑吞掉，就画不出「b 要退回 a」
    const { chart } = buildPipelineFlowchart(stages, {
      semanticEdges: [{ from: "b", to: "a", kind: "rerun" }],
    });
    expect(chart).toContain("-.->");
  });

  it("语义边的 linkStyle 下标接在依赖边之后", () => {
    const { chart } = buildPipelineFlowchart(stages, {
      semanticEdges: [
        { from: "b", to: "a", kind: "rerun" },
        { from: "a", to: "b", kind: "gate" },
      ],
    });
    // 依赖边 1 条 → 语义边下标 1 / 2
    expect(chart).toContain("linkStyle 1 stroke:#dc2626");
    expect(chart).toContain("linkStyle 2 stroke:#ca8a04");
  });

  it("悬空 / 自指语义边被丢弃", () => {
    const { chart } = buildPipelineFlowchart(stages, {
      semanticEdges: [
        { from: "zzz", to: "a", kind: "rerun" },
        { from: "a", to: "a", kind: "gate" },
      ],
    });
    expect(chart).not.toContain("-.->");
  });

  it("暗色主题用另一套语义边配色", () => {
    const { chart } = buildPipelineFlowchart(stages, {
      theme: "dark",
      semanticEdges: [{ from: "b", to: "a", kind: "rerun" }],
    });
    expect(chart).toContain("stroke:#f87171");
  });
});
