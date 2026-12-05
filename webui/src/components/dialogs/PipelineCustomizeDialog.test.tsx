import { describe, it, expect, vi, afterEach } from "vitest";
import { act, cleanup, render, screen, waitFor, fireEvent, within } from "@testing-library/react";
import { PipelineCustomizeDialog } from "./PipelineCustomizeDialog";
import { api } from "../../lib/api";
import type { User } from "../../lib/api";

/**
 * 自定义阶段的「编辑 / 删除」严格限定创建人（管理员也不放行）；legacy 空 created_by 视为任意人可改。
 * 前端只做显隐：非创建人不展示操作入口，改为「仅创建人可编辑」提示（真正的 403 由后端兜底）。
 */
/**
 * 流程图由 mermaid 真实渲染，但 jsdom 没有 SVG 的 getBBox，渲染必失败。
 * 这里替换成固定的三段节点 SVG：既让组件走完「渲染 → 给节点挂点击」的流程，
 * 又能断言生成源码本身（结构化断言见 lib/stageView.group.test.ts）。
 */
vi.mock("mermaid", () => {
  const nodes = [0, 1, 2]
    .map((i) => `<g class="node default" id="flowchart-n${i}-${i}"><rect/></g>`)
    .join("");
  // 边的 id 与真实 mermaid 同形（L_n0_n1_0）：组件靠它反解出依赖两端
  const edges = '<path class="flowchart-link" id="L_n0_n1_0" d="M 0 0 L 10 10" />'
    + '<path class="flowchart-link" id="L_n0_n2_0" d="M 0 0 L 10 10" />';
  return {
    default: {
      initialize: vi.fn(),
      render: vi.fn(() =>
        Promise.resolve({ svg: `<svg data-mock="mermaid">${nodes}${edges}</svg>` })),
    },
  };
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

function cfgWith(createdByAlice: string, createdByBob: string) {
  return {
    stages: [
      {
        id: "self_stage", order: 1, name: "我的阶段", label: "我的阶段", kind: "doc",
        acceptance: [], input_doc_types: [], is_custom: true, enabled: true,
        created_by: createdByAlice,
      },
      {
        id: "other_stage", order: 2, name: "他人阶段", label: "他人阶段", kind: "doc",
        acceptance: [], input_doc_types: [], is_custom: true, enabled: true,
        created_by: createdByBob,
      },
    ],
    disabled: [], custom: ["self_stage", "other_stage"], catalog: [],
  };
}

const alice: User = {
  id: "u1", username: "alice", display_name: "Alice", role: "member", disabled: false,
};
const admin: User = {
  id: "u2", username: "admin", display_name: "Admin", role: "admin", disabled: false,
};

function renderDialog(cfg: unknown, currentUser: User) {
  vi.spyOn(api, "getPipelineConfig").mockResolvedValue(cfg as Awaited<ReturnType<typeof api.getPipelineConfig>>);
  render(
    <PipelineCustomizeDialog
      open
      onClose={vi.fn()}
      requirementId="r1"
      providers={[]}
      onChanged={vi.fn()}
      push={vi.fn()}
      currentUser={currentUser}
    />,
  );
}

describe("自定义阶段编辑/删除按创建人显隐", () => {
  it("创建人能看到编辑/删除按钮；他人自建阶段只显示「仅创建人可编辑」", async () => {
    renderDialog(cfgWith("alice", "bob"), alice);
    await waitFor(() => expect(screen.queryByText("加载流程配置…")).toBeNull());
    // 编辑 / 删除入口收进卡片「⋯」菜单；展开自己阶段查看
    const selfRow = document.getElementById("pipeline-stage-self_stage")!;
    fireEvent.click(within(selfRow).getByTitle("更多操作：同层并行 / 上移 / 下移"));
    expect(screen.getAllByTitle("编辑自定义阶段")).toHaveLength(1);
    expect(screen.getAllByTitle("删除自定义阶段")).toHaveLength(1);
    // 展开他人阶段查看「仅创建人可编辑」提示
    const otherRow = document.getElementById("pipeline-stage-other_stage")!;
    fireEvent.click(within(otherRow).getByTitle("更多操作：同层并行 / 上移 / 下移"));
    expect(screen.getAllByText("仅创建人可编辑")).toHaveLength(1);
  });

  it("管理员也不能编辑他人的自定义阶段（严格口径，管理员不放行）", async () => {
    renderDialog(cfgWith("alice", "bob"), admin);
    await waitFor(() => expect(screen.queryByText("加载流程配置…")).toBeNull());
    // 两个他人自建阶段均不提供编辑 / 删除，各在菜单里给出「仅创建人可编辑」
    const selfRow = document.getElementById("pipeline-stage-self_stage")!;
    fireEvent.click(within(selfRow).getByTitle("更多操作：同层并行 / 上移 / 下移"));
    expect(screen.queryAllByTitle("编辑自定义阶段")).toHaveLength(0);
    expect(screen.queryAllByTitle("删除自定义阶段")).toHaveLength(0);
    expect(screen.getAllByText("仅创建人可编辑")).toHaveLength(1);
    const otherRow = document.getElementById("pipeline-stage-other_stage")!;
    fireEvent.click(within(otherRow).getByTitle("更多操作：同层并行 / 上移 / 下移"));
    expect(screen.getAllByText("仅创建人可编辑")).toHaveLength(1);
  });

  it("legacy 空 created_by 视为任意人可改", async () => {
    renderDialog(cfgWith("", ""), alice);
    await waitFor(() => expect(screen.queryByText("加载流程配置…")).toBeNull());
    // 两个阶段的「⋯」菜单都提供编辑 / 删除
    const selfRow = document.getElementById("pipeline-stage-self_stage")!;
    fireEvent.click(within(selfRow).getByTitle("更多操作：同层并行 / 上移 / 下移"));
    expect(screen.getAllByTitle("编辑自定义阶段")).toHaveLength(1);
    expect(screen.getAllByTitle("删除自定义阶段")).toHaveLength(1);
    const otherRow = document.getElementById("pipeline-stage-other_stage")!;
    fireEvent.click(within(otherRow).getByTitle("更多操作：同层并行 / 上移 / 下移"));
    expect(screen.getAllByTitle("编辑自定义阶段")).toHaveLength(1);
    expect(screen.getAllByTitle("删除自定义阶段")).toHaveLength(1);
    expect(screen.queryByText("仅创建人可编辑")).toBeNull();
  });
});

describe("自定义阶段执行器：严格两种，存量多角色收敛", () => {
  it("下拉只有自研 / Claude CLI 两项；不再有子阶段编辑器，创建 payload 恒不带 phases", async () => {
    const createSpy = vi.spyOn(api, "createCustomStage").mockResolvedValue({
      stages: [], disabled: [], custom: [], catalog: [],
    });
    renderDialog({ stages: [], disabled: [], custom: [], catalog: [] }, alice);
    await waitFor(() => expect(screen.queryByText("加载流程配置…")).toBeNull());

    fireEvent.click(screen.getByText("新建阶段"));
    const executor = screen.getByRole("combobox", {
      name: "新建阶段执行器",
    }) as HTMLSelectElement;
    expect(Array.from(executor.options).map((o) => o.value)).toEqual(["self", "claude_cli"]);
    expect(Array.from(executor.options).map((o) => o.textContent)).toEqual([
      "自研执行器", "Claude CLI 执行器",
    ]);
    // 多角色（multi_doc）路径彻底下线：既没有第三个选项，也没有子阶段编辑器
    expect(screen.queryByText("添加子阶段")).toBeNull();
    expect(screen.queryByText("子阶段")).toBeNull();
    expect(screen.queryByText("运行方式")).toBeNull();

    fireEvent.change(screen.getByPlaceholderText("compliance"),
      { target: { value: "compliance" } });
    fireEvent.change(screen.getByPlaceholderText("合规审查"),
      { target: { value: "合规审查" } });
    fireEvent.change(screen.getByPlaceholderText(/逐条给出合规结论/),
      { target: { value: "逐条给出合规结论" } });
    fireEvent.click(screen.getByText("创建阶段"));
    await waitFor(() => expect(createSpy).toHaveBeenCalledTimes(1));
    const payload = createSpy.mock.calls[0][1];
    expect(payload.kind).toBe("doc");
    expect(payload.execution_mode).toBe("self");
    expect(payload.phases).toBeUndefined();
  });

  it("编辑存量 multi_doc：显式警示收敛，保存后落 doc+self 且不带 phases", async () => {
    const updateSpy = vi.spyOn(api, "updateCustomStage").mockResolvedValue({
      stages: [], disabled: [], custom: [], catalog: [],
    });
    renderDialog({
      stages: [{
        id: "legacy_multi", order: 1, name: "旧多角色", label: "旧多角色",
        kind: "multi_doc", execution_mode: "self",
        acceptance: ["逐条核对"], input_doc_types: [], is_custom: true,
        enabled: true, created_by: "alice",
        phases: [
          { role: "writer", label: "撰写", prompt: "写 A" },
          { role: "checker", label: "核对", prompt: "写 B" },
        ],
      }],
      disabled: [], custom: ["legacy_multi"], catalog: [],
    }, alice);
    await waitFor(() => expect(screen.queryByText("加载流程配置…")).toBeNull());

    const row = document.getElementById("pipeline-stage-legacy_multi")!;
    fireEvent.click(within(row).getByTitle("更多操作：同层并行 / 上移 / 下移"));
    fireEvent.click(screen.getAllByTitle("编辑自定义阶段")[0]);
    expect(document.body.textContent).toContain("存量多角色定义（2 个子阶段）");
    expect((screen.getByRole("combobox", {
      name: "编辑阶段执行器",
    }) as HTMLSelectElement).value).toBe("self");

    fireEvent.click(screen.getByRole("button", { name: "保存修改" }));
    await waitFor(() => expect(updateSpy).toHaveBeenCalledTimes(1));
    const payload = updateSpy.mock.calls[0][2];
    expect(payload.kind).toBe("doc");
    expect(payload.execution_mode).toBe("self");
    expect(payload.phases).toBeUndefined();
  });
});

/**
 * DAG 编排：每个阶段的上游可自由勾选（分叉 / 汇合），同层阶段折叠成泳道并可整段起跑。
 * 依赖是**显式声明**的（没有默认值），所以桩里把每条边都写进 needs。
 * 依赖推导与环检测由后端负责（tests/test_stage_dag.py 覆盖），这里只验证交互契约。
 */
function pipelineCfg(parallelOnC: boolean) {
  return {
    stages: [
      {
        id: "a", order: 1, name: "A", label: "阶段A", kind: "doc",
        acceptance: [], input_doc_types: [], is_custom: false, enabled: true,
        layer: 0, needs: null, needs_declared: false,
      },
      {
        id: "b", order: 2, name: "B", label: "阶段B", kind: "doc",
        acceptance: [], input_doc_types: ["a"], is_custom: false, enabled: true,
        layer: 1, needs: ["a"], needs_declared: true,
      },
      {
        id: "c", order: 3, name: "C", label: "阶段C", kind: "doc",
        acceptance: [],
        // 并行时 C 只依赖 A（与 B 同层），否则依赖 A、B
        input_doc_types: parallelOnC ? ["a"] : ["a", "b"],
        is_custom: false, enabled: true,
        layer: parallelOnC ? 1 : 2,
        needs: parallelOnC ? ["a"] : ["a", "b"],
        needs_declared: true,
        parallel: parallelOnC, parallel_group: parallelOnC ? "b" : "",
      },
    ],
    disabled: [], custom: [], catalog: [],
  };
}

/** 真正的默认状态：三个阶段都没有上游（没有任何依赖声明）。 */
function isolatedCfg() {
  const ids = ["a", "b", "c"];
  return {
    stages: ids.map((id, i) => ({
      id, order: i + 1, name: id.toUpperCase(), label: `阶段${"ABC"[i]}`,
      kind: "doc", acceptance: [], input_doc_types: [], is_custom: false,
      enabled: true, layer: 0, needs: null, needs_declared: false,
      parallel: false, parallel_group: "",
    })),
    disabled: [], custom: [], catalog: [],
  };
}

function renderRunnable(cfg: unknown, onGroupLaunched: (ids: string[]) => void = vi.fn()) {
  vi.spyOn(api, "getPipelineConfig").mockResolvedValue(
    cfg as Awaited<ReturnType<typeof api.getPipelineConfig>>);
  const push = vi.fn();
  render(
    <PipelineCustomizeDialog
      open
      onClose={vi.fn()}
      requirementId="r1"
      providers={[]}
      onChanged={vi.fn()}
      push={push}
      codebaseId={null}
      canRun
      onGroupLaunched={onGroupLaunched}
    />,
  );
  return push;
}

describe("DAG 编排", () => {
  it("默认线性流程：逐行平铺，无并行泳道与运行入口", async () => {
    renderRunnable(pipelineCfg(false));
    await waitFor(() => expect(screen.queryByText("加载流程配置…")).toBeNull());

    expect(screen.queryByText("并行运行本组")).toBeNull();
    const text = document.body.textContent || "";
    expect(text).toContain("上游：阶段A · 阶段B（已编排）");
  });

  it("同层阶段折叠成泳道，并标出层号与共同上游", async () => {
    renderRunnable(pipelineCfg(true));
    await waitFor(() => expect(screen.queryByText("加载流程配置…")).toBeNull());

    const text = document.body.textContent || "";
    expect(text).toContain("第 2 层 · 2 个阶段可并行");
    expect(text).toContain("（上游阶段A，彼此互不等待）");
    expect(screen.getByText("并行")).toBeDefined();
    // C 的上游只剩 A（已编排），不再包含 B
    expect(text).toContain("上游：阶段A（已编排） · 与「阶段B」同层");
  });

  it("流程图交给 mermaid 渲染：源码含节点与依赖边", async () => {
    renderRunnable(pipelineCfg(true));
    await waitFor(() => expect(screen.queryByText("加载流程配置…")).toBeNull());

    const host = screen.getByTestId("pipeline-flowchart");
    const chart = host.getAttribute("data-chart") || "";
    expect(chart).toContain("flowchart LR");
    // 节点按阶段顺序映射成 n0/n1/n2，标签取中文展示名
    expect(chart).toContain('n0("阶段A")');
    expect(chart).toContain('n2("阶段C")');
    // C 已编排为只依赖 A：有 n0-->n2，没有 n1-->n2
    expect(chart).toContain("n0-->n1");
    expect(chart).toContain("n0-->n2");
    expect(chart).not.toContain("n1-->n2");
    // 渲染结果是 mermaid 的 SVG（jsdom 下由 mermaid mock 提供）
    await waitFor(() => expect(host.querySelector("svg")).toBeTruthy());
  });

  it("点流程图节点 → 展开该阶段的上游编辑面板", async () => {
    renderRunnable(pipelineCfg(true));
    await waitFor(() => expect(screen.queryByText("加载流程配置…")).toBeNull());

    const host = screen.getByTestId("pipeline-flowchart");
    await waitFor(() => expect(host.querySelector("#flowchart-n2-2")).toBeTruthy());
    // 单击 = pointerdown + pointerup（未超过拖拽阈值），与图上手势一致
    const g = host.querySelector("#flowchart-n2-2")!;
    // 手势事件直接派发到 DOM，用 act 包住以合并随之而来的状态更新
    act(() => {
      g.dispatchEvent(new MouseEvent("pointerdown", { bubbles: true, clientX: 5, clientY: 5, button: 0 }));
      window.dispatchEvent(new MouseEvent("pointerup", { clientX: 5, clientY: 5 }));
    });

    // 展开的是阶段C（已编排 → 只等 A），而不是别的阶段
    await waitFor(() =>
      expect(document.body.textContent).toContain("选择「阶段C」的上游"));
    expect(document.body.textContent).toContain("当前等待 1 个上游");
  });

  it("图上把阶段B拖到阶段C = 给 C 补一条上游（汇合）", async () => {
    const spy = vi.spyOn(api, "setStageNeeds").mockResolvedValue(
      pipelineCfg(true) as Awaited<ReturnType<typeof api.setStageNeeds>>);
    renderRunnable(pipelineCfg(true));
    await waitFor(() => expect(screen.queryByText("加载流程配置…")).toBeNull());

    const host = screen.getByTestId("pipeline-flowchart");
    const from = await waitFor(() => {
      const el = host.querySelector("#flowchart-n1-1");
      expect(el).toBeTruthy();
      return el!;
    });
    const to = host.querySelector("#flowchart-n2-2")!;
    act(() => {
      from.dispatchEvent(new MouseEvent("pointerdown", { bubbles: true, clientX: 0, clientY: 0, button: 0 }));
      window.dispatchEvent(new MouseEvent("pointermove", { clientX: 40, clientY: 20 }));
      to.dispatchEvent(new MouseEvent("pointerover", { bubbles: true }));
      window.dispatchEvent(new MouseEvent("pointerup", { clientX: 40, clientY: 20 }));
    });

    // C 原本只依赖 A（needs=[a]），加上 B → [a, b]
    await waitFor(() => expect(spy).toHaveBeenCalledWith("r1", "c", ["a", "b"]));
  });

  it("重复连线只提示、不重复写入（该边已在声明里）", async () => {
    const spy = vi.spyOn(api, "setStageNeeds").mockResolvedValue(
      pipelineCfg(true) as Awaited<ReturnType<typeof api.setStageNeeds>>);
    const push = renderRunnable(pipelineCfg(true));
    await waitFor(() => expect(screen.queryByText("加载流程配置…")).toBeNull());

    const host = screen.getByTestId("pipeline-flowchart");
    const from = await waitFor(() => {
      const el = host.querySelector("#flowchart-n0-0");
      expect(el).toBeTruthy();
      return el!;
    });
    const to = host.querySelector("#flowchart-n2-2")!;
    act(() => {
      from.dispatchEvent(new MouseEvent("pointerdown", { bubbles: true, clientX: 0, clientY: 0, button: 0 }));
      window.dispatchEvent(new MouseEvent("pointermove", { clientX: 40, clientY: 20 }));
      to.dispatchEvent(new MouseEvent("pointerover", { bubbles: true }));
      window.dispatchEvent(new MouseEvent("pointerup", { clientX: 40, clientY: 20 }));
    });

    // C 已经有 A 这条上游：不写库，只提示（避免把已编排的依赖重写成同一份）
    await waitFor(() => expect(push).toHaveBeenCalledWith(
      "「阶段A」已经是「阶段C」的上游", "info"));
    expect(spy).not.toHaveBeenCalled();
  });

  it("图上点连线 = 断开该依赖（依赖变化即重新推导层号）", async () => {
    const spy = vi.spyOn(api, "setStageNeeds").mockResolvedValue(
      pipelineCfg(true) as Awaited<ReturnType<typeof api.setStageNeeds>>);
    renderRunnable(pipelineCfg(false));
    await waitFor(() => expect(screen.queryByText("加载流程配置…")).toBeNull());

    const host = screen.getByTestId("pipeline-flowchart");
    const edge = await waitFor(() => {
      const el = host.querySelector('path[class*="flowchart-link"]');
      expect(el).toBeTruthy();
      return el!;
    });
    expect(edge.getAttribute("data-edge")).toBe("a>b");
    act(() => {
      edge.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });

    // B 的默认上游是 [a]，断开后没有上游（可直接运行）
    await waitFor(() => expect(spy).toHaveBeenCalledWith("r1", "b", []));
  });

  it("编辑上游：展开依赖面板并勾选，写入 needs", async () => {
    const spy = vi.spyOn(api, "setStageNeeds").mockResolvedValue(
      pipelineCfg(true) as Awaited<ReturnType<typeof api.setStageNeeds>>);
    renderRunnable(pipelineCfg(true));
    await waitFor(() => expect(screen.queryByText("加载流程配置…")).toBeNull());

    // 打开 C 的依赖面板（C 已编排为只依赖 A）：依赖编辑入口已并入列表里的「上游：…」按钮
    const cRow = document.getElementById("pipeline-stage-c")!;
    const upstreamBtn = cRow.querySelector<HTMLButtonElement>('[title^="点击编辑上游依赖"]')!;
    fireEvent.click(upstreamBtn);
    const text = document.body.textContent || "";
    expect(text).toContain("当前等待 1 个上游");

    // 勾上「阶段B」→ 提交 [a, b]（汇合）
    const chips = screen.getAllByText(/阶段[AB]/).filter((el) => el.tagName === "BUTTON");
    fireEvent.click(chips[chips.length - 1]);
    await waitFor(() => expect(spy).toHaveBeenCalled());
    expect(spy.mock.calls[0][0]).toBe("r1");
    expect(spy.mock.calls[0][1]).toBe("c");
    expect(spy.mock.calls[0][2].sort()).toEqual(["a", "b"]);
  });

  it("快捷并行：把上游设成上一阶段的上游（首阶段不参与）", async () => {
    const spy = vi.spyOn(api, "setStageNeeds").mockResolvedValue(
      pipelineCfg(true) as Awaited<ReturnType<typeof api.setStageNeeds>>);
    renderRunnable(pipelineCfg(false));
    await waitFor(() => expect(screen.queryByText("加载流程配置…")).toBeNull());

    // 并行菜单入口已收进卡片「⋯」；展开首阶段可见其并行项禁用提示
    const aRow = document.getElementById("pipeline-stage-a")!;
    fireEvent.click(within(aRow).getByTitle("更多操作：同层并行 / 上移 / 下移"));
    expect(screen.getAllByTitle("首个阶段没有可并行的同伴")).toHaveLength(1);
    // 展开 B 的菜单并点「同层并行」：B 上游设为 A 的上游 = []
    const bRow = document.getElementById("pipeline-stage-b")!;
    fireEvent.click(within(bRow).getByTitle("更多操作：同层并行 / 上移 / 下移"));
    fireEvent.click(screen.getAllByTitle("与上一阶段同层并行：两者同时运行，互不等待")[0]);
    await waitFor(() => expect(spy).toHaveBeenCalled());
    // B 的上游设为 A 的上游 = []
    expect(spy).toHaveBeenCalledWith("r1", "b", []);
  });

  it("泳道可就地整段起跑，并汇总启动结果", async () => {
    const runSpy = vi.spyOn(api, "runStageGroup").mockResolvedValue({
      group: "b",
      stages: [
        { stage: "b", name: "阶段B", codebase_id: null, status: "started", missing: [], missing_names: [] },
        { stage: "c", name: "阶段C", codebase_id: null, status: "started", missing: [], missing_names: [] },
      ],
      started: 2, already_running: 0, blocked: 0, total: 2,
    });
    vi.spyOn(api, "getStageRunStatus").mockResolvedValue({
      running: false, status: "done", started_at: null, event_count: 0, error: null,
    });
    const onGroupLaunched = vi.fn();
    const push = renderRunnable(pipelineCfg(true), onGroupLaunched);
    await waitFor(() => expect(screen.queryByText("加载流程配置…")).toBeNull());

    fireEvent.click(screen.getByText("并行运行本组"));
    await waitFor(() => expect(runSpy).toHaveBeenCalledWith("r1", ["b", "c"], null));
    await waitFor(() => expect(push).toHaveBeenCalledWith(
      "并行运行 2 个阶段：启动 2", "ok"));
    // 每个已起跑阶段都要回主工作台挂独立 SSE，否则工作台来回切换时只有一处有实时正文
    expect(onGroupLaunched).toHaveBeenCalledWith(["b", "c"]);
  });

  /**
   * 默认状态（用户明确要求：不做任何默认依赖）：三个阶段彼此独立，
   * 图里一条边都没有，列表里逐个标「独立节点」。
   */
  it("初始互不依赖：图里没有边，每个阶段都标「独立节点」", async () => {
    renderRunnable(isolatedCfg());
    await waitFor(() => expect(screen.queryByText("加载流程配置…")).toBeNull());

    const chart = screen
      .getByTestId("pipeline-flowchart")
      .getAttribute("data-chart") || "";
    expect(chart).toContain("flowchart LR");
    expect(chart).not.toContain("-->");
    // 隐形链让独立节点横排成一行（否则 mermaid 会把它们竖着摞成一列）
    expect(chart).toContain("~~~");

    const text = document.body.textContent || "";
    // 逐行平铺（不折叠泳道），每行都标出自己没有上游
    expect(text.match(/上游：无（独立节点）/g)).toHaveLength(3);
    expect(text).not.toContain("个阶段可并行");
    // 没有共享上游 → 不该有「并行」徽标，也不该有组跑入口
    expect(screen.queryByText("并行")).toBeNull();
    expect(screen.queryByText("并行运行本组")).toBeNull();
  });

  it("一键串成线性链 / 全部断开：批量写 needs", async () => {
    const bulk = vi.spyOn(api, "bulkSetStageNeeds").mockResolvedValue(
      isolatedCfg() as Awaited<ReturnType<typeof api.bulkSetStageNeeds>>);
    const push = renderRunnable(isolatedCfg());
    await waitFor(() => expect(screen.queryByText("加载流程配置…")).toBeNull());

    // 工具栏与「互不依赖」提示条各有一个入口，任一都能触发
    fireEvent.click(screen.getAllByText("串成线性链")[0]);
    await waitFor(() => expect(bulk).toHaveBeenCalledWith("r1", "chain"));
    expect(push).toHaveBeenCalledWith(
      "已按当前顺序串成线性链（每个阶段等待前一个阶段）", "ok");

    fireEvent.click(screen.getByText("全部断开"));
    await waitFor(() => expect(bulk).toHaveBeenCalledWith("r1", "clear"));
  });
});

describe("自定义阶段表单：两态执行器与共享范围三态", () => {
  async function openForm() {
    renderDialog({ stages: [], disabled: [], custom: [], catalog: [] }, alice);
    await waitFor(() => expect(screen.queryByText("加载流程配置…")).toBeNull());
    fireEvent.click(screen.getByText("新建阶段"));
  }

  function fillRequired() {
    fireEvent.change(screen.getByPlaceholderText("compliance"),
      { target: { value: "compliance" } });
    fireEvent.change(screen.getByPlaceholderText("合规审查"),
      { target: { value: "合规审查" } });
    fireEvent.change(screen.getByPlaceholderText(/逐条给出合规结论/),
      { target: { value: "逐条给出合规结论" } });
  }

  it("与阶段模板管理同一张表单：入口/标题/提交文案一致，字段齐全且展开在工具条下方", async () => {
    await openForm();
    // 表单紧跟工具条，不再藏在长列表最底部（治理台也是「工具条 → 表单 → 列表」）
    const card = document.getElementById("custom-stage-form")!;
    expect(card.previousElementSibling?.textContent).toContain("串成线性链");
    expect(screen.getByText("新建自定义阶段")).toBeInTheDocument();
    for (const label of [
      "阶段 id", "阶段名称", "执行器", "执行顺序",
      "共享范围", "供应商", "模型", "阶段提示词", "验收标准", "关联技能（skill）",
    ]) {
      expect(screen.getByText(label)).toBeInTheDocument();
    }
    // 归属需求不再是表单项：由当前需求上下文自动绑定
    expect(screen.queryByText("归属需求")).toBeNull();
    expect(screen.queryByRole("combobox", { name: "阶段归属需求" })).toBeNull();
    expect(document.body.textContent).toContain("自动绑定到当前需求");
    // 名称就是唯一展示口径，表单不再收集别名（label 由后端用 name 兜底）
    expect(screen.queryByText("别名")).toBeNull();
    expect(screen.getByRole("combobox", { name: "新建阶段执行器" })).toBeInTheDocument();
    expect(screen.getByRole("combobox", { name: "新建阶段共享范围" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "创建阶段" })).toBeInTheDocument();
    expect(screen.queryByText("加入流程")).toBeNull();
    expect(screen.queryByText("新增自定义阶段")).toBeNull();
  });

  it("只有一个「执行器」，共享范围三态且提交时同时写 scope 与派生 shared", async () => {
    const createSpy = vi.spyOn(api, "createCustomStage").mockResolvedValue({
      stages: [], disabled: [], custom: [], catalog: [],
    });
    await openForm();

    // 「执行器 / 执行模式」两个重复下拉 → 一个互斥的「执行器」，且严格两项
    expect(screen.getByText("执行器")).toBeInTheDocument();
    expect(screen.queryByText("执行模式")).toBeNull();
    expect(screen.queryByText("运行方式")).toBeNull();
    const executor = screen.getByRole("combobox", {
      name: "新建阶段执行器",
    }) as HTMLSelectElement;
    expect(Array.from(executor.options).map((o) => o.value)).toEqual([
      "self", "claude_cli",
    ]);
    const scope = screen.getAllByRole("combobox")
      .find((el) => (el as HTMLSelectElement).value === "requirement") as HTMLSelectElement;
    expect(Array.from(scope.options).map((o) => o.value)).toEqual([
      "requirement", "private", "public",
    ]);

    fillRequired();
    fireEvent.change(scope, { target: { value: "private" } });
    fireEvent.click(screen.getByText("创建阶段"));
    await waitFor(() => expect(createSpy).toHaveBeenCalledTimes(1));
    const payload = createSpy.mock.calls[0][1];
    expect(payload.shared_scope).toBe("private");
    expect(payload.shared).toBe(false);
    expect(payload.kind).toBe("doc");
    expect(payload.execution_mode).toBe("self");
    expect(payload.phases).toBeUndefined();
    expect(payload.label).toBeUndefined();   // 不再写别名，展示名统一取 name
  });

  it("选 Claude CLI 执行器时一次写入 kind/execution_mode，不再有第二个模式下拉", async () => {
    const createSpy = vi.spyOn(api, "createCustomStage").mockResolvedValue({
      stages: [], disabled: [], custom: [], catalog: [],
    });
    await openForm();
    const executor = screen.getByRole("combobox", {
      name: "新建阶段执行器",
    }) as HTMLSelectElement;
    fireEvent.change(executor, { target: { value: "claude_cli" } });
    expect(screen.queryByText("执行模式")).toBeNull();
    fillRequired();
    fireEvent.click(screen.getByText("创建阶段"));
    await waitFor(() => expect(createSpy).toHaveBeenCalledTimes(1));
    const payload = createSpy.mock.calls[0][1];
    expect(payload.kind).toBe("claude_code");
    expect(payload.execution_mode).toBe("shell");
    expect(payload.phases).toBeUndefined();
  });
});

/** 阶段进 / 出流程的操作词：不用「启用 / 停用」这种电源开关措辞，也不与「删除」混淆。
 *  「移除」只退出流程、阶段定义与产出都保留，与「⋯」菜单里的「删除阶段」是两回事。 */
describe("阶段使用 / 移除的措辞与行为", () => {
  const mixedCfg = () => ({
    stages: [
      {
        id: "plan", order: 1, name: "规划", label: "规划", kind: "doc",
        acceptance: [], input_doc_types: [], is_custom: false, enabled: true,
      },
      {
        id: "review", order: 2, name: "评审", label: "评审", kind: "doc",
        acceptance: [], input_doc_types: [], is_custom: false, enabled: false,
      },
    ],
    disabled: ["review"], custom: [], catalog: [],
  });
  type Cfg = Awaited<ReturnType<typeof api.getPipelineConfig>>;

  const openMixed = () => {
    vi.spyOn(api, "getPipelineConfig").mockResolvedValue(mixedCfg() as Cfg);
    const push = vi.fn();
    render(
      <PipelineCustomizeDialog
        open
        onClose={vi.fn()}
        requirementId="r1"
        providers={[]}
        onChanged={vi.fn()}
        push={push}
      />,
    );
    return push;
  };

  it("生效流程用「移除」、已移除区用「使用」，全页不再出现启用 / 停用", async () => {
    openMixed();
    await waitFor(() => expect(screen.queryByText("加载流程配置…")).toBeNull());

    expect(screen.getByRole("button", { name: "移除" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "使用" })).toBeInTheDocument();
    // 按按钮文案精确断言：document.body.textContent 会带上 mermaid 注入的样式注释，
    // 其中「悬停用紫色」恰好含「停用」二字，但不能代表任何用户可见措辞。
    const buttonLabels = screen.getAllByRole("button")
      .map((b) => b.textContent?.trim() || "");
    expect(buttonLabels).not.toContain("启用");
    expect(buttonLabels).not.toContain("停用");
    const text = document.body.textContent || "";
    expect(text).toContain("已移除（1）");
    expect(text).toContain("阶段定义与已有产出保留");
    expect(screen.queryByText(/已停用/)).toBeNull();
  });

  it("「移除」写 enabled=false，按钮说明不删定义与产出，toast 用「已移除」", async () => {
    const push = openMixed();
    const setSpy = vi.spyOn(api, "setStageEnabled").mockResolvedValue(mixedCfg() as Cfg);
    await waitFor(() => expect(screen.queryByText("加载流程配置…")).toBeNull());

    const btn = screen.getByRole("button", { name: "移除" });
    expect(btn.getAttribute("title")).toContain("阶段定义与已有产出保留");
    fireEvent.click(btn);
    await waitFor(() => expect(setSpy).toHaveBeenCalledWith("r1", "plan", false));
    expect(push).toHaveBeenCalledWith("已移除「规划」", "ok");
  });

  it("「使用」把已移除阶段加回流程，写 enabled=true，toast 用「已使用」", async () => {
    const push = openMixed();
    const setSpy = vi.spyOn(api, "setStageEnabled").mockResolvedValue(mixedCfg() as Cfg);
    await waitFor(() => expect(screen.queryByText("加载流程配置…")).toBeNull());

    const btn = screen.getByRole("button", { name: "使用" });
    expect(btn.getAttribute("title")).toContain("加回当前生效流程");
    fireEvent.click(btn);
    await waitFor(() => expect(setSpy).toHaveBeenCalledWith("r1", "review", true));
    expect(push).toHaveBeenCalledWith("已使用「评审」", "ok");
  });
});

/**
 * 契约台账参与模式：**不是所有阶段都需要契约台账**。
 *
 * 参与度在流程编排里按阶段配（不涉及 / 只读对齐 / 强制对齐），后端写入需求级覆盖记录。
 * 前端只负责三件事：把当前档位显示清楚、可选、可恢复默认；全局关闭时明确说明不生效。
 */
function ledgerCfg(opts?: { enabled?: boolean }) {
  const enabled = opts?.enabled ?? true;
  return {
    stages: [
      {
        id: "plan", order: 1, name: "规划", label: "规划", kind: "doc",
        acceptance: [], input_doc_types: [], is_custom: false, enabled: true,
        ledger_mode: "require", ledger_mode_declared: false,
      },
      {
        id: "build", order: 2, name: "构建", label: "构建", kind: "doc",
        acceptance: [], input_doc_types: ["plan"], is_custom: false, enabled: true,
        ledger_mode: "consume", ledger_mode_declared: true,
      },
    ],
    disabled: [], custom: [], catalog: [],
    ledger: {
      enabled, gate: true, source_stage: "plan",
      modes: ["off", "consume", "require"],
      labels: { off: "不涉及", consume: "只读对齐", require: "强制对齐" },
    },
  };
}

function openLedgerDialog(cfg: unknown) {
  type Cfg = Awaited<ReturnType<typeof api.getPipelineConfig>>;
  vi.spyOn(api, "getPipelineConfig").mockResolvedValue(cfg as Cfg);
  const push = vi.fn();
  render(
    <PipelineCustomizeDialog
      open onClose={vi.fn()} requirementId="r1" providers={[]}
      onChanged={vi.fn()} push={push} currentUser={alice}
    />,
  );
  return push;
}

describe("契约台账参与模式（流程编排里可配）", () => {
  it("按阶段显示当前档位：来源阶段单独标注，强制 / 只读一眼可辨", async () => {
    openLedgerDialog(ledgerCfg());
    await waitFor(() => expect(screen.queryByText("加载流程配置…")).toBeNull());

    const text = document.body.textContent || "";
    expect(text).toContain("契约台账：来源阶段 · 强制对齐");
    expect(text).toContain("契约台账：只读对齐");
    // 顶部全局口径：说明台账已启用，且点得进每行的配置
    expect(text).toContain("契约台账");
  });

  it("点行内入口 → 三档可选项；选「不涉及」即写后端", async () => {
    const spy = vi.spyOn(api, "setStageLedgerMode").mockResolvedValue(
      ledgerCfg() as Awaited<ReturnType<typeof api.setStageLedgerMode>>);
    const push = openLedgerDialog(ledgerCfg());
    await waitFor(() => expect(screen.queryByText("加载流程配置…")).toBeNull());

    const buildRow = document.getElementById("pipeline-stage-build")!;
    fireEvent.click(within(buildRow).getByTitle(/配置本阶段是否参与跨系统契约台账/));

    expect(document.body.textContent).toContain("选择「构建」参与");
    // 三档的说明都写清「关掉之后会发生什么」，而不只是三个词
    expect(document.body.textContent).toContain("不注入契约、不做门禁");
    expect(document.body.textContent).toContain("须先把台账收干净");
    // 当前档位标出来（本需求已单独配过 → 可恢复默认）
    expect(document.body.textContent).toContain("本需求已单独配置（当前：只读对齐）");

    fireEvent.click(screen.getByText("不涉及").closest("button")!);
    await waitFor(() => expect(spy).toHaveBeenCalledWith("r1", "build", "off"));
    expect(push).toHaveBeenCalledWith("「构建」契约台账：不涉及", "ok");
  });

  it("「恢复默认」只在配过覆盖时可用，并传 null 清除", async () => {
    const spy = vi.spyOn(api, "setStageLedgerMode").mockResolvedValue(
      ledgerCfg() as Awaited<ReturnType<typeof api.setStageLedgerMode>>);
    openLedgerDialog(ledgerCfg());
    await waitFor(() => expect(screen.queryByText("加载流程配置…")).toBeNull());

    // plan 没有覆盖 → 恢复默认禁用
    fireEvent.click(within(document.getElementById("pipeline-stage-plan")!)
      .getByTitle(/配置本阶段是否参与跨系统契约台账/));
    expect(screen.getByRole("button", { name: "跟随默认" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "收起" }));

    // build 有覆盖 → 可恢复默认
    fireEvent.click(within(document.getElementById("pipeline-stage-build")!)
      .getByTitle(/配置本阶段是否参与跨系统契约台账/));
    fireEvent.click(screen.getByRole("button", { name: "跟随默认" }));
    await waitFor(() => expect(spy).toHaveBeenCalledWith("r1", "build", null));
  });

  it("全局关闭时显示「全局未启用」且不给配置入口（避免配了不生效）", async () => {
    openLedgerDialog(ledgerCfg({ enabled: false }));
    await waitFor(() => expect(screen.queryByText("加载流程配置…")).toBeNull());

    expect(document.body.textContent).toContain("契约台账：全局未启用");
    const chip = within(document.getElementById("pipeline-stage-build")!)
      .getByText("契约台账：全局未启用").closest("button")!;
    expect(chip).toBeDisabled();
    fireEvent.click(chip);
    expect(document.body.textContent).not.toContain("选择「构建」参与");
  });
});
