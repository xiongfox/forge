import { describe, it, expect, vi, afterEach } from "vitest";
import mermaid from "mermaid";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { Mermaid } from "./Mermaid";

/**
 * 阶段产出内 Mermaid 图的全屏查看契约：
 * ① 渲染成功才给「放大」入口，失败时仍只有「修正此图」；
 * ② 查看层复用卡片里那份 SVG，不二次 render；
 * ③ 缩放按钮改变视图 transform，Esc 关闭且不影响原图。
 *
 * jsdom 下 mermaid 渲染必失败（无 SVG getBBox），按既有测试惯例 mock 成固定 SVG。
 */
vi.mock("mermaid", () => ({
  default: {
    initialize: vi.fn(),
    render: vi.fn((id: string) => Promise.resolve({
      svg: `<svg viewBox="0 0 200 80" data-render-id="${id}"><rect width="200" height="80" /></svg>`,
    })),
  },
}));

const renderMock = vi.mocked(mermaid.render);
const okSvg = (id: string) => Promise.resolve({
  svg: `<svg viewBox="0 0 200 80" data-render-id="${id}"><rect width="200" height="80" /></svg>`,
}) as any;

afterEach(() => {
  cleanup();
  renderMock.mockReset();
  renderMock.mockImplementation(okSvg);
});

const CHART = "flowchart LR\n  A --> B";

async function renderChartOk() {
  render(<Mermaid chart={CHART} />);
  await waitFor(() => expect(screen.getByTestId("mermaid-canvas").innerHTML).toContain("<svg"));
}

describe("Mermaid · 全屏放大查看", () => {
  it("渲染成功后提供放大入口，查看层复用同一份 SVG", async () => {
    await renderChartOk();
    const callsAfterCard = renderMock.mock.calls.length;

    fireEvent.click(screen.getByRole("button", { name: "放大" }));

    expect(screen.getByRole("dialog")).toBeTruthy();
    expect(screen.getByText("图表全屏查看")).toBeTruthy();
    expect(screen.getByTestId("mermaid-zoom-content").innerHTML).toContain("data-render-id");
    expect(screen.getByText(/滚轮缩放/)).toBeTruthy();
    // 查看层不触发第二次 mermaid.render
    expect(renderMock.mock.calls.length).toBe(callsAfterCard);
  });

  it("放大 / 缩小 / 百分比重置改变视图比例", async () => {
    await renderChartOk();
    fireEvent.click(screen.getByRole("button", { name: "放大" }));
    const content = screen.getByTestId("mermaid-zoom-content");

    fireEvent.click(screen.getByRole("button", { name: "放大图表" }));
    await waitFor(() => expect(content.style.transform).toContain("scale(1.25)"));
    fireEvent.click(screen.getByRole("button", { name: "放大图表" }));
    await waitFor(() => expect(content.style.transform).toContain("scale(1.5625)"));
    fireEvent.click(screen.getByRole("button", { name: "缩小图表" }));
    await waitFor(() => expect(content.style.transform).toContain("scale(1.25)"));
    fireEvent.click(screen.getByTitle("点击恢复 100%"));
    await waitFor(() => expect(content.style.transform).toContain("scale(1)"));
  });

  it("Esc 关闭查看层，卡片内原图仍在", async () => {
    await renderChartOk();
    fireEvent.click(screen.getByRole("button", { name: "放大" }));
    expect(screen.getByRole("dialog")).toBeTruthy();

    fireEvent.keyDown(window, { key: "Escape" });

    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.getByTestId("mermaid-canvas").innerHTML).toContain("<svg");
  });

  it("渲染失败时只给修正入口，不出现放大按钮", async () => {
    renderMock.mockRejectedValue(new Error("bad graph"));
    render(<Mermaid chart={CHART} />);

    await waitFor(() => expect(screen.getByText(/Mermaid 渲染失败/)).toBeTruthy());
    expect(screen.queryByRole("button", { name: "放大" })).toBeNull();
    expect(screen.getByRole("button", { name: "修正此图" })).toBeTruthy();
  });
});
