import { describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import { PipelineProblemCard } from "./PipelineProblemCard";
import type { PipelineHealthIssue } from "../lib/api";

// 2026-11-18 用户纠偏：「提示重复了，不要上面的黄色告警」——
// 同一屏只允许出现**一条**编排问题提示，由这张卡片承担（标题 + 逐条原因 + 修复入口）。
describe("PipelineProblemCard · 流程编排问题卡片", () => {
  const issues: PipelineHealthIssue[] = [
    { code: "empty_pipeline", message: "没有配置任何可运行阶段，请在流程编排里启用阶段或新建自定义阶段。" },
    { code: "unknown_upstream", message: "阶段「测试」的上游「评审」不在生效流程中。", stage: "test", upstream: "review" },
  ];

  it("点明问题并逐条列出原因", () => {
    render(<PipelineProblemCard issues={issues} onOpenPipeline={() => {}} />);
    expect(screen.getByText("需求流程编排存在问题")).toBeInTheDocument();
    expect(screen.getByText(issues[0].message)).toBeInTheDocument();
    expect(screen.getByText(issues[1].message)).toBeInTheDocument();
  });

  it("给出唯一的修复入口（打开流程编排）", () => {
    const onOpen = vi.fn();
    render(<PipelineProblemCard issues={issues} onOpenPipeline={onOpen} />);
    const btns = screen.getAllByRole("button");
    expect(btns).toHaveLength(1);
    fireEvent.click(btns[0]);
    expect(onOpen).toHaveBeenCalledTimes(1);
  });

  // 2026-11-18 用户纠偏：「这种样式更符合现在的界面风格」——
  // 沿用工作台既有的虚线空态卡片，不另造红框告警块。
  it("沿用工作台虚线空态卡片样式（不是红框告警块）", () => {
    const { container } = render(
      <PipelineProblemCard issues={issues} onOpenPipeline={() => {}} />,
    );
    const card = container.firstElementChild as HTMLElement;
    expect(card.className).toContain("border-dashed");
    expect(card.className).toContain("bg-card");
    expect(card.className).not.toContain("bad-");
  });
});
