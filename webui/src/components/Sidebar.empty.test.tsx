import { describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import { Sidebar } from "./Sidebar";
import type { RequirementSummary } from "../lib/api";

// 空列表的两种成因必须有不同出口：
// - 一条需求都没有 → 引导新建（新库用户不该看到「没有匹配的需求」这种搜索语义）
// - 有需求但被搜索 / 筛选清空 → 提供「清除筛选条件」，一键回到完整列表
function req(id: string, name: string): RequirementSummary {
  return { id, name, confirmed: 0, total: 6, last_status: "pending" } as RequirementSummary;
}

describe("Sidebar 空态：区分空库与筛选空", () => {
  it("一条需求都没有时引导新建需求", () => {
    const onNew = vi.fn();
    render(
      <Sidebar
        summaries={[]}
        selectedId={null}
        onSelect={() => {}}
        onNew={onNew}
        collapsed={false}
        onToggle={() => {}}
      />,
    );
    expect(screen.getByText("还没有需求")).toBeInTheDocument();
    expect(screen.queryByText("当前筛选下没有需求")).not.toBeInTheDocument();

    fireEvent.click(screen.getByText("新建需求").closest("button")!);
    expect(onNew).toHaveBeenCalledTimes(1);
  });

  it("有需求但被搜索清空时给清除入口，点后恢复列表", () => {
    render(
      <Sidebar
        summaries={[req("r1", "需求甲")]}
        selectedId={null}
        onSelect={() => {}}
        onNew={() => {}}
        collapsed={false}
        onToggle={() => {}}
      />,
    );
    fireEvent.change(screen.getByPlaceholderText("搜索需求标题…"), { target: { value: "zzz" } });

    expect(screen.getByText("当前筛选下没有需求")).toBeInTheDocument();
    expect(screen.getByText(/没有标题包含「zzz」/)).toBeInTheDocument();
    expect(screen.queryByText("还没有需求")).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "清除筛选条件" }));
    expect(screen.getByText("需求甲")).toBeInTheDocument();
    expect(screen.queryByText("当前筛选下没有需求")).not.toBeInTheDocument();
  });
});
