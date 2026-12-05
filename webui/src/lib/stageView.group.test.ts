import { describe, it, expect } from "vitest";
import { groupPipelineStages, isParallelLane } from "./stageView";

/**
 * 编排面板的并行分组：把一维顺序列表折叠成「串行阶段 + 并行段」。
 * 语义是「与上一组并行」，所以规则只有一条：声明 parallel 的并入上一组。
 */
describe("groupPipelineStages", () => {
  it("全串行时每个阶段自成一组", () => {
    const groups = groupPipelineStages([
      { id: "a" }, { id: "b" }, { id: "c" },
    ]);
    expect(groups.map((g) => g.head)).toEqual(["a", "b", "c"]);
    expect(groups.every((g) => !g.parallel)).toBe(true);
    expect(groups.every((g) => g.members.length === 1)).toBe(true);
  });

  it("声明并行的阶段并入上一组，一组变并行段", () => {
    const groups = groupPipelineStages([
      { id: "a" }, { id: "b" }, { id: "c", parallel: true }, { id: "d" },
    ]);
    expect(groups.map((g) => g.head)).toEqual(["a", "b", "d"]);
    expect(groups[1].parallel).toBe(true);
    expect(groups[1].members.map((m) => m.id)).toEqual(["b", "c"]);
    expect(groups[0].parallel).toBe(false);
  });

  it("连续多个并行阶段落在同一段内", () => {
    const groups = groupPipelineStages([
      { id: "a" }, { id: "b", parallel: true }, { id: "c", parallel: true },
      { id: "d" },
    ]);
    expect(groups).toHaveLength(2);
    expect(groups[0].parallel).toBe(true);
    expect(groups[0].members.map((m) => m.id)).toEqual(["a", "b", "c"]);
    expect(groups[1].members.map((m) => m.id)).toEqual(["d"]);
  });

  it("首阶段的并行声明被忽略（没有同伴，按串行起组）", () => {
    const groups = groupPipelineStages([{ id: "a", parallel: true }, { id: "b" }]);
    expect(groups[0].head).toBe("a");
    expect(groups[0].parallel).toBe(false);
    expect(groups[0].members.map((m) => m.id)).toEqual(["a"]);
  });

  it("按 layer 合并：同层相邻阶段并成一条泳道", () => {
    const groups = groupPipelineStages([
      { id: "a", layer: 0 }, { id: "b", layer: 1 }, { id: "c", layer: 1 },
    ]);
    expect(groups.map((g) => g.head)).toEqual(["a", "b"]);
    expect(groups[1].parallel).toBe(true);
    expect(groups[1].layer).toBe(1);
    expect(groups[1].members.map((m) => m.id)).toEqual(["b", "c"]);
  });

  it("层号允许回退：同一层出现两次时不强行合并成一段", () => {
    const groups = groupPipelineStages([
      { id: "a", layer: 0 }, { id: "b", layer: 1 }, { id: "c", layer: 0 },
    ]);
    expect(groups.map((g) => g.head)).toEqual(["a", "b", "c"]);
    expect(groups[2].layer).toBe(0);
  });

  it("空列表返回空分组", () => {
    expect(groupPipelineStages([])).toEqual([]);
  });
});

/**
 * 泳道判据：`needs` 没有默认依赖（未声明即无上游），所以默认管道里全部阶段都在第 0 层。
 * 只认 `layer > 0` 会让泳道永不出现、「并行运行本组」入口点不到。
 */
describe("isParallelLane", () => {
  it("同层 ≥2 且层号 > 0 → 泳道", () => {
    const [g] = groupPipelineStages([
      { id: "a", layer: 1 }, { id: "b", layer: 1 },
    ]);
    expect(isParallelLane(g)).toBe(true);
  });

  it("第 0 层全靠 needs 显式声明才折泳道", () => {
    const [undeclared] = groupPipelineStages([
      { id: "a", layer: 0 }, { id: "b", layer: 0 },
    ]);
    expect(isParallelLane(undeclared)).toBe(false);   // 默认未排依赖：平铺

    const [declared] = groupPipelineStages([
      { id: "a", layer: 0, needs_declared: true },
      { id: "b", layer: 0, needs_declared: true },
    ]);
    expect(isParallelLane(declared)).toBe(true);      // 显式写 needs: []：要第一层并跑
  });

  it("段内只要有一个没声明过，就不折泳道（半个泳道比不折更误导）", () => {
    const [g] = groupPipelineStages([
      { id: "a", layer: 0, needs_declared: true }, { id: "b", layer: 0 },
    ]);
    expect(isParallelLane(g)).toBe(false);
  });

  it("单成员段永远不是泳道", () => {
    const [g] = groupPipelineStages([{ id: "a", needs_declared: true }]);
    expect(isParallelLane(g)).toBe(false);
  });
});

/**
 * 流程图源码生成：编排面板把结果交给 mermaid 渲染，所以这里只需锁定「阶段列表 →
 * 源码」的确定性映射（节点、边、转义、悬空上游），排版由 mermaid 负责。
 */
import { buildPipelineFlowchart } from "./stageView";

describe("buildPipelineFlowchart", () => {
  const chain = [
    { id: "a", label: "调研", input_doc_types: [] },
    { id: "b", label: "规划", input_doc_types: ["a"] },
    { id: "c", label: "设计", input_doc_types: ["b"] },
  ];

  it("线性链：n0→n1→n2 三条声明 + 两条边，方向默认 LR", () => {
    const { chart } = buildPipelineFlowchart(chain);
    const lines = chart.trim().split("\n");
    expect(lines[0]).toContain('"flowchart"');
    expect(lines[1]).toBe("flowchart LR");
    // 源码末尾还有配色用的 classDef / class 语句，图结构断言只看节点与边
    const body = lines.slice(2).filter((l) => !/^\s*(class(Def)?|linkStyle) /.test(l));
    expect(body).toEqual([
      '  n0("调研")',
      '  n1("规划")',
      '  n2("设计")',
      "  n0-->n1",
      "  n1-->n2",
    ]);
  });

  it("分叉 / 汇合：保留分叉边与汇合边，且按阶段声明顺序输出", () => {
    const { chart } = buildPipelineFlowchart([
      { id: "a", label: "调研" },
      { id: "b", label: "规划", input_doc_types: ["a"] },
      { id: "c", label: "设计", input_doc_types: ["a"] },
      { id: "t", label: "测试", input_doc_types: ["a", "b", "c"] },
    ]);
    expect(chart).toContain("  n0-->n1");
    expect(chart).toContain("  n0-->n2");
    expect(chart).toContain("  n1-->n3");
    expect(chart).toContain("  n2-->n3");
    // a→t 可经 b / c 到达，属冗余边：约简后不画
    expect(chart).not.toContain("  n0-->n3");
  });

  it("传递约简：冗余的跨层连边被收紧成一条直线，不再是一张蛛网", () => {
    const full = ["a", "b", "c", "d"];
    const { chart } = buildPipelineFlowchart(
      full.map((id, i) => ({ id, label: id, input_doc_types: full.slice(0, i) })));
    const edges = chart.trim().split("\n").filter((l) => l.includes("-->"));
    // 手工把 4 个阶段两两相连本应 6 条边（a→b、a→c、a→d…），约简后只剩链式 3 条
    expect(edges).toEqual(["  n0-->n1", "  n1-->n2", "  n2-->n3"]);
  });

  it("minimizeEdges=false 时保留全部声明边（用于排查「到底依赖了谁」）", () => {
    const { chart } = buildPipelineFlowchart(
      [
        { id: "a", label: "a" },
        { id: "b", label: "b", input_doc_types: ["a"] },
        { id: "c", label: "c", input_doc_types: ["a", "b"] },
      ],
      { minimizeEdges: false },
    );
    expect(chart).toContain("  n0-->n2");
    expect(chart).toContain("  n1-->n2");
  });

  it("节点 key 映射为 n0/n1…，并可从 key 反查阶段 id", () => {
    const { keyById, idByKey } = buildPipelineFlowchart([
      { id: "my-stage.v2", label: "自定义" },
      { id: "build", label: "构建" },
    ]);
    // 阶段 id 含 '-' '.' 时不能直接当 mermaid 节点 id，必须映射
    expect(keyById["my-stage.v2"]).toBe("n0");
    expect(keyById.build).toBe("n1");
    expect(idByKey).toEqual({ n0: "my-stage.v2", n1: "build" });
  });

  it("标签转义：内部双引号换成单引号，空标签回落阶段 id", () => {
    const { chart } = buildPipelineFlowchart([
      { id: "a", label: '带"引号"的标签' },
      { id: "b", label: "   " },
    ]);
    expect(chart).toContain(`n0("带'引号'的标签")`);
    // 空标签回落 id（此处 label 只有空白）
    expect(chart).toContain('n1("b")');
  });

  it("悬空上游 / 自环 / 重复边都不画", () => {
    const { chart } = buildPipelineFlowchart([
      { id: "a", label: "A", input_doc_types: ["ghost", "a"] },
      { id: "b", label: "B", input_doc_types: ["a", "a"] },
    ]);
    expect(chart).not.toContain("ghost");
    expect(chart).not.toContain("n0-->n0");
    expect(chart.match(/n0-->n1/g)).toHaveLength(1);
  });

  it("方向可切成 TB（自上而下的经典 mermaid 画法）", () => {
    expect(buildPipelineFlowchart(chain, { direction: "TB" }).chart)
      .toContain("flowchart TB");
  });

  it("主题随界面切换：暗色用 dark，浅色用 default", () => {
    expect(buildPipelineFlowchart(chain).chart).toContain('"theme": "default"');
    expect(buildPipelineFlowchart(chain, { theme: "dark" }).chart)
      .toContain('"theme": "dark"');
  });

  // ---- 进度配色：看图即知跑到哪一步 --------------------------------------
  it("每种状态一个 classDef + 一条批量 class 语句", () => {
    const { chart } = buildPipelineFlowchart([
      { id: "a", label: "调研", status: "confirmed" },
      { id: "b", label: "规划", status: "draft" },
      { id: "c", label: "设计", status: "pending" },
    ]);
    expect(chart).toContain("classDef stConfirmed fill:#dcfce7,stroke:#16a34a");
    expect(chart).toContain("classDef stDraft fill:#fef9c3,stroke:#ca8a04");
    // 与 index.css 的 --pending-line(#64748b) 及暗色表逐值对齐（旧 #cbd5e1 会与列表徽标两种灰）
    expect(chart).toContain("classDef stPending fill:#f1f5f9,stroke:#64748b");
    expect(chart).toContain("  class n0 stConfirmed");
    expect(chart).toContain("  class n1 stDraft");
    expect(chart).toContain("  class n2 stPending");
  });

  it("只为出现的状态输出 classDef：同状态合并成一语句，不留死样式", () => {
    const { chart } = buildPipelineFlowchart([
      { id: "a", status: "running" },
      { id: "b", status: "running" },
    ]);
    expect(chart).toContain("classDef stRunning");
    expect(chart).not.toContain("classDef stConfirmed");
    expect(chart).toContain("  class n0,n1 stRunning");
  });

  it("未给状态按 pending 处理（老数据不会变成无样式节点）", () => {
    expect(buildPipelineFlowchart([{ id: "a" }]).chart).toContain("class n0 stPending");
  });

  it("stale 用红色；暗色主题换深底浅字，语义不变", () => {
    const light = buildPipelineFlowchart([{ id: "a", status: "stale" }]).chart;
    expect(light).toContain("fill:#fee2e2,stroke:#dc2626");
    const dark = buildPipelineFlowchart([{ id: "a", status: "stale" }], { theme: "dark" }).chart;
    expect(dark).toContain("fill:#450a0a,stroke:#f87171");
  });

  it("连线按下游阶段状态上色：待确认黄、需重跑红、未开始灰", () => {
    const { chart } = buildPipelineFlowchart([
      { id: "a", label: "调研", status: "confirmed" },
      { id: "b", label: "规划", input_doc_types: ["a"], status: "draft" },
      { id: "c", label: "设计", input_doc_types: ["b"], status: "stale" },
      { id: "d", label: "构建", input_doc_types: ["c"], status: "pending" },
    ]);
    // linkStyle 的下标就是边的声明顺序：a→b=0、b→c=1、c→d=2
    expect(chart).toContain("linkStyle 0 stroke:#d97706");
    expect(chart).toContain("linkStyle 1 stroke:#dc2626");
    expect(chart).toContain("linkStyle 2 stroke:#94a3b8");

    // 暗色主题换一套更亮的线色
    const dark = buildPipelineFlowchart(
      [
        { id: "a", label: "a" },
        { id: "b", label: "b", input_doc_types: ["a"], status: "draft" },
      ],
      { theme: "dark" },
    ).chart;
    expect(dark).toContain("linkStyle 0 stroke:#fbbf24");
  });

  it("同状态的连线合并成一条 linkStyle 语句（源码不啰嗦）", () => {
    const { chart } = buildPipelineFlowchart([
      { id: "a", label: "a", status: "confirmed" },
      { id: "b", label: "b", input_doc_types: ["a"], status: "confirmed" },
      { id: "c", label: "c", input_doc_types: ["b"], status: "confirmed" },
    ]);
    const links = chart.split("\n").filter((l) => l.includes("linkStyle"));
    expect(links).toEqual(["  linkStyle 0,1 stroke:#16a34a,stroke-width:1.8px"]);
  });

  it("全部断开：用隐形链（~~~）把独立节点排成一行，仍不画任何依赖边", () => {
    const { chart } = buildPipelineFlowchart([
      { id: "a", label: "调研" },
      { id: "b", label: "规划" },
      { id: "c", label: "设计" },
    ]);
    // 隐形链只是布局锚，不产生依赖：源码里没有任何 -->
    expect(chart).not.toContain("-->");
    const body = chart.trim().split("\n").filter((l) => !/^\s*class(Def)? /.test(l));
    expect(body.filter((l) => l.includes("~~~"))).toEqual([
      "  n0 ~~~ n1",
      "  n1 ~~~ n2",
    ]);
  });

  it("空列表只产出画布头，不产出节点", () => {
    const { chart, keyById } = buildPipelineFlowchart([]);
    expect(chart.trim().split("\n")).toHaveLength(2);
    expect(keyById).toEqual({});
  });
});
