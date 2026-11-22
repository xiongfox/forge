import { describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import { CommandPalette, type PaletteCommand } from "./CommandPalette";

// 组件层只测「键盘能不能用、过滤是否生效、选中项是否唯一」——
// 检索排序的细节交给 lib/commandPalette.test.ts，两层各测各的。
function cmd(id: string, title: string, group: string, run = vi.fn(), hint?: string): PaletteCommand {
  return { id, title, group, hint, run };
}

describe("CommandPalette", () => {
  it("关闭时不渲染任何内容", () => {
    const { container } = render(
      <CommandPalette open={false} onClose={() => {}} commands={[cmd("a", "新建需求", "操作")]} />,
    );
    expect(container).toBeEmptyDOMElement();
  });

  it("打开后按分组列出命令，输入关键词即过滤", () => {
    const commands = [
      cmd("a", "新建需求", "操作"),
      cmd("b", "进入专注模式", "操作"),
      cmd("r1", "登录鉴权改造", "需求"),
    ];
    render(<CommandPalette open onClose={() => {}} commands={commands} />);
    expect(screen.getByText("新建需求")).toBeInTheDocument();
    expect(screen.getByText("登录鉴权改造")).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText("搜索需求或执行命令"), { target: { value: "专注" } });
    expect(screen.getByText("进入专注模式")).toBeInTheDocument();
    expect(screen.queryByText("登录鉴权改造")).not.toBeInTheDocument();
  });

  it("无匹配时给出空态而不是空白列表", () => {
    render(<CommandPalette open onClose={() => {}} commands={[cmd("a", "新建需求", "操作")]} />);
    fireEvent.change(screen.getByLabelText("搜索需求或执行命令"), { target: { value: "zzz" } });
    expect(screen.getByText(/没有匹配的/)).toBeInTheDocument();
  });

  it("空输入无预选，Enter 不误触发操作项；↓ 后才执行", () => {
    const runA = vi.fn();
    const runB = vi.fn();
    const onClose = vi.fn();
    render(
      <CommandPalette
        open
        onClose={onClose}
        commands={[cmd("a", "新建需求", "操作", runA), cmd("b", "进入专注模式", "操作", runB)]}
      />,
    );
    const input = screen.getByLabelText("搜索需求或执行命令");
    // 空输入时直接回车：既不执行也不关闭，杜绝误建需求
    fireEvent.keyDown(input, { key: "Enter" });
    expect(runA).not.toHaveBeenCalled();
    expect(runB).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();
    // ↓ 选中第一项后 Enter 执行并关闭
    fireEvent.keyDown(input, { key: "ArrowDown" });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(runA).toHaveBeenCalledTimes(1);
    expect(onClose).toHaveBeenCalledTimes(1);
    // ↑ 从第一条环绕到最后一条，执行的是 runB
    fireEvent.keyDown(input, { key: "ArrowUp" });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(runB).toHaveBeenCalledTimes(1);
  });

  it("输入关键词后自动选中首项，Enter 直接执行匹配命令", () => {
    const run = vi.fn();
    render(
      <CommandPalette
        open
        onClose={() => {}}
        commands={[cmd("a", "新建需求", "操作"), cmd("b", "登录鉴权改造", "需求", run)]}
      />,
    );
    const input = screen.getByLabelText("搜索需求或执行命令");
    fireEvent.change(input, { target: { value: "鉴权" } });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(run).toHaveBeenCalledTimes(1);
  });

  it("↑ 从无预选态直接跳到最后一项", () => {
    const runA = vi.fn();
    const runB = vi.fn();
    render(
      <CommandPalette
        open
        onClose={() => {}}
        commands={[cmd("a", "新建需求", "操作", runA), cmd("b", "进入专注模式", "操作", runB)]}
      />,
    );
    const input = screen.getByLabelText("搜索需求或执行命令");
    fireEvent.keyDown(input, { key: "ArrowUp" });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(runA).not.toHaveBeenCalled();
    expect(runB).toHaveBeenCalledTimes(1);
  });

  it("Esc 关闭面板且不执行任何命令", () => {
    const run = vi.fn();
    const onClose = vi.fn();
    render(<CommandPalette open onClose={onClose} commands={[cmd("a", "新建需求", "操作", run)]} />);
    fireEvent.keyDown(screen.getByLabelText("搜索需求或执行命令"), { key: "Escape" });
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(run).not.toHaveBeenCalled();
  });

  it("搜索框不叠加全局焦点环，选中行用状态色而非纯淡色", () => {
    render(
      <CommandPalette
        open
        onClose={() => {}}
        commands={[cmd("a", "新建需求", "操作"), cmd("b", "登录鉴权改造", "需求")]}
      />,
    );
    // 与面板头部融为一体的裸输入框：显式退出全局 outline 兜底，否则会套出悬空直角蓝框
    expect(screen.getByLabelText("搜索需求或执行命令").className)
      .toContain("focus-visible:outline-none");
    fireEvent.keyDown(screen.getByLabelText("搜索需求或执行命令"), { key: "ArrowDown" });
    const selected = screen.getAllByRole("option")
      .find((el) => el.getAttribute("aria-selected") === "true");
    expect(selected?.className).toContain("bg-info-soft");
    expect(selected?.className).toContain("border-info-line");
    // 分组用 role=group 标注，listbox 的语义结构完整
    expect(screen.getAllByRole("group").length).toBeGreaterThan(0);
  });

  it("选中态唯一（aria-selected 只在一行上为 true）", () => {
    render(
      <CommandPalette
        open
        onClose={() => {}}
        commands={[cmd("a", "新建需求", "操作"), cmd("b", "提示词维护", "操作")]}
      />,
    );
    // 打开时无预选（避免回车误建单）
    expect(screen.getAllByRole("option").filter((el) => el.getAttribute("aria-selected") === "true"))
      .toHaveLength(0);
    // ↓ 之后恰好一行选中，且是第一项
    fireEvent.keyDown(screen.getByLabelText("搜索需求或执行命令"), { key: "ArrowDown" });
    const selected = screen.getAllByRole("option").filter((el) => el.getAttribute("aria-selected") === "true");
    expect(selected).toHaveLength(1);
    expect(selected[0]).toHaveTextContent("新建需求");
  });
});
