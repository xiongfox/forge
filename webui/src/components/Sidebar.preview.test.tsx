import { describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent, within } from "@testing-library/react";
import { Sidebar } from "./Sidebar";
import type { RequirementSummary } from "../lib/api";

function req(id: string, name: string, extra: Partial<RequirementSummary> = {}): RequirementSummary {
  return { id, name, confirmed: 2, total: 6, in_progress: true, last_status: "pending", ...extra } as RequirementSummary;
}

const summaries = [
  req("r1", "需求甲", { pipeline: { total: 5, custom_count: 1, disabled_count: 2, labels: ["规划", "设计", "评审", "测试"] } }),
  req("r2", "需求乙"),
];

function renderSidebar() {
  const onSelect = vi.fn();
  render(
    <Sidebar
      summaries={summaries}
      selectedId="r1"
      onSelect={onSelect}
      onNew={() => {}}
      onEdit={() => {}}
      onReset={() => {}}
      onCustomizePipeline={() => {}}
      collapsed={false}
      onToggle={() => {}}
    />,
  );
  return { onSelect };
}

/** 展开某张卡片（0 基）的「⋯」菜单 */
function openMenu(cardIndex: number) {
  fireEvent.click(screen.getAllByLabelText("更多操作")[cardIndex]);
}

describe("Sidebar 需求卡片：放大查看（遮罩层预览）", () => {
  it("每张卡片「⋯」菜单各有放大入口，点击打开针对该卡片的遮罩层预览", () => {
    const { onSelect } = renderSidebar();
    // 第二张卡片（非选中）的菜单 → 放大查看
    openMenu(1);
    fireEvent.click(screen.getByText("放大查看"));
    const dialog = screen.getByRole("dialog");
    expect(within(dialog).getByText("需求乙")).toBeInTheDocument(); // 弹窗标题
    // 副标题讲需求事实，不再写「这是放大预览」这种 UI 自述
    expect(within(dialog).getByText(/已确认 2\/6/)).toBeInTheDocument();
    expect(within(dialog).queryByText("需求卡片放大预览")).toBeNull();
    expect(onSelect).not.toHaveBeenCalled(); // 放大入口 stopPropagation，不误触选中

    // 「进入处理」从预览跳入正式处理，带该卡片 id 并关闭预览
    fireEvent.click(within(dialog).getByText("进入处理"));
    expect(onSelect).toHaveBeenCalledWith("r2");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("预览展示放大的管道 / 进度信息", () => {
    renderSidebar();
    openMenu(0);
    fireEvent.click(screen.getByText("放大查看"));
    const dialog = screen.getByRole("dialog");
    // 放大版管道摘要
    expect(within(dialog).getByText("5 阶段")).toBeInTheDocument();
    // 阶段链改成逐阶段 chip + 箭头分隔，长流程不再挤成一串纯文本
    for (const label of ["规划", "设计", "评审", "测试"]) {
      expect(within(dialog).getByText(label)).toBeInTheDocument();
    }
    expect(within(dialog).getByText("自定义1")).toBeInTheDocument();
    expect(within(dialog).getByText("停用2")).toBeInTheDocument();
    // 放大版进度（2/6）+ 进度条语义
    expect(within(dialog).getByText("2/6（33%）")).toBeInTheDocument();
    const bar = within(dialog).getByRole("progressbar", { name: "阶段确认进度" });
    expect(bar.getAttribute("aria-valuenow")).toBe("2");
    expect(bar.getAttribute("aria-valuemax")).toBe("6");
  });

  it("关闭按钮可收起遮罩层预览", () => {
    renderSidebar();
    openMenu(0);
    fireEvent.click(screen.getByText("放大查看"));
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "关闭" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });
});
