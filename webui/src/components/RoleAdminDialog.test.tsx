import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { RoleAdminDialog } from "./RoleAdminDialog";
import { api, type RoleInfo } from "../lib/api";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

const roles: RoleInfo[] = [
  {
    name: "general_doc_writer", has_persona: true,
    system_prompt: "通用人格", allowed_tools: [], used_by_stages: [], builtin: true,
    version: 2,
  },
  {
    name: "requirement_researcher", has_persona: true,
    system_prompt: "调研人格", allowed_tools: [], used_by_stages: ["research"], builtin: true,
    version: 1,
  },
  {
    name: "dev_engineer", has_persona: false,
    system_prompt: "", allowed_tools: ["Read", "Bash"], used_by_stages: ["build"], builtin: true,
    version: 7,
  },
];

function mockRoles() {
  vi.spyOn(api, "getRoles").mockResolvedValue({ roles: roles.map((r) => ({ ...r })) });
}

describe("RoleAdminDialog · 角色人格管理", () => {
  it("打开即拉角色列表，展示人格、版本与引用", async () => {
    mockRoles();
    render(<RoleAdminDialog open onClose={() => {}} />);
    await screen.findByText("角色人格管理");
    await waitFor(() => expect(screen.getByText("内置角色（3）")).toBeTruthy());
    // 角色名同时出现在左侧按钮与右侧编辑标题，按 button role 断言清单项
    expect(screen.getByRole("button", { name: /general_doc_writer/ })).toBeTruthy();
    expect(screen.getByRole("button", { name: /requirement_researcher/ })).toBeTruthy();
    expect(screen.getByLabelText("general_doc_writer 人格")).toBeTruthy();
    // 版本号要能看见：它进 config_version 指纹，用来回答「这次产出用的是哪版人格」
    expect(screen.getByText("v2")).toBeTruthy();
    // 默认选中第一个角色；点选有引用的角色后才显示引用来源
    fireEvent.click(screen.getByRole("button", { name: /requirement_researcher/ }));
    expect(screen.getByText(/引用：research/)).toBeTruthy();
    expect(screen.getByText("v1")).toBeTruthy();
  });

  it("仅管理员提示可见", async () => {
    mockRoles();
    render(<RoleAdminDialog open onClose={() => {}} />);
    await screen.findByText("仅管理员");
  });

  it("编辑人格后保存：调 updateRolePrompt 并重新拉取", async () => {
    mockRoles();
    const save = vi.spyOn(api, "updateRolePrompt")
      .mockResolvedValue({ ok: true, name: "general_doc_writer", changed: true,
        version: 3, roles_loaded: 3 });
    render(<RoleAdminDialog open onClose={() => {}} />);
    const box = (await screen.findByLabelText("general_doc_writer 人格")) as HTMLTextAreaElement;
    fireEvent.change(box, { target: { value: "新版人格内容" } });
    fireEvent.click(screen.getByRole("button", { name: /保存人格/ }));
    await waitFor(() => expect(save).toHaveBeenCalledWith("general_doc_writer", "新版人格内容"));
    await waitFor(() => expect(screen.getByText(/已保存并即时生效/)).toBeTruthy());
  });

  it("无改动时保存按钮禁用", async () => {
    mockRoles();
    render(<RoleAdminDialog open onClose={() => {}} />);
    await screen.findByLabelText("general_doc_writer 人格");
    const btn = screen.getByRole("button", { name: /保存人格/ }) as HTMLButtonElement;
    expect(btn.disabled).toBe(true);
  });

  it("切换角色显示对应人格", async () => {
    mockRoles();
    render(<RoleAdminDialog open onClose={() => {}} />);
    await screen.findByLabelText("general_doc_writer 人格");
    fireEvent.click(await screen.findByRole("button", { name: /requirement_researcher/ }));
    await waitFor(() => {
      const box = screen.getByLabelText("requirement_researcher 人格") as HTMLTextAreaElement;
      expect(box.value).toBe("调研人格");
    });
  });
});
