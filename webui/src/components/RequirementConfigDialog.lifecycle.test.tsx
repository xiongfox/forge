// 需求配置弹窗的生命周期区块契约：不暴露存储格式、按提交语义分组、危险操作分级。
import { describe, it, expect, vi, afterEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { RequirementConfigDialog } from "./RequirementConfigDialog";
import { api, type Requirement, type User } from "../lib/api";

const requirement: Requirement = {
  id: "r1", name: "支付回调幂等性改造", content: "回调链路缺少幂等键",
  references: [], collaborators: [], status: "open",
};
const users: User[] = [
  { id: "users:admin", username: "admin", display_name: "管理员", role: "admin", disabled: false },
  { id: "users:fox", username: "fox", display_name: "小狐", role: "member", disabled: false },
];

function baseProps() {
  return {
    requirement, users,
    onClose: vi.fn(),
    onSaveFields: vi.fn().mockResolvedValue(undefined),
    onCloseRequirement: vi.fn().mockResolvedValue(undefined),
    onReopenRequirement: vi.fn().mockResolvedValue(undefined),
    onArchiveRequirement: vi.fn().mockResolvedValue(undefined),
  };
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("需求配置弹窗 · 生命周期区块", () => {
  it("负责人从成员里选（显示姓名、存 id），不再暴露 users 表 record id", async () => {
    vi.spyOn(api, "listCodebases").mockResolvedValue([]);
    render(<RequirementConfigDialog {...baseProps()} />);
    await waitFor(() => expect(api.listCodebases).toHaveBeenCalled());

    const owner = screen.getByLabelText("负责人") as HTMLSelectElement;
    expect(owner.tagName).toBe("SELECT");
    expect(Array.from(owner.options).map((o) => o.textContent)).toContain("管理员");
    expect(screen.queryByText(/users 表 record id/)).toBeNull();

    fireEvent.change(owner, { target: { value: "users:fox" } });
    expect(owner.value).toBe("users:fox");
  });

  it("生命周期字段说明放在组标题，不让负责人字段单独多出一行撑歪同排控件", async () => {
    vi.spyOn(api, "listCodebases").mockResolvedValue([]);
    render(<RequirementConfigDialog {...baseProps()} />);
    await waitFor(() => expect(api.listCodebases).toHaveBeenCalled());

    expect(screen.getByText("负责人可留空")).toBeTruthy();
    expect(screen.queryByText("指派责任人，可留空")).toBeNull();
    const owner = screen.getByLabelText("负责人");
    expect(owner.closest("div")?.textContent).not.toContain("负责人可留空");
  });

  it("历史负责人不在成员列表时保留原值，不被静默清空", async () => {
    vi.spyOn(api, "listCodebases").mockResolvedValue([]);
    render(<RequirementConfigDialog {...baseProps()} requirement={{
      ...requirement, owner: "users:departed" as unknown as string,
    }} />);
    await waitFor(() => expect(api.listCodebases).toHaveBeenCalled());

    const owner = screen.getByLabelText("负责人") as HTMLSelectElement;
    expect(owner.value).toBe("users:departed");
    expect(Array.from(owner.options).some((o) => o.textContent?.includes("历史记录"))).toBe(true);
  });

  it("状态操作与代码库绑定同在配置弹窗、同为即时生效，归档按钮用破坏性变体", async () => {
    vi.spyOn(api, "listCodebases").mockResolvedValue([]);
    render(<RequirementConfigDialog {...baseProps()} />);
    await waitFor(() => expect(api.listCodebases).toHaveBeenCalled());

    expect(screen.getByText("代码库与状态操作")).toBeTruthy();
    expect(screen.getByText("状态与操作")).toBeTruthy();
    expect(screen.getAllByText("即时生效").length).toBeGreaterThan(0);
    const archive = screen.getByRole("button", { name: "归档" });
    expect(archive.className).toContain("bg-bad");
  });

  it("保存配置只提交配置字段，不带标题 / 正文 / 引用", async () => {
    const onSaveFields = vi.fn().mockResolvedValue(undefined);
    vi.spyOn(api, "listCodebases").mockResolvedValue([]);
    render(<RequirementConfigDialog {...baseProps()} onSaveFields={onSaveFields} />);
    await waitFor(() => expect(api.listCodebases).toHaveBeenCalled());

    // 改负责人 → 保存配置按钮可用
    fireEvent.change(screen.getByLabelText("负责人"), { target: { value: "users:fox" } });
    const save = screen.getByRole("button", { name: "保存配置" });
    expect(save).not.toBeDisabled();
    fireEvent.click(save);
    await waitFor(() => expect(onSaveFields).toHaveBeenCalledWith(
      "r1",
      expect.objectContaining({ owner: "users:fox" }),
    ));
    // 提交的 patch 里绝不出现 title / content / references
    const patch = onSaveFields.mock.calls[0][1];
    expect(patch).not.toHaveProperty("title");
    expect(patch).not.toHaveProperty("content");
    expect(patch).not.toHaveProperty("references");
  });
});
