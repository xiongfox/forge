// 占用条展示判据：同一把锁有两个来源（点了运行被拒 / 轮询发现），必须合并成一条，
// 且文案只用后端给的句子。这里逐条锁住边界，避免以后有人「顺手拼一句更友好的文案」。
import { describe, it, expect } from "vitest";
import { lockView } from "./lockView";
import type { RequirementLock } from "./api";

const HOLDER: RequirementLock = {
  requirement_id: "r1",
  holder_task_id: "task-1",
  holder_user: "user-b",
  holder_node: "MacBook-A",
  holder_stage: "product_design",
  acquired_at: "2026-11-19T14:00:00",
  status: "active",
  message: "该需求正在执行：张三 于 2026-11-19 14:00:00 发起「product_design」，当前在 MacBook-A。",
};

describe("lockView · 合并两个来源", () => {
  it("无冲突、无占用 → 不显示（不编提示）", () => {
    expect(lockView({ block: null, lock: null, meId: "user-a" })).toBeNull();
  });

  it("轮询发现别人占着 → 显示后端文案，不是本次尝试触发", () => {
    const v = lockView({ block: null, lock: HOLDER, meId: "user-a" })!;
    expect(v.message).toBe(HOLDER.message);
    expect(v.fromAttempt).toBe(false);
    expect(v.mine).toBe(false);
    expect(v.holder?.holder_node).toBe("MacBook-A");
  });

  it("轮询发现是自己占着（另一标签页）→ 不吵自己", () => {
    expect(lockView({ block: null, lock: HOLDER, meId: "user-b" })).toBeNull();
  });

  it("点了运行被拒（显式 409）→ 一定显示，即使持有者就是自己", () => {
    const v = lockView({
      block: { message: "该需求正在执行：我 于 …", holder: HOLDER },
      lock: null,
      meId: "user-b",
    })!;
    expect(v.fromAttempt).toBe(true);
    expect(v.mine).toBe(true);
    expect(v.message).toContain("该需求正在执行");
  });

  it("显式 409 优先于轮询结果（用户刚点完按钮，不能让文案晚 15s）", () => {
    const v = lockView({
      block: { message: "409 原文", holder: HOLDER },
      lock: { ...HOLDER, message: "轮询文案" },
      meId: "user-a",
    })!;
    expect(v.message).toBe("409 原文");
    expect(v.fromAttempt).toBe(true);
  });

  it("409 没带 message 时退回轮询那条文案，仍算本次尝试", () => {
    const v = lockView({ block: {}, lock: HOLDER, meId: "user-a" })!;
    expect(v.message).toBe(HOLDER.message);
    expect(v.fromAttempt).toBe(true);
  });

  it("两个来源都没有文案 → 不显示（宁可不说，也不在 UI 里另写一句）", () => {
    expect(lockView({ block: {}, lock: { ...HOLDER, message: "" }, meId: "user-a" })).toBeNull();
    expect(lockView({ block: null, lock: { ...HOLDER, message: undefined }, meId: "user-a" })).toBeNull();
  });

  it("未登录（无 meId）时不把持有者误判为自己", () => {
    const v = lockView({ block: null, lock: HOLDER, meId: null })!;
    expect(v.mine).toBe(false);
  });
});
