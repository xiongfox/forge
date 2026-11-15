import { useState } from "react";
import { describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import {
  AcceptanceListEditor, compactAcceptance, parseAcceptance,
} from "./AcceptanceListEditor";

/**
 * 验收标准的展示 / 编辑契约：
 * - 结构化逐项（序号、条数、增删改），不再是一个大文本框或分号拼接的一行；
 * - 解析只按换行：中文条款里的逗号 / 分号是句内标点，旧实现会把一句话拆成两条；
 * - 编辑中的空项保留在界面上、不计入条数，保存前才清理。
 */

/** 受控包装：让组件像真实调用方那样把 onChange 写回 state。 */
function Harness({ initial = [] as string[], onChange }: {
  initial?: string[];
  onChange?: (next: string[]) => void;
}) {
  const [value, setValue] = useState(initial);
  return (
    <AcceptanceListEditor
      value={value}
      onChange={(next) => { setValue(next); onChange?.(next); }}
    />
  );
}

describe("验收标准解析契约", () => {
  it("中文逗号 / 分号不再被当成条款分隔符", () => {
    const raw = "产出包含 A、B，且必须逐条给出依据\n列出证据文件；并标注版本";
    expect(parseAcceptance(raw)).toEqual([
      "产出包含 A、B，且必须逐条给出依据",
      "列出证据文件；并标注版本",
    ]);
  });

  it("compact 只丢空项、不改顺序与内容", () => {
    expect(compactAcceptance([" A ", "", "B，含逗号", "  "]))
      .toEqual(["A", "B，含逗号"]);
  });
});

describe("验收标准编辑", () => {
  it("空态给一条可直接输入的占位行，输入后按数组回传", () => {
    const onChange = vi.fn();
    render(<Harness onChange={onChange} />);
    expect(screen.getByText("0 项")).toBeInTheDocument();
    const first = screen.getByRole("textbox", { name: "第 1 项验收标准" });
    fireEvent.change(first, { target: { value: "逐条给出合规结论" } });
    expect(onChange).toHaveBeenLastCalledWith(["逐条给出合规结论"]);
  });

  it("可添加 / 删除 / 上下移，序号始终从 1. 开始", () => {
    render(<Harness initial={["A", "B"]} />);
    expect(screen.getByText("2 项")).toBeInTheDocument();
    expect(screen.getByRole("textbox", { name: "第 1 项验收标准" })).toHaveValue("A");
    fireEvent.click(screen.getByRole("button", { name: "上移第 2 项验收标准" }));
    expect(screen.getByRole("textbox", { name: "第 1 项验收标准" })).toHaveValue("B");
    fireEvent.click(screen.getByRole("button", { name: /添加验收项/ }));
    expect(screen.getByText("2 项")).toBeInTheDocument();  // 空项不计入条数
    expect(screen.getByRole("textbox", { name: "第 3 项验收标准" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "删除第 3 项验收标准" }));
    expect(screen.queryByRole("textbox", { name: "第 3 项验收标准" })).toBeNull();
    expect(screen.getByText("1.")).toBeInTheDocument();
  });

  it("Enter 直接开下一项，空项按 Backspace 删除", () => {
    render(<Harness initial={["A"]} />);
    fireEvent.keyDown(screen.getByRole("textbox", { name: "第 1 项验收标准" }),
      { key: "Enter" });
    expect(screen.getByRole("textbox", { name: "第 2 项验收标准" })).toHaveValue("");
    fireEvent.keyDown(screen.getByRole("textbox", { name: "第 2 项验收标准" }),
      { key: "Backspace" });
    expect(screen.queryByRole("textbox", { name: "第 2 项验收标准" })).toBeNull();
  });

  it("粘贴多行一次拆成多条，换行不会塞进单个输入框", () => {
    const onChange = vi.fn();
    render(<Harness initial={["已有条款"]} onChange={onChange} />);
    fireEvent.paste(screen.getByRole("textbox", { name: "第 1 项验收标准" }), {
      clipboardData: { getData: () => "第一条\n第二条\n第三条" },
    });
    expect(onChange).toHaveBeenLastCalledWith([
      "已有条款", "第一条", "第二条", "第三条",
    ]);
  });

  it("空项与重复项当场提示，不阻断编辑", () => {
    render(<Harness initial={["A", "A", ""]} />);
    expect(screen.getByText(/2 项内容重复/)).toBeInTheDocument();
    expect(screen.getByText(/1 项为空/)).toBeInTheDocument();
    expect(screen.getByText("2 项")).toBeInTheDocument();
  });
});

describe("验收标准展示与默认对比", () => {
  it("只读模式是带序号的条目列表，不提供输入框", () => {
    render(<AcceptanceListEditor
      value={["产出包含 A、B，且必须逐条给出依据", "列出证据文件"]}
      compact
    />);
    expect(screen.getByText("2 项")).toBeInTheDocument();
    expect(screen.getByText("产出包含 A、B，且必须逐条给出依据")).toBeInTheDocument();
    expect(screen.queryByRole("textbox")).toBeNull();
    expect(screen.getByText("1.")).toBeInTheDocument();
  });

  it("空态明确说明没有逐条核对依据", () => {
    render(<AcceptanceListEditor value={[]} compact />);
    expect(screen.getByText(/未设置验收标准/)).toBeInTheDocument();
  });

  it("与 sdlc.yaml 默认逐条对照，标出新增与已移除", () => {
    render(<AcceptanceListEditor
      value={["沿用条款", "新增条款"]}
      defaultValue={["沿用条款", "被删条款"]}
      onChange={vi.fn()}
      showCompare
    />);
    const text = document.body.textContent || "";
    expect(text).toContain("对比 sdlc.yaml 默认 · 2 项");
    expect(text).toContain("1 新增 / 1 移除");
    expect(text).toContain("已移除");
    expect(text).toContain("新增");
  });
});
