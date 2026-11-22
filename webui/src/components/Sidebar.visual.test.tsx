import { describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent, within } from "@testing-library/react";
import { Sidebar } from "./Sidebar";
import type { RequirementSummary } from "../lib/api";
import { fmtShortDate } from "../lib/utils";

function req(id: string, name: string, extra: Partial<RequirementSummary> = {}): RequirementSummary {
  return { id, name, confirmed: 0, total: 6, last_status: "pending", ...extra } as RequirementSummary;
}

function renderSidebar(summaries: RequirementSummary[], props: Record<string, unknown> = {}) {
  return render(
    <Sidebar
      summaries={summaries}
      selectedId="r1"
      onSelect={() => {}}
      onNew={() => {}}
      users={[{ id: "u1", username: "alice", display_name: "艾丽斯", role: "member", disabled: false },
              { id: "u2", username: "bob", display_name: "鲍勃", role: "member", disabled: false }]}
      aiReadyIds={new Set(["r1"])}
      codebaseNamesById={{ r1: ["订单服务"] }}
      collapsed={false}
      onToggle={() => {}}
      {...props}
    />,
  );
}

describe("Sidebar 选中态强化", () => {
  it("选中卡片有 4px 主色左竖条 + 明确浅蓝底 + 加深标题；未选中卡片没有", () => {
    const { container } = renderSidebar([req("r1", "订单主流程回归测试"), req("r2", "需求乙")]);
    const cards = container.querySelectorAll(".group.relative.w-full");
    expect(cards).toHaveLength(2);
    expect(cards[0].className).toContain("bg-select");
    expect(cards[1].className).not.toContain("bg-select");
    // 左侧 4px 主色竖条（w-1 = 4px）只在选中卡上
    const bars = container.querySelectorAll(".w-1.rounded-r-full.bg-brand");
    expect(bars).toHaveLength(1);
    // 选中的标题加深（brand-strong + 加粗）
    const title = screen.getByText("订单主流程回归测试");
    expect(title.className).toContain("text-brand-strong");
    expect(title.className).toContain("font-bold");
  });
});

describe("Sidebar 四态状态：彩色圆点 + 文字", () => {
  it("未开始=灰 / 进行中=蓝+微动效 / 已完成=绿 / 异常驳回=红", () => {
    const { container } = renderSidebar([
      req("r1", "未开始需求"),
      req("r2", "进行中需求", { confirmed: 2, in_progress: true }),
      req("r3", "已完成需求", { confirmed: 6, total: 6 }),
      req("r4", "驳回需求", { last_status: "rejected" }),
    ]);
    // 状态文字（筛选胶囊里也有「未开始/进行中/已完成」，故用 getAllByText）
    for (const label of ["未开始", "进行中", "已完成", "已驳回"]) {
      expect(screen.getAllByText(label).length).toBeGreaterThan(0);
    }
    // 圆点颜色：灰 / 蓝(动效) / 绿 / 红(动效)，一一对应四态
    expect(container.querySelectorAll(".bg-fg-3.rounded-full").length).toBe(1);
    expect(container.querySelectorAll(".bg-brand.animate-pulse").length).toBe(1);
    expect(container.querySelectorAll(".bg-ok.rounded-full").length).toBe(1);
    expect(container.querySelectorAll(".bg-bad.animate-pulse").length).toBe(1);
    // 异常不再另挂「重跑N」小标：stale 也收敛到红色状态
    expect(screen.queryByText(/重跑\d/)).toBeNull();
  });

  it("stale（需重跑）收敛为红色异常态，不重复渲染标签", () => {
    renderSidebar([req("r1", "需重跑需求", { stale_count: 2 })]);
    expect(screen.getByText("需重跑")).toBeInTheDocument();
    expect(screen.queryByText("重跑2")).toBeNull();
  });
});

describe("Sidebar AI 属性外显与标签克制", () => {
  it("仅 aiReadyIds 命中的卡片显示「✨ AI」小标", () => {
    renderSidebar([req("r1", "有 AI 素材"), req("r2", "无素材")]);
    const badges = screen.getAllByLabelText("已关联 AI，可运行");
    expect(badges).toHaveLength(1);
    expect(badges[0].textContent).toContain("AI");
  });

  it("协作者头像栈精简为紧凑人数徽标，完整名单在 title；放大预览仍展示头像", () => {
    const { container } = renderSidebar([
      req("r1", "协作需求", { collaborators: ["u1", "u2"] }),
    ]);
    expect(screen.getByTitle("协作者：艾丽斯、鲍勃")).toBeInTheDocument();
    // 卡片上没有 16px 头像圆（h-4 w-4 rounded-full）；完整头像只在放大预览里
    expect(container.querySelectorAll(".h-4.w-4.rounded-full")).toHaveLength(0);
    fireEvent.click(screen.getAllByLabelText("更多操作")[0]);
    fireEvent.click(screen.getByText("放大查看"));
    const dialog = screen.getByRole("dialog");
    expect(within(dialog).getByTitle("艾丽斯")).toBeInTheDocument();
    expect(within(dialog).getByTitle("鲍勃")).toBeInTheDocument();
  });

  it("时间与状态同排、菜单只剩低频操作（去重后 3 项）", () => {
    renderSidebar([req("r1", "需求甲")], { onEdit: () => {}, onReset: () => {} });
    fireEvent.click(screen.getAllByLabelText("更多操作")[0]);
    const menu = screen.getByRole("menu");
    expect(within(menu).getAllByRole("menuitem")).toHaveLength(3); // 编辑 / 重置 / 放大查看
    expect(within(menu).queryByText("流程编排")).toBeNull();
    expect(within(menu).queryByText("关联代码库")).toBeNull();
  });
});

describe("fmtShortDate 紧凑时间", () => {
  it("今天 / 昨天用相对时间，同年用 MM-DD HH:mm", () => {
    const now = new Date();
    const p2 = (n: number) => String(n).padStart(2, "0");
    const hm = (d: Date) => `${p2(d.getHours())}:${p2(d.getMinutes())}`;
    expect(fmtShortDate(now.toISOString())).toBe(`今天 ${hm(now)}`);
    const y = new Date(now); y.setDate(y.getDate() - 1);
    expect(fmtShortDate(y.toISOString())).toBe(`昨天 ${hm(y)}`);
    const earlier = new Date(now.getFullYear(), 0, 2, 9, 5);
    const sameYear = `${p2(earlier.getMonth() + 1)}-${p2(earlier.getDate())} ${hm(earlier)}`;
    // 1 月 2 日若正好是今天/昨天则跳过断言
    if (dayKey(earlier) !== dayKey(now) && dayKey(earlier) !== dayKey(y)) {
      expect(fmtShortDate(earlier.toISOString())).toBe(sameYear);
    }
    expect(fmtShortDate("")).toBe("");
  });

  it("跨年只显示年月日", () => {
    const pastYear = new Date().getFullYear() - 2;
    expect(fmtShortDate(`${pastYear}-03-05T08:07:00`)).toBe(`${pastYear}/03/05`);
  });
});

describe("Sidebar 筛选计数对称", () => {
  it("0 值筛选也渲染计数，四个胶囊口径一致；「待处理」已从筛选中移除", () => {
    renderSidebar([req("r1", "唯一需求")]); // 无已完成
    const chip = (label: string, n: number) =>
      screen.getByRole("button", { name: new RegExp(`^${label}\\s*${n}$`) });
    expect(chip("全部", 1)).toBeInTheDocument();
    expect(chip("未开始", 1)).toBeInTheDocument();
    expect(chip("进行中", 0)).toBeInTheDocument();
    expect(chip("已完成", 0)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^待处理/ })).not.toBeInTheDocument();
  });

  it("筛选计数与首页概览同源：需重跑 / 已驳回计入「进行中」", () => {
    renderSidebar([
      req("r1", "需重跑需求", { stale_count: 2 }),
      req("r2", "驳回需求", { last_status: "rejected" }),
    ]);
    const chip = (label: string, n: number) =>
      screen.getByRole("button", { name: new RegExp(`^${label}\\s*${n}$`) });
    expect(chip("全部", 2)).toBeInTheDocument();
    // 异常需求同样未收口，与顶栏 / 首页概览的「进行中」口径一致
    expect(chip("进行中", 2)).toBeInTheDocument();
    expect(chip("未开始", 0)).toBeInTheDocument();
  });

  it("选中需求时给出「返回工作台概览」入口（首页看板必须可达）", () => {
    const onBack = vi.fn();
    renderSidebar([req("r1", "唯一需求")], { onBackToOverview: onBack });
    const btn = screen.getByRole("button", { name: "返回工作台概览" });
    fireEvent.click(btn);
    expect(onBack).toHaveBeenCalledTimes(1);
  });

  it("未选中时不给概览入口（避免与首页重复）", () => {
    renderSidebar([req("r1", "唯一需求")], { selectedId: null });
    expect(screen.queryByRole("button", { name: "返回工作台概览" })).toBeNull();
  });
});

describe("Sidebar 窄屏抽屉", () => {
  it("overlay 模式下展开态为 fixed 浮层，不占 300px 常驻列", () => {
    const { container } = renderSidebar([req("r1", "抽屉需求")], { overlay: true });
    const aside = container.querySelector("aside");
    expect(aside).not.toBeNull();
    expect(aside!.className).toContain("fixed");
    expect(aside!.className).toContain("z-50");
    expect(aside!.className).not.toContain("shrink-0");
  });

  it("默认模式仍是 shrink-0 常驻列（桌面无回归）", () => {
    const { container } = renderSidebar([req("r1", "桌面需求")]);
    const aside = container.querySelector("aside");
    expect(aside!.className).toContain("w-[300px]");
    expect(aside!.className).toContain("shrink-0");
    expect(aside!.className).not.toContain("fixed");
  });
});

function dayKey(d: Date) { return `${d.getFullYear()}-${d.getMonth()}-${d.getDate()}`; }
