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

describe("mermaid: 提示词要求的图均可解析", () => {
  for (const c of CASES) {
    it(`解析通过: ${c.name}`, async () => {
      // mermaid.parse 在语法无误时 resolve，语法错误时 reject。
      await expect(mermaid.parse(c.chart)).resolves.toBeDefined();
    });
  }
});
