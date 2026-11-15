import { describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import { HomeWorkbench } from "./HomeWorkbench";
import type { RequirementSummary } from "../lib/api";

function req(over: Partial<RequirementSummary> = {}): RequirementSummary {
  return {
    id: "r1", name: "需求甲", confirmed: 0, total: 6, last_status: "pending", ...over,
  } as RequirementSummary;
}

const pipeline = [
  { id: "research", order: 1, name: "Research · 需求调研" },
  { id: "plan", order: 2, name: "Plan · 方案规划" },
];

function renderWb(props: Partial<Parameters<typeof HomeWorkbench>[0]> = {}) {
  const onSelect = vi.fn();
  const onNew = vi.fn();
  const onBrowse = vi.fn();
  const onContinue = vi.fn();
  render(
    <HomeWorkbench
      summaries={[]}
      pipeline={pipeline}
      lastReq={null}
      onSelect={onSelect}
      onNew={onNew}
      onBrowse={onBrowse}
      onContinue={onContinue}
      {...props}
    />,
  );
  return { onSelect, onNew, onBrowse, onContinue };
}

describe("HomeWorkbench · 首页工作台", () => {
  it("无需求时只留引导入口与默认管道预览", () => {
    const { onNew } = renderWb();
    expect(screen.getByText("从一个需求开始")).toBeInTheDocument();
    expect(screen.queryByText("待我处理")).not.toBeInTheDocument();

    // 默认管道预览：阶段名走 stageLabel 的中文短名
    expect(screen.getByText("默认阶段管道")).toBeInTheDocument();
    expect(screen.getByText("需求调研")).toBeInTheDocument();
    expect(screen.getByText("方案规划")).toBeInTheDocument();
    // 空态补上手引导；管道阶段带 01.. 编号，与流程编排页节点编号映射
    expect(screen.getByText("创建需求")).toBeInTheDocument();
    expect(screen.getByText("逐级确认")).toBeInTheDocument();
    expect(screen.getByText("01")).toBeInTheDocument();

    fireEvent.click(screen.getByText("新建需求").closest("button")!);
    expect(onNew).toHaveBeenCalledTimes(1);
  });

  it("概览与待我处理按 pending/stale 聚合，点击进入对应需求", () => {
    const { onSelect } = renderWb({
      summaries: [
        req({ id: "r1", name: "卡点需求", confirmed: 1, total: 6, pending_count: 3, stale_count: 1 }),
        req({ id: "r2", name: "正常需求", confirmed: 2, total: 6, pending_count: 0, stale_count: 0 }),
      ],
    });

    // 四个概览数字都在（进行中 / 已完成之外的聚合值）
    expect(screen.getByText("需求总数")).toBeInTheDocument();
    expect(screen.getByText("待确认事项")).toBeInTheDocument();
    expect(screen.getByText("需重跑阶段")).toBeInTheDocument();
    // 四项口径不同：每张概览卡须注明统计单位/口径，避免被当成可加总的分布
    expect(screen.getByText("跨需求累计")).toBeInTheDocument();
    expect(screen.getByText("上游变更后失效")).toBeInTheDocument();

    // 待我处理只列有卡点的需求，且给出待确认 / 需重跑数量
    expect(screen.getByText("卡点需求")).toBeInTheDocument();
    expect(screen.getByText("待确认 3")).toBeInTheDocument();
    expect(screen.getByText("需重跑 1")).toBeInTheDocument();
    // 「需重跑」必须落在 bad 红档，不能沿用 warn 黄（与五档状态色一致）
    expect(screen.getByText("需重跑 1")).toHaveClass("text-bad-text");
    // 最近需求的进度条有无障碍语义（2/6 ≈ 33%）
    expect(screen.getByRole("progressbar", { name: /正常需求/ })).toHaveAttribute("aria-valuenow", "33");
    // 正常需求不在「待我处理」里重复出现，而是落到「最近需求」
    expect(screen.getByText("最近需求")).toBeInTheDocument();
    expect(screen.getByText("正常需求")).toBeInTheDocument();

    fireEvent.click(screen.getByText("卡点需求"));
    expect(onSelect).toHaveBeenCalledWith("r1");
  });

  it("默认管道区块给管理员一个「管理默认模板」一级入口", () => {
    const onOpenStageTemplates = vi.fn();
    renderWb({ onOpenStageTemplates });
    const entry = screen.getByRole("button", { name: /管理默认模板/ });
    expect(entry).toHaveAttribute("title", expect.stringContaining("不影响已有需求"));
    fireEvent.click(entry);
    expect(onOpenStageTemplates).toHaveBeenCalledTimes(1);
  });

  it("非管理员不显示模板管理入口", () => {
    renderWb();
    expect(screen.queryByRole("button", { name: /管理默认模板/ })).toBeNull();
  });
});
