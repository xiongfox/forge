// StageCard · 执行器清单（多 CLI）渲染契约。
//
// 执行器从「claude 一种」扩到 4 种后，卡片上有三个新契约必须锁住：
// 1. 下拉项来自后端清单（不是前端写死），未安装的执行器要能一眼看出来；
// 2. 自带账号体系的 CLI（native）不再展示 LiteLLM 的供应商 / 模型下拉——
//    否则用户会以为给该 CLI 选个 `chat` 别名就能跑（实际会被 CLI 当未知模型拒绝）；
// 3. 执行行与验收行都要跟随，不能只改其中一行。
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import { StageCard } from "./StageCard";
import { resetModelPlanDisclosure } from "./modelPlan/useModelPlanDisclosure";
import type { StageInfo, ExecutorInfo } from "../lib/api";

function mkStage(over: Partial<StageInfo> = {}): StageInfo {
  return {
    id: "research",
    order: 1,
    name: "Research · 需求调研",
    label: "需求调研",
    kind: "doc",
    roles: [],
    acceptance: ["有可行性结论"],
    input_doc_types: [],
    status: "draft",
    has_draft: true,
    runnable: true,
    gate_missing: [],
    provider: "ollama",
    model: "chat",
    execution_mode: "self",
    ...over,
  } as StageInfo;
}

const EXECUTORS: ExecutorInfo[] = [
  {
    id: "claude", label: "Claude CLI", bins: ["claude"], installed: true,
    executable: "/usr/local/bin/claude", install_hint: "install claude",
    output_mode: "stream-json", supports_tools: true,
    routes_via_proxy: true, env_kind: "anthropic", note: "经 LiteLLM 代理",
  },
  {
    id: "codebuddy", label: "CodeBuddy CLI", bins: ["codebuddy"], installed: false,
    executable: null, install_hint: "install codebuddy",
    output_mode: "stream-json", supports_tools: true,
    routes_via_proxy: false, env_kind: "native", note: "使用 CodeBuddy 登录态",
  },
  {
    id: "trae", label: "Trae CLI", bins: ["traecli"], installed: true,
    executable: "/usr/local/bin/traecli", install_hint: "install traecli",
    output_mode: "stream-json", supports_tools: true,
    routes_via_proxy: false, env_kind: "native", note: "非交互子命令 exec",
  },
];

const PROVIDERS = [
  { name: "ollama", label: "ollama", type: "openai", default_model: "qwen3:14b" },
  { name: "claude_litellm", label: "Claude CLI", type: "claude_cli", default_model: "chat" },
];
const MODELS = { ollama: ["chat", "qwen3:14b"], claude_litellm: ["chat"] };

// 配置区默认收起；本组用例测的是展开后的执行器下拉，统一在 helper 里展开。
// 展开状态是会话级模块 Map，用例之间必须重置，否则后续用例找不到「展开配置」按钮。
beforeEach(() => resetModelPlanDisclosure());

function renderCard(stage: StageInfo, extra: Record<string, unknown> = {}) {
  const result = render(
    <StageCard
      stage={stage}
      content={"# 调研\n\n## 结论\n可实现。"}
      running={false}
      streamText=""
      streamThought=""
      editing={false}
      onEditingChange={() => {}}
      onRun={() => {}}
      onConfirm={() => {}}
      onReject={() => {}}
      onSave={() => {}}
      onFullscreen={() => {}}
      llm={{ provider: "ollama", model: "chat" }}
      providers={PROVIDERS}
      modelsByProvider={MODELS}
      onLLMChange={() => {}}
      executors={EXECUTORS}
      selfLabel="自研（内置模型）"
      requirementId="executors-test"
      {...extra}
    />,
  );
  fireEvent.click(screen.getByRole("button", { name: /展开配置/ }));
  return result;
}

/** 取第 n 个「执行方式」下拉（0=执行行，1=验收行）。 */
function modeSelects() {
  return screen
    .getAllByRole("combobox")
    .filter((el) => Array.from((el as HTMLSelectElement).options).some((o) => o.value === "self"));
}

describe("StageCard · 多执行器清单", () => {
  it("执行方式下拉由后端清单驱动，并标出未安装项", () => {
    renderCard(mkStage({ execution_mode: "shell", shell_cli: "claude" }), { shellCli: "claude", executionMode: "shell" });
    const [execRow] = modeSelects();
    const labels = Array.from((execRow as HTMLSelectElement).options).map((o) => o.textContent);
    expect(labels).toEqual([
      "自研（内置模型）",
      "Claude CLI",
      "CodeBuddy CLI（未安装）",
      "Trae CLI",
    ]);
  });

  it("选中未安装的执行器时，卡片上直接给出⚠未安装（不用等运行失败）", () => {
    renderCard(mkStage({ execution_mode: "shell", shell_cli: "codebuddy" }), { shellCli: "codebuddy", executionMode: "shell" });
    expect(screen.getAllByText("⚠ 未安装").length).toBeGreaterThan(0);
  });

  it("native 执行器不给 LiteLLM 供应商下拉，改用该 CLI 自己的模型清单", () => {
    renderCard(mkStage({ execution_mode: "shell", shell_cli: "codebuddy" }), { shellCli: "codebuddy", executionMode: "shell" });
    // 不再是一句不可操作的说明，而是真的能选
    expect(screen.queryAllByText(/模型由 CLI 自身配置/)).toHaveLength(0);
    const modelSelect = screen
      .getAllByRole("combobox")
      .find((el) => (el as HTMLElement).getAttribute("aria-label") === "CodeBuddy CLI 模型");
    expect(modelSelect).toBeTruthy();
    // 首项为空值 = 用 CLI 自身默认模型（不能默认塞一个 forge 别名进去）
    expect(Array.from((modelSelect as HTMLSelectElement).options)[0].value).toBe("");
    // 供应商下拉只应剩下「自研」那一行的一个（执行行不再渲染）
    const providerSelects = screen
      .getAllByRole("combobox")
      .filter((el) =>
        Array.from((el as HTMLSelectElement).options).some((o) => o.value === "ollama"));
    expect(providerSelects).toHaveLength(1);
  });

  it("开启 use_gateway 的 native 执行器回到 providers.yaml 那套（展示供应商+模型下拉）", () => {
    // codebuddy 支持端点变量：开启后与 claude 同构，模型清单来自 forge 的 LLM 配置
    const gatewayExecs: ExecutorInfo[] = EXECUTORS.map((e) =>
      e.id === "codebuddy"
        ? { ...e, installed: true, supports_gateway: true, gateway_enabled: true }
        : e);
    renderCard(
      mkStage({ execution_mode: "shell", shell_cli: "codebuddy" }),
      { shellCli: "codebuddy", executionMode: "shell", executors: gatewayExecs },
    );
    const providerSelects = screen
      .getAllByRole("combobox")
      .filter((el) =>
        Array.from((el as HTMLSelectElement).options).some((o) => o.value === "ollama"));
    expect(providerSelects.length).toBeGreaterThanOrEqual(1);
    // 走网关就不该再出现 CLI 内建模型下拉
    expect(screen.queryAllByLabelText(/CodeBuddy CLI 模型/)).toHaveLength(0);
  });

  it("claude 执行器仍保留供应商/模型下拉（它经 LiteLLM 代理）", () => {
    renderCard(mkStage({ execution_mode: "shell", shell_cli: "claude" }), { shellCli: "claude", executionMode: "shell" });
    const providerSelects = screen
      .getAllByRole("combobox")
      .filter((el) =>
        Array.from((el as HTMLSelectElement).options).some((o) => o.value === "ollama"));
    // 执行行 + 验收行各一个（验收默认跟随执行方案=shell claude）
    expect(providerSelects.length).toBeGreaterThanOrEqual(2);
    expect(screen.queryAllByText(/模型由 CLI 自身配置/)).toHaveLength(0);
  });

  it("执行方案行的执行器名只渲染一次（下拉已显示，不再追加 · 名称）", () => {
    // 回归：执行器下拉的 <option> 已显示 label，行内曾再渲染一个「· Trae CLI」span，
    // 造成同一执行器名并排出现两遍（验收行无此问题）。删冗余 span 后只应剩下拉一项。
    renderCard(mkStage({ execution_mode: "shell", shell_cli: "trae" }), {
      shellCli: "trae", executionMode: "shell",
    });
    const mode = modeSelects()[0] as HTMLSelectElement;
    expect(Array.from(mode.options).some((o) => o.textContent === "Trae CLI")).toBe(true);
    // 不该再有独立的「· Trae CLI」装饰文本（那是重复渲染）
    expect(screen.queryAllByText(/^·\s*Trae CLI$/)).toHaveLength(0);
  });

  it("验收行同样跟随执行器清单（不是只有执行行改造了）", () => {
    renderCard(mkStage({
      execution_mode: "shell", shell_cli: "claude",
      reviewer: {
        execution_mode: "shell", shell_cli: "trae", provider: null, model: null,
        independent: true, source: "requirement", source_label: "需求定制",
      },
      reviewer_overridden: true,
    } as Partial<StageInfo>), { shellCli: "claude", executionMode: "shell" });
    const selects = modeSelects();
    expect(selects.length).toBe(2);
    const reviewerOpts = Array.from((selects[1] as HTMLSelectElement).options).map((o) => o.value);
    expect(reviewerOpts).toEqual(["self", "claude", "codebuddy", "trae"]);
    expect((selects[1] as HTMLSelectElement).value).toBe("trae");
  });
});
