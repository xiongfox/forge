// StageCard ·「模型方案」配置区渲染与写路径契约。
//
// 原实现把「执行 / 验收」两行 8 个 select 常驻展开，信息过载；现在默认一行只读摘要，
// 需要改时同容器向下展开。本组用例锁定：
// 1. 默认摘要态：展示「谁写 / 谁判 / 会不会自评」，配置区收起且有 aria 关联；
// 2. 不出现「保存 / 取消 / 应用 / 修改」这类二段式文案（选择即写后端）；
// 3. 展开状态按「需求:阶段」在会话内记忆，切卡片回来仍展开；
// 4. 展开后的执行 / 验收两行交互契约不变（写 payload、复位入口）；
// 5. 写入串行化 + 失败回滚本地筛选态（防「显示 A、生效 B」）；
// 6. 反思页脚是「本轮事实」，配「去修改 ↗」直达配置区。
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor, act } from "@testing-library/react";
import { StageCard } from "./StageCard";
import { resetModelPlanDisclosure } from "./modelPlan/useModelPlanDisclosure";
import type { StageInfo } from "../lib/api";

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

const PROVIDERS = [
  { name: "ollama", label: "ollama", type: "openai", default_model: "qwen3:14b" },
  { name: "vllm", label: "vllm", type: "openai", default_model: "chat" },
  { name: "claude_litellm", label: "Claude CLI", type: "claude_cli" },
];
const MODELS = {
  ollama: ["chat", "qwen3:14b"],
  vllm: ["chat", "qwen2.5-72b-instruct"],
  claude_litellm: ["chat"],
};

const FOLLOW = {
  execution_mode: "self", provider: "ollama", model: "chat",
  source: "generator", source_label: "跟随执行方案", independent: false,
};
const INDEPENDENT = {
  execution_mode: "self", provider: "vllm", model: "qwen2.5-72b-instruct",
  source: "stage", source_label: "阶段定义", independent: true,
};

function renderCard(stage: StageInfo, extra: Record<string, unknown> = {}) {
  return render(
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
      requirementId="req-1"
      {...extra}
    />,
  );
}

function expandConfig() {
  const btn = screen.getByRole("button", { name: /展开配置/ });
  fireEvent.click(btn);
  return btn;
}

function configNode(btn: HTMLElement) {
  return document.getElementById(btn.getAttribute("aria-controls") || "");
}

beforeEach(() => resetModelPlanDisclosure());

describe("StageCard · 模型方案摘要与展开", () => {
  it("默认只展示一行摘要，配置区收起且 aria 关联正确", () => {
    renderCard(mkStage({ reviewer: FOLLOW }));
    expect(screen.getByText("模型方案")).toBeInTheDocument();
    expect(screen.getByText("执行")).toBeInTheDocument();
    expect(screen.getByText("验收")).toBeInTheDocument();
    const toggle = screen.getByRole("button", { name: /展开配置/ });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(configNode(toggle)).toHaveAttribute("hidden");
  });

  it("不出现「保存 / 取消 / 应用」等二段式文案（选择即写后端）", () => {
    renderCard(mkStage({ reviewer: FOLLOW }));
    expect(screen.queryByRole("button", { name: /^(保存|取消|应用|修改)/ })).toBeNull();
    expect(screen.getByText(/选择后立即写入本需求的阶段覆盖/)).toBeInTheDocument();
  });

  it("摘要给出执行 / 验收方案、来源与「下一轮」独立性预测", () => {
    renderCard(mkStage({ reviewer: FOLLOW }));
    expect(screen.getAllByText("自研 · chat")).toHaveLength(2);
    expect(screen.getAllByText(/跟随执行方案/).length).toBeGreaterThan(0);
    expect(screen.getAllByText(/将同模型自评/).length).toBeGreaterThan(0);
  });

  it("独立裁判：来源标签显示配置层并标注独立裁判", () => {
    renderCard(mkStage({ reviewer: INDEPENDENT }));
    expect(screen.getAllByText(/阶段定义/).length).toBeGreaterThan(0);
    expect(screen.getAllByText(/独立裁判/).length).toBeGreaterThan(0);
    expect(screen.queryAllByText(/将同模型自评/)).toHaveLength(0);
  });

  it("展开 / 收起切换，aria-expanded 与 hidden 同步", () => {
    renderCard(mkStage({ reviewer: FOLLOW }));
    const opened = expandConfig();
    expect(screen.getByRole("button", { name: /收起配置/ })).toHaveAttribute("aria-expanded", "true");
    expect(configNode(opened)).not.toHaveAttribute("hidden");
    fireEvent.click(screen.getByRole("button", { name: /收起配置/ }));
    expect(configNode(opened)).toHaveAttribute("hidden");
  });

  it("展开状态按「需求:阶段」在会话内记忆，卸载重挂仍展开", () => {
    const first = renderCard(mkStage({ reviewer: FOLLOW }));
    expandConfig();
    first.unmount();
    renderCard(mkStage({ reviewer: FOLLOW }));
    expect(screen.getByRole("button", { name: /收起配置/ })).toBeInTheDocument();
  });

  it("换一个需求不共享展开状态", () => {
    const first = renderCard(mkStage({ reviewer: FOLLOW }));
    expandConfig();
    first.unmount();
    renderCard(mkStage({ reviewer: FOLLOW }), { requirementId: "req-2" });
    expect(screen.getByRole("button", { name: /展开配置/ })).toBeInTheDocument();
  });
});

describe("StageCard · 展开后的执行 / 验收配置契约", () => {
  it("两行配置并存，执行行与验收行各一个执行器下拉", () => {
    renderCard(mkStage({ reviewer: FOLLOW }));
    expandConfig();
    expect(screen.getByText("执行方案")).toBeInTheDocument();
    expect(screen.getByText("验收方案")).toBeInTheDocument();
    expect(screen.getByTitle(/切换本阶段执行方式/)).toBeInTheDocument();
    expect(screen.getByTitle(/验收执行器/)).toBeInTheDocument();
  });

  it("切到执行器：只回报 execution_mode + shell_cli，不动供应商 / 模型", async () => {
    const onReviewerChange = vi.fn();
    renderCard(mkStage({ reviewer: FOLLOW }), { onReviewerChange });
    expandConfig();
    await act(async () => {
      fireEvent.change(screen.getByTitle(/验收执行器/), { target: { value: "claude" } });
    });
    expect(onReviewerChange).toHaveBeenCalledWith({
      execution_mode: "shell", shell_cli: "claude",
    });
  });

  it("切验收供应商时把模型吸附到该供应商首个模型", async () => {
    const onReviewerChange = vi.fn();
    renderCard(mkStage({ reviewer: FOLLOW }), { onReviewerChange });
    expandConfig();
    await act(async () => {
      fireEvent.change(screen.getByTitle(/验收模型所属供应商/), { target: { value: "vllm" } });
    });
    expect(onReviewerChange).toHaveBeenCalledWith({ provider: "vllm", model: "chat" });
  });

  it("有需求级覆盖时给出「跟随执行」复位入口，点击回调复位", async () => {
    const onReviewerReset = vi.fn();
    renderCard(mkStage({ reviewer: INDEPENDENT, reviewer_overridden: true }), { onReviewerReset });
    expandConfig();
    await act(async () => {
      fireEvent.click(screen.getByTitle(/恢复为「跟随执行方案」/));
    });
    expect(onReviewerReset).toHaveBeenCalledTimes(1);
  });

  it("无覆盖时不显示复位入口", () => {
    renderCard(mkStage({ reviewer: FOLLOW, reviewer_overridden: false }));
    expandConfig();
    expect(screen.queryByTitle(/恢复为「跟随执行方案」/)).toBeNull();
  });

  it("同模型自评的提示色只留在可改的配置区", () => {
    renderCard(mkStage({ reviewer: FOLLOW }));
    expandConfig();
    expect(screen.getByText("⚠ 建议换验收模型")).toBeInTheDocument();
  });
});

describe("StageCard · 写路径：串行化与失败回滚", () => {
  it("写入失败时把本地供应商筛选态回滚，避免「显示 B、生效 A」", async () => {
    const onReviewerChange = vi.fn(async () => false);
    renderCard(mkStage({ reviewer: FOLLOW }), { onReviewerChange });
    expandConfig();
    const sel = screen.getByTitle(/验收模型所属供应商/);
    expect(sel).toHaveValue("ollama");
    fireEvent.change(sel, { target: { value: "vllm" } });
    await waitFor(() => expect(sel).toHaveValue("ollama"));
  });

  it("写入成功时不回滚", async () => {
    const onReviewerChange = vi.fn(async () => true);
    renderCard(mkStage({ reviewer: FOLLOW }), { onReviewerChange });
    expandConfig();
    const sel = screen.getByTitle(/验收模型所属供应商/);
    fireEvent.change(sel, { target: { value: "vllm" } });
    await waitFor(() => expect(sel).toHaveValue("vllm"));
  });

  it("写入期间禁用配置控件、播报保存中，并挡住并发写入", async () => {
    let resolveWrite: (v: boolean) => void = () => {};
    const onReviewerChange = vi.fn(() => new Promise<boolean>((r) => { resolveWrite = r; }));
    renderCard(mkStage({ reviewer: FOLLOW }), { onReviewerChange });
    expandConfig();
    fireEvent.change(screen.getByTitle(/验收模型所属供应商/), { target: { value: "vllm" } });
    expect(screen.getByText("保存中")).toBeInTheDocument();
    expect(screen.getByTitle(/验收执行器/)).toBeDisabled();
    fireEvent.change(screen.getByTitle(/验收执行器/), { target: { value: "claude" } });
    expect(onReviewerChange).toHaveBeenCalledTimes(1);
    resolveWrite(true);
    await waitFor(() => expect(screen.queryByText("保存中")).toBeNull());
  });
});

describe("StageCard · 反思页脚事实与配置锚点", () => {
  it("页脚陈述本轮事实，点「去修改 ↗」直接展开配置区", () => {
    const reflection = {
      overall: "pass", summary: "通过", items: [], suggestions: [], checked: 1, unmet: 0,
      reviewer: { provider: "ollama", model: "chat", independent: false },
    };
    renderCard(mkStage({ reviewer: FOLLOW, reflection } as Partial<StageInfo>));
    expect(screen.getByText("本轮为同模型自评")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /展开配置/ })).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(screen.getByRole("button", { name: /去修改/ }));
    expect(screen.getByRole("button", { name: /收起配置/ })).toHaveAttribute("aria-expanded", "true");
  });
});
