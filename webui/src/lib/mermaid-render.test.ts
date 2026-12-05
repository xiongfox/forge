/**
 * Mermaid 渲染校验：确保所有「提示词要求 LLM 产出」的图都能被 mermaid 正确解析。
 *
 * 背景：
 * - 真正的渲染发生在浏览器（MarkdownView → Mermaid.tsx，securityLevel="antiscript"）。
 * - 本测试在 jsdom 下用与运行时一致的配置调用 mermaid.parse，作为 CI 门禁，
 *   提前拦截「LLM 按提示词画出的图却无法渲染」这类语法错误（替代此前未接入 CI 的 _runner.mjs）。
 * - 覆盖形状：流程图(ELK init + classDef + & 标签)、时序图(participant 别名)、
 *   含特殊字符标题的 subgraph(引号包裹)、<br/> 换行标签。这些正是 guidance.py /
 *   sdlc.yaml / agents.yaml 三处提示词要求的画法。
 */
import { JSDOM } from "jsdom";
import { describe, it, expect, beforeAll } from "vitest";
import mermaid from "mermaid";
import { buildPipelineFlowchart } from "./stageView";
import { sanitizeMermaid, stripMermaidDecorations } from "./mermaidSetup";

// mermaid 解析需要 DOM 环境；jsdom 下补齐全局，与 _runner.mjs 同构。
beforeAll(() => {
  const dom = new JSDOM("<!DOCTYPE html><html><body></body></html>", {
    pretendToBeVisual: true,
  });
  const w = dom.window as unknown as typeof globalThis;
  (globalThis as any).window = w;
  (globalThis as any).document = w.document;
  (globalThis as any).navigator = w.navigator;
  mermaid.initialize({ startOnLoad: false, securityLevel: "antiscript" });
});

// 与 sdlc.yaml plan 阶段「现状流程图」要求一致：ELK 引擎 + classDef + 含 & 的标签。
const FLOWCHART_ELK = `%%{init: {"flowchart": {"defaultRenderer": "elk"}}}%%
flowchart LR
  A[用户] --> B["订单 & 账单同步"]
  classDef supported fill:#d1fae5,stroke:#059669;
  classDef pending fill:#fee2e2,stroke:#dc2626;
  class A supported
  class B pending`;

// 与 sdlc.yaml plan 阶段「改动时序图」要求一致：participant 显式声明别名。
const SEQUENCE = `sequenceDiagram
  participant U as 用户
  participant O as 订单服务
  U->>O: 创建订单
  O-->>U: 返回订单号`;

// 与 guidance.py「subgraph 标题含特殊字符须加引号」要求一致。
const SUBGRAPH_SPECIAL = `flowchart TB
  subgraph "编排层 ← 本次新增"
    A[模块A] --> B[模块B]
  end`;

// 与三处提示词「长标签用 <br/> 换行」要求一致（antiscript 下才能真换行）。
const LABEL_BR = `flowchart LR
  A["长标签需要<br/>换行展示"] --> B[短标签]`;

const CASES: { name: string; chart: string }[] = [
  { name: "flowchart+ELK+classDef+&", chart: FLOWCHART_ELK },
  { name: "sequenceDiagram", chart: SEQUENCE },
  { name: "subgraph 特殊字符标题", chart: SUBGRAPH_SPECIAL },
  { name: "label <br/> 换行", chart: LABEL_BR },
];

/** LLM 实际写出的多节点 class 语句（2026-11-24 事故：逗号后带空格，词法报 got 'SPACE'）。 */
const CLASS_MULTI_SPACES = `flowchart LR
  A[查询] --> B[下单]
  B --> C[退款]
  B --> D[发货]
  B --> E[评价]
  A --> F[日志]
  C --> G[审核]
  E --> H[通知]
  F --> I[归档]
  D --> J[补货]
  classDef supported fill:#d4edda,stroke:#28a745,stroke-width:2px;
  classDef pending fill:#fff3cd,stroke:#ffc107,stroke-width:2px;
  class D, F, G, J supported
  class E, H, I pending`;

describe("mermaid: class 多节点语句（逗号空格）sanitize", () => {
  it("原始写法确实无法解析（回归事故本体）", async () => {
    await expect(mermaid.parse(CLASS_MULTI_SPACES)).rejects.toBeDefined();
  });

  it("sanitize 后解析通过，且逗号空格被压掉", async () => {
    const fixed = sanitizeMermaid(CLASS_MULTI_SPACES);
    expect(fixed).toContain("class D,F,G,J supported");
    expect(fixed).toContain("class E,H,I pending");
    // classDef 样式值里的空格合法，不受影响
    expect(fixed).toContain("stroke-width:2px;");
    await expect(mermaid.parse(fixed)).resolves.toBeDefined();
  });

  it("单节点 class 语句与缩进保持原样", () => {
    const src = "flowchart LR\n  A --> B\n  class A supported\n  class B pending";
    expect(sanitizeMermaid(src)).toBe(src);
  });
});

describe("mermaid: 方/花括号标签含括号 sanitize", () => {
  it("未引号标签含圆括号 → 加引号后可解析", async () => {
    const src = 'flowchart LR\n  A[流程(OLD)] --> B[支付]';
    await expect(mermaid.parse(src)).rejects.toBeDefined();
    const fixed = sanitizeMermaid(src);
    expect(fixed).toContain('A["流程(OLD)"]');
    // 合法部分不动
    expect(fixed).toContain("B[支付]");
    await expect(mermaid.parse(fixed)).resolves.toBeDefined();
  });

  it("已带引号的标签不动", () => {
    const src = 'flowchart LR\n  A["流程(OLD)"] --> B(圆角形状)';
    expect(sanitizeMermaid(src)).toBe(src);
  });
});

describe("mermaid: stripMermaidDecorations 降级", () => {
  /** LLM 产出里「装饰语句本身坏掉」（如 class 引用了不存在的节点）的图：结构行完全合法。 */
  const BROKEN_DECOR = `flowchart LR
  A[查询] --> B[下单]
  B --> C[退款]
  %%{init: {"theme": "forest"}}%%
  %% 注释行
  classDef supported fill:#d4edda
  class 支付,退款,不存在的节点 supported
  style A fill:#fff
  linkStyle 0 stroke:#f00
  click A callback()`;

  it("剥离后只剩结构且可解析", async () => {
    const stripped = stripMermaidDecorations(BROKEN_DECOR);
    expect(stripped).not.toContain("classDef");
    expect(stripped).not.toContain("class ");
    expect(stripped).not.toContain("style ");
    expect(stripped).not.toContain("linkStyle");
    expect(stripped).not.toContain("click");
    expect(stripped).toContain("A[查询] --> B[下单]");
    await expect(mermaid.parse(sanitizeMermaid(stripped))).resolves.toBeDefined();
  });
});

describe("mermaid: 提示词要求的图均可解析", () => {
  for (const c of CASES) {
    it(`解析通过: ${c.name}`, async () => {
      // mermaid.parse 在语法无误时 resolve，语法错误时 reject。
      await expect(mermaid.parse(c.chart)).resolves.toBeDefined();
    });
  }

  /**
   * 编排面板默认状态：依赖没有任何默认值，所有阶段都是独立节点 → 图里一条边都没有。
   * 「只有节点、没有连线」也是必须能解析的合法图（否则初次打开面板就白屏）。
   */
  it("解析通过: 编排面板（无依赖，只有节点）", async () => {
    const { chart } = buildPipelineFlowchart([
      { id: "research", label: "需求调研" },
      { id: "plan", label: "技术方案" },
      { id: "design", label: "详细设计" },
    ]);
    expect(chart).not.toContain("-->");
    await expect(mermaid.parse(chart)).resolves.toBeDefined();
  });

  /** 连好线之后（分叉 + 汇合）同样要能解析。 */
  it("解析通过: 编排面板（分叉 + 汇合）", async () => {
    const { chart } = buildPipelineFlowchart([
      { id: "research", label: "需求调研" },
      { id: "plan", label: "技术方案", input_doc_types: ["research"] },
      { id: "design", label: "详细设计", input_doc_types: ["research"] },
      { id: "build", label: "编码实现", input_doc_types: ["plan", "design"] },
    ]);
    await expect(mermaid.parse(chart)).resolves.toBeDefined();
  });

  /** 带进度状态时会额外产出 classDef + linkStyle，配色语句同样不能破坏语法。 */
  it("解析通过: 编排面板（状态配色 + 连线颜色）", async () => {
    const { chart } = buildPipelineFlowchart([
      { id: "research", label: "需求调研", status: "confirmed" },
      { id: "plan", label: "技术方案", input_doc_types: ["research"], status: "draft" },
      { id: "design", label: "详细设计", input_doc_types: ["plan"], status: "stale" },
      { id: "build", label: "编码实现", input_doc_types: ["design"], status: "pending" },
    ]);
    expect(chart).toContain("linkStyle");
    await expect(mermaid.parse(chart)).resolves.toBeDefined();
  });
});
