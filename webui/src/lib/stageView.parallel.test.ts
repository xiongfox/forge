import { describe, expect, test } from "vitest";
import { parallelSystemChips } from "./stageView";
import type { CodebaseBinding } from "./api";

const cb = (id: string, name = id): CodebaseBinding =>
  ({ id, name, git_url: `git@example.com:${id}.git` }) as CodebaseBinding;

describe("parallelSystemChips：并行进度的展示门槛", () => {
  test("单系统不展示（与普通「运行」等价，多一排状态只是噪音）", () => {
    expect(parallelSystemChips([cb("a")], { a: { status: "running" } })).toEqual([]);
  });

  test("多系统但全部 idle 不展示（日常未并行时不占空间）", () => {
    const out = parallelSystemChips([cb("a"), cb("b")], {
      a: { status: "idle" }, b: { status: "idle" },
    });
    expect(out).toEqual([]);
  });

  test("任一系统有活动 → 列出全部系统（含未运行的，清单要完整）", () => {
    const out = parallelSystemChips([cb("a", "订单系统"), cb("b", "支付系统")], {
      a: { status: "done" },
    });
    expect(out).toEqual([
      { id: "a", name: "订单系统", status: "done", label: "完成" },
      { id: "b", name: "支付系统", status: "idle", label: "未运行" },
    ]);
  });

  test("状态语义映射：running / error / blocked", () => {
    const out = parallelSystemChips([cb("a"), cb("b"), cb("c")], {
      a: { status: "running" }, b: { status: "error" }, c: { status: "blocked" },
    });
    expect(out.map((x) => x.label)).toEqual(["运行中", "失败", "门禁拦截"]);
  });

  test("未知状态按 idle 处理（后端新增状态不能让前端误显示为完成）", () => {
    const out = parallelSystemChips([cb("a"), cb("b")], {
      a: { status: "some_new_state" },
    });
    // 未知状态既不算活动、也不显示为完成
    expect(out).toEqual([]);
    const out2 = parallelSystemChips([cb("a"), cb("b")], {
      a: { status: "running" }, b: { status: "some_new_state" },
    });
    expect(out2[1]).toEqual({
      id: "b", name: "b", status: "idle", label: "未运行",
    });
  });

  test("Agent 任务态要归一：pending/claimed 算活动，failed/interrupted 是失败", () => {
    // 并行组改走任务通道后，后端回的是任务态；不映射就会把「跑着」显示成「未运行」。
    const out = parallelSystemChips([cb("a"), cb("b"), cb("c"), cb("d"), cb("e")], {
      a: { status: "pending" }, b: { status: "claimed" },
      c: { status: "failed" }, d: { status: "interrupted" }, e: { status: "cancelled" },
    });
    expect(out.map((x) => x.label)).toEqual(
      ["运行中", "运行中", "失败", "失败", "未运行"]);
    expect(out.map((x) => x.status)).toEqual(
      ["running", "running", "error", "error", "idle"]);
  });

  test("只有任务态 pending 时也出胶囊（否则真并行时整排状态消失）", () => {
    const out = parallelSystemChips([cb("a"), cb("b")], { a: { status: "pending" } });
    expect(out.length).toBe(2);
    expect(out[0].label).toBe("运行中");
  });

  test("未绑定系统 / 无运行状态时安全返回空", () => {
    expect(parallelSystemChips(undefined, undefined)).toEqual([]);
    expect(parallelSystemChips([], {})).toEqual([]);
  });
});
