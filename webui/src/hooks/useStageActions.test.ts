// 待确认事项「采纳 / 确认」按钮的交互回归测试。
//
// 历史缺陷：确认接口在写库后同步 await 一次真实 LLM 反思重验（可达 180s），
// HTTP 迟迟不返回；前端把状态更新排在 await 之后 → 点击后界面纹丝不动，
// 用户判定「按钮失效」。服务端改为有界等待 + 超时转后台后，前端再把本地更新
// 前置到发请求之前，做到零等待的可视反馈，并在失败时按快照回滚。
//
// 本组用例锁定：
// 1. 请求尚未返回时，本地已把事项从「待确认」迁到「已确认」（点击即生效）；
// 2. 请求失败且服务端状态也拉不到 → 回滚到点击前的快照（只覆盖本阶段）；
// 3. 请求失败但服务端其实已落库 → 权威刷新把界面纠正为「已确认」；
// 4. 后台重验（reason=async）/ 快速重验 / 重验失败 三种提示文案。
import { renderHook, act } from "@testing-library/react";
import { describe, it, expect, vi, beforeEach } from "vitest";

// api.ts 模块加载期会重写 window.fetch，且本测试不触发真实网络 → 整体 mock。
// Proxy 缓存每个方法，保证 api.confirmPending 在多次访问中始终是同一个 spy。
vi.mock("../lib/api", () => {
  const fns: Record<string, unknown> = {};
  return {
    api: new Proxy({}, {
      get: (_t, k: string) => (fns[k] ??= vi.fn()),
    }),
  };
});

import { api } from "../lib/api";
import { useStageActions } from "./useStageActions";
import type { StageInfo } from "../lib/api";

type Deps = Parameters<typeof useStageActions>[0];

const TEXT = "是否沿用上游命名";
const DOC = `# 概要设计

## 待确认事项
- [ ] ${TEXT}
  - 建议：沿用上游命名

## 已确认事项
`;

function makeStage(pending = true): StageInfo {
  return {
    id: "design", order: 2, name: "概要设计", kind: "design",
    roles: [], acceptance: [], input_doc_types: [], status: "draft",
    has_draft: true, runnable: true, gate_missing: [],
    pending_items: pending ? [{ text: TEXT, suggestion: "沿用上游命名" }] : [],
    confirmed_items: pending ? [] : [{ text: TEXT, decision: "沿用上游命名" }],
  } as unknown as StageInfo;
}

function harness(stage: StageInfo = makeStage()) {
  const local = {
    stages: [stage] as StageInfo[],
    content: { design: DOC } as Record<string, string | null>,
  };
  const setStages = vi.fn((u: any) => {
    local.stages = typeof u === "function" ? u(local.stages) : u;
  });
  const setContent = vi.fn((u: any) => {
    local.content = typeof u === "function" ? u(local.content) : u;
  });
  const push = vi.fn();
  const deps: Deps = {
    selectedId: "r1",
    currentCodebaseId: "cb1",
    stages: [stage],
    setStages: setStages as any,
    setCodebaseStatuses: vi.fn(),
    content: { design: DOC },
    setContent: setContent as any,
    editingStateRef: { current: { stage: false, dirty: false } },
    setEditingStage: vi.fn(),
    setEditingDirty: vi.fn(),
    setViewingStage: vi.fn(),
    setSectionFill: vi.fn(),
    setGateFix: vi.fn(),
    exemption: null,
    setExemption: vi.fn(),
    push,
    refreshStages: vi.fn().mockResolvedValue([]),
    refreshMeta: vi.fn().mockResolvedValue({}),
    refreshLedger: vi.fn().mockResolvedValue(undefined),
    gateGuide: vi.fn(),
  };
  return { deps, local, setStages, setContent, push };
}

beforeEach(() => {
  vi.clearAllMocks();
});

describe("useStageActions · handleConfirmPending 点击即生效", () => {
  it("请求还没返回，本地已勾选文档并把事项迁入「已确认」区", async () => {
    // 永不 resolve 的请求：模拟修复前「HTTP 长时间挂住」的场景
    let release!: (v: any) => void;
    const hanging = new Promise<any>((resolve) => { release = resolve; });
    vi.mocked(api.confirmPending).mockReturnValue(hanging as any);
    vi.mocked(api.listStages).mockResolvedValue({ stages: [], codebaseStatuses: {} } as any);

    const h = harness();
    const { result } = renderHook(() => useStageActions(h.deps));

    let pending!: Promise<void>;
    act(() => { pending = result.current.handleConfirmPending("design", TEXT); });

    // 不等 await：本地状态必须已经变化，这正是「按钮不再像失效」的关键
    expect(h.setContent).toHaveBeenCalledTimes(1);
    expect(h.setStages).toHaveBeenCalledTimes(1);
    expect(h.local.content.design).toContain(`- [x] ${TEXT}`);
    expect(h.local.content.design).toContain("决策意见：沿用上游命名");
    expect(h.local.stages[0].pending_items).toHaveLength(0);
    expect(h.local.stages[0].confirmed_items?.[0]).toMatchObject({
      text: TEXT, decision: "沿用上游命名",
    });
    expect(api.confirmPending).toHaveBeenCalledWith("r1", "design", TEXT, undefined, "cb1");

    release({ success: true });
    await act(async () => { await pending; });
  });

  it("请求失败且权威状态也拉不到 → 按快照回滚，只覆盖本阶段", async () => {
    vi.mocked(api.confirmPending).mockRejectedValue(new Error("网络中断"));
    vi.mocked(api.listStages).mockRejectedValue(new Error("offline"));

    const h = harness();
    const { result } = renderHook(() => useStageActions(h.deps));
    await act(async () => {
      await result.current.handleConfirmPending("design", TEXT, "改用新命名");
    });

    expect(h.local.content.design).toBe(DOC);
    expect(h.local.stages[0].pending_items).toEqual([
      { text: TEXT, suggestion: "沿用上游命名" },
    ]);
    expect(h.local.stages[0].confirmed_items).toHaveLength(0);
    expect(h.push).toHaveBeenCalledWith(
      expect.stringContaining("刷新页面核对状态"), "err"
    );
  });

  it("请求失败但服务端已落库 → 权威刷新纠正为「已确认」，不残留回滚态", async () => {
    vi.mocked(api.confirmPending).mockRejectedValue(new Error("响应超时"));
    const serverStage = makeStage(false);
    vi.mocked(api.listStages).mockResolvedValue({
      stages: [serverStage], codebaseStatuses: {},
    } as any);

    const h = harness();
    const { result } = renderHook(() => useStageActions(h.deps));
    await act(async () => {
      await result.current.handleConfirmPending("design", TEXT);
    });

    expect(h.local.stages[0].confirmed_items).toHaveLength(1);
    expect(h.push).toHaveBeenCalledWith(
      expect.stringContaining("已按服务端最新状态刷新"), "err"
    );
  });

  it("reason=async：提示验收结论正在后台重验", async () => {
    vi.mocked(api.confirmPending).mockResolvedValue({
      success: true,
      reflection_revalidation: {
        revalidated: false, reason: "async",
        detail: "验收结论正在后台重验，稍后刷新阶段即可看到最新结果",
      },
    } as any);
    vi.mocked(api.listStages).mockResolvedValue({ stages: [], codebaseStatuses: {} } as any);

    const h = harness();
    const { result } = renderHook(() => useStageActions(h.deps));
    await act(async () => {
      await result.current.handleConfirmPending("design", TEXT);
    });

    expect(h.push).toHaveBeenCalledWith(
      expect.stringContaining("后台重验"), "ok"
    );
  });

  it("快速重验：保留「N 项转为通过」的真实结论提示", async () => {
    vi.mocked(api.confirmPending).mockResolvedValue({
      success: true,
      reflection_revalidation: {
        revalidated: true, turned_met: 2, after_unmet: 0,
      },
    } as any);
    vi.mocked(api.listStages).mockResolvedValue({ stages: [], codebaseStatuses: {} } as any);

    const h = harness();
    const { result } = renderHook(() => useStageActions(h.deps));
    await act(async () => {
      await result.current.handleConfirmPending("design", TEXT);
    });

    expect(h.push).toHaveBeenCalledWith(
      expect.stringContaining("2 项转为通过"), "ok"
    );
    expect(h.push).toHaveBeenCalledWith(
      expect.stringContaining("全部通过"), "ok"
    );
  });
});

describe("useStageActions · handleReReflect 进行中反馈", () => {
  // 重新反思要等后端 LLM 跑完才返回（本地 Ollama 冷加载 + 长提示词预填充，可达数分钟），
  // 无法像确认那样乐观更新。故契约是：点击后 reReflecting 立即置为 stageId（按钮转
  // spinner），结束（成功或失败）后清空，避免「点击后界面纹丝不动」被判为按钮失效。

  it("请求挂起期间 reReflecting 置为 stageId，结束后清空", async () => {
    let release!: (v: any) => void;
    const hanging = new Promise<any>((resolve) => { release = resolve; });
    vi.mocked(api.reReflect).mockReturnValue(hanging as any);

    const h = harness();
    const { result } = renderHook(() => useStageActions(h.deps));

    let pending!: Promise<void>;
    act(() => { pending = result.current.handleReReflect("design"); });

    // 不等 await：进行中态必须已经可见
    expect(result.current.reReflecting).toBe("design");

    release({ reflection: {} });
    await act(async () => { await pending; });
    expect(result.current.reReflecting).toBeNull();
    expect(api.reReflect).toHaveBeenCalledWith("r1", "design", "cb1");
    expect(h.push).toHaveBeenCalledWith(expect.stringContaining("已重新反思"), "ok");
  });

  it("反思失败也清空进行中态并提示错误", async () => {
    vi.mocked(api.reReflect).mockRejectedValue(new Error("本地模型超时"));

    const h = harness();
    const { result } = renderHook(() => useStageActions(h.deps));
    await act(async () => {
      await result.current.handleReReflect("design");
    });

    expect(result.current.reReflecting).toBeNull();
    expect(h.push).toHaveBeenCalledWith(
      expect.stringContaining("重新反思失败"), "err"
    );
  });

  it("selectedId 为空时静默返回，不发起请求、不进入进行中态", async () => {
    const h = harness();
    h.deps.selectedId = null;
    const { result } = renderHook(() => useStageActions(h.deps));
    await act(async () => {
      await result.current.handleReReflect("design");
    });

    expect(api.reReflect).not.toHaveBeenCalled();
    expect(result.current.reReflecting).toBeNull();
  });
});

describe("useStageActions · 需求级聚合的跨绑定确认路由", () => {
  // pending_scope=requirement（research）：条目可能来自其它绑定（带 codebase_id），
  // 确认必须路由到来源绑定，且不能用来源绑定的全文覆盖当前视图内容。
  const FOREIGN = "另一绑定上的待拍板决策";
  const foreignStage = {
    ...makeStage(),
    pending_items: [{
      text: FOREIGN, suggestion: "建议值",
      codebase_id: "cb9", codebase_name: "订单系统",
    }],
  } as unknown as StageInfo;

  it("带 codebase_id 的条目：确认路由到来源绑定，而不是当前绑定", async () => {
    vi.mocked(api.confirmPending).mockResolvedValue({ success: true } as any);
    vi.mocked(api.listStages).mockResolvedValue({ stages: [], codebaseStatuses: {} } as any);

    const h = harness(foreignStage);
    const { result } = renderHook(() => useStageActions(h.deps));
    await act(async () => {
      await result.current.handleConfirmPending("design", FOREIGN);
    });

    expect(api.confirmPending).toHaveBeenCalledWith("r1", "design", FOREIGN, undefined, "cb9");
  });

  it("跨绑定确认不用来源绑定的全文覆盖当前视图内容", async () => {
    // 后端返回的是来源绑定（cb9）落库后的全文；当前查看的是 cb1 的草稿，
    // 覆盖会把另一份草稿顶替进当前视图——必须跳过。
    vi.mocked(api.confirmPending).mockResolvedValue({
      success: true, confirmed_content: "# 来源绑定的产出全文",
    } as any);
    vi.mocked(api.listStages).mockResolvedValue({ stages: [], codebaseStatuses: {} } as any);

    const h = harness(foreignStage);
    const { result } = renderHook(() => useStageActions(h.deps));
    await act(async () => {
      await result.current.handleConfirmPending("design", FOREIGN);
    });

    expect(h.local.content.design).toBe(DOC);
  });
});
