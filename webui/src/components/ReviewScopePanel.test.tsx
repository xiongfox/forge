import { describe, it, expect, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { ReviewScopePanel } from "./ReviewScopePanel";
import type { ReviewScope } from "../lib/api/types";

function mkScope(over: Partial<ReviewScope> = {}): ReviewScope {
  return {
    ok: true,
    state: "unconfirmed",
    confirmed: false,
    confirmed_at: null,
    stale_reason: "",
    adjusted: false,
    scope_error: null,
    repos: [{
      name: "支付系统", local_path: "/repo/t-payment", branch: "yas-master",
      since: "2026-12-20", until: "2026-12-22",
      keywords: ["支付", "后台"], total_commits: 5, matched_commits: 2,
      excluded_commits: 3, commit_count: 2, file_count: 3, insertions: 12, deletions: 4,
      commits: [{ hash: "abcdef1234567890", author: "a", date: "2026-12-21", subject: "feat: 支付后台参数" }],
    }],
    items: [
      { text: "提交记录匹配关键字", scope_key: "0:keywords", suggestion: "支付、后台", confirmed: false },
      { text: "代码时间范围", scope_key: "0:time_range", suggestion: "2026-12-20 ~ 2026-12-22", confirmed: false },
    ],
    ...over,
  };
}

describe("ReviewScopePanel · 评审范围前置条件", () => {
  it("已确认态展示已锁定摘要，不再给确认按钮", () => {
    render(<ReviewScopePanel scope={mkScope({
      state: "confirmed", confirmed: true, confirmed_at: "2026-12-22T20:15:00",
    })} onConfirm={() => {}} />);
    expect(screen.getAllByText("已确认").length).toBeGreaterThan(0);
    expect(screen.queryByRole("button", { name: /确认此范围/ })).toBeNull();
  });

  it("空范围需二次点击确认（第一次只切换为「确认空范围」）", () => {
    const onConfirm = vi.fn();
    render(<ReviewScopePanel scope={mkScope({
      repos: [{ ...mkScope().repos![0], matched_commits: 0, total_commits: 0, commit_count: 0, commits: [] }],
    })} onConfirm={onConfirm} />);
    const btn = screen.getByRole("button", { name: /确认此范围/ });
    fireEvent.click(btn);
    expect(onConfirm).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: /确认空范围（0 提交）/ })).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /确认空范围（0 提交）/ }));
    expect(onConfirm).toHaveBeenCalledTimes(1);
  });

  it("编辑关键词保存调用 onEditItem（保存只调参数，不自动确认）", () => {
    const onEditItem = vi.fn();
    render(<ReviewScopePanel scope={mkScope()} onConfirm={() => {}} onEditItem={onEditItem} />);
    const editButtons = screen.getAllByRole("button", { name: /编辑/ });
    fireEvent.click(editButtons[1]);   // 第二行 = 匹配关键词
    const input = screen.getByPlaceholderText(/以「、」分隔/);
    fireEvent.change(input, { target: { value: "支付、网关" } });
    fireEvent.click(screen.getByRole("button", { name: /保存/ }));
    expect(onEditItem).toHaveBeenCalledWith("0:keywords", "支付、网关", "提交记录匹配关键字");
  });

  it("失效态展示原因，且仍可重新确认", () => {
    render(<ReviewScopePanel scope={mkScope({
      state: "stale", confirmed: false, stale_reason: "代码库绑定已变更",
    })} onConfirm={() => {}} />);
    expect(screen.getByText(/代码库绑定已变更/)).toBeTruthy();
    expect(screen.getByRole("button", { name: /确认此范围/ })).toBeTruthy();
  });

  it("未绑定代码库时给出绑定入口", () => {
    const onBind = vi.fn();
    render(<ReviewScopePanel scope={{ ok: false, state: "no_codebase", message: "尚未绑定可用的代码库" }}
      onBindCodebase={onBind} />);
    expect(screen.getByText(/尚未绑定可用的代码库/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /绑定代码库/ }));
    expect(onBind).toHaveBeenCalledTimes(1);
  });
});
