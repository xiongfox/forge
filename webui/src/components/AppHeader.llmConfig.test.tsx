import { describe, it, expect, vi, afterEach } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import { AppHeader } from "./AppHeader";
import { ProviderDialog } from "./ProviderDialog";
import { api, type User } from "../lib/api";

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
