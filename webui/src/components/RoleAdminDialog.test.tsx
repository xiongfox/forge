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
  },
  {
    name: "requirement_researcher", has_persona: true,
    system_prompt: "调研人格", allowed_tools: [], used_by_stages: ["research"], builtin: true,
  },
  {
    name: "dev_engineer", has_persona: false,
    system_prompt: "", allowed_tools: ["Read", "Bash"], used_by_stages: ["build"], builtin: true,
  },
];

function mockRoles() {
  vi.spyOn(api, "getRoles").mockResolvedValue({ roles: roles.map((r) => ({ ...r })) });
}

describe("RoleAdminDialog · 角色人格管理", () => {
  it("打开即拉角色列表，展示人格与内置阶段引用", async () => {
    mockRoles();
    render(<RoleAdminDialog open onClose={() => {}} />);
    await screen.findByText("角色人格管理");
    await waitFor(() => expect(screen.getByText("内置角色（3）")).toBeTruthy());
    // 角色名同时出现在左侧按钮与右侧编辑标题，按 button role 断言清单项
    expect(screen.getByRole("button", { name: /general_doc_writer/ })).toBeTruthy();
    expect(screen.getByRole("button", { name: /requirement_researcher/ })).toBeTruthy();
    expect(screen.getByLabelText("general_doc_writer 人格")).toBeTruthy();
    // 默认选中第一个角色；点选有引用的角色后才显示「内置阶段引用」
    fireEvent.click(screen.getByRole("button", { name: /requirement_researcher/ }));
    expect(screen.getByText(/内置阶段引用：research/)).toBeTruthy();
  });

  it("仅管理员提示可见", async () => {
    mockRoles();
    render(<RoleAdminDialog open onClose={() => {}} />);
    await screen.findByText("仅管理员");
  });

  it("编辑人格后保存：调 updateRolePrompt 并重新拉取", async () => {
    mockRoles();
    const save = vi.spyOn(api, "updateRolePrompt")
      .mockResolvedValue({ ok: true, name: "general_doc_writer", changed: true, roles_loaded: 3 });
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
