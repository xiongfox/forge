/**
 * mermaidDoc 纯函数测试：文档级围栏块索引与替换（手工纠正 mermaid 的定位层）。
 * 事故背景：LLM 产出的 mermaid 图渲染失败时，用户需要能在文档里手工纠正并保存回去——
 * 定位必须精确到块，替换失败绝不能静默丢内容。
 */
import { describe, it, expect } from "vitest";
import { buildMermaidBlockMap, rebuildMermaidBlock, replaceMermaidBlock } from "./mermaidDoc";

const DOC = `# 报告

## 现状流程图

\`\`\`mermaid
flowchart LR
  A[查询] --> B[下单]
  class D, F, G, J supported
\`\`\`

一些正文。

\`\`\`mermaid
sequenceDiagram
  U->>O: 创建订单
\`\`\`
`;

describe("buildMermaidBlockMap", () => {
  it("按块内源码索引围栏块全文", () => {
    const map = buildMermaidBlockMap(DOC);
    expect(map.size).toBe(2);
    const flow = map.get("flowchart LR\n  A[查询] --> B[下单]\n  class D, F, G, J supported");
    expect(flow).toBeTruthy();
    expect(flow).toContain("```mermaid");
    expect(flow).toContain("```");
    expect(map.get("sequenceDiagram\n  U->>O: 创建订单")).toBeTruthy();
  });

  it("无 mermaid 块的文档返回空映射", () => {
    expect(buildMermaidBlockMap("# 无图\n\n正文").size).toBe(0);
    expect(buildMermaidBlockMap("").size).toBe(0);
  });

  it("内容相同的块共享同一映射项", () => {
    const dup = "```mermaid\nflowchart LR\n A --> B\n```\n\n```mermaid\nflowchart LR\n A --> B\n```";
    expect(buildMermaidBlockMap(dup).size).toBe(1);
  });
});

describe("rebuildMermaidBlock", () => {
  it("保留原围栏头并用新源码重建", () => {
    const out = rebuildMermaidBlock("```mermaid\nflowchart LR\n  A --> B\n```", "flowchart LR\n  A --> C");
    expect(out).toBe("```mermaid\nflowchart LR\n  A --> C\n```");
  });

  it("围栏头带额外参数时原样保留", () => {
    const out = rebuildMermaidBlock("```mermaid dir=LR\nold\n```", "new");
    expect(out).toBe("```mermaid dir=LR\nnew\n```");
  });
});

describe("replaceMermaidBlock", () => {
  it("精确替换目标块，其余内容不动", () => {
    const block = buildMermaidBlockMap(DOC).get("sequenceDiagram\n  U->>O: 创建订单")!;
    const next = replaceMermaidBlock(DOC, block, "sequenceDiagram\n  U->>O: 下单");
    expect(next).toBeTruthy();
    expect(next).toContain("U->>O: 下单");
    expect(next).not.toContain("U->>O: 创建订单");
    // 流程图块不受影响
    expect(next).toContain("class D, F, G, J supported");
  });

  it("块不存在时返回 null（绝不静默丢内容）", () => {
    expect(replaceMermaidBlock(DOC, "```mermaid\n已失效的块\n```", "x")).toBeNull();
  });
});
