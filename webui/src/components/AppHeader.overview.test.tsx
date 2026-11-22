import { describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import { AppHeader } from "./AppHeader";
import type { User } from "../lib/api";

/**
 * 顶栏「返回工作台概览」入口：
 * 此前「选中需求」是单向的——进过需求就回不到首页看板，刷新时还会被自动恢复到
 * 上次的需求，于是用户永远看不到首页概览。选中态下左上角 F 必须可点回概览。
 */

const user: User = {
  id: "u1", username: "tester", display_name: "测试用户",
  role: "admin", disabled: false,
};

function renderHeader(props: Partial<Parameters<typeof AppHeader>[0]> = {}) {
  const noop = vi.fn();
  render(
    <AppHeader
      onOpenProviderConfig={noop}
      dark={false}
      onToggleDark={noop}
      authUser={user}
      onOpenUserManagement={noop}
      onLogout={noop}
      {...props}
    />,
  );
  return noop;
}

describe("顶栏返回概览入口", () => {
  it("未选中需求时不显示概览入口（F 徽标是静态标识）", () => {
    renderHeader();
    expect(screen.queryByRole("button", { name: "返回工作台概览" })).toBeNull();
  });

  it("选中需求时 F 徽标变为可点按钮，点击回到概览", () => {
    const onBack = vi.fn();
    renderHeader({ onBackToOverview: onBack });
    const btn = screen.getByRole("button", { name: "返回工作台概览" });
    expect(btn).toHaveAttribute("title", "返回工作台概览");
    fireEvent.click(btn);
    expect(onBack).toHaveBeenCalledTimes(1);
  });
});
