import { describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import { CollaboratorPicker } from "./CollaboratorPicker";
import type { User } from "../lib/api";

const users: User[] = [
  { id: "users:a", username: "alice", display_name: "艾丽斯", role: "member", disabled: false },
  { id: "users:b", username: "bob", display_name: "鲍勃", role: "member", disabled: false },
];

function setup(selected: string[], list: User[] = users) {
  const onChange = vi.fn();
  render(
    <CollaboratorPicker users={list} selected={selected} onChange={onChange} />,
  );
  return onChange;
}

describe("CollaboratorPicker", () => {
  it("已知用户可切换选中 / 取消选中", () => {
    const onChange = setup(["users:a"]);
    fireEvent.click(screen.getByRole("button", { name: /艾丽斯/ }));
    expect(onChange).toHaveBeenCalledWith([]);
    fireEvent.click(screen.getByRole("button", { name: /鲍勃/ }));
    expect(onChange).toHaveBeenCalledWith(["users:a", "users:b"]);
  });

  it("失效协作人单独列出且可点 × 移除（核心回归：以前删不掉）", () => {
    const onChange = setup(["users:a", "users:gone", "admin"]);
    expect(screen.getByText(/失效协作人 2 个/)).toBeInTheDocument();
    fireEvent.click(screen.getByTitle("移除失效协作人 users:gone"));
    expect(onChange).toHaveBeenCalledWith(["users:a", "admin"]);
  });

  it("全部移除一次清掉所有失效项、保留有效项", () => {
    const onChange = setup(["users:a", "users:gone", "admin"]);
    fireEvent.click(screen.getByRole("button", { name: "全部移除" }));
    expect(onChange).toHaveBeenCalledWith(["users:a"]);
  });

  it("用户列表为空时，失效协作人仍可见可删", () => {
    const onChange = setup(["admin"], []);
    expect(screen.getByText(/暂无可选用户/)).toBeInTheDocument();
    fireEvent.click(screen.getByTitle("移除失效协作人 admin"));
    expect(onChange).toHaveBeenCalledWith([]);
  });
});
