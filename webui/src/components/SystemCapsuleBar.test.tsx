import { describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import type { ComponentProps } from "react";
import { SystemCapsuleBar } from "./SystemCapsuleBar";
import type { CodebaseBinding, User } from "../lib/api";

function cb(id: string, name = id): CodebaseBinding {
  return { id, name, git_url: `https://example.com/${id}.git` } as CodebaseBinding;
}

describe("SystemCapsuleBar", () => {
  it("每个代码库渲染一个胶囊，点击切换到对应系统", () => {
    const onSelect = vi.fn();
    render(
      <SystemCapsuleBar
        codebases={[cb("order"), cb("pay"), cb("inv")]}
        currentCodebaseId="order"
        onSelect={onSelect}
        statuses={{ order: "done", pay: "running", inv: "waiting" }}
      />,
    );

    // 胶囊以系统名呈现
    expect(screen.getByText("order")).toBeInTheDocument();
    expect(screen.getByText("pay")).toBeInTheDocument();
    expect(screen.getByText("inv")).toBeInTheDocument();

    // 点击非选中胶囊触发切换
    fireEvent.click(screen.getByText("pay"));
    expect(onSelect).toHaveBeenCalledWith("pay");
  });

  it("选中态命中但落在溢出区时仍常驻可见", () => {
    const onSelect = vi.fn();
    const many = Array.from({ length: 6 }, (_, i) => cb(`c${i}`));
    render(
      <SystemCapsuleBar
        codebases={many}
        currentCodebaseId="c5" // 选中项原本在溢出区
        onSelect={onSelect}
      />,
    );
    // 选中项 c5 被交换到常驻位（MAX_VISIBLE=4），不应被收进「更多」
    expect(screen.getByText("c5")).toBeInTheDocument();
  });

  it("超出 MAX_VISIBLE 时收进「更多 ▾」下拉", () => {
    const onSelect = vi.fn();
    const many = Array.from({ length: 6 }, (_, i) => cb(`c${i}`));
    render(
      <SystemCapsuleBar
        codebases={many}
        currentCodebaseId="c0"
        onSelect={onSelect}
      />,
    );
    // 常驻最多 4 个
    expect(screen.getByText("c0")).toBeInTheDocument();
    expect(screen.getByText("c3")).toBeInTheDocument();
    // c4 / c5 在「更多」里，默认不直接可见（被收起）
    expect(screen.queryByText("c4")).not.toBeInTheDocument();
    // 点开「更多」后可看到溢出项
    fireEvent.click(screen.getByText(/更多/));
    expect(screen.getByText("c4")).toBeInTheDocument();
    fireEvent.click(screen.getByText("c5"));
    expect(onSelect).toHaveBeenCalledWith("c5");
  });
});

// 导航条压缩的配套约束：颜色不再撞车、头像不再刷屏、代码库维护入口全部收进「编辑需求」。
const ownedCbs: CodebaseBinding[] = [
  { id: "c1", name: "forge", git_url: "", owner: "u1" },
  { id: "c2", name: "orchestrator-svc", git_url: "", owner: "u1" },
  { id: "c3", name: "mq-gateway", git_url: "", owner: "u2" },
];
const ownedUsers: User[] = [
  { id: "u1", username: "song", display_name: "宋工", role: "admin", disabled: false },
  { id: "u2", username: "li", display_name: "李工", role: "member", disabled: false },
];

function renderOwnedBar(props: Partial<ComponentProps<typeof SystemCapsuleBar>> = {}) {
  const onSelect = vi.fn();
  render(
    <SystemCapsuleBar
      codebases={ownedCbs}
      currentCodebaseId="c1"
      onSelect={onSelect}
      statuses={{ c1: "done", c2: "running", c3: "waiting" }}
      users={ownedUsers}
      {...props}
    />,
  );
  return { onSelect };
}

describe("SystemCapsuleBar 紧凑化", () => {
  it("选中胶囊统一走品牌蓝实心，不再用绿色撞「已确认」状态徽标", () => {
    renderOwnedBar();
    // 按钮内有可见文字，accessible name 取文字而非 title，故这里用 getByTitle 定位
    const active = screen.getByTitle(/^系统：forge/);
    // 用 classList 精确匹配 class 名，避免字符串 includes("bg-brand") 把浅色变体误判成实心。
    expect(active.classList.contains("bg-brand")).toBe(true);
    expect(active.classList.contains("bg-ok")).toBe(false);
    const idle = screen.getByTitle(/^系统：orchestrator-svc/);
    expect(idle.classList.contains("bg-brand")).toBe(false);
  });

  it("负责人头像不再常驻，信息完整保留在胶囊 tooltip 里", () => {
    renderOwnedBar();
    // 彩色头像（title 以「负责人：」开头）已从常驻条移除；下拉未展开时也不渲染
    expect(screen.queryAllByTitle(/^负责人：/)).toHaveLength(0);
    expect(screen.getByTitle(/^系统：forge/).getAttribute("title"))
      .toContain("负责人 宋工");
    expect(screen.getByTitle(/^系统：mq-gateway/).getAttribute("title"))
      .toContain("负责人 李工");
  });

  it("常驻胶囊统一中性配色，状态只由左侧圆点承载", () => {
    renderOwnedBar();
    // c1 选中（品牌蓝实心），c2 running / c3 waiting 都走同一套中性外观
    const running = screen.getByTitle(/^系统：orchestrator-svc/);
    const waiting = screen.getByTitle(/^系统：mq-gateway/);
    expect(running.className).toBe(waiting.className);
    for (const cls of ["bg-brand/10", "bg-ok-soft", "text-ok", "text-brand", "border-ok/40", "border-brand/40"]) {
      expect(running.className).not.toContain(cls);
    }
    // 状态色只剩圆点：running=品牌蓝、waiting=中性灰
    const dot = (el: HTMLElement) => el.querySelector("span.rounded-full");
    expect(dot(running)?.classList.contains("bg-brand")).toBe(true);
    expect(dot(waiting)?.classList.contains("bg-muted-foreground/50")).toBe(true);
  });

  it("系统条不再有「管理」按钮：代码库维护统一从编辑需求进入", () => {
    renderOwnedBar();
    expect(screen.queryByText("管理")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "关联 / 管理代码库" })).not.toBeInTheDocument();
    // 系统切换与跨系统契约入口不受影响
    expect(screen.getByTitle(/^系统：forge/)).toBeInTheDocument();
  });

  it("溢出「更多」下拉也只列系统，不再挂「管理代码库」", () => {
    const many = Array.from({ length: 6 }, (_, i) => cb(`c${i}`));
    renderOwnedBar({ codebases: many, currentCodebaseId: "c0" });
    fireEvent.click(screen.getByText(/更多/));
    expect(screen.getByText("c4")).toBeInTheDocument();
    expect(screen.queryByText("管理代码库")).not.toBeInTheDocument();
  });

  it("跨系统契约入口在紧凑布局下仍可见", () => {
    renderOwnedBar({ ledger: { total: 3, unclosed: 1 }, onLedger: vi.fn() });
    expect(screen.getByRole("button", { name: /跨系统契约/ })).toBeInTheDocument();
  });
});
