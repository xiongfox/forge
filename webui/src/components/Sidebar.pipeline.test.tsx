import { describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import { Sidebar } from "./Sidebar";
import type { RequirementSummary } from "../lib/api";

function req(id: string, name: string): RequirementSummary {
  return { id, name, confirmed: 0, total: 6, last_status: "pending" } as RequirementSummary;
}

const summaries = [req("r1", "需求甲"), req("r2", "需求乙")];

/** 展开某张卡片（0 基）的「⋯」菜单 */
function openMenu(cardIndex: number) {
  fireEvent.click(screen.getAllByLabelText("更多操作")[cardIndex]);
}

describe("Sidebar 需求卡片：流程编排入口", () => {
  it("卡片不再展示流程信息，右上角编排入口仍作用于该卡片且不误触切换选中", () => {
    const onCustomizePipeline = vi.fn();
    const onSelect = vi.fn();
    render(
      <Sidebar
        summaries={summaries}
        selectedId="r1"
        onSelect={onSelect}
        onNew={() => {}}
        onEdit={() => {}}
        onReset={() => {}}
        onCustomizePipeline={onCustomizePipeline}
        collapsed={false}
        onToggle={() => {}}
      />,
    );

    // 卡片表面不再有可点的微缩进度条 / 阶段数 / n/total / 停用数
    expect(screen.queryAllByTitle(/查看 \/ 调整流程管道/)).toHaveLength(0);
    expect(screen.queryByText("0/6")).toBeNull();
    expect(screen.queryByText("停用2")).toBeNull();

    // 编排入口仍在右上角常驻；第二张卡片回调带它自己的 id，且 stopPropagation 阻断选中
    const icons = screen.getAllByLabelText("流程编排");
    expect(icons).toHaveLength(2);
    fireEvent.click(icons[1]);
    expect(onCustomizePipeline).toHaveBeenCalledWith("r2");
    expect(onSelect).not.toHaveBeenCalled();
  });

  it("「编排」改为右上角常驻小图标，作用于该卡片且 ⋯ 菜单不再重复", () => {
    const onCustomizePipeline = vi.fn();
    render(
      <Sidebar
        summaries={summaries}
        selectedId="r1"
        onSelect={() => {}}
        onNew={() => {}}
        onCustomizePipeline={onCustomizePipeline}
        collapsed={false}
        onToggle={() => {}}
      />,
    );
    const icons = screen.getAllByLabelText("流程编排");
    expect(icons).toHaveLength(2); // 每张卡片各一个，常驻（非 hover 才出现）
    fireEvent.click(icons[1]);
    expect(onCustomizePipeline).toHaveBeenCalledWith("r2");

    // ⋯ 菜单只留低频操作，不再有「流程编排」重复项
    openMenu(0);
    expect(screen.queryByText("流程编排")).toBeNull();
  });

  it("管道摘要不再常显在卡片上，放大查看里仍可查到阶段数 / 停用数 / 阶段链", () => {
    const withPipeline = [{
      ...req("r1", "需求甲"),
      pipeline: {
        total: 5, custom_count: 1, disabled_count: 2,
        labels: ["规划", "设计", "合规审查", "评审", "测试"],
      },
    }];
    render(
      <Sidebar
        summaries={withPipeline}
        selectedId="r1"
        onSelect={() => {}}
        onNew={() => {}}
        onCustomizePipeline={() => {}}
        collapsed={false}
        onToggle={() => {}}
      />,
    );
    // 卡片不再常显阶段数 / 阶段链 / 自定义与停用标记
    expect(screen.queryByText("5 阶段")).toBeNull();
    expect(screen.queryByTitle(/规划 → 设计/)).toBeNull();
    expect(screen.queryByText("自定义1")).toBeNull();
    expect(screen.queryByText("停用2")).toBeNull();

    // 信息只是降层：点「放大查看」进详情，管道摘要完整可见
    openMenu(0);
    fireEvent.click(screen.getByText("放大查看"));
    expect(screen.getByText("5 阶段")).toBeInTheDocument();
    expect(screen.getByText("自定义1")).toBeInTheDocument();
    expect(screen.getByText("停用2")).toBeInTheDocument();
    // 阶段链以 chip 逐项呈现，顺序仍与后端 labels 一致
    for (const label of ["规划", "设计", "合规审查", "评审", "测试"]) {
      expect(screen.getByText(label)).toBeInTheDocument();
    }
  });

  it("未接入回调时不渲染编排小图标（卡片本就无进度条，组件可独立复用）", () => {
    render(
      <Sidebar
        summaries={summaries}
        selectedId="r1"
        onSelect={() => {}}
        onNew={() => {}}
        collapsed={false}
        onToggle={() => {}}
      />,
    );
    expect(screen.queryAllByLabelText("流程编排")).toHaveLength(0);
    expect(screen.queryAllByTitle(/查看 \/ 调整流程管道/)).toHaveLength(0);
  });

  it("侧栏收起态不渲染需求卡片（入口随卡片展开态呈现）", () => {
    render(
      <Sidebar
        summaries={summaries}
        selectedId="r1"
        onSelect={() => {}}
        onNew={() => {}}
        onCustomizePipeline={() => {}}
        collapsed
        onToggle={() => {}}
      />,
    );
    expect(screen.queryAllByLabelText("流程编排")).toHaveLength(0);
    expect(screen.queryByText("需求甲")).not.toBeInTheDocument();
  });
});
