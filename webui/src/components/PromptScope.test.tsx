import { describe, it, expect, vi, afterEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { AppHeader } from "./AppHeader";
import { StageOverrideDialog } from "./StageOverrideDialog";
import { StageTemplateAdminDialog } from "./StageTemplateAdminDialog";
import { api } from "../lib/api";
import { SKILL_NAMES, describeSkill } from "../lib/skillCatalog";
import type { User, CustomStageDef } from "../lib/api";

/**
 * 提示词两套配置的「去重」契约：
 * - 顶栏不再常驻「提示词」入口（与阶段卡片「定制」并列时被当成同一功能），
 *   但保留「搜索 ⌘K」作为全局提示词维护的可见发现点；
 * - 默认模板（系统内置阶段内容字段，仅新需求模板）由管理员在「阶段模板管理」维护，
 *   与「阶段定制（本需求 × 本阶段）」是两层作用域，且能从需求级「阶段定制」一键跳到默认模板。
 */
afterEach(() => vi.restoreAllMocks());

const user: User = {
  id: "u1", username: "tester", display_name: "测试用户",
  role: "member", disabled: false,
};

function renderHeader() {
  const noop = vi.fn();
  render(
    <AppHeader
      onOpenProviderConfig={noop}
      dark={false}
      onToggleDark={noop}
      authUser={user}
      onOpenUserManagement={noop}
      onOpenStageTemplates={noop}
      onLogout={noop}
      onOpenPalette={noop}
    />,
  );
  return noop;
}

describe("顶栏提示词入口已收敛", () => {
  it("不再有「提示词」按钮，但保留搜索 ⌘K 发现点", () => {
    renderHeader();
    expect(screen.queryByRole("button", { name: /提示词/ })).toBeNull();
    expect(screen.getByTitle(/搜索需求 \/ 执行命令/)).toBeInTheDocument();
  });
});

describe("管理员阶段模板管理弹窗", () => {
  it("标题与说明都标明「仅管理员 · 新需求模板」，并指向阶段卡片定制", async () => {
    vi.spyOn(api, "getStageTemplates").mockResolvedValue({
      stages: [
        {
          stage_id: "research", name: "调研", kind: "doc",
          prompts: [{ key: "main", role: null, label: "主提示词", default_prompt: "默认调研", template_prompt: null, customized: false }],
          acceptance: { default: ["a"], template: null, customized: false },
          skills: { default: ["s1"], template: null, customized: false },
          customized: false,
        },
      ],
      total: 1,
    });
    render(<StageTemplateAdminDialog open onClose={vi.fn()} />);
    expect(screen.getByText("阶段模板管理")).toBeInTheDocument();
    expect(screen.getByText("仅管理员")).toBeInTheDocument();
    expect(screen.getByText(/不影响已有需求/)).toBeInTheDocument();
    // 等异步加载落地，避免 act(...) 警告（"调研" 同时出现在阶段胶囊与选中阶段标题，用 getAll 规避多重匹配）
    await waitFor(() => expect(screen.getAllByText("调研").length).toBeGreaterThanOrEqual(1));
  });
});

describe("阶段模板：提示词关联与占位符", () => {
  /** 多角色文档阶段：两条提示词各锚定一个子阶段角色。 */
  function mockDesign(health: Record<string, unknown> = {}) {
    vi.spyOn(api, "getStageTemplates").mockResolvedValue({
      stages: [
        {
          stage_id: "design", name: "详细设计", kind: "multi_doc",
          prompts: [
            { key: "system_architect", role: "system_architect", label: "子阶段 · 系统架构",
              default_prompt: "架构：{inputs.plan}", template_prompt: null, customized: false,
              health },
            { key: "frontend_prototype", role: "frontend_prototype", label: "子阶段 · 前端原型",
              default_prompt: "原型：{phase.system_architect}", template_prompt: null, customized: false,
              health: {} },
          ],
          placeholders: [
            { token: "{requirement_content}", desc: "需求正文（Markdown）" },
            { token: "{inputs.plan}", desc: "上游「方案」的已确认产出" },
            { token: "{phase.system_architect}", desc: "前序子阶段「系统架构」的产出" },
          ],
          acceptance: { default: [], template: null, customized: false },
          skills: { default: [], template: null, customized: false },
          customized: false,
        },
      ],
      total: 1,
    });
  }

  it("标出子阶段执行顺序与角色锚点，且不再有「关联角色」", async () => {
    mockDesign();
    render(<StageTemplateAdminDialog open onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText("system_architect")).toBeInTheDocument());

    expect(document.body.textContent).toContain("按 系统架构 → 前端原型 顺序执行");
    expect(document.body.textContent).toContain("每条提示词只在其对应的子阶段执行时生效");
    expect(document.body.textContent).not.toContain("关联角色");
    expect(document.body.textContent).not.toContain("roles");
  });

  it("点占位符标签即插入到提示词末尾", async () => {
    mockDesign();
    render(<StageTemplateAdminDialog open onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText("system_architect")).toBeInTheDocument());

    const box = screen.getAllByRole("textbox")[0] as HTMLTextAreaElement;
    expect(box.value).toBe("架构：{inputs.plan}");
    fireEvent.click(screen.getByText("{requirement_content}"));
    expect(box.value).toBe("架构：{inputs.plan}{requirement_content}");
  });

  it("保存固定在 footer，阶段清单带序号与选中语义", async () => {
    mockDesign();
    render(<StageTemplateAdminDialog open onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText("system_architect")).toBeInTheDocument());

    // 两套任务是可见、可访问的 tab，选中态由 aria-selected 表达而非只靠配色
    const tabs = screen.getAllByRole("tab");
    expect(tabs).toHaveLength(2);
    expect(tabs[0].getAttribute("aria-selected")).toBe("true");
    // 阶段顺序与首页 / 流程编排页的 01… 编号对齐，选中项有 aria-current
    expect(screen.getByText("01")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /第 1 个阶段/ }).getAttribute("aria-current")).toBe("true");
    // 保存区固定在底部：未编辑时状态明确且按钮禁用，不会埋在长表单末尾
    expect(screen.getByText(/内容已是最新/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "保存" })).toBeDisabled();
  });

  it("改动提示词后底部状态立即变为未保存", async () => {
    mockDesign();
    render(<StageTemplateAdminDialog open onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText("system_architect")).toBeInTheDocument());

    const box = screen.getAllByRole("textbox")[0] as HTMLTextAreaElement;
    fireEvent.change(box, { target: { value: "改过的提示词" } });
    expect(screen.getByText(/有未保存的改动/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "保存" })).not.toBeDisabled();
  });

  it("切到别的阶段后仍能看到上一阶段的未保存改动（不丢编辑）", async () => {
    const mk = (id: string, name: string) => ({
      stage_id: id, name, kind: "doc" as const,
      prompts: [{ key: "main", role: null, label: "主提示词",
        default_prompt: `默认${name}`, template_prompt: null, customized: false }],
      acceptance: { default: [], template: null, customized: false },
      skills: { default: [], template: null, customized: false },
      customized: false,
    });
    vi.spyOn(api, "getStageTemplates").mockResolvedValue({
      stages: [mk("research", "调研"), mk("plan", "规划")], total: 2,
    });
    render(<StageTemplateAdminDialog open onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText("01")).toBeInTheDocument());

    fireEvent.change(screen.getAllByRole("textbox")[0], { target: { value: "改过" } });
    fireEvent.click(screen.getByRole("button", { name: /第 2 个阶段/ }));
    // 脏状态按全量统计，切阶段后不能误报「内容已是最新」
    expect(screen.getByText(/有未保存的改动 · 1 个阶段/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "保存" })).not.toBeDisabled();
  });

  it("模板漏掉系统注入占位符时当场给出警告", async () => {
    mockDesign({
      degraded: true,
      missing_placeholders: ["multi_codebase_guidance"],
      warning: "当前自定义提示词缺少系统注入占位符：multi_codebase_guidance（多代码库调研专项指引）。",
    });
    render(<StageTemplateAdminDialog open onClose={vi.fn()} />);
    await waitFor(() =>
      expect(document.body.textContent).toContain("缺少系统注入占位符"));
    expect(document.body.textContent).toContain("多代码库调研专项指引");
    // 警告走统一语义提示条（text-warn-text），不再手写 amber 色阶 / dark: 变体
    expect(document.querySelector(".text-warn-text")).toBeTruthy();
    expect(document.body.innerHTML).not.toContain("dark:bg-amber");
  });
});

describe("技能关联统一选择器", () => {
  const overrideWithSkills = () => vi.spyOn(api, "getStageOverride").mockResolvedValue({
    acceptance_effective: [], acceptance_default: [], acceptance_overridden: false,
    prompts: [],
    skills: ["prime-codebase", "ghost-skill", "piv-implement"],
    skills_default: ["prime-codebase"], skills_overridden: true,
    available_skills: ["prime-codebase", "piv-implement", "ast-grep", "plan-create-prd"],
    invalid_skills: ["ghost-skill"],
    incompatible_skills: [{ skill: "piv-implement", missing_tools: ["Bash(npm:*)"] }],
  } as Awaited<ReturnType<typeof api.getStageOverride>>);

  function renderOverride() {
    render(
      <StageOverrideDialog requirementId="r1" stageId="build" stageName="编码实现"
        onClose={vi.fn()} onSaved={vi.fn()} />,
    );
  }

  it("健康状态落在每个技能 chip 上，且点名后果与处理动作", async () => {
    overrideWithSkills();
    renderOverride();
    await waitFor(() => expect(screen.queryByText("加载定制…")).toBeNull());

    // 失效 / 工具缺失不再是两段顶部小灰字，而是各自 chip 上的「色 + 文字」
    const badChip = screen.getByText("ghost-skill").closest("[role=listitem]")!;
    expect(badChip.className).toContain("text-bad-text");
    expect(badChip.textContent).toContain("已失效");
    const warnChip = screen.getByText("piv-implement").closest("[role=listitem]")!;
    expect(warnChip.className).toContain("text-warn-text");
    expect(warnChip.textContent).toContain("缺工具");

    expect(document.body.textContent).toContain("保存会被拒绝，请先移除");
    expect(document.body.textContent).toContain("缺 Bash(npm:*)");
    // 保存区固定在 footer，不再随长表单滚走
    expect(screen.getByText(/改动仅在保存后生效/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "保存定制" })).toBeInTheDocument();
  });

  it("可搜索候选、点选添加、移除，且支持键盘与自定义名称", async () => {
    overrideWithSkills();
    renderOverride();
    await waitFor(() => expect(screen.queryByText("加载定制…")).toBeNull());

    const combo = screen.getByRole("combobox", { name: /搜索并添加本阶段技能/ });
    expect(screen.queryByRole("option", { name: /ast-grep/ })).toBeNull();
    fireEvent.focus(combo);
    expect(screen.getByRole("option", { name: /ast-grep/ })).toBeInTheDocument();

    // 关键词收敛：36 个目录不该靠一次性 select 盲选
    fireEvent.change(combo, { target: { value: "ast" } });
    expect(screen.queryByRole("option", { name: /plan-create-prd/ })).toBeNull();
    fireEvent.click(screen.getByRole("option", { name: /ast-grep/ }));
    expect(screen.getByText("ast-grep")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "移除技能 ghost-skill" }));
    expect(screen.queryByText("ghost-skill")).toBeNull();

    // 回车可添加清单外的名称（模板层允许、需求层由后端校验）
    fireEvent.change(combo, { target: { value: "brand-new" } });
    fireEvent.keyDown(combo, { key: "Enter" });
    expect(screen.getByText("brand-new")).toBeInTheDocument();
  });

  it("管理员模板层也用同一选择器，不再手打目录名", async () => {
    vi.spyOn(api, "getStageTemplates").mockResolvedValue({
      stages: [{
        stage_id: "research", name: "调研", kind: "doc",
        prompts: [{ key: "main", role: null, label: "主提示词",
          default_prompt: "默认", template_prompt: null, customized: false }],
        acceptance: { default: [], template: null, customized: false },
        skills: { default: ["prime-codebase"], template: null, customized: false },
        customized: false,
      }],
      total: 1,
    });
    render(<StageTemplateAdminDialog open onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText("主提示词")).toBeInTheDocument());

    expect(screen.getByRole("combobox", { name: /搜索并添加关联技能/ })).toBeInTheDocument();
    expect(document.body.innerHTML).not.toContain("每行一个 skill 目录名");
    expect(screen.getByText(/模板层只写入内容字段/)).toBeInTheDocument();
    // 候选来自内置技能目录 + 模板值，无需改后端；
    // 「对比默认」的 <pre> 里也有同名文本，因此断言它确实成了一个已选项
    expect(screen.getAllByRole("listitem").some((li) => li.textContent?.includes("prime-codebase"))).toBe(true);
  });

  it("已选技能直接显示功能说明，未知技能如实标注而不编造", async () => {
    overrideWithSkills();
    renderOverride();
    await waitFor(() => expect(screen.queryByText("加载定制…")).toBeNull());
    // 说明常驻可见，不是只放在 title 里
    expect(screen.getByText("通读结构、文档与关键文件，建立代码库整体理解")).toBeInTheDocument();
    expect(screen.getByText(/暂无内置说明/)).toBeInTheDocument();
  });

  it("候选项带功能说明，中文功能词可检索且不会被当成目录名添加", async () => {
    vi.spyOn(api, "getStageTemplates").mockResolvedValue({
      stages: [{
        stage_id: "research", name: "调研", kind: "doc",
        prompts: [{ key: "main", role: null, label: "主提示词",
          default_prompt: "默认", template_prompt: null, customized: false }],
        acceptance: { default: [], template: null, customized: false },
        skills: { default: [], template: null, customized: false },
        customized: false,
      }],
      total: 1,
    });
    render(<StageTemplateAdminDialog open onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText("主提示词")).toBeInTheDocument());

    const combo = screen.getByRole("combobox", { name: /搜索并添加关联技能/ });
    fireEvent.focus(combo);
    expect(screen.getByRole("option", { name: /用 AST 结构化规则检索与分析代码/ })).toBeInTheDocument();
    // SKILL.md 标了 hidden 的技能不进候选，与后端 _valid_skill_names() 保持一致
    expect(screen.queryByRole("option", { name: /agent-browser/ })).toBeNull();

    // 按中文功能 / 分类检索，不必先记住英文目录名
    fireEvent.change(combo, { target: { value: "评审" } });
    expect(screen.getByRole("option", { name: /技术评审最近改动/ })).toBeInTheDocument();
    expect(screen.queryByRole("option", { name: /agent-browser/ })).toBeNull();
    // 中文词绝不能被当成技能目录名自由添加
    expect(screen.queryByText(/添加自定义名称/)).toBeNull();

    fireEvent.click(screen.getByRole("option", { name: /技术评审最近改动/ }));
    expect(screen.getByText("技术评审最近改动：缺陷、安全与规范，输出报告")).toBeInTheDocument();
  });
});

describe("阶段定制弹窗", () => {
  it("声明「本需求 × 本阶段」，管理员点击「改默认模板」触发跳转", async () => {
    vi.spyOn(api, "getStageOverride").mockResolvedValue({
      acceptance_effective: [], acceptance_default: [], acceptance_overridden: false,
      prompts: [], skills: [], skills_default: [], skills_overridden: false,
      available_skills: [], invalid_skills: [], incompatible_skills: [],
    } as Awaited<ReturnType<typeof api.getStageOverride>>);
    const onOpenStageTemplates = vi.fn();
    render(
      <StageOverrideDialog
        requirementId="r1"
        stageId="design"
        stageName="设计"
        isAdmin
        onClose={vi.fn()}
        onSaved={vi.fn()}
        onOpenStageTemplates={onOpenStageTemplates}
      />,
    );
    expect(screen.getByText("本需求 × 本阶段")).toBeInTheDocument();
    // 等 useEffect 的异步加载落地，避免 React 的 act(...) 警告
    await waitFor(() => expect(screen.queryByText("加载定制…")).toBeNull());
    fireEvent.click(screen.getByRole("button", { name: /改默认模板/ }));
    expect(onOpenStageTemplates).toHaveBeenCalledTimes(1);
  });
});

describe("技能目录摘要的数据契约", () => {
  it("hidden 技能不进候选，但保留说明供读懂历史引用", () => {
    expect(SKILL_NAMES).not.toContain("agent-browser");
    expect(describeSkill("agent-browser")?.summary).toContain("浏览器");
    expect(SKILL_NAMES).toContain("ast-grep");
    expect(SKILL_NAMES).toContain("prime-codebase");
  });
});

describe("阶段模板管理升为一级入口", () => {
  const admin: User = { ...user, role: "admin" };

  it("管理员在顶栏一步直达，且用户菜单不再重复同一入口", () => {
    const onOpen = vi.fn();
    render(
      <AppHeader
        onOpenProviderConfig={vi.fn()}
        dark={false}
        onToggleDark={vi.fn()}
        authUser={admin}
        onOpenUserManagement={vi.fn()}
        onOpenStageTemplates={onOpen}
        onLogout={vi.fn()}
        onOpenPalette={vi.fn()}
      />,
    );
    const entry = screen.getByRole("button", { name: "阶段模板管理" });
    // 作用域写进 title，避免与阶段卡片「定制」（本需求 × 本阶段）混淆
    expect(entry).toHaveAttribute("title", expect.stringContaining("不影响已有需求"));
    fireEvent.click(entry);
    expect(onOpen).toHaveBeenCalledTimes(1);

    // 展开用户菜单后仍只有一个入口（即顶栏那个按钮）
    fireEvent.click(screen.getByTitle("测试用户"));
    expect(screen.getAllByRole("button", { name: "阶段模板管理" })).toHaveLength(1);
  });

  it("非管理员看不到该入口，但仍有搜索发现点", () => {
    renderHeader();
    expect(screen.queryByRole("button", { name: "阶段模板管理" })).toBeNull();
    expect(screen.getByTitle(/搜索需求 \/ 执行命令/)).toBeInTheDocument();
  });
});

describe("阶段模板管理：自定义阶段新建入口与共享范围三态", () => {
  function mockAdminData(defs: CustomStageDef[] = []) {
    vi.spyOn(api, "getStageTemplates").mockResolvedValue({
      stages: [{
        stage_id: "research", name: "调研", kind: "doc",
        prompts: [{ key: "main", role: null, label: "主提示词",
          default_prompt: "默认", template_prompt: null, customized: false }],
        acceptance: { default: [], template: null, customized: false },
        skills: { default: [], template: null, customized: false },
        customized: false,
      }],
      total: 1,
    });
    vi.spyOn(api, "listCustomStageDefs").mockResolvedValue(defs);
    vi.spyOn(api, "listRequirements").mockResolvedValue([
      { id: "requirements:r1", name: "跨系统支付改造" },
    ]);
    // CustomStageForm 现在会拉内置角色清单供关联下拉用
    vi.spyOn(api, "getRoles").mockResolvedValue({ roles: [
      { name: "requirement_researcher", has_persona: true, system_prompt: "调研人格",
        allowed_tools: [], used_by_stages: ["research"], builtin: true },
    ] });
  }

  async function openCreatePanel() {
    render(<StageTemplateAdminDialog open onClose={vi.fn()} />);
    fireEvent.click(screen.getByRole("tab", { name: "自定义阶段" }));
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "新建阶段" })).toBeInTheDocument());
    fireEvent.click(screen.getByRole("button", { name: "新建阶段" }));
    await waitFor(() => expect(screen.getByText("新建自定义阶段")).toBeInTheDocument());
  }

  it("空库也常驻「新建阶段」一级入口；表单只有一个执行器（两项）与三态共享范围", async () => {
    mockAdminData();
    await openCreatePanel();
    expect(screen.getByText(/暂无自定义阶段/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "创建阶段" })).toBeInTheDocument();
    // 「执行器 / 执行模式」两个重复下拉 → 一个互斥的「执行器」，且严格两项
    expect(screen.getByText("执行器")).toBeInTheDocument();
    expect(screen.queryByText("执行模式")).toBeNull();
    expect(screen.queryByText("运行方式")).toBeNull();
    const executor = screen.getByRole("combobox", {
      name: "新建阶段执行器",
    }) as HTMLSelectElement;
    expect(Array.from(executor.options).map((o) => o.value)).toEqual(["self", "claude_cli"]);
    expect(Array.from(executor.options).map((o) => o.textContent)).toEqual([
      "自研执行器", "Claude CLI 执行器",
    ]);
    const scope = screen.getByRole("combobox", {
      name: "新建阶段共享范围",
    }) as HTMLSelectElement;
    expect(Array.from(scope.options).map((o) => o.value)).toEqual([
      "requirement", "private", "public",
    ]);
    expect(Array.from(scope.options).map((o) => o.textContent)).toEqual([
      "仅当前需求可用", "私有 · 自己的所有需求可用", "共享 · 所有人、所有需求可用",
    ]);
    // 归属需求整项移除；全局弹窗未选中需求时「仅当前需求」不可选，默认落到「私有」
    expect(screen.queryByText("归属需求")).toBeNull();
    expect(screen.queryByRole("combobox", { name: "阶段归属需求" })).toBeNull();
    expect(Array.from(scope.options).find((o) => o.value === "requirement")?.disabled).toBe(true);
    expect(scope.value).toBe("private");
  });

  it("归属自动绑定：不选归属需求也能创建，payload 带 shared_scope 与派生 shared", async () => {
    mockAdminData();
    const createSpy = vi.spyOn(api, "createCustomStage").mockResolvedValue({
      stages: [], disabled: [], custom: [], catalog: [],
    });
    await openCreatePanel();
    expect(screen.queryByRole("combobox", { name: "阶段归属需求" })).toBeNull();
    fireEvent.change(screen.getByPlaceholderText("compliance"),
      { target: { value: "compliance" } });
    fireEvent.change(screen.getByPlaceholderText("合规审查"),
      { target: { value: "合规审查" } });
    fireEvent.change(screen.getByPlaceholderText(/逐条给出合规结论/),
      { target: { value: "逐条给出合规结论" } });
    fireEvent.change(screen.getByRole("combobox", { name: "新建阶段共享范围" }),
      { target: { value: "public" } });
    fireEvent.click(screen.getByRole("button", { name: "创建阶段" }));
    await waitFor(() => expect(createSpy).toHaveBeenCalledTimes(1));
    const [rid, payload] = createSpy.mock.calls[0];
    expect(rid).toBe("requirements:r1");
    expect(payload.shared_scope).toBe("public");
    expect(payload.shared).toBe(true);
    expect(payload.kind).toBe("doc");
    expect(payload.execution_mode).toBe("self");
  });

  it("带当前需求上下文：「仅当前需求」可选且创建时自动绑定到该需求", async () => {
    mockAdminData();
    const createSpy = vi.spyOn(api, "createCustomStage").mockResolvedValue({
      stages: [], disabled: [], custom: [], catalog: [],
    });
    render(<StageTemplateAdminDialog
      open onClose={vi.fn()}
      currentRequirementId="requirements:current"
      currentRequirementName="当前需求"
    />);
    fireEvent.click(screen.getByRole("tab", { name: "自定义阶段" }));
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "新建阶段" })).toBeInTheDocument());
    fireEvent.click(screen.getByRole("button", { name: "新建阶段" }));

    const scope = screen.getByRole("combobox", {
      name: "新建阶段共享范围",
    }) as HTMLSelectElement;
    expect(scope.value).toBe("requirement");
    expect(Array.from(scope.options).find((o) => o.value === "requirement")?.disabled).toBe(false);
    expect(document.body.textContent).toContain("自动绑定到当前需求「当前需求」");
    expect(screen.queryByText("归属需求")).toBeNull();

    fireEvent.change(screen.getByPlaceholderText("compliance"),
      { target: { value: "auto_bind" } });
    fireEvent.change(screen.getByPlaceholderText("合规审查"),
      { target: { value: "自动绑定阶段" } });
    fireEvent.change(screen.getByPlaceholderText(/逐条给出合规结论/),
      { target: { value: "逐条核对" } });
    fireEvent.click(screen.getByRole("button", { name: "创建阶段" }));
    await waitFor(() => expect(createSpy).toHaveBeenCalledTimes(1));
    expect(createSpy.mock.calls[0][0]).toBe("requirements:current");
    expect(createSpy.mock.calls[0][1].shared_scope).toBe("requirement");
  });

  it("列表徽标与编辑表单都用三态；旧 bool 定义归一化为 private/public", async () => {
    mockAdminData([{
      requirement_id: "requirements:r1", source_requirement_name: "跨系统支付改造",
      id: "compliance", name: "合规审查", kind: "doc",
      shared_scope: "private", shared: false, created_by: "tester",
      definition: { name: "合规审查", acceptance: ["逐条核对"], skills: [] },
    }]);
    render(<StageTemplateAdminDialog open onClose={vi.fn()} />);
    fireEvent.click(screen.getByRole("tab", { name: "自定义阶段" }));
    await waitFor(() => expect(screen.getByText("私有")).toBeInTheDocument());
    fireEvent.click(screen.getByRole("button", { name: "编辑 合规审查" }));
    const scope = screen.getByRole("combobox", {
      name: "编辑阶段共享范围",
    }) as HTMLSelectElement;
    expect(scope.value).toBe("private");
    expect(screen.queryByRole("checkbox")).toBeNull();   // 不再是布尔开关
  });
});

describe("阶段模板管理：验收标准结构化展示与编辑", () => {
  // 中文条款里天然带逗号 / 分号，旧实现按 /[\n,;]/ 切会把一句话拆成多条
  const clauses = [
    "产出包含接口清单、字段表，且必须标注来源",
    "列出证据文件；并标注版本",
  ];

  function mockTemplates() {
    vi.spyOn(api, "getStageTemplates").mockResolvedValue({
      stages: [{
        stage_id: "research", name: "调研", kind: "doc",
        prompts: [{ key: "main", role: null, label: "主提示词",
          default_prompt: "默认", template_prompt: null, customized: false }],
        acceptance: { default: clauses, template: null, customized: false },
        skills: { default: [], template: null, customized: false },
        customized: false,
      }],
      total: 1,
    });
  }

  it("内置模板逐条展示并可单独增删，保存时中文逗号不会被切成多条", async () => {
    mockTemplates();
    const saveSpy = vi.spyOn(api, "saveStageTemplate").mockResolvedValue({
      success: true, stage: "research", template: null,
    });
    render(<StageTemplateAdminDialog open onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByText("主提示词")).toBeInTheDocument());

    expect(screen.getByText("2 项")).toBeInTheDocument();
    expect(screen.getByRole("textbox", { name: "第 1 项验收标准" })).toHaveValue(clauses[0]);
    expect(screen.getByRole("textbox", { name: "第 2 项验收标准" })).toHaveValue(clauses[1]);
    // 不再是一个「每行一条」的大文本框
    expect(screen.queryByPlaceholderText("每行一条验收标准")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: /添加验收项/ }));
    fireEvent.change(screen.getByRole("textbox", { name: "第 3 项验收标准" }),
      { target: { value: "新增条款，含逗号" } });
    fireEvent.click(screen.getByRole("button", { name: "保存" }));
    await waitFor(() => expect(saveSpy).toHaveBeenCalledTimes(1));
    expect(saveSpy.mock.calls[0][1].acceptance).toEqual([
      ...clauses, "新增条款，含逗号",
    ]);
  });

  it("自定义阶段详情按条展示验收标准，不再用分号挤成一行", async () => {
    mockTemplates();
    vi.spyOn(api, "listCustomStageDefs").mockResolvedValue([{
      requirement_id: "requirements:r1", source_requirement_name: "跨系统支付改造",
      id: "compliance", name: "合规审查", kind: "doc",
      shared_scope: "private", shared: false, created_by: "tester",
      definition: { name: "合规审查", prompt: "主提示词", acceptance: clauses, skills: [] },
    }]);
    render(<StageTemplateAdminDialog open onClose={vi.fn()} />);
    fireEvent.click(screen.getByRole("tab", { name: "自定义阶段" }));
    await waitFor(() => expect(screen.getByText("私有")).toBeInTheDocument());
    fireEvent.click(screen.getByRole("button", { name: "查看 合规审查 详情" }));

    expect(screen.getByText("2 项")).toBeInTheDocument();
    expect(screen.getByText(clauses[0])).toBeInTheDocument();
    expect(screen.getByText(clauses[1])).toBeInTheDocument();
    expect(document.body.textContent).not.toContain(`验收：${clauses.join("；")}`);
    expect(screen.queryByRole("textbox", { name: "第 1 项验收标准" })).toBeNull();
  });
});
