// 生命周期区块的界面契约：不暴露存储格式、按提交语义分组、危险操作分级、
// 副作用提示只在真的有未保存改动时出现。
import { describe, it, expect, vi, afterEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { RequirementEditDialog } from "./RequirementEditDialog";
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
    onSave: vi.fn().mockResolvedValue(undefined),
    onUploadDoc: vi.fn().mockResolvedValue(undefined),
    onCloseRequirement: vi.fn().mockResolvedValue(undefined),
    onReopenRequirement: vi.fn().mockResolvedValue(undefined),
    onArchiveRequirement: vi.fn().mockResolvedValue(undefined),
  };
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("编辑需求弹窗 · 生命周期区块", () => {
  it("负责人从成员里选（显示姓名、存 id），不再暴露 users 表 record id", async () => {
    vi.spyOn(api, "listCodebases").mockResolvedValue([]);
    render(<RequirementEditDialog {...baseProps()} />);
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
    render(<RequirementEditDialog {...baseProps()} />);
    await waitFor(() => expect(api.listCodebases).toHaveBeenCalled());

    expect(screen.getByText("负责人可留空")).toBeTruthy();
    expect(screen.queryByText("指派责任人，可留空")).toBeNull();
    const owner = screen.getByLabelText("负责人");
    expect(owner.closest("div")?.textContent).not.toContain("负责人可留空");
  });

  it("历史负责人不在成员列表时保留原值，不被静默清空", async () => {
    vi.spyOn(api, "listCodebases").mockResolvedValue([]);
    render(<RequirementEditDialog {...baseProps()} requirement={{
      ...requirement, owner: "users:departed" as unknown as string,
    }} />);
    await waitFor(() => expect(api.listCodebases).toHaveBeenCalled());

    const owner = screen.getByLabelText("负责人") as HTMLSelectElement;
    expect(owner.value).toBe("users:departed");
    expect(Array.from(owner.options).some((o) => o.textContent?.includes("历史记录"))).toBe(true);
  });

  it("状态与操作独立成组，归档按钮用破坏性变体而非文字链接", async () => {
    vi.spyOn(api, "listCodebases").mockResolvedValue([]);
    render(<RequirementEditDialog {...baseProps()} />);
    await waitFor(() => expect(api.listCodebases).toHaveBeenCalled());

    expect(screen.getByText("状态与操作")).toBeTruthy();
    expect(screen.getByText("即时生效")).toBeTruthy();
    const archive = screen.getByRole("button", { name: "归档" });
    expect(archive.className).toContain("bg-bad");
  });

  it("保存副作用提示只在存在未保存改动时出现，文案落到本次改动", async () => {
    vi.spyOn(api, "listCodebases").mockResolvedValue([]);
    render(<RequirementEditDialog {...baseProps()} />);
    await waitFor(() => expect(api.listCodebases).toHaveBeenCalled());

    expect(screen.queryByText(/需重新运行并确认/)).toBeNull();
    fireEvent.change(screen.getByLabelText("需求标题"), { target: { value: "新标题" } });
    expect(screen.getByText(/本次改动保存后/)).toBeTruthy();
  });
});
