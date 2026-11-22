import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { StageTemplateAdminDialog } from "./StageTemplateAdminDialog";
import { api, type RoleInfo, type StageTemplateList } from "../lib/api";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

const roles: RoleInfo[] = [
  {
    name: "general_doc_writer", label: "通用文档撰写员", has_persona: true,
    system_prompt: "通用人格", allowed_tools: [], used_by_stages: [], builtin: true,
  },
  {
    name: "requirement_researcher", label: "需求调研员", has_persona: true,
    system_prompt: "调研人格", allowed_tools: [], used_by_stages: ["research"], builtin: true,
  },
];

function execView() {
  return {
    roles: { default: ["requirement_researcher"], template: null, customized: false },
    execution_mode: { default: "self", template: null, customized: false },
    shell_cli: { default: "", template: null, customized: false },
    provider: { default: "vllm", template: null, customized: false },
    model: { default: "chat", template: null, customized: false },
    reviewer_execution_mode: { default: "", template: null, customized: false },
    reviewer_shell_cli: { default: "", template: null, customized: false },
    reviewer_provider: { default: "", template: null, customized: false },
    reviewer_model: { default: "", template: null, customized: false },
  };
}

function mockList(overrides?: Partial<StageTemplateList["stages"][number]>): StageTemplateList {
  const base: StageTemplateList["stages"][number] = {
    stage_id: "research",
    name: "Research · 需求调研",
    kind: "doc",
    prompts: [{
      key: "main", role: null, label: "主提示词",
      default_prompt: "调研 {requirement_content}", template_prompt: null, customized: false,
    }],
    acceptance: { default: ["结论明确"], template: null, customized: false },
    skills: { default: [], template: null, customized: false },
    exec: execView(),
    customized: false,
  };
  return { stages: [{ ...base, ...overrides }], total: 1 };
}

function mockApis(list?: StageTemplateList) {
  vi.spyOn(api, "getStageTemplates").mockResolvedValue(list ?? mockList());
  vi.spyOn(api, "getRoles").mockResolvedValue({ roles: roles.map((r) => ({ ...r })) });
}

describe("StageTemplateAdminDialog · 绑定角色 / 执行配置 / 反思验收", () => {
  it("角色独立成块：中文标签 + 默认值提示，执行配置不再含角色", async () => {
    mockApis();
    render(<StageTemplateAdminDialog open onClose={() => {}} providers={[]} />);
    await screen.findByText("绑定角色");
    // 角色按钮用中文标签展示，且归属「绑定角色」独立区块
    expect(screen.getByRole("button", { name: "需求调研员" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "通用文档撰写员" })).toBeTruthy();
    expect(screen.getByText(/阶段默认：需求调研员/)).toBeTruthy();
    // 执行配置与需求工作台「模型方案」同构：摘要行 + 执行/验收两行三下拉
    expect(screen.getByText(/执行配置/)).toBeTruthy();
    expect(screen.getByText("执行方案")).toBeTruthy();
    expect(screen.getByText("验收方案")).toBeTruthy();
    expect(screen.getByText(/收起配置/)).toBeTruthy();
    expect(screen.queryByLabelText("模板 CLI 内建模型")).toBeNull();
    // 执行方式把 mode + cli 合并成一个下拉，首项 = 沿用默认
    const mode = screen.getByLabelText("执行方案的执行方式") as HTMLSelectElement;
    expect(mode.value).toBe("");
    expect(screen.getAllByText(/（默认：自研（内置模型））/).length).toBeGreaterThanOrEqual(1);
    // 每行三个下拉：执行方式 / 供应商 / 模型，验收行同构
    expect(screen.getByLabelText("执行方案的供应商")).toBeTruthy();
    expect(screen.getByLabelText("执行方案的模型")).toBeTruthy();
    expect(screen.getByLabelText("验收方案的执行方式")).toBeTruthy();
    expect(screen.getByLabelText("验收方案的供应商")).toBeTruthy();
    expect(screen.getByLabelText("验收方案的模型")).toBeTruthy();
  });

  it("绑定角色并保存：载荷转换空值为显式 null（=清除模板覆盖）", async () => {
    const save = vi.spyOn(api, "saveStageTemplate")
      .mockResolvedValue({ success: true, stage: "research", template: {} });
    mockApis();
    render(<StageTemplateAdminDialog open onClose={() => {}} providers={[]} />);
    // 选中「通用文档撰写员」→ roles 脏
    fireEvent.click(await screen.findByRole("button", { name: "通用文档撰写员" }));
    fireEvent.click(screen.getByRole("button", { name: /保存/ }));
    await waitFor(() => expect(save).toHaveBeenCalled());
    const [, patch] = save.mock.calls[0];
    expect(patch.roles).toEqual(["general_doc_writer"]);
    // 未改动的执行配置字段整块提交：空值 → 显式 null；内容字段不受 exec 脏标记影响
    expect(patch.execution_mode).toBeNull();
    expect(patch.provider).toBeNull();
    expect(patch.reviewer_provider).toBeNull();
    expect(patch.acceptance).toBeUndefined();
    expect(patch.prompts).toBeUndefined();
    // 已撤掉的 shell_model 不应出现在载荷里
    expect("shell_model" in patch).toBe(false);
  });

  it("验收方案可独立设置并保存 reviewer_* 载荷", async () => {
    const save = vi.spyOn(api, "saveStageTemplate")
      .mockResolvedValue({ success: true, stage: "research", template: {} });
    mockApis();
    render(<StageTemplateAdminDialog open onClose={() => {}} providers={[]} />);
    await screen.findByText("验收方案");
    // 验收执行方式选 self 即产生差异（options 来自阶段默认）
    fireEvent.change(screen.getByLabelText("验收方案的执行方式"), { target: { value: "self" } });
    fireEvent.click(screen.getByRole("button", { name: /保存/ }));
    await waitFor(() => expect(save).toHaveBeenCalled());
    const [, patch] = save.mock.calls[0];
    expect(patch.reviewer_execution_mode).toBe("self");
    // 其余验收字段未改动 → 显式 null（no-op）
    expect(patch.reviewer_provider).toBeNull();
    expect(patch.execution_mode).toBeNull();
  });

  it("执行方式与 CLI 合并下拉：选 CLI 写入 shell+cli，验收行「跟随执行」清除覆盖", async () => {
    const save = vi.spyOn(api, "saveStageTemplate")
      .mockResolvedValue({ success: true, stage: "research", template: {} });
    // 模板层已有验收定制 → 出现「跟随执行」复位入口
    const ex = execView();
    ex.reviewer_provider = { default: "", template: "vllm", customized: true };
    mockApis(mockList({ exec: ex as StageTemplateList["stages"][number]["exec"], customized: true }));
    render(<StageTemplateAdminDialog open onClose={() => {}} providers={[]} />);
    await screen.findByText("验收方案");
    // 执行方式选 CLI：同时写 execution_mode=shell + shell_cli=claude
    fireEvent.change(screen.getByLabelText("执行方案的执行方式"), { target: { value: "claude" } });
    // 验收行复位
    fireEvent.click(screen.getByTitle(/恢复为「跟随执行方案」/));
    fireEvent.click(screen.getByRole("button", { name: /保存/ }));
    await waitFor(() => expect(save).toHaveBeenCalled());
    const [, patch] = save.mock.calls[0];
    expect(patch.execution_mode).toBe("shell");
    expect(patch.shell_cli).toBe("claude");
    expect(patch.reviewer_provider).toBeNull();
  });

  it("收起配置按钮折叠两行，展开状态不丢失编辑", async () => {
    mockApis();
    render(<StageTemplateAdminDialog open onClose={() => {}} providers={[]} />);
    const mode = (await screen.findByLabelText("执行方案的执行方式")) as HTMLSelectElement;
    fireEvent.change(mode, { target: { value: "self" } });
    fireEvent.click(screen.getByText(/收起配置/));
    expect((screen.getByLabelText("执行方案的执行方式") as HTMLSelectElement).closest("[hidden]")).toBeTruthy();
    fireEvent.click(screen.getByText(/展开配置/));
    expect((screen.getByLabelText("执行方案的执行方式") as HTMLSelectElement).value).toBe("self");
  });

  it("恢复默认（清除模板覆盖）：载荷 roles=null", async () => {
    const save = vi.spyOn(api, "saveStageTemplate")
      .mockResolvedValue({ success: true, stage: "research", template: {} });
    // 模板层已有 roles 定制
    const ex = execView();
    ex.roles = { default: ["requirement_researcher"], template: ["general_doc_writer"], customized: true };
    mockApis(mockList({
      exec: ex as StageTemplateList["stages"][number]["exec"],
      customized: true,
    }));
    render(<StageTemplateAdminDialog open onClose={() => {}} providers={[]} />);
    // 模板角色（通用文档撰写员）初始选中
    const btn = (await screen.findByRole("button", { name: "通用文档撰写员" })) as HTMLButtonElement;
    expect(btn.getAttribute("aria-pressed")).toBe("true");
    fireEvent.click(screen.getByRole("button", { name: "恢复默认 执行角色" }));
    fireEvent.click(screen.getByRole("button", { name: /保存/ }));
    await waitFor(() => expect(save).toHaveBeenCalled());
    const [, patch] = save.mock.calls[0];
    expect(patch.roles).toBeNull();
  });

  it("旧后端无 exec 字段时不渲染角色与执行配置区块", async () => {
    const list = mockList();
    // @ts-expect-error 模拟旧后端缺字段
    delete list.stages[0].exec;
    mockApis(list);
    render(<StageTemplateAdminDialog open onClose={() => {}} providers={[]} />);
    await screen.findByText("主提示词");
    expect(screen.queryByText("绑定角色")).toBeNull();
    expect(screen.queryByText("执行配置")).toBeNull();
  });

  it("multi_doc 按子阶段维度绑定角色：逐子阶段下拉 + 载荷 phase_roles", async () => {
    const save = vi.spyOn(api, "saveStageTemplate")
      .mockResolvedValue({ success: true, stage: "design", template: {} });
    const list = mockList({
      stage_id: "design", name: "Design · 设计", kind: "multi_doc",
      prompts: [
        { key: "code_analyst", role: "code_analyst", label: "子阶段 · 代码分析",
          default_prompt: "分析", template_prompt: null, customized: false },
        { key: "system_architect", role: "system_architect", label: "子阶段 · 系统架构",
          default_prompt: "设计", template_prompt: null, customized: false },
      ],
      exec: execView() as StageTemplateList["stages"][number]["exec"],
      phase_roles: {
        code_analyst: { label: "子阶段 · 代码分析", role: "code_analyst",
          default: "code_analyst", template: null, customized: false },
        system_architect: { label: "子阶段 · 系统架构", role: "system_architect",
          default: "system_architect", template: null, customized: false },
      },
    });
    mockApis(list);
    render(<StageTemplateAdminDialog open onClose={() => {}} providers={[]} />);
    // 标题切到子阶段维度，不再渲染阶段级多选按钮
    await screen.findByText("绑定角色（按子阶段）");
    expect(screen.queryByRole("button", { name: "需求调研员" })).toBeNull();
    // 逐子阶段下拉，首项 = 沿用默认
    const sel = screen.getByLabelText("子阶段 子阶段 · 代码分析 执行角色") as HTMLSelectElement;
    expect(sel.value).toBe("");
    // code_analyst 不在 mock 角色清单 → label 回落英文 id（行内 + 下拉首项各一处）
    expect(screen.getAllByText(/默认：code_analyst/).length).toBeGreaterThanOrEqual(1);
    // 给第一个子阶段绑定「需求调研员」
    fireEvent.change(sel, { target: { value: "requirement_researcher" } });
    fireEvent.click(screen.getByRole("button", { name: /保存/ }));
    await waitFor(() => expect(save).toHaveBeenCalled());
    const [, patch] = save.mock.calls[0];
    // phase_roles 整体替换：只含绑定的键；未绑定键不入 map
    expect(patch.phase_roles).toEqual({ code_analyst: "requirement_researcher" });
  });

  it("multi_doc 清除全部子阶段绑定：载荷 phase_roles=null", async () => {
    const save = vi.spyOn(api, "saveStageTemplate")
      .mockResolvedValue({ success: true, stage: "design", template: {} });
    const list = mockList({
      stage_id: "design", name: "Design · 设计", kind: "multi_doc",
      prompts: [{ key: "code_analyst", role: "code_analyst", label: "子阶段 · 代码分析",
        default_prompt: "分析", template_prompt: null, customized: false }],
      exec: execView() as StageTemplateList["stages"][number]["exec"],
      phase_roles: {
        code_analyst: { label: "子阶段 · 代码分析", role: "code_analyst",
          default: "code_analyst", template: "requirement_researcher", customized: true },
      },
    });
    mockApis(list);
    render(<StageTemplateAdminDialog open onClose={() => {}} providers={[]} />);
    // 模板绑定值初始选中
    const sel = (await screen.findByLabelText(
      "子阶段 子阶段 · 代码分析 执行角色")) as HTMLSelectElement;
    expect(sel.value).toBe("requirement_researcher");
    fireEvent.click(screen.getByRole("button", { name: "恢复默认 子阶段角色" }));
    fireEvent.click(screen.getByRole("button", { name: /保存/ }));
    await waitFor(() => expect(save).toHaveBeenCalled());
    const [, patch] = save.mock.calls[0];
    expect(patch.phase_roles).toBeNull();
  });
});

describe("StageTemplateAdminDialog · 编辑体验打磨", () => {
  it("字数常驻标题栏且不重复：切换放大编辑区", async () => {
    const list = mockList({
      prompts: [{
        key: "main", role: null, label: "主提示词",
        default_prompt: "调研 {requirement_content}", template_prompt: null, customized: false,
      }],
    });
    mockApis(list);
    render(<StageTemplateAdminDialog open onClose={() => {}} providers={[]} />);
    const ta = (await screen.findByLabelText("提示词：主提示词")) as HTMLTextAreaElement;
    // 默认 160px 高；字数只在标题栏出现一次（不再在章节行 / 占位符行重复）
    expect(ta.className).toContain("min-h-[160px]");
    expect(screen.getAllByText(/字 · \d+ 行/).length).toBe(1);
    // 放大编辑：高度变大，按钮切换为「还原」
    fireEvent.click(screen.getByRole("button", { name: "放大编辑 主提示词" }));
    expect((screen.getByLabelText("提示词：主提示词") as HTMLTextAreaElement).className)
      .toContain("min-h-[420px]");
    fireEvent.click(screen.getByRole("button", { name: "还原编辑 主提示词" }));
    expect((screen.getByLabelText("提示词：主提示词") as HTMLTextAreaElement).className)
      .toContain("min-h-[160px]");
  });

  it("doc 角色分「已选 / 可选」两组，第一个已选标为人设", async () => {
    const ex = execView();
    ex.roles = {
      default: ["requirement_researcher"],
      template: ["general_doc_writer", "requirement_researcher"],
      customized: true,
    };
    mockApis(mockList({ exec: ex as StageTemplateList["stages"][number]["exec"], customized: true }));
    render(<StageTemplateAdminDialog open onClose={() => {}} providers={[]} />);
    await screen.findByText("已选 · 2（第 1 位 = 执行人设）");
    // 分组标签都在
    expect(screen.getByText(/可选角色 · 点击加入/)).toBeTruthy();
    // 两枚已选按钮都在，且 aria-pressed=true；人设标记只出现一次
    expect(screen.getByRole("button", { name: "通用文档撰写员" }).getAttribute("aria-pressed"))
      .toBe("true");
    expect(screen.getByRole("button", { name: "需求调研员" }).getAttribute("aria-pressed"))
      .toBe("true");
    expect(screen.getAllByText("人设").length).toBe(1);
    // 点已选的人设取消 → 载荷 roles 只剩第二位
    const save = vi.spyOn(api, "saveStageTemplate")
      .mockResolvedValue({ success: true, stage: "research", template: {} });
    fireEvent.click(screen.getByRole("button", { name: "通用文档撰写员" }));
    fireEvent.click(screen.getByRole("button", { name: /保存/ }));
    await waitFor(() => expect(save).toHaveBeenCalled());
    expect(save.mock.calls[0][1].roles).toEqual(["requirement_researcher"]);
  });

  it("空模板 roles 全部落在可选组，不显示人设标记", async () => {
    mockApis();
    render(<StageTemplateAdminDialog open onClose={() => {}} providers={[]} />);
    await screen.findByText("绑定角色");
    expect(screen.queryByText(/已选 · \d/)).toBeNull();
    expect(screen.queryAllByText("人设").length).toBe(0);
    // 两个角色都在可选组，aria-pressed=false
    expect(screen.getByRole("button", { name: "通用文档撰写员" }).getAttribute("aria-pressed"))
      .toBe("false");
    expect(screen.getByRole("button", { name: "需求调研员" }).getAttribute("aria-pressed"))
      .toBe("false");
  });

  it("运行配置给出一次列图例，说明三格顺序与默认语义", async () => {
    mockApis();
    render(<StageTemplateAdminDialog open onClose={() => {}} providers={[]} />);
    await screen.findByText("执行方案");
    expect(screen.getByText("每行三格依次：")).toBeTruthy();
    expect(screen.getByText(/「（默认…）」表示沿用阶段默认/)).toBeTruthy();
  });
});
