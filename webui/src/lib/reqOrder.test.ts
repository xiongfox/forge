import { describe, it, expect, beforeEach } from "vitest";
import { applyOrder, moveId, loadOrder, saveOrder, clearOrder } from "./reqOrder";

type Item = { id: string; created_at?: string };

describe("reqOrder 排序覆盖", () => {
  beforeEach(() => clearOrder());

  it("applyOrder：已知 id 按保存顺序优先，新需求按 created_at 倒序补在末尾", () => {
    const items: Item[] = [
      { id: "c", created_at: "2026-01-03" },
      { id: "a", created_at: "2026-01-01" },
      { id: "b", created_at: "2026-01-02" },
    ];
    // 用户把 a 拖到最前
    const ordered = applyOrder(items, ["a", "b", "c"]);
    expect(ordered.map((x) => x.id)).toEqual(["a", "b", "c"]);

    // 加入一个新需求 d（不在 order 里），应补在末尾
    const withNew = [...items, { id: "d", created_at: "2026-01-04" }];
    const r2 = applyOrder(withNew, ["a", "b", "c"]);
    expect(r2.map((x) => x.id)).toEqual(["a", "b", "c", "d"]);
  });

  it("applyOrder：空顺序时保持输入顺序（后端默认 created_at 倒序）", () => {
    const items: Item[] = [
      { id: "a" }, { id: "b" },
    ];
    expect(applyOrder(items, [])).toBe(items);
  });

  it("moveId：把 from 移动到 over 之前，且不重复", () => {
    expect(moveId(["a", "b", "c"], "c", "a")).toEqual(["c", "a", "b"]);
    expect(moveId(["a", "b", "c"], "a", "c")).toEqual(["b", "a", "c"]);
    // 自身移动不变
    expect(moveId(["a", "b", "c"], "a", "a")).toEqual(["a", "b", "c"]);
    // over 不在列表里 → 追加到末尾
    expect(moveId(["a", "b"], "a", "z")).toEqual(["b", "a"]);
  });

  it("localStorage 持久化往返", () => {
    saveOrder(["x", "y"]);
    expect(loadOrder()).toEqual(["x", "y"]);
    clearOrder();
    expect(loadOrder()).toEqual([]);
  });
});
