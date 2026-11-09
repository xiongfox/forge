import { describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import { SystemCombobox } from "./SystemCombobox";

const OPTIONS = ["订单系统", "支付系统", "POS终端"];

function setup(value: string, onChange = vi.fn()) {
  const utils = render(
    <SystemCombobox
      label="调用方（发起方 / MQ producer）"
      value={value}
      onChange={onChange}
      options={OPTIONS}
      listId="test-options"
    />,
  );
  // input[list] 的隐式 role 在 dom-accessibility-api 不同版本可能是 textbox / combobox，
  // 用 placeholder 定位更稳（避免依赖 role 推断）。
  const input = screen.getByPlaceholderText("选择或手动输入系统名") as HTMLInputElement;
  return { ...utils, input, onChange };
}

describe("SystemCombobox", () => {
  it("渲染下拉候选（datalist）并保留可输入的 input", () => {
    const { input } = setup("");
    expect(input.tagName).toBe("INPUT");
    expect(input.getAttribute("list")).toBe("test-options");
    const dl = document.getElementById("test-options") as HTMLDataListElement;
    expect(dl).toBeTruthy();
    expect(Array.from(dl.options).map((o) => o.value)).toEqual(OPTIONS);
  });

  it("可手动输入列表外的外部系统名，并给出外部系统提示", () => {
    const onChange = vi.fn();
    const { input } = setup("", onChange);
    fireEvent.change(input, { target: { value: "冶商渠道" } });
    expect(onChange).toHaveBeenCalledWith("冶商渠道");
  });

  it("预填列表外的外部名能正常显示（原 select 会显示空白）", () => {
    const { input } = setup("冶商渠道");
    expect(input.value).toBe("冶商渠道");
    expect(screen.getByText(/列表外名称按外部系统记录/)).toBeInTheDocument();
  });

  it("值命中候选时不显示外部系统提示", () => {
    setup("支付系统");
    expect(screen.queryByText(/列表外名称按外部系统记录/)).not.toBeInTheDocument();
    expect(screen.getByText(/可从列表选择，也可直接输入新系统名/)).toBeInTheDocument();
  });

  it("空值不误报外部系统", () => {
    setup("   ");
    expect(screen.queryByText(/列表外名称按外部系统记录/)).not.toBeInTheDocument();
  });
});
