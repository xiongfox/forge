import { describe, it, expect } from "vitest";
import { render, screen } from "@testing-library/react";
import { AppSkeleton, StageSkeleton, StageStepperSkeleton } from "./AppSkeleton";

// 骨架屏是纯展示，只守住两点：可被读屏识别为"加载中"，且不再回退成单个 spinner。
describe("AppSkeleton", () => {
  it("整页骨架标记 aria-busy 并渲染三栏轮廓", () => {
    render(<AppSkeleton />);
    const root = screen.getByLabelText("正在加载工作台");
    expect(root).toHaveAttribute("aria-busy", "true");
    // 侧栏 / 主区 / 右侧流程节点各自有可辨识的加载区块
    expect(screen.getByLabelText("正在加载阶段产出")).toBeInTheDocument();
  });

  it("阶段骨架自带 aria-busy，切需求时不变成一行文字", () => {
    render(<StageSkeleton />);
    expect(screen.getByLabelText("正在加载阶段产出")).toHaveAttribute("aria-busy", "true");
  });

  // 右侧流程进度栏在切需求期间必须占住 212px，否则主区会被撑宽再挤回去（一次点击抖两下）
  it("右侧流程骨架与真实步骤条同宽，且可被读屏识别", () => {
    render(<StageStepperSkeleton />);
    const el = screen.getByLabelText("正在加载流程进度");
    expect(el).toHaveAttribute("aria-busy", "true");
    expect(el.className).toContain("w-[212px]");
    expect(el.className).toContain("shrink-0");
  });
});
