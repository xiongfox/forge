import { describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent, within } from "@testing-library/react";
import { Sidebar } from "./Sidebar";
import type { RequirementSummary } from "../lib/api";

function req(id: string, name: string): RequirementSummary {
  return { id, name, confirmed: 0, total: 6, last_status: "pending" } as RequirementSummary;
}

const summaries = [req("r1", "需求甲"), req("r2", "需求乙")];
const codebaseNamesById = { r1: ["订单服务"], r2: ["支付网关", "账务中心", "对账服务"] };

/** 展开某张卡片（0 基）的「⋯」菜单 */
function openMenu(cardIndex: number) {
  fireEvent.click(screen.getAllByLabelText("更多操作")[cardIndex]);
}

describe("Sidebar 需求卡片：关联代码库克制展示 + 管理入口移入详情", () => {
  it("卡片只显示代码库数量「📦 N」，不显示完整名称列表；Hover 名称放 title / 浮层", () => {
    render(
      <Sidebar
        summaries={summaries}
        selectedId="r1"
        onSelect={() => {}}
        onNew={() => {}}
        codebaseNamesById={codebaseNamesById}
        collapsed={false}
        onToggle={() => {}}
      />,
    );
    // 数量徽标：N 个代码库，名称只在 title / aria-label 里
    expect(screen.getByLabelText("关联代码库 1 个：订单服务")).toBeInTheDocument();
    const badge = screen.getByLabelText("关联代码库 3 个：支付网关、账务中心、对账服务");
    expect(badge).toBeInTheDocument();
    expect(badge.textContent).toContain("3");
    expect(screen.queryByText("关联代码库整行")).not.toBeInTheDocument();
    // ⋯ 菜单不再重复「关联代码库」入口
    openMenu(1);
    expect(screen.queryByText("关联代码库")).toBeNull();
  });

  it("点「📦 N」进入放大预览详情，从详情里的「管理关联代码库」作用于该卡片需求", () => {
    const onOpenCodebases = vi.fn();
    const onSelect = vi.fn();
    render(
      <Sidebar
        summaries={summaries}
        selectedId="r1"
        onSelect={onSelect}
        onNew={() => {}}
        onOpenCodebases={onOpenCodebases}
        codebaseNamesById={codebaseNamesById}
        collapsed={false}
        onToggle={() => {}}
      />,
    );
    fireEvent.click(screen.getByLabelText("关联代码库 3 个：支付网关、账务中心、对账服务"));
    const dialog = screen.getByRole("dialog");
    expect(within(dialog).getByText("关联代码库")).toBeInTheDocument();
    // 详情里列出完整名称（卡片上只有数量）
    expect(within(dialog).getByText("支付网关")).toBeInTheDocument();
    expect(within(dialog).getByText("账务中心")).toBeInTheDocument();
    expect(within(dialog).getByText("对账服务")).toBeInTheDocument();
    fireEvent.click(within(dialog).getByText("管理关联代码库"));
    expect(onOpenCodebases).toHaveBeenCalledWith("r2");
    expect(onSelect).not.toHaveBeenCalled();
  });

  it("未接入管理回调时详情不显示「管理关联代码库」按钮（组件可独立复用）", () => {
    render(
      <Sidebar
        summaries={summaries}
        selectedId="r1"
        onSelect={() => {}}
        onNew={() => {}}
        codebaseNamesById={codebaseNamesById}
        collapsed={false}
        onToggle={() => {}}
      />,
    );
    fireEvent.click(screen.getByLabelText("关联代码库 1 个：订单服务"));
    const dialog = screen.getByRole("dialog");
    expect(within(dialog).queryByText("管理关联代码库")).not.toBeInTheDocument();
    expect(within(dialog).getByText("订单服务")).toBeInTheDocument();
  });

  it("无绑定数据时不渲染 📦 徽标，卡片本身的选中能力不受影响", () => {
    const onSelect = vi.fn();
    render(
      <Sidebar
        summaries={summaries}
        selectedId="r1"
        onSelect={onSelect}
        onNew={() => {}}
        onOpenCodebases={() => {}}
        collapsed={false}
        onToggle={() => {}}
      />,
    );
    expect(screen.queryAllByLabelText(/关联代码库 \d+ 个/)).toHaveLength(0);
    fireEvent.click(screen.getByText("需求乙"));
    expect(onSelect).toHaveBeenCalledWith("r2");
  });
});
