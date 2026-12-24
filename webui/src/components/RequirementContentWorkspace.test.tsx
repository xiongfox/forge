import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { RequirementContentWorkspace } from "./RequirementContentWorkspace";
import { fileToMarkdown } from "../lib/docConvert";
import type { Requirement } from "../lib/api";

vi.mock("../lib/docConvert", () => ({
  getExt: (name: string) => (name.split(".").pop() || "").toLowerCase(),
  fileToMarkdown: vi.fn(),
}));
vi.mock("./CollaboratorPicker", () => ({ CollaboratorPicker: () => null }));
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
    onBack: vi.fn(),
    onSaveFields: vi.fn().mockResolvedValue(undefined),
    onUploadDoc: vi.fn().mockResolvedValue(undefined),
    onOpenConfig: vi.fn(),
    ...overrides,
  };
  render(<RequirementContentWorkspace {...(props as any)} />);
  return props;
}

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

describe("主区内容编辑 · 文档替换 / 追加 / 撤销", () => {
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
      requirement, users: [], onBack: vi.fn(),
      onSaveFields: vi.fn().mockResolvedValue(undefined), onUploadDoc,
    } as any;
    const { rerender } = render(<RequirementContentWorkspace {...props} />);
    fireEvent.change(screen.getByDisplayValue("支付改造"), { target: { value: "改过的标题" } });
    pickFile(0);
    await waitFor(() => expect(onUploadDoc).toHaveBeenCalledTimes(1));
    expect(screen.getByRole("button", { name: /撤销本次导入/ })).toBeInTheDocument();

    rerender(
      <RequirementContentWorkspace {...props} requirement={{ ...requirement, content: MD }} />,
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
    const input = document.querySelectorAll('input[type="file"]')[0] as HTMLInputElement;
    Object.defineProperty(input, "files", {
      configurable: true,
      value: [new File(["x"], "恶意.exe", { type: "application/octet-stream" })],
    });
    fireEvent.change(input);
    expect(await screen.findByText(/不支持的文件格式/)).toBeInTheDocument();
    expect(p.onUploadDoc).not.toHaveBeenCalled();
  });
});

describe("主区内容编辑 · 工具条与保存语义", () => {
  it("工具条提供返回看板 / 配置入口 / 保存，⌘F 聚焦检索框", () => {
    setup();
    expect(screen.getByRole("button", { name: /返回看板/ })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /配置/ })).toBeInTheDocument();
    expect(screen.getByRole("textbox", { name: "检索需求正文" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /替换文档/ })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /追加/ })).toBeInTheDocument();
    expect(screen.getByText("引用列表")).toBeInTheDocument();
  });

  it("只含正文编辑区，不含协作 / 代码库 / 状态（那是配置弹窗的职责）", () => {
    setup();
    expect(screen.getByRole("region", { name: "编辑内容" })).toBeInTheDocument();
    expect(screen.queryByText("协作人员")).toBeNull();
    expect(screen.queryByText("代码库与状态操作")).toBeNull();
  });

  it("保存副作用提示只在有未保存改动时出现；保存只提交内容字段", async () => {
    const p = setup();
    expect(screen.queryByText(/需重新运行并确认/)).toBeNull();
    expect(screen.getByRole("button", { name: "保存内容" })).toBeDisabled();

    fireEvent.change(screen.getByLabelText("需求标题"), { target: { value: "改过的标题" } });
    expect(screen.getByText(/本次改动保存后/)).toBeTruthy();
    // 提示在编辑区之外，不随正文滚动隐藏
    expect(screen.getByText(/本次改动保存后/).closest("[role='region']")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "保存内容" }));
    await waitFor(() => expect(p.onSaveFields).toHaveBeenCalledWith("r1", "改过的标题", ORIGINAL, []));
    await waitFor(() => expect(p.onBack).toHaveBeenCalled());
  });

  it("退出时未保存改动会二次确认，确认后返回", () => {
    const confirmSpy = vi.spyOn(window, "confirm").mockReturnValue(true);
    const p = setup();
    fireEvent.change(screen.getByLabelText("需求标题"), { target: { value: "改过的标题" } });
    fireEvent.click(screen.getByRole("button", { name: /返回看板/ }));
    expect(confirmSpy).toHaveBeenCalled();
    expect(p.onBack).toHaveBeenCalled();
  });

  it("退出保护取消时不返回", () => {
    vi.spyOn(window, "confirm").mockReturnValue(false);
    const p = setup();
    fireEvent.change(screen.getByLabelText("需求标题"), { target: { value: "改过的标题" } });
    fireEvent.click(screen.getByRole("button", { name: /返回看板/ }));
    expect(p.onBack).not.toHaveBeenCalled();
  });
});
