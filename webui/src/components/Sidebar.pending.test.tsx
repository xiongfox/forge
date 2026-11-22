import { describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import { Sidebar } from "./Sidebar";
import type { RequirementSummary } from "../lib/api";

// 「切换中」标记：点击卡片后阶段总览要 100~300ms 才回来，这段时间必须有可辨识的加载态，
// 否则用户以为没点中又点一次（第二次点击会白跑一遍评审范围采集）。
function req(id: string, name: string): RequirementSummary {
  return { id, name, confirmed: 0, total: 6, last_status: "pending" } as RequirementSummary;
}

function renderSidebar(props: Partial<React.ComponentProps<typeof Sidebar>> = {}) {
  return render(
    <Sidebar
      summaries={[req("r1", "需求甲"), req("r2", "需求乙")]}
      selectedId={null}
      onSelect={() => {}}
      onNew={() => {}}
      collapsed={false}
      onToggle={() => {}}
      {...props}
    />,
  );
}

describe("Sidebar 切换需求时的加载态", () => {
  it("pendingId 命中的卡片显示转圈，其余卡片不显示", () => {
    renderSidebar({ pendingId: "r2" });
    expect(screen.getAllByLabelText("正在加载该需求的阶段进度")).toHaveLength(1);
  });

  it("还没成为 selectedId 的 pending 卡片也先亮起，点击立即有回应", () => {
    renderSidebar({ selectedId: "r1", pendingId: "r2" });
    const spinner = screen.getByLabelText("正在加载该需求的阶段进度");
    const card = spinner.closest("div.rounded-xl");
    expect(card).not.toBeNull();
    expect(card!.className).toContain("bg-select");
  });

  it("点击卡片把 id 透传给 onSelect（与 pendingId 无关，纯回调契约）", () => {
    const onSelect = vi.fn();
    renderSidebar({ onSelect });
    fireEvent.click(screen.getByText("需求甲"));
    expect(onSelect).toHaveBeenCalledWith("r1");
  });
});
