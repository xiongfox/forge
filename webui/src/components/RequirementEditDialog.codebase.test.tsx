import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { RequirementEditDialog } from "./RequirementEditDialog";
import { api, type CodebaseBinding, type Requirement, type User } from "../lib/api";

// 关联代码库已从独立 CodebaseDialog 并入「编辑需求」弹窗：这里锁住三件事——
// 区块确实在弹窗里、从代码库入口进来会展开并滚动到位、绑定变更按需求 id 回调且不参与 dirty。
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
    onSave: vi.fn().mockResolvedValue(undefined),
    onUploadDoc: vi.fn().mockResolvedValue(undefined),
  };
}

beforeEach(() => {
  vi.spyOn(api, "listCodebases").mockResolvedValue(cbs);
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("编辑需求弹窗 · 关联代码库区块", () => {
  it("普通「编辑」入口：区块存在但默认收起，并说明绑定即时生效", async () => {
    render(<RequirementEditDialog {...baseProps()} />);
    await waitFor(() => expect(api.listCodebases).toHaveBeenCalledWith("r1"));

    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(screen.getByText("关联代码库")).toBeInTheDocument();
    // 两种保存语义必须物理分区并各自带徽标，不能只靠 11px 灰字说明
    expect(screen.getByText("需求内容")).toBeInTheDocument();
    expect(screen.getByText("统一保存")).toBeInTheDocument();
    expect(screen.getByText("即时生效的设置")).toBeInTheDocument();
    expect(screen.getByText("无需点保存")).toBeInTheDocument();
    // footer 显式给出当前保存状态
    expect(screen.getByText("内容已是最新")).toBeInTheDocument();
    // 收起态不渲染新增表单
    expect(screen.queryByPlaceholderText(/git 地址，如/)).toBeNull();
    expect(screen.getByText(/即时生效，不随下方/)).toBeInTheDocument();
  });

  it("从关联代码库入口打开：自动展开，展示已绑定库与新增表单", async () => {
    render(<RequirementEditDialog {...baseProps()} initialCodebasesExpanded />);

    expect(await screen.findByText("order-service")).toBeInTheDocument();
    expect(screen.getByPlaceholderText(/git 地址，如/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "绑定" })).toBeInTheDocument();
  });

  it("新增绑定即时落库：回调携带编辑目标需求 id，且不让「保存修改」变脏", async () => {
    const onCodebasesChanged = vi.fn();
    const onCodebasesChange = vi.fn();
    const addSpy = vi.spyOn(api, "addCodebase").mockResolvedValue({} as never);

    render(
      <RequirementEditDialog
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
    // 绑定不参与标题 / 正文 / 引用 / 协作人员的 dirty 计算
    expect(screen.getByRole("button", { name: "保存修改" })).toBeDisabled();
  });

  it("从代码库入口打开时把区块滚进视口（正文 textarea 很长，不滚会看不见）", async () => {
    const scrollIntoView = vi.fn();
    vi.stubGlobal("requestAnimationFrame", (cb: FrameRequestCallback) => { cb(0); return 1; });
    vi.stubGlobal("cancelAnimationFrame", () => {});
    Object.defineProperty(Element.prototype, "scrollIntoView", {
      configurable: true,
      value: scrollIntoView,
    });

    render(<RequirementEditDialog {...baseProps()} initialCodebasesExpanded />);

    await waitFor(() => expect(scrollIntoView).toHaveBeenCalled());
    await waitFor(() => expect(api.listCodebases).toHaveBeenCalledWith("r1"));
    delete (Element.prototype as unknown as { scrollIntoView?: unknown }).scrollIntoView;
  });

  it("普通「编辑」入口不触发滚动定位", async () => {
    const scrollIntoView = vi.fn();
    vi.stubGlobal("requestAnimationFrame", (cb: FrameRequestCallback) => { cb(0); return 1; });
    vi.stubGlobal("cancelAnimationFrame", () => {});
    Object.defineProperty(Element.prototype, "scrollIntoView", {
      configurable: true,
      value: scrollIntoView,
    });

    render(<RequirementEditDialog {...baseProps()} />);

    await waitFor(() => expect(api.listCodebases).toHaveBeenCalledWith("r1"));
    expect(scrollIntoView).not.toHaveBeenCalled();
    delete (Element.prototype as unknown as { scrollIntoView?: unknown }).scrollIntoView;
  });
});
