import { describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import { SystemCapsuleBar } from "./SystemCapsuleBar";
import type { CodebaseBinding } from "../lib/api";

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
        onManage={() => {}}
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
        onManage={() => {}}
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
        onManage={() => {}}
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
