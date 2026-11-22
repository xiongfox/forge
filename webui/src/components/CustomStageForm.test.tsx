import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { CustomStageForm } from "./CustomStageForm";
import { api } from "../lib/api";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

function mockRoles(names = ["requirement_researcher", "product_designer"]) {
  vi.spyOn(api, "getRoles").mockResolvedValue({
    roles: names.map((name) => ({
      name, has_persona: true, system_prompt: `${name} 人格`,
      allowed_tools: [], used_by_stages: [], builtin: true,
    })),
  });
}

function renderForm(onSubmit = vi.fn()) {
  render(
    <CustomStageForm mode="create" requirementId="requirements:r1"
      hasCurrentRequirement onSubmit={onSubmit} onCancel={vi.fn()} />,
  );
  return onSubmit;
}

function fillRequired() {
  fireEvent.change(screen.getByPlaceholderText("compliance"), { target: { value: "compliance" } });
  fireEvent.change(screen.getByPlaceholderText("合规审查"), { target: { value: "合规审查" } });
  fireEvent.change(screen.getByPlaceholderText(/逐条给出合规结论/),
    { target: { value: "逐条给出合规结论" } });
}

describe("CustomStageForm · 角色关联与人格覆盖", () => {
  it("关联内置角色 + 人格覆盖进入 payload（覆盖文本 trim 首尾）", async () => {
    mockRoles();
    const onSubmit = renderForm();
    // 等角色清单异步加载完成后才渲染角色按钮
    const roleBtn = (await screen.findByText("requirement_researcher")).closest("button")!;
    fillRequired();
    fireEvent.click(roleBtn);
    fireEvent.change(screen.getByPlaceholderText(/留空 = 沿用关联角色人格/),
      { target: { value: "  专属人格文本  " } });
    fireEvent.click(screen.getByRole("button", { name: "创建阶段" }));
    await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(1));
    const { payload } = onSubmit.mock.calls[0][0];
    expect(payload.roles).toEqual(["requirement_researcher"]);
    expect(payload.persona_override).toBe("专属人格文本");
  });

  it("人格覆盖留空时不写入 payload", async () => {
    mockRoles();
    const onSubmit = renderForm();
    await screen.findByText("product_designer");
    fillRequired();
    fireEvent.click(screen.getByText("product_designer").closest("button")!);
    fireEvent.click(screen.getByRole("button", { name: "创建阶段" }));
    await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(1));
    const { payload } = onSubmit.mock.calls[0][0];
    expect(payload.roles).toEqual(["product_designer"]);
    expect(payload.persona_override).toBeUndefined();
  });

  it("多选角色全部进入 payload，顺序即选中顺序", async () => {
    mockRoles();
    const onSubmit = renderForm();
    const a = (await screen.findByText("requirement_researcher")).closest("button")!;
    const b = screen.getByText("product_designer").closest("button")!;
    fillRequired();
    fireEvent.click(a);
    fireEvent.click(b);
    fireEvent.click(screen.getByRole("button", { name: "创建阶段" }));
    await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(1));
    const { payload } = onSubmit.mock.calls[0][0];
    expect(payload.roles).toEqual(["requirement_researcher", "product_designer"]);
  });

  it("外部 CLI 执行器不渲染角色人格区块", async () => {
    mockRoles();
    renderForm();
    await screen.findByPlaceholderText("compliance");
    fireEvent.change(screen.getByRole("combobox", { name: "新建阶段执行器" }),
      { target: { value: "claude_cli" } });
    expect(screen.getByText(/外部 CLI 执行器.*不使用角色人格/)).toBeTruthy();
    expect(screen.queryByText("product_designer")).toBeNull();
  });
});
