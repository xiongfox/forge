import { describe, it, expect, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { CliModelSelect } from "./CliModelSelect";
import type { ExecutorModels } from "../../lib/api";

function mkMeta(over: Partial<ExecutorModels> = {}): ExecutorModels {
  return {
    executor: "codebuddy",
    label: "CodeBuddy CLI",
    installed: true,
    executable: "/usr/local/bin/codebuddy",
    supports_model_selection: true,
    model_flag: "--model",
    default_model: "hy4flash-free",
    models: [{ id: "hy4flash-free", label: "hy4flash-free", source: "help" }],
    source: "help",
    error: "",
    hint: "留空 = 用 CodeBuddy 免费模型 hy4flash-free",
    ...over,
  };
}

describe("CliModelSelect", () => {
  it("未显式选模型时展示执行器默认模型（codebuddy → hy4flash-free）", () => {
    render(
      <CliModelSelect cli="codebuddy" value="" meta={mkMeta()} onLoad={() => {}} onChange={() => {}} />,
    );
    expect(screen.getByRole("option", { name: /默认：hy4flash-free/ })).toBeTruthy();
  });

  it("没有默认模型的执行器回落到通用文案", () => {
    render(
      <CliModelSelect
        cli="trae" value="" meta={mkMeta({ executor: "trae", default_model: "" })}
        onLoad={() => {}} onChange={() => {}}
      />,
    );
    expect(screen.getByRole("option", { name: /CLI 默认模型/ })).toBeTruthy();
  });

  it("探测到本机未登录时展示「未登录」与登录引导（不让用户跑完才看报错）", () => {
    render(
      <CliModelSelect
        cli="codebuddy" value=""
        meta={mkMeta({
          auth: {
            logged_in: false,
            probe: "login_probe",
            guidance: {
              command: "codebuddy",
              hint: "在终端运行 `codebuddy` 后输入 `/login` 完成登录",
              steps: ["打开终端，运行 `codebuddy`"],
              text: "⛔ CodeBuddy CLI 尚未登录，无法调用模型。",
            },
          },
        })}
        onLoad={() => {}} onChange={() => {}}
      />,
    );
    const badge = screen.getByRole("status");
    expect(badge.textContent).toMatch(/未登录/);
    expect(badge.textContent).toMatch(/\/login/);
    expect(badge.getAttribute("title")).toContain("尚未登录");
  });

  it("登录态无法判定（null）时不展示未登录提示", () => {
    render(
      <CliModelSelect
        cli="codebuddy" value=""
        meta={mkMeta({ auth: { logged_in: null, probe: "login_probe" } })}
        onLoad={() => {}} onChange={() => {}}
      />,
    );
    expect(screen.queryByRole("status")).toBeNull();
  });

  it("清单来自账号实际可用模型时展示可选项并标注来源", () => {
    render(
      <CliModelSelect
        cli="codebuddy" value=""
        meta={mkMeta({
          source: "account",
          models: [
            { id: "hy4std", label: "hy4std", source: "account" },
            { id: "minimax-m4", label: "minimax-m4", source: "account" },
          ],
          auth: { logged_in: true, probe: "login_probe", account_models: ["hy4std", "minimax-m4"] },
        })}
        onLoad={() => {}} onChange={() => {}}
      />,
    );
    const sel = screen.getByLabelText("codebuddy 模型");
    expect(Array.from((sel as HTMLSelectElement).options).map((o) => o.value))
      .toEqual(["", "hy4std", "minimax-m4"]);
    expect(sel.getAttribute("title")).toContain("账号实际可用");
  });
});

describe("CliModelSelect · 重新探测（2026-12-18 回归）", () => {
  const loginBlockedMeta = () => mkMeta({
    auth: {
      logged_in: false,
      probe: "login_probe",
      guidance: {
        command: "codebuddy",
        hint: "在终端运行 `codebuddy` 后输入 `/login` 完成登录",
        steps: ["打开终端，运行 `codebuddy`"],
        text: "⛔ CodeBuddy CLI 尚未登录，无法调用模型。",
      },
    },
  });

  it("清单缺失（首次探测失败/未返回）时 ↻ 仍可点击触发探测，不再永久置灰", async () => {
    // 旧实现 loading=!meta 把 ↻ 与下拉一起禁用：首次探测请求失败后 meta 永远缺失，
    // 用户明知已登录也点不了重新探测（点 ↻ 毫无反应）。
    let resolveRefresh: (v: any) => void = () => {};
    const onRefresh = vi.fn(() => new Promise((r) => { resolveRefresh = r; }));
    render(
      <CliModelSelect
        cli="codebuddy" value="" meta={undefined}
        onLoad={() => {}} onRefresh={onRefresh} onChange={() => {}}
      />,
    );
    const btn = screen.getByRole("button", { name: "刷新模型清单" }) as HTMLButtonElement;
    expect(btn.disabled).toBe(false);
    fireEvent.click(btn);
    expect(onRefresh).toHaveBeenCalledWith("codebuddy");
    // 进行中有可见反馈（探测约 6~10s，没有反馈会被当成点击无效）
    await waitFor(() => expect(btn.textContent).toContain("探测中"));
    expect((btn as HTMLButtonElement).disabled).toBe(true);
    await act(async () => {
      resolveRefresh({
        ...loginBlockedMeta(),
        auth: { logged_in: true, probe: "login_probe" },
      });
    });
    await waitFor(() => expect(screen.getByText("已重新探测：登录态正常")).toBeTruthy());
    expect(btn.textContent).toBe("↻");
    expect((btn as HTMLButtonElement).disabled).toBe(false);
  });

  it("登录后重新探测仍判未登录：明确回显「仍未检测到登录态」", async () => {
    const onRefresh = vi.fn(async () => loginBlockedMeta());
    render(
      <CliModelSelect
        cli="codebuddy" value="" meta={loginBlockedMeta()}
        onLoad={() => {}} onRefresh={onRefresh} onChange={() => {}}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "刷新模型清单" }));
    await waitFor(() => expect(screen.getByText("已重新探测：仍未检测到登录态")).toBeTruthy());
    expect(onRefresh).toHaveBeenCalledWith("codebuddy");
  });

  it("探测请求失败（返回 null）：回显失败并恢复可重试", async () => {
    const onRefresh = vi.fn(async () => null);
    render(
      <CliModelSelect
        cli="codebuddy" value="" meta={loginBlockedMeta()}
        onLoad={() => {}} onRefresh={onRefresh} onChange={() => {}}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "刷新模型清单" }));
    await waitFor(() => expect(screen.getByText("重新探测失败，请重试")).toBeTruthy());
  });

  it("父组件重渲染传新 onLoad 引用：只在切换 CLI 时拉一次清单", () => {
    const onLoad = vi.fn();
    const { rerender } = render(
      <CliModelSelect cli="codebuddy" value="" meta={mkMeta()} onLoad={onLoad} onChange={() => {}} />,
    );
    expect(onLoad).toHaveBeenCalledTimes(1);
    // StageCard 传的是内联箭头 → 每次渲染都是新函数；旧 effect 依赖 [cli, onLoad] 会重复触发
    rerender(
      <CliModelSelect cli="codebuddy" value="" meta={mkMeta()} onLoad={() => onLoad("again")} onChange={() => {}} />,
    );
    expect(onLoad).toHaveBeenCalledTimes(1);
  });
});
