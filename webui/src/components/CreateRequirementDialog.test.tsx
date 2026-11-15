import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { CreateRequirementDialog } from "./CreateRequirementDialog";
import { fileToMarkdown } from "../lib/docConvert";

// 浏览器侧文档解析（mammoth / pdfjs-dist）不在单测范围：只固定「文件 → Markdown」结果。
vi.mock("../lib/docConvert", () => ({
  getExt: (name: string) => (name.split(".").pop() || "").toLowerCase(),
  fileToMarkdown: vi.fn(),
}));
vi.mock("./CollaboratorPicker", () => ({ CollaboratorPicker: () => null }));

const MD = "# PRD\n\n需求正文";
const SRC = "订单导出PRD.docx";

function docFile() {
  return new File(["x"], SRC, { type: "application/octet-stream" });
}

// getByDisplayValue 默认会归一化换行，多行 Markdown 必须直接读 textarea.value
function contentValue() {
  return (document.querySelector("textarea") as HTMLTextAreaElement).value;
}

function setup(overrides: Record<string, unknown> = {}) {
  const props = {
    open: true,
    onClose: vi.fn(),
    users: [],
    onCreate: vi.fn().mockResolvedValue({ id: "r-paste" }),
    onCreateFromDoc: vi.fn().mockResolvedValue({ id: "r-doc" }),
    onCreated: vi.fn(),
    ...overrides,
  };
  render(<CreateRequirementDialog {...(props as any)} />);
  return props;
}

function pickFile(index = 0) {
  const inputs = document.querySelectorAll('input[type="file"]');
  const input = inputs[index] as HTMLInputElement;
  Object.defineProperty(input, "files", { configurable: true, value: [docFile()] });
  fireEvent.change(input);
}

function submit() {
  fireEvent.click(screen.getByRole("button", { name: /创建并进入/ }));
}

beforeEach(() => {
  vi.mocked(fileToMarkdown).mockReset().mockResolvedValue(MD);
});

describe("新建需求 · 粘贴 / 上传文档双模式", () => {
  it("默认粘贴模式：提交走纯文本创建，不触发一步式上传", async () => {
    const p = setup();
    fireEvent.change(screen.getByPlaceholderText(/需求标题/), { target: { value: "手工需求" } });
    fireEvent.change(screen.getByPlaceholderText(/原始需求记录/), { target: { value: "手写正文" } });
    submit();
    await waitFor(() => expect(p.onCreate).toHaveBeenCalledWith("手工需求", "手写正文", []));
    expect(p.onCreateFromDoc).not.toHaveBeenCalled();
    expect(p.onCreated).toHaveBeenCalledWith("r-paste");
  });

  it("上传模式：文件名预填标题、解析结果可编辑、提交走一步式接口", async () => {
    const p = setup();
    fireEvent.click(screen.getByRole("button", { name: /上传文档/ }));
    pickFile();
    await waitFor(() => expect(screen.getByDisplayValue("订单导出PRD")).toBeInTheDocument());
    expect(contentValue()).toBe(MD);
    expect(screen.getByText(/1 份文档/)).toBeInTheDocument();
    submit();
    await waitFor(() =>
      expect(p.onCreateFromDoc).toHaveBeenCalledWith("订单导出PRD", MD, [], [SRC]));
    expect(p.onCreate).not.toHaveBeenCalled();
    expect(p.onCreated).toHaveBeenCalledWith("r-doc");
    expect(p.onClose).toHaveBeenCalled();
  });

  it("上传模式未选文件时阻止提交并给出明确提示", async () => {
    const p = setup();
    fireEvent.click(screen.getByRole("button", { name: /上传文档/ }));
    fireEvent.change(screen.getByPlaceholderText(/需求标题/), { target: { value: "T" } });
    fireEvent.change(screen.getByPlaceholderText(/这里会显示转换出的 Markdown/), { target: { value: "正文" } });
    submit();
    expect(await screen.findByText(/请先上传至少一份文档/)).toBeInTheDocument();
    expect(p.onCreateFromDoc).not.toHaveBeenCalled();
    expect(p.onCreated).not.toHaveBeenCalled();
  });

  it("一步式提交失败时保持弹窗打开、内容还在、错误可见（旧实现会先关窗）", async () => {
    const p = setup({
      onCreateFromDoc: vi.fn().mockRejectedValue(new Error("磁盘已满，已回滚创建")),
    });
    fireEvent.click(screen.getByRole("button", { name: /上传文档/ }));
    pickFile();
    await waitFor(() => expect(contentValue()).toBe(MD));
    submit();
    expect(await screen.findByText(/磁盘已满，已回滚创建/)).toBeInTheDocument();
    expect(p.onClose).not.toHaveBeenCalled();
    expect(p.onCreated).not.toHaveBeenCalled();
    expect(contentValue()).toBe(MD);
  });

  it("解析失败给出中文原因，不把坏数据交给后端", async () => {
    vi.mocked(fileToMarkdown).mockRejectedValueOnce(new Error("docx 结构损坏"));
    const p = setup();
    fireEvent.click(screen.getByRole("button", { name: /上传文档/ }));
    pickFile();
    expect(await screen.findByText(/解析文档失败：docx 结构损坏/)).toBeInTheDocument();
    expect(p.onCreateFromDoc).not.toHaveBeenCalled();
  });

  it("切换模式不丢已输入 / 已解析的正文", async () => {
    setup();
    fireEvent.change(screen.getByPlaceholderText(/原始需求记录/), { target: { value: "粘贴内容" } });
    fireEvent.click(screen.getByRole("button", { name: /上传文档/ }));
    pickFile();
    await waitFor(() => expect(contentValue()).toBe(MD));
    fireEvent.click(screen.getByRole("button", { name: /粘贴文本/ }));
    expect(screen.getByDisplayValue("粘贴内容")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /上传文档/ }));
    expect(contentValue()).toBe(MD);
  });
});
