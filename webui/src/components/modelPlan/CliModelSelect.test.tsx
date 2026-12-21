import { describe, it, expect } from "vitest";
import { render, screen } from "@testing-library/react";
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
});
