// LockBanner · 需求占用提示条。
//
// 锁住四件事：
// 1. 文案原样展示后端那句（不在组件里拼「某某在跑」）；
// 2. 「重试」只在**本次启动被拒**时出现（旁观发现时没有东西可重试，给了会误导）；
// 3. 「强制释放」只对管理员出现（这是唯一会解开别人任务的入口）；
// 4. 自己占着时说明是「你自己在另一处运行」，避免用户以为是别人。
import { describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import { LockBanner } from "./LockBanner";
import type { LockView } from "../lib/lockView";

const view: LockView = {
  message: "该需求正在执行：张三 于 2026-11-19 14:00:00 发起「product_design」，当前在 MacBook-A。",
  holder: {
    requirement_id: "r1", holder_task_id: "t1", holder_user: "user-b",
    holder_node: "MacBook-A", status: "active",
  },
  mine: false,
  fromAttempt: true,
};

describe("LockBanner", () => {
  it("原样展示后端占用说明与执行节点", () => {
    render(<LockBanner view={view} />);
    expect(screen.getByText(view.message)).toBeTruthy();
    // 执行节点单独一行（便于扫视「是谁的机器在跑」）；文案里也含机器名，
    // 故按行首标签定位，避免 getByText(/MacBook-A/) 命中两处。
    expect(screen.getByText(/执行节点/)).toBeTruthy();
    expect(screen.getByText(/需求被占用/)).toBeTruthy();
  });

  it("本次启动被拒 → 有「重试」；旁观发现 → 没有", () => {
    const onRetry = vi.fn();
    const { rerender } = render(<LockBanner view={view} onRetry={onRetry} />);
    fireEvent.click(screen.getByText("重试"));
    expect(onRetry).toHaveBeenCalledTimes(1);

    rerender(<LockBanner view={{ ...view, fromAttempt: false }} onRetry={onRetry} />);
    expect(screen.queryByText("重试")).toBeNull();
  });

  it("非管理员看不到「强制释放」，管理员可点", () => {
    const onForceRelease = vi.fn();
    const { rerender } = render(<LockBanner view={view} onForceRelease={onForceRelease} />);
    expect(screen.queryByText("强制释放")).toBeNull();

    rerender(<LockBanner view={view} canForceRelease onForceRelease={onForceRelease} />);
    fireEvent.click(screen.getByText("强制释放"));
    expect(onForceRelease).toHaveBeenCalledTimes(1);
  });

  it("自己占着时点明「你自己在另一处运行」", () => {
    render(<LockBanner view={{ ...view, mine: true }} />);
    expect(screen.getByText(/你自己在另一处运行/)).toBeTruthy();
  });
});
