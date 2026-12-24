import { describe, it, expect, vi, afterEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { AppHeader } from "./AppHeader";
import { ProviderDialog } from "./ProviderDialog";
import { api, type User } from "../lib/api";
import { PlaneContext } from "../lib/plane";

/**
 * 顶栏入口契约：
 * - 「全局默认供应商 / 模型」切换入口已撤掉（与阶段卡片上的逐阶段覆盖形成两套口径），
 *   顶栏不再出现模型下拉 / select；
 * - 「LLM 配置」用 ico-only 齿轮一步直达，且**不依赖供应商数据是否加载成功**——
 *   供应商接口超时时恰恰需要进配置页修服务地址与密钥；
 * - 配置弹窗在空清单下直接落到新增表单，不发 /api/providers/ 的 404 请求。
 */
afterEach(() => vi.restoreAllMocks());

const user: User = {
  id: "u1", username: "tester", display_name: "测试用户",
  role: "admin", disabled: false,
};

function renderHeader(onOpenProviderConfig = vi.fn()) {
  const noop = vi.fn();
  render(
    <AppHeader
      onOpenProviderConfig={onOpenProviderConfig}
      dark={false}
      onToggleDark={noop}
      authUser={user}
      onOpenUserManagement={noop}
      onLogout={noop}
      onOpenPalette={noop}
    />,
  );
  return onOpenProviderConfig;
}

describe("顶栏不再提供全局默认模型入口", () => {
  it("没有模型下拉 / 供应商与模型选择框，但 LLM 配置齿轮仍在", () => {
    const onOpen = renderHeader();
    expect(screen.queryByRole("button", { name: "模型与 LLM 配置" })).toBeNull();
    expect(screen.queryByRole("combobox")).toBeNull();
    expect(screen.queryByText("全局默认 · 各阶段可在阶段卡片上单独覆盖")).toBeNull();

    const gear = screen.getByRole("button", { name: "LLM 配置" });
    expect(gear).toHaveAttribute("title", expect.stringContaining("服务地址与密钥"));
    fireEvent.click(gear);
    expect(onOpen).toHaveBeenCalledTimes(1);
  });
});

describe("控制面实例的能力收敛", () => {
  it("control 角色下不渲染本机 LLM 配置入口", () => {
    const onOpen = vi.fn();
    const noop = vi.fn();
    render(
      <PlaneContext.Provider value={{ role: "control", executionAvailable: false }}>
        <AppHeader
          onOpenProviderConfig={onOpen}
          dark={false}
          onToggleDark={noop}
          authUser={user}
          onOpenUserManagement={noop}
          onLogout={noop}
        />
      </PlaneContext.Provider>,
    );
    expect(screen.queryByRole("button", { name: "LLM 配置" })).toBeNull();
    expect(onOpen).not.toHaveBeenCalled();
  });
});

describe("LLM 配置弹窗的空清单兜底", () => {
  it("无供应商时落到新增表单，不请求详情接口", async () => {
    const getProvider = vi.spyOn(api, "getProvider").mockRejectedValue(new Error("不应调用"));
    vi.spyOn(api, "getLitellmStatus").mockResolvedValue({ online: true, models_count: 0, error: "" });
    render(<ProviderDialog providers={[]} current="" onSaved={vi.fn()} />);
    expect(await screen.findByText("已配置供应商（0）")).toBeInTheDocument();
    expect(getProvider).not.toHaveBeenCalled();
    // 空态自动处于新增模式，且不会展示点了无反应的「取消新增」
    expect(screen.queryByText("取消新增")).toBeNull();
  });
});

// 窗口大小 / 输出上限：LLM 配置页必须可见、可改、可清空。
// 之前这两个值只能手改 providers.yaml，界面完全看不到，用户按过期的 32768 排查了很久。
describe("LLM 配置弹窗的窗口预算字段", () => {
  const info = {
    name: "vllm", label: "vllm", category: "lan", type: "openai",
    default_model: "chat", has_api_key: true, models: ["chat"],
    context_limit: 262144, max_tokens: 32000,
  };
  const detail = {
    ...info,
    base_url: "http://127.0.0.1:4000", proxy_url: "http://127.0.0.1:4000",
    provider_url: "http://gateway.internal.example:4000/v1", route: "proxy",
    api_key_masked: "sk-****",
  };

  it("展示当前窗口，并在修改后随保存提交", async () => {
    vi.spyOn(api, "getLitellmStatus").mockResolvedValue({ online: true, models_count: 1, error: "" });
    vi.spyOn(api, "getProvider").mockResolvedValue(detail as any);
    const save = vi.spyOn(api, "saveProvider").mockResolvedValue({ ok: true } as any);
    render(<ProviderDialog providers={[info as any]} current="vllm" onSaved={vi.fn()} />);

    const win = (await screen.findByPlaceholderText("如 262144；留空 = 不启用预检")) as HTMLInputElement;
    expect(win.value).toBe("262144");
    expect((screen.getByPlaceholderText("如 32000；留空 = 用默认值") as HTMLInputElement).value).toBe("32000");
    // 列表里窗口一眼可见（256k 而非一长串数字）
    expect(screen.getByText("256k")).toBeInTheDocument();

    fireEvent.change(win, { target: { value: "131072" } });
    fireEvent.click(screen.getByRole("button", { name: "保存" }));
    expect(save).toHaveBeenCalledWith("vllm", expect.objectContaining({ context_limit: 131072 }));
  });

  it("清空窗口输入 → 提交 0（后端整行删除，回到不预检）", async () => {
    vi.spyOn(api, "getLitellmStatus").mockResolvedValue({ online: true, models_count: 1, error: "" });
    vi.spyOn(api, "getProvider").mockResolvedValue(detail as any);
    const save = vi.spyOn(api, "saveProvider").mockResolvedValue({ ok: true } as any);
    render(<ProviderDialog providers={[info as any]} current="vllm" onSaved={vi.fn()} />);

    const win = await screen.findByPlaceholderText("如 262144；留空 = 不启用预检");
    fireEvent.change(win, { target: { value: "" } });
    fireEvent.click(screen.getByRole("button", { name: "保存" }));
    expect(save).toHaveBeenCalledWith("vllm", expect.objectContaining({ context_limit: 0 }));
  });

  it("非数字输入被拦下，不发保存请求", async () => {
    vi.spyOn(api, "getLitellmStatus").mockResolvedValue({ online: true, models_count: 1, error: "" });
    vi.spyOn(api, "getProvider").mockResolvedValue(detail as any);
    const save = vi.spyOn(api, "saveProvider").mockResolvedValue({ ok: true } as any);
    render(<ProviderDialog providers={[info as any]} current="vllm" onSaved={vi.fn()} />);

    const win = await screen.findByPlaceholderText("如 262144；留空 = 不启用预检");
    fireEvent.change(win, { target: { value: "三十二k" } });
    fireEvent.click(screen.getByRole("button", { name: "保存" }));
    expect(save).not.toHaveBeenCalled();
    expect(screen.getByText(/窗口大小 \/ 输出上限必须是正整数/)).toBeInTheDocument();
  });

  it("窗口预算空值口径统一：提示区分窗口与输出上限，不再笼统说「留空表示不限制」", async () => {
    vi.spyOn(api, "getLitellmStatus").mockResolvedValue({ online: true, models_count: 1, error: "" });
    vi.spyOn(api, "getProvider").mockResolvedValue(detail as any);
    render(<ProviderDialog providers={[info as any]} current="vllm" onSaved={vi.fn()} />);

    const win = (await screen.findByPlaceholderText("如 262144；留空 = 不启用预检")) as HTMLInputElement;
    fireEvent.change(win, { target: { value: "" } });
    expect(screen.getByText(/上下文窗口留空 = 不启用提示词体量预检（不限制）；输出上限留空 = 用默认值/)).toBeInTheDocument();
    expect(screen.queryByText(/留空表示不限制/)).toBeNull();
  });

  it("窗口预算未改动且保存按钮禁用时，提示原因是「没有改动」而非「不能留空」", async () => {
    vi.spyOn(api, "getLitellmStatus").mockResolvedValue({ online: true, models_count: 1, error: "" });
    vi.spyOn(api, "getProvider").mockResolvedValue(detail as any);
    render(<ProviderDialog providers={[info as any]} current="vllm" onSaved={vi.fn()} />);

    await screen.findByPlaceholderText("如 262144；留空 = 不启用预检");
    expect(screen.getByRole("button", { name: "保存" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "保存" })).toHaveAttribute(
      "title", expect.stringContaining("没有改动，无需保存")
    );
  });

  it("新增供应商时窗口预算留空 → 可保存且不传预算字段", async () => {
    vi.spyOn(api, "getLitellmStatus").mockResolvedValue({ online: true, models_count: 1, error: "" });
    const add = vi.spyOn(api, "addProvider").mockResolvedValue({ ok: true } as any);
    render(<ProviderDialog providers={[info as any]} current="vllm" onSaved={vi.fn()} />);

    fireEvent.click(await screen.findByRole("button", { name: "新增供应商" }));
    fireEvent.change(screen.getByPlaceholderText("如 DeepSeek / 本地 Ollama"), { target: { value: "新供应商" } });
    fireEvent.change(screen.getByPlaceholderText("多个用逗号 / 换行分隔"), { target: { value: "m1" } });
    fireEvent.click(screen.getByRole("button", { name: "新增" }));
    expect(add).toHaveBeenCalledWith(expect.objectContaining({
      name: "provider", label: "新供应商", default_model: "m1", models: ["m1"],
    }));
    expect(add.mock.calls[0][0]).not.toHaveProperty("context_limit");
    expect(add.mock.calls[0][0]).not.toHaveProperty("max_tokens");
    expect(screen.queryByText(/窗口大小 \/ 输出上限必须是正整数/)).toBeNull();
  });
});

// 执行器后端（claude_cli）预算区块：此前它的 context_limit / max_output_tokens
// 只能在 yaml 里改，被供应商列表过滤掉后页面上完全够不着。这里守住可见 + 可存 + 可清。
describe("LLM 配置弹窗的执行器后端预算区块", () => {
  const execInfo = {
    name: "claude_litellm", label: "Claude CLI（执行器后端）", category: "executor",
    type: "claude_cli", default_model: "chat", has_api_key: true, models: ["chat"],
    context_limit: 262144, max_output_tokens: 16000,
  };
  const supplierInfo = {
    name: "vllm", label: "vllm", category: "lan", type: "openai",
    default_model: "chat", has_api_key: true, models: ["chat"],
    context_limit: 262144, max_tokens: 32000,
  };

  function renderExec(onChanged = vi.fn()) {
    vi.spyOn(api, "getLitellmStatus").mockResolvedValue({ online: true, models_count: 2, error: "" });
    // 执行器后端区块不用详情接口（值已在列表里），确保没有误发请求
    const getProvider = vi.spyOn(api, "getProvider").mockRejectedValue(new Error("不应拉执行器详情"));
    const save = vi.spyOn(api, "saveProvider").mockResolvedValue({ ok: true } as any);
    render(
      <ProviderDialog
        providers={[supplierInfo as any, execInfo as any]}
        current="vllm"
        onSaved={vi.fn()}
        onChanged={onChanged}
      />
    );
    return { save, getProvider, onChanged };
  }

  it("展示执行器后端并随保存提交两个预算字段", async () => {
    const { save, getProvider, onChanged } = renderExec();
    expect(await screen.findByText("执行器后端预算（1）")).toBeInTheDocument();
    expect(screen.getByText("Claude CLI（执行器后端）")).toBeInTheDocument();
    const ctx = screen.getByPlaceholderText("如 262144；留空 = 不启用预检") as HTMLInputElement;
    const out = screen.getByPlaceholderText("如 16000；留空 = 用默认值") as HTMLInputElement;
    expect(ctx.value).toBe("262144");
    expect(out.value).toBe("16000");
    // 供应商详情照常拉 vllm，但执行器后端的值已随列表下发，不额外拉详情
    expect(getProvider).not.toHaveBeenCalledWith("claude_litellm");

    fireEvent.change(ctx, { target: { value: "131072" } });
    fireEvent.change(out, { target: { value: "8000" } });
    fireEvent.click(screen.getByRole("button", { name: "保存预算" }));
    expect(save).toHaveBeenCalledWith("claude_litellm", expect.objectContaining({
      context_limit: 131072, max_output_tokens: 8000,
    }));
    await waitFor(() => expect(onChanged).toHaveBeenCalled());
  });

  it("清空输出上限 → 提交 0（后端整行删除）", async () => {
    const { save } = renderExec();
    const out = (await screen.findByPlaceholderText("如 16000；留空 = 用默认值")) as HTMLInputElement;
    fireEvent.change(out, { target: { value: "" } });
    fireEvent.click(screen.getByRole("button", { name: "保存预算" }));
    expect(save).toHaveBeenCalledWith("claude_litellm", expect.objectContaining({ max_output_tokens: 0 }));
  });

  it("没有改动时保存按钮禁用", async () => {
    renderExec();
    await screen.findByText("执行器后端预算（1）");
    expect(screen.getByRole("button", { name: "保存预算" })).toBeDisabled();
  });
});

// 上游网关手工探测：LLM 配置页「探测网关」按钮 → 探针 API → 结果常驻展示。
describe("LLM 配置弹窗的上游网关探测", () => {
  const providers = [
    {
      name: "vllm", label: "vllm", category: "lan", type: "openai",
      default_model: "chat", has_api_key: true, models: ["chat"],
    },
    {
      name: "deepseek", label: "DeepSeek", category: "cloud", type: "openai",
      default_model: "deepseek-chat", has_api_key: true, models: ["deepseek-chat"],
    },
  ];
  const detail = {
    ...providers[0], base_url: "http://127.0.0.1:4000", proxy_url: "http://127.0.0.1:4000",
    provider_url: "http://gateway.internal.example:4000/v1", route: "proxy", api_key_masked: "sk-****",
  };

  function renderDialog() {
    vi.spyOn(api, "getLitellmStatus").mockResolvedValue({ online: true, models_count: 1, error: "" });
    vi.spyOn(api, "getProvider").mockResolvedValue(detail as any);
    render(<ProviderDialog providers={providers as any} current="vllm" onSaved={vi.fn()} />);
  }

  it("探测成功 → 展示就绪 / 延迟 / 目标地址", async () => {
    const probe = vi.spyOn(api, "probeProvider").mockResolvedValue({
      ok: true, reason: "ok", hint: "上游网关就绪（地址、鉴权、模型推理均正常）。",
      status: 200, latency_ms: 81, target: "http://gateway.internal.example:4000/v1", label: "vllm",
    });
    renderDialog();
    fireEvent.click(screen.getByRole("button", { name: "探测上游网关" }));
    expect(await screen.findByText("上游网关就绪")).toBeInTheDocument();
    expect(screen.getByText(/81ms/)).toBeInTheDocument();
    expect(screen.getByText(/gateway\.internal\.example/)).toBeInTheDocument();
    expect(probe).toHaveBeenCalledWith("vllm");
  });

  it("探测失败 → 展示不可用与可操作原因，不回显密钥", async () => {
    vi.spyOn(api, "probeProvider").mockResolvedValue({
      ok: false, reason: "no_db_connection", hint: "上游网关返回 no_db_connection：通常是密钥无效或未生效。",
      status: 400, latency_ms: 42, target: "http://gateway.internal.example:4000/v1", label: "vllm",
    });
    renderDialog();
    fireEvent.click(screen.getByRole("button", { name: "探测上游网关" }));
    expect(await screen.findByText("上游网关不可用")).toBeInTheDocument();
    expect(screen.getByText(/no_db_connection：通常是密钥无效/)).toBeInTheDocument();
  });

  it("探测接口抛错 → 展示错误文案且不崩", async () => {
    vi.spyOn(api, "probeProvider").mockRejectedValue(new Error("探测上游网关失败 500"));
    renderDialog();
    fireEvent.click(screen.getByRole("button", { name: "探测上游网关" }));
    expect(await screen.findByText("探测上游网关失败 500")).toBeInTheDocument();
  });

  it("探测当前选中供应商：点列表切到 DeepSeek 后探测的是 deepseek", async () => {
    const probe = vi.spyOn(api, "probeProvider").mockResolvedValue({
      ok: true, reason: "ok", hint: "就绪", status: 200, latency_ms: 30,
      target: "https://api.deepseek.com/v1", label: "DeepSeek",
    });
    renderDialog();
    // 列表里点 DeepSeek 行（其 label 文案）切换到该供应商
    fireEvent.click(await screen.findByText("DeepSeek"));
    fireEvent.click(screen.getByRole("button", { name: "探测上游网关" }));
    expect(await screen.findByText("上游网关就绪")).toBeInTheDocument();
    expect(probe).toHaveBeenCalledWith("deepseek");
  });
});
