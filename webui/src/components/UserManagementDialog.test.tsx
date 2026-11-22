import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { UserManagementDialog } from "./UserManagementDialog";
import { api, type User } from "../lib/api";

/**
 * 用户管理弹窗的交互契约：
 * 1. 编辑 / 新建时账号列表不消失（此前编辑态把整张表藏起来，用户丢失上下文）；
 * 2. 表单 label 与控件通过 htmlFor 关联（同行对齐的前提，也是屏幕阅读器可读的前提）；
 * 3. 删除走行内二次确认，不再弹浏览器原生 confirm；
 * 4. 图标按钮有可访问名，搜索与人数口径正确。
 */
const USERS: User[] = [
  { id: "u1", username: "fox", display_name: "福克斯", role: "admin", disabled: false },
  { id: "u2", username: "alice", display_name: "艾丽斯", role: "member", disabled: false },
  { id: "u3", username: "bob", display_name: "鲍勃", role: "member", disabled: true },
];

function mount() {
  const onChanged = vi.fn(async () => undefined);
  const onClose = vi.fn();
  render(<UserManagementDialog open currentUser={USERS[0]} onClose={onClose} onChanged={onChanged} />);
  return { onChanged, onClose };
}

beforeEach(() => {
  vi.spyOn(api, "listUsers").mockResolvedValue(USERS);
  vi.spyOn(api, "createUser").mockResolvedValue(USERS[0] as never);
  vi.spyOn(api, "updateUser").mockResolvedValue(USERS[0] as never);
  vi.spyOn(api, "deleteUser").mockResolvedValue(undefined as never);
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("用户管理弹窗 · 表单与列表", () => {
  it("打开编辑表单时列表仍常驻，正在编辑的行就地高亮", async () => {
    mount();
    await screen.findByText("艾丽斯");

    fireEvent.click(screen.getByRole("button", { name: "编辑用户 艾丽斯" }));

    expect(screen.getByRole("table")).toBeInTheDocument();
    expect(screen.getByText("福克斯")).toBeInTheDocument();
    expect(screen.getByText("鲍勃")).toBeInTheDocument();
    expect(screen.getByText(/编辑用户/)).toBeInTheDocument();
    expect(screen.getByText("艾丽斯").closest("tr")?.className).toContain("bg-brand/");
  });

  it("新建表单的 label 与控件关联，且回车/提交按钮可创建", async () => {
    mount();
    await screen.findByText("艾丽斯");
    fireEvent.click(screen.getByRole("button", { name: /新建用户/ }));

    expect(screen.getByLabelText("用户名 *")).toBeInTheDocument();
    expect(screen.getByLabelText("显示名")).toBeInTheDocument();
    expect(screen.getByLabelText("密码 *")).toBeInTheDocument();
    expect(screen.getByLabelText("角色")).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText("用户名 *"), { target: { value: "newbie" } });
    fireEvent.change(screen.getByLabelText("密码 *"), { target: { value: "pw123" } });
    fireEvent.click(screen.getByRole("button", { name: "创建" }));
    await waitFor(() => expect(api.createUser).toHaveBeenCalledWith(
      expect.objectContaining({ username: "newbie", password: "pw123", role: "member" }),
    ));
  });

  it("列表按关键词过滤并显示命中 / 总数", async () => {
    mount();
    await screen.findByText("艾丽斯");

    fireEvent.change(screen.getByRole("textbox", { name: "搜索用户" }), { target: { value: "alice" } });
    expect(screen.getByText("艾丽斯")).toBeInTheDocument();
    expect(screen.queryByText("鲍勃")).toBeNull();
    expect(screen.getByText("1/3 人")).toBeInTheDocument();
  });

  it("空列表给出可操作引导而非误导性文案", async () => {
    vi.mocked(api.listUsers).mockResolvedValue([]);
    mount();
    expect(await screen.findByText(/暂无用户/)).toBeInTheDocument();
  });
});

describe("用户管理弹窗 · 破坏性操作", () => {
  it("删除先展开行内确认，再点才真删；不调用 window.confirm", async () => {
    const confirmSpy = vi.spyOn(window, "confirm").mockReturnValue(true);
    mount();
    await screen.findByText("艾丽斯");

    fireEvent.click(screen.getByRole("button", { name: "删除用户 艾丽斯" }));
    expect(api.deleteUser).not.toHaveBeenCalled();
    expect(confirmSpy).not.toHaveBeenCalled();
    expect(screen.getByText("确认删除？")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "确认删除用户 艾丽斯" }));
    await waitFor(() => expect(api.deleteUser).toHaveBeenCalledWith("u2"));
  });

  it("当前登录账号的删除入口禁用，避免误删自己", async () => {
    mount();
    await screen.findByText("福克斯");
    const selfDelete = screen.getByRole("button", { name: "删除用户 福克斯" }) as HTMLButtonElement;
    expect(selfDelete.disabled).toBe(true);
    expect(selfDelete.getAttribute("title")).toBe("不能删除自己");
  });
});
