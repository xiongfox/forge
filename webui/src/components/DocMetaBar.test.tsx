// DocMetaBar · 产出署名条。
//
// 锁住三件事（都是容易悄悄退化的口径）：
// 1. 有版本 → 显示「第 N 版 / 执行人 / 节点 / 模型 / 时间」；
// 2. **无版本 → 说「尚无版本记录」，不显示第 0 版**（历史数据与单机直跑确实没有链）；
// 3. 发起人 ≠ 执行人时才显示发起人（避免「谁点的不等于谁跑的」被合并成一个词）。
import { describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import { DocMetaBar } from "./DocMetaBar";

describe("DocMetaBar", () => {
  it("无版本记录时如实说明，且不出现「第 0 版」", () => {
    render(<DocMetaBar meta={null} />);
    expect(screen.getByText(/尚无版本记录/)).toBeTruthy();
    expect(screen.queryByText(/第 0 版/)).toBeNull();
  });

  it("有版本时显示版本号、执行人、节点与模型", () => {
    render(<DocMetaBar meta={{
      revision_no: 3,
      actor_label: "爱丽丝",
      node_label: "MacBook-A",
      model: "claude-sonnet",
      at: "2026-11-19T10:03:00",
      actor: "users:alice",
    }} />);
    expect(screen.getByText("第 3 版")).toBeTruthy();
    expect(screen.getByText(/爱丽丝/)).toBeTruthy();
    expect(screen.getByText("MacBook-A")).toBeTruthy();
    expect(screen.getByText("claude-sonnet")).toBeTruthy();
    expect(screen.getByText(/11-19/)).toBeTruthy();
  });

  it("执行人未绑定时如实说「未绑定执行人」，不拿发起人冒充", () => {
    render(<DocMetaBar meta={{
      revision_no: 1, actor: null, actor_label: null, node_label: "机器B",
      requested_by: "users:bob", note: "节点未绑定执行人（仅知机器）",
    }} />);
    expect(screen.getByText(/未绑定执行人/)).toBeTruthy();
  });

  it("发起人与执行人不同才显示发起人", () => {
    const { rerender } = render(<DocMetaBar meta={{
      revision_no: 1, actor: "users:alice", actor_label: "爱丽丝",
      requested_by: "users:bob",
    }} />);
    expect(screen.getByText(/发起人 bob/)).toBeTruthy();

    rerender(<DocMetaBar meta={{
      revision_no: 1, actor: "users:bob", actor_label: "鲍勃",
      requested_by: "users:bob",
    }} />);
    expect(screen.queryByText(/发起人/)).toBeNull();
  });

  it("历史版本入口可点击", () => {
    const onOpen = vi.fn();
    render(<DocMetaBar meta={{ revision_no: 2 }} onOpenHistory={onOpen} />);
    fireEvent.click(screen.getByText(/历史版本/));
    expect(onOpen).toHaveBeenCalledTimes(1);
  });
});
