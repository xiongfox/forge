import { describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { MarkdownView } from "./MarkdownView";
import { markPendingConfirmed } from "../lib/pendingMark";
import type { PendingItem } from "../lib/api";

// 真实文档结构：两个「待确认事项」章节 + 两个「已确认事项」章节（模型分两次产出合并），
// 且 - [ ] / - [x] 混排。用于验证交互卡片渲染与「采纳 / 确认」按钮回调。
const DOC = `# 设计文档

## 一、背景
正文若干。

## 待确认事项

- [ ] 控制器实际路径需确认
  - 建议：在 api 目录搜索
  - 影响：影响改动点定位
- [x] 终端类型枚举新增 SELF_POS
  - 决策意见：确认新增

## 已确认事项

- [x] 不新增 API 端点
  - 决策意见：沿用现有端点

## 九、前端结论

## 待确认事项

- [ ] Tab 切换后 URL 是否带 terminalType
  - 建议：是，带 Query 参数

## 已确认事项

- [x] 使用 Tab 而非下拉
  - 决策意见：使用 Tab
`;

const PENDING: PendingItem[] = [
  { text: "控制器实际路径需确认", suggestion: "在 api 目录搜索", impact: "影响改动点定位" },
  { text: "Tab 切换后 URL 是否带 terminalType", suggestion: "是，带 Query 参数" },
];
const CONFIRMED: PendingItem[] = [
  { text: "不新增 API 端点", decision: "沿用现有端点" },
  { text: "使用 Tab 而非下拉", decision: "使用 Tab" },
];

function setup(onAdopt = vi.fn()) {
  const utils = render(
    <MarkdownView
      content={DOC}
      pendingItems={PENDING}
      confirmedItems={CONFIRMED}
      onAdoptPending={onAdopt}
    />
  );
  return { ...utils, onAdopt };
}

describe("MarkdownView 待确认事项交互", () => {
  it("后端权威列表渲染：每个待确认项只出现一次，且采纳按钮可点击并回传原文", () => {
    const { onAdopt } = setup();
    const adoptBtns = screen.getAllByRole("button", { name: "采纳" });
    // 两个待确认项各一个单条采纳按钮（批量「全部采纳」按钮名称不同，不在此列）
    expect(adoptBtns).toHaveLength(2);
    adoptBtns.forEach((b) => expect((b as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(adoptBtns[0]);
    expect(onAdopt).toHaveBeenCalledWith("控制器实际路径需确认", undefined);
  });

  it("批量采纳：一次点击确认全部非 needs_input 事项", async () => {
    const { onAdopt } = setup();
    const batchBtn = screen.getByRole("button", { name: /全部采纳/ });
    expect(batchBtn.textContent).toContain("全部采纳（2）");
    fireEvent.click(batchBtn);
    await waitFor(() => expect(onAdopt).toHaveBeenCalledTimes(2));
    expect(onAdopt).toHaveBeenCalledWith("控制器实际路径需确认");
    expect(onAdopt).toHaveBeenCalledWith("Tab 切换后 URL 是否带 terminalType");
  });

  it("「确认此项」按钮可点击并回传事项原文", () => {
    const { onAdopt } = setup();
    // 已确认区默认折叠：先展开才看得到「重新确认」入口
    fireEvent.click(screen.getByRole("button", { name: /已确认事项/ }));
    const confirmBtns = screen.getAllByRole("button", { name: /确认此项|重新确认|确认并提交/ });
    // 待确认 2 项 + 已确认 2 项（重新确认）
    expect(confirmBtns.length).toBeGreaterThanOrEqual(4);
    const first = confirmBtns.find((b) => b.textContent?.includes("确认此项"))!;
    expect((first as HTMLButtonElement).disabled).toBe(false);
    fireEvent.click(first);
    expect(onAdopt).toHaveBeenCalledWith("控制器实际路径需确认", undefined);
  });

  it("已确认事项默认折叠，待确认区仍默认展开（占屏收敛）", () => {
    setup();
    const toggle = screen.getByRole("button", { name: /已确认事项/ });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(toggle.textContent).toContain("已确认（2 项）");
    // 已确认卡片与决策意见均未渲染
    expect(screen.queryByText("不新增 API 端点")).toBeNull();
    expect(screen.queryByText("沿用现有端点")).toBeNull();
    // 待确认区照常展开
    expect(screen.getAllByRole("button", { name: "采纳" })).toHaveLength(2);
  });

  it("点击标题行展开已确认事项，再点收起，重新确认入口随折叠隐藏", () => {
    setup();
    const toggle = screen.getByRole("button", { name: /已确认事项/ });
    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByText("不新增 API 端点")).toBeInTheDocument();
    expect(screen.getAllByRole("button", { name: /重新确认|确认并提交/ }).length)
      .toBeGreaterThanOrEqual(2);
    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByText("不新增 API 端点")).toBeNull();
  });

  it("只读场景（未传 onAdoptPending）：按钮禁用 / 不渲染", () => {
    render(<MarkdownView content={DOC} pendingItems={PENDING} confirmedItems={CONFIRMED} />);
    const adoptBtns = screen.queryAllByRole("button", { name: /采纳/ });
    expect(adoptBtns.every((b) => (b as HTMLButtonElement).disabled)).toBe(true);
    expect(screen.queryByRole("button", { name: /确认此项/ })).toBeNull();
  });

  it("后端返回空 pendingItems 时回落文档解析，采纳入口不消失", () => {
    // 回归：曾因「后端列表优先且空数组不回退」导致待确认区显示「0 项」、采纳按钮整块消失。
    const onAdopt = vi.fn();
    render(<MarkdownView content={DOC} pendingItems={[]} confirmedItems={CONFIRMED} onAdoptPending={onAdopt} />);
    // 首段「待确认事项」含 1 个未勾选项（带建议），文档解析兜底应渲染其「采纳」按钮
    const adoptBtns = screen.getAllByRole("button", { name: /采纳/ });
    expect(adoptBtns.length).toBeGreaterThanOrEqual(1);
    expect((adoptBtns[0] as HTMLButtonElement).disabled).toBe(false);
    fireEvent.click(adoptBtns[0]);
    expect(onAdopt).toHaveBeenCalled();
  });

  it("空壳「待确认事项」章节不渲染，避免只剩一个没有内容的标题", () => {
    // 回归：条目被确认迁走后，文档里常残留「## 待确认事项」+ 空行。
    // 渲染出来会让用户以为还有一章待确认却什么都没有。
    const doc = "## 待确认事项\n\n\n## 已确认事项\n\n- [x] 甲\n  - 决策意见：A\n";
    render(<MarkdownView content={doc} pendingItems={[]} confirmedItems={[{ text: "甲", decision: "A" }]} />);
    expect(screen.queryByText("待确认事项")).toBeNull();
    expect(screen.getByText("已确认事项")).toBeInTheDocument();
  });

  it("经乐观更新迁移后的文档不再出现「待确认事项」空标题", () => {
    // 端到端串起来：点击确认 → markPendingConfirmed 迁移章节 → 渲染。
    // 这是截图缺陷的完整回归路径（旧实现只勾选不迁移，导致待确认标题下挂已确认卡片）。
    const before = "## 待确认事项\n\n- [ ] 甲\n  - 建议：A\n";
    const after = markPendingConfirmed(before, "甲");
    render(<MarkdownView content={after} pendingItems={[]} confirmedItems={[{ text: "甲", decision: "A" }]} />);
    expect(screen.queryByText("待确认事项")).toBeNull();
    expect(screen.getByText("已确认事项")).toBeInTheDocument();
  });

  it("回落文档解析时过滤否定式占位项「无」（截图回归）", () => {
    // 2026-12-12 截图：后端权威列表为空、文档写了 `- [ ] 无`，旧实现把它当决策项渲染成
    // 「仍待确认（1 项）— 无」，用户无法确认出任何结论。前端回落解析必须与后端同口径。
    const doc = "## 待确认事项\n\n- [ ] 无\n- [ ] 暂无待确认事项\n";
    render(<MarkdownView content={doc} pendingItems={[]} confirmedItems={[]} />);
    expect(screen.queryByText("仍待确认（2 项）")).toBeNull();
    expect(screen.queryByText("无")).toBeNull();
    expect(screen.queryByRole("button", { name: /确认此项/ })).toBeNull();
  });

  it("模型自述已确认条目不会因已确认区回落文档解析而重复显示（2026-12-23 截图回归）", () => {
    // 后端已把无人工痕的条目从 confirmed_items 剔除（返回空数组）；旧实现回落文档解析
    // 又把它画回绿色「已确认」区，于是同一条同时出现在「需人工复核」与「已确认」。
    const doc = ("## 待确认事项\n\n- [ ] 决策甲\n\n"
      + "## 已确认事项\n\n- [x] 决策丙\n  - 决策意见：按现状实现\n");
    const pending: PendingItem[] = [
      { text: "决策甲" },
      { text: "决策丙", checked: true, source_section: "confirmed" } as PendingItem,
    ];
    render(<MarkdownView content={doc} pendingItems={pending} confirmedItems={[]} onAdoptPending={vi.fn()} />);
    expect(screen.getByText("决策丙")).toBeInTheDocument();
    expect(screen.getByText("模型自述已确认 · 需人工复核")).toBeInTheDocument();
    expect(screen.queryByText("已确认（1 项，可重新确认）")).toBeNull();
    expect(screen.queryByText("决策意见：按现状实现")).toBeNull();
  });
});
