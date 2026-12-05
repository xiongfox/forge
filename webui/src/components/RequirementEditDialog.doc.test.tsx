import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { RequirementEditDialog } from "./RequirementEditDialog";
import { fileToMarkdown } from "../lib/docConvert";
import type { Requirement } from "../lib/api";

vi.mock("../lib/docConvert", () => ({
  getExt: (name: string) => (name.split(".").pop() || "").toLowerCase(),
  fileToMarkdown: vi.fn(),
}));
vi.mock("./CollaboratorPicker", () => ({ CollaboratorPicker: () => null }));
vi.mock("./CodebasePanel", () => ({ CodebasePanel: () => null }));
vi.mock("./CitationTooltip", () => ({ CitationTooltip: () => null }));
vi.mock("./CitationList", () => ({ CitationList: () => null }));

const MD = "# PRD\n\n需求正文";
const SRC = "补充PRD.docx";
const ORIGINAL = "原有正文";
const requirement: Requirement = {
  id: "r1", name: "支付改造", content: ORIGINAL,
  references: [], collaborators: [],
};

function setup(overrides: Record<string, unknown> = {}) {
  const props = {
    requirement,
    users: [],
    onClose: vi.fn(),
    onSave: vi.fn().mockResolvedValue(undefined),
    onUploadDoc: vi.fn().mockResolvedValue(undefined),
    ...overrides,
  };
  render(<RequirementEditDialog {...(props as any)} />);
  return props;
}

// getByDisplayValue 默认会归一化换行，多行 Markdown 必须直接读 textarea.value
function contentValue() {
  return (document.querySelector("textarea") as HTMLTextAreaElement).value;
}

function pickFile(index: 0 | 1) {
  const inputs = document.querySelectorAll('input[type="file"]');
  const input = inputs[index] as HTMLInputElement;
  Object.defineProperty(input, "files", {
    configurable: true,
    value: [new File(["x"], SRC, { type: "application/octet-stream" })],
  });
  fireEvent.change(input);
}

beforeEach(() => {
  vi.mocked(fileToMarkdown).mockReset().mockResolvedValue(MD);
});
afterEach(() => vi.restoreAllMocks());

describe("编辑需求 · 文档替换 / 追加 / 撤销", () => {
  it("替换文档：即时落盘，正文被解析结果覆盖", async () => {
    const p = setup();
    pickFile(0);
    await waitFor(() => expect(p.onUploadDoc).toHaveBeenCalledWith("r1", MD, SRC));
    expect(contentValue()).toBe(MD);
    expect(screen.getByText(/已替换文档/)).toBeInTheDocument();
  });

  it("追加文档：原文保留，解析结果接在分隔线之后", async () => {
    const p = setup();
    pickFile(1);
    const expected = `${ORIGINAL}\n\n---\n\n${MD.trim()}\n`;
    await waitFor(() => expect(p.onUploadDoc).toHaveBeenCalledWith("r1", expected, SRC));
    expect(screen.getByText(/已追加文档/)).toBeInTheDocument();
  });

  it("撤销：正文与落盘文件一起还原到导入前", async () => {
    const p = setup();
    pickFile(0);
    await waitFor(() => expect(p.onUploadDoc).toHaveBeenCalledTimes(1));
    fireEvent.click(screen.getByRole("button", { name: /撤销本次导入/ }));
    await waitFor(() =>
      expect(p.onUploadDoc).toHaveBeenLastCalledWith("r1", ORIGINAL, "撤销导入"));
    expect(contentValue()).toBe(ORIGINAL);
    expect(screen.queryByText(/已替换文档/)).toBeNull();
  });

  it("空需求首次导入也能撤销（空串是合法基线）", async () => {
    const p = setup({ requirement: { ...requirement, content: "" } });
    pickFile(0);
    await waitFor(() => expect(p.onUploadDoc).toHaveBeenCalledTimes(1));
    fireEvent.click(screen.getByRole("button", { name: /撤销本次导入/ }));
    await waitFor(() =>
      expect(p.onUploadDoc).toHaveBeenLastCalledWith("r1", "", "撤销导入"));
    expect(contentValue()).toBe("");
  });

  it("导入后父级重建 requirement 对象：不重置表单、不清撤销入口", async () => {
    const onUploadDoc = vi.fn().mockResolvedValue(undefined);
    const props = {
      requirement, users: [], onClose: vi.fn(),
      onSave: vi.fn().mockResolvedValue(undefined), onUploadDoc,
    } as any;
    const { rerender } = render(<RequirementEditDialog {...props} />);
    fireEvent.change(screen.getByDisplayValue("支付改造"), { target: { value: "改过的标题" } });
    pickFile(0);
    await waitFor(() => expect(onUploadDoc).toHaveBeenCalledTimes(1));
    expect(screen.getByRole("button", { name: /撤销本次导入/ })).toBeInTheDocument();

    // 模拟 applyDocUpload 的 prev.map：同 id、全新对象引用（旧 effect 依赖整个对象会全量重置）
    rerender(
      <RequirementEditDialog {...props} requirement={{ ...requirement, content: MD }} />,
    );

    expect(screen.getByDisplayValue("改过的标题")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /撤销本次导入/ })).toBeInTheDocument();
  });

  it("落盘失败时不改正文，错误可见", async () => {
    const p = setup({
      onUploadDoc: vi.fn().mockRejectedValue(new Error("文档超出 20MB 上限")),
    });
    pickFile(0);
    expect(await screen.findByText(/导入文档失败：文档超出 20MB 上限/)).toBeInTheDocument();
    expect(contentValue()).toBe(ORIGINAL);
    expect(screen.queryByText(/已替换文档/)).toBeNull();
  });

  it("正文检索无命中给出文字结果，而不是含义不清的 0/0", () => {
    setup();
    fireEvent.change(screen.getByRole("textbox", { name: "检索需求正文" }), {
      target: { value: "完全不存在的关键词" },
    });
    expect(screen.getByText("无匹配")).toBeInTheDocument();
  });

  it("不支持的格式在解析层被拦，不会请求后端", async () => {
    vi.mocked(fileToMarkdown).mockReset();
    const p = setup();
    const inputs = document.querySelectorAll('input[type="file"]');
    const input = inputs[0] as HTMLInputElement;
    Object.defineProperty(input, "files", {
      configurable: true,
      value: [new File(["x"], "恶意.exe", { type: "application/octet-stream" })],
    });
    fireEvent.change(input);
    expect(await screen.findByText(/不支持的文件格式/)).toBeInTheDocument();
    expect(p.onUploadDoc).not.toHaveBeenCalled();
  });
});

describe("编辑需求 · 布局与元信息", () => {
  it("顶部摘要条展示需求 ID / 协作 / 引用 / 正文字数，进入弹窗即有上下文", () => {
    setup();
    expect(screen.getByText("需求 ID")).toBeInTheDocument();
    // requirement.id="r1" → 缩写为 "r1"
    expect(screen.getByText("r1")).toBeInTheDocument();
    expect(screen.getByText("协作")).toBeInTheDocument();
    expect(screen.getByText("引用")).toBeInTheDocument();
    expect(screen.getByText("正文")).toBeInTheDocument();
    // 正文字数在摘要条与工具栏各出现一处（「原有正文」4 字）
    expect(screen.getAllByText(/字$/).length).toBeGreaterThanOrEqual(2);
  });

  it("原文区整合为编辑器工具栏：检索框与文档导入（替换/追加）同在区块内", () => {
    setup();
    expect(screen.getByRole("textbox", { name: "检索需求正文" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /替换文档/ })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /追加/ })).toBeInTheDocument();
    // 引用列表 / 协作人员带有数量徽标
    expect(screen.getByText("引用列表")).toBeInTheDocument();
    expect(screen.getByText("协作人员")).toBeInTheDocument();
  });

  it("保存副作用提示只在有未保存改动时出现，且位于「即时生效的设置」之前", () => {
    setup();
    // 常驻警告等于没有警告：无改动时不显示，改了内容才出现并说明因果。
    expect(screen.queryByText(/需重新运行并确认/)).toBeNull();
    fireEvent.change(screen.getByLabelText("需求标题"), { target: { value: "改过的标题" } });
    const callout = screen.getByText(/本次改动保存后/);
    const instant = screen.getByText("即时生效的设置");
    expect(callout.compareDocumentPosition(instant, Node.DOCUMENT_POSITION_FOLLOWING) &
      Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });
});
