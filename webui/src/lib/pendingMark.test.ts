import { describe, it, expect } from "vitest";
import { markPendingConfirmed } from "./pendingMark.ts";

// 这一组用例锁的是「前端本地即时改写」与后端 confirm_pending_item 的同口径约定：
// 决策意见 = 用户输入 > 既有决策意见 > 确认 > 建议；旧的建议 / 确认子行收敛成一行。
// 口径一旦漂移，卡片会先显示一个值、刷新后又变成另一个值。

const DOC = [
  "## 待确认事项",
  "- [ ] 支付回调是否需要幂等表",
  "  - 建议：需要，按 order_id 唯一索引",
  "  - 影响：重复入账",
  "",
  "## 已确认事项",
  "- [x] 库存扣减时机",
  "  - 决策意见：下单即扣",
].join("\n");

describe("markPendingConfirmed", () => {
  it("未填写意见时沿用原建议值，并勾选为已完成", () => {
    const out = markPendingConfirmed(DOC, "支付回调是否需要幂等表");
    expect(out.includes("- [x] 支付回调是否需要幂等表")).toBe(true);
    expect(out.includes("  - 决策意见：需要，按 order_id 唯一索引")).toBe(true);
    // 旧的「建议」子行被收敛，不再重复出现
    expect(out.includes("- 建议：")).toBe(false);
    // 其它区块不受影响
    expect(out.includes("- [x] 库存扣减时机")).toBe(true);
    expect(out.includes("  - 决策意见：下单即扣")).toBe(true);
  });

  it("用户填写意见时以用户意见为准", () => {
    const out = markPendingConfirmed(DOC, "支付回调是否需要幂等表", "暂不做幂等，先观察一周");
    expect(out.includes("  - 决策意见：暂不做幂等，先观察一周")).toBe(true);
    expect(out.includes("需要，按 order_id 唯一索引")).toBe(false);
  });

  it("保留非建议类子行（影响 / 需输入）", () => {
    const out = markPendingConfirmed(DOC, "支付回调是否需要幂等表", "需要");
    expect(out.includes("  - 影响：重复入账")).toBe(true);
  });

  it("重新确认是幂等的：不重复追加决策意见行", () => {
    const once = markPendingConfirmed(DOC, "库存扣减时机", "支付成功后再扣");
    const twice = markPendingConfirmed(once, "库存扣减时机", "发货时再扣");
    const rows = twice.split("\n").filter((l) => l.trim().startsWith("- 决策意见："));
    expect(rows.length).toBe(1); // 同一条事项只会有一行决策意见
    expect(twice.includes("- 决策意见：发货时再扣")).toBe(true);
    expect(twice.includes("- 决策意见：支付成功后再扣")).toBe(false);
  });

  it("未命中事项时原样返回", () => {
    const out = markPendingConfirmed(DOC, "不存在的事项");
    expect(out).toBe(DOC);
  });

  it("同名事项在多处出现时全部处理", () => {
    const doc = [
      "- [ ] 字段命名",
      "  - 建议：snake_case",
      "- [ ] 字段命名",
      "  - 建议：camelCase",
    ].join("\n");
    const out = markPendingConfirmed(doc, "字段命名", "统一 camelCase");
    const marks = out.split("\n").filter((l) => l.includes("[x] 字段命名"));
    const decisions = out.split("\n").filter((l) => l.trim() === "- 决策意见：统一 camelCase");
    expect(marks.length).toBe(2);
    expect(decisions.length).toBe(2);
  });

  it("首尾空白不影响匹配", () => {
    const out = markPendingConfirmed(DOC, "  支付回调是否需要幂等表  ", "需要");
    expect(out.includes("[x] 支付回调是否需要幂等表")).toBe(true);
  });
});
