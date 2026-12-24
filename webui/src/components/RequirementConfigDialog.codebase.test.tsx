import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { RequirementConfigDialog } from "./RequirementConfigDialog";
import { api, type CodebaseBinding, type Requirement, type User } from "../lib/api";

// 需求配置弹窗里的关联代码库区块：锁住三件事——区块确实在弹窗里、
// 从代码库入口进来会展开并滚动到位、绑定变更按需求 id 回调且不参与配置 dirty。
const requirement: Requirement = {
  id: "r1",
  name: "支付回调幂等性改造",
  content: "回调链路缺少幂等键",
  references: [],
  collaborators: [],
};
const cbs: CodebaseBinding[] = [
  { id: "cb1", name: "order-service", git_url: "git@example.com/order.git", branch: "main" },
];

function baseProps() {
  return {
    requirement,
    users: [] as User[],
    onClose: vi.fn(),
    onSaveFields: vi.fn().mockResolvedValue(undefined),
  };
}

beforeEach(() => {
  vi.spyOn(api, "listCodebases").mockResolvedValue(cbs);
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("需求配置弹窗 · 关联代码库区块", () => {
  it("配置弹窗只放属性与代码库 / 状态，不含正文编辑区", async () => {
    render(<RequirementConfigDialog {...baseProps()} />);
    await waitFor(() => expect(api.listCodebases).toHaveBeenCalledWith("r1"));

    expect(screen.getByRole("dialog", { name: "需求配置" })).toBeInTheDocument();
    // 配置弹窗里没有正文 textarea / 检索框——那是主区内容编辑视图的职责
    expect(screen.queryByLabelText("需求原文")).toBeNull();
    expect(screen.queryByLabelText("检索需求正文")).toBeNull();
    // 代码库与状态都即时生效，不随「保存配置」提交
    expect(screen.getByText("无需点保存")).toBeInTheDocument();
    expect(screen.getByText(/不随「保存配置」提交/)).toBeInTheDocument();
    // footer 显式给出配置保存状态，按钮文案是「保存配置」
    expect(screen.getByText("配置已是最新")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "保存配置" })).toBeDisabled();
    // 收起态不渲染新增表单
    expect(screen.queryByPlaceholderText(/git 地址，如/)).toBeNull();
  });

  it("从关联代码库入口打开：自动展开，展示已绑定库与新增表单", async () => {
    render(<RequirementConfigDialog {...baseProps()} initialCodebasesExpanded />);

    expect(await screen.findByText("order-service")).toBeInTheDocument();
    expect(screen.getByPlaceholderText(/git 地址，如/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "绑定" })).toBeInTheDocument();
  });

  it("新增绑定即时落库：回调携带目标需求 id，且不让「保存配置」变脏", async () => {
    const onCodebasesChanged = vi.fn();
    const onCodebasesChange = vi.fn();
    const addSpy = vi.spyOn(api, "addCodebase").mockResolvedValue({} as never);

    render(
      <RequirementConfigDialog
        {...baseProps()}
        initialCodebasesExpanded
        onCodebasesChanged={onCodebasesChanged}
        onCodebasesChange={onCodebasesChange}
      />,
    );

    fireEvent.change(screen.getByPlaceholderText(/git 地址，如/), {
      target: { value: "git@example.com/pay.git" },
    });
    fireEvent.click(screen.getByRole("button", { name: "绑定" }));

    await waitFor(() => expect(onCodebasesChanged).toHaveBeenCalledWith("r1"));
    expect(addSpy).toHaveBeenCalledWith(
      "r1",
      expect.objectContaining({ git_url: "git@example.com/pay.git" }),
    );
    expect(onCodebasesChange).toHaveBeenCalledWith("r1", cbs);
    expect(screen.getByRole("button", { name: "保存配置" })).toBeDisabled();
  });

  it("从代码库入口打开时把区块滚进视口", async () => {
    const scrollIntoView = vi.fn();
    vi.stubGlobal("requestAnimationFrame", (cb: FrameRequestCallback) => { cb(0); return 1; });
    vi.stubGlobal("cancelAnimationFrame", () => {});
    Object.defineProperty(Element.prototype, "scrollIntoView", {
      configurable: true,
      value: scrollIntoView,
    });

    render(<RequirementConfigDialog {...baseProps()} initialCodebasesExpanded />);

    await waitFor(() => expect(scrollIntoView).toHaveBeenCalled());
    await waitFor(() => expect(api.listCodebases).toHaveBeenCalledWith("r1"));
    delete (Element.prototype as unknown as { scrollIntoView?: unknown }).scrollIntoView;
  });

  it("普通「配置」入口不触发滚动定位", async () => {
    const scrollIntoView = vi.fn();
    vi.stubGlobal("requestAnimationFrame", (cb: FrameRequestCallback) => { cb(0); return 1; });
    vi.stubGlobal("cancelAnimationFrame", () => {});
    Object.defineProperty(Element.prototype, "scrollIntoView", {
      configurable: true,
      value: scrollIntoView,
    });

    render(<RequirementConfigDialog {...baseProps()} />);

    await waitFor(() => expect(api.listCodebases).toHaveBeenCalledWith("r1"));
    expect(scrollIntoView).not.toHaveBeenCalled();
    delete (Element.prototype as unknown as { scrollIntoView?: unknown }).scrollIntoView;
  });
});
