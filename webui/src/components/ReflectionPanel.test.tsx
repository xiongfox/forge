import { describe, it, expect } from "vitest";
import { render, screen } from "@testing-library/react";
import { ReflectionPanel } from "./ReflectionPanel";
import type { StageReflection } from "../lib/api";

// 后端把合法 JSON 落进 narrative 兜底（overall=unknown）时，前端应自救解析为结构化展示，
// 而不是直接甩原始 JSON；且 met 写成字符串 "false" 必须正确判为未满足。
const narrativeJson = JSON.stringify({
  overall: "fail",
  summary: "阶段产出缺失所有核心章节内容。",
  items: [
    { criterion: "1. 有可行性结论", met: "false", comment: "缺失", source: "section_contract" },
    { criterion: "2. 有业务影响分析", met: "true", comment: "已提供", source: "llm" },
  ],
  suggestions: ["必须补充缺失的章节内容"],
});

function makeUnknown(reflection: Partial<StageReflection>): StageReflection {
  return {
    overall: "unknown",
    summary: "反思结果解析失败（模型未返回有效 JSON），保留原始反思文本备查。",
    items: [],
    suggestions: [],
    checked: 0,
    unmet: 0,
    narrative: narrativeJson,
    ...reflection,
  };
}

describe("ReflectionPanel · narrative 自救（解析失败兜底不再甩原始 JSON）", () => {
  it("overall=unknown 且 narrative 是合法 JSON：渲染结构化结论，不显示原始 JSON 文本", () => {
    render(<ReflectionPanel reflection={makeUnknown({})} />);
    // 结构化：整体判定「未满足」、summary、逐条、改进建议都应出现
    expect(screen.getByText("未满足")).toBeInTheDocument();
    expect(screen.getByText("阶段产出缺失所有核心章节内容。")).toBeInTheDocument();
    expect(screen.getByText(/必须补充缺失的章节内容/)).toBeInTheDocument();
    // 原始 JSON 不应再直接展示
    expect(screen.queryByText(narrativeJson)).not.toBeInTheDocument();
    // 满足计数：2 条中 1 条满足、1 条待完善
    expect(screen.getByText(/满足 1\/2 条验收标准/)).toBeInTheDocument();
    expect(screen.getByText(/1 条待完善/)).toBeInTheDocument();
  });

  it("met 写成字符串 \"false\" 必须判为未满足（红叉），而非被 bool() 误判为满足", () => {
    const { container } = render(<ReflectionPanel reflection={makeUnknown({})} />);
    // 两条 criterion 都应出现在文档里
    expect(screen.getByText("1. 有可行性结论")).toBeInTheDocument();
    expect(screen.getByText("2. 有业务影响分析")).toBeInTheDocument();
    // 至少有一条未满足（红叉，text-rose-600），结构没有把全部当成满足
    const xCircles = container.querySelectorAll("svg.text-rose-600");
    expect(xCircles.length).toBeGreaterThanOrEqual(1);
  });

  it("narrative 真的不是 JSON：仍按原逻辑展示原始文本兜底", () => {
    render(<ReflectionPanel reflection={makeUnknown({ narrative: "模型只返回了半句话，无法解析" })} />);
    expect(screen.getByText("模型只返回了半句话，无法解析")).toBeInTheDocument();
    expect(screen.getByText("未知")).toBeInTheDocument();
  });

  it("overall 已是结构化（非 unknown）：不进入自救，直接渲染原字段", () => {
    render(
      <ReflectionPanel
        reflection={makeUnknown({
          overall: "pass",
          summary: "全部满足",
          items: [{ criterion: "x", met: true, comment: "", source: "met" }],
          suggestions: [],
          checked: 1,
          unmet: 0,
          narrative: narrativeJson,
        })}
      />,
    );
    // 用原 summary / overall，而不是从 narrative 重解析
    expect(screen.getByText("全部满足")).toBeInTheDocument();
    expect(screen.getByText("通过")).toBeInTheDocument();
    // narrative 已结构化，不应再显示原始 JSON
    expect(screen.queryByText(narrativeJson)).not.toBeInTheDocument();
  });
});
