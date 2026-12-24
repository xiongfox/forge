// 构建/测试客观验证面板：三态（通过 / 未通过 / 验不了）展示。
// 红线：inconclusive 的 error 原因与缺少工具必须直接可见（不能藏在折叠里），且不算「未通过」。
import { describe, it, expect } from "vitest";
import { render, screen } from "@testing-library/react";
import { BuildVerifyPanel, TestVerifyPanel } from "./BuildVerifyPanel";

describe("BuildVerifyPanel · 三态展示", () => {
  it("验不了（缺工具 / setup 失败）：原因与缺失工具直接可见，不渲染为未通过", () => {
    render(
      <BuildVerifyPanel
        buildCheck={{
          checked: true,
          per_repo: [
            {
              repo: "订单系统",
              command: "mvn -q -DskipTests compile",
              passed: null,
              inconclusive: true,
              missing_tools: ["mvn"],
              error: "环境预检未通过：本机缺少 mvn，命令未执行（「验不了」，不代表未通过）。",
            },
          ],
        }}
      />,
    );
    expect(screen.getByText("验不了")).toBeInTheDocument();
    expect(
      screen.getByText(/环境预检未通过：本机缺少 mvn/),
    ).toBeInTheDocument();
    expect(screen.getByText("缺少工具：mvn")).toBeInTheDocument();
    expect(screen.getByText("✅ 通过 0")).toBeInTheDocument();
    expect(screen.getByText("❌ 未通过 0")).toBeInTheDocument();
    expect(screen.getByText("⚠️ 验不了 1")).toBeInTheDocument();
  });

  it("混合结果：通过 / 未通过 / 验不了 分别计数，失败提示只在真有未通过时出现", () => {
    render(
      <BuildVerifyPanel
        buildCheck={{
          checked: true,
          per_repo: [
            { repo: "订单系统", command: "npm run build", passed: true, exit_code: 0 },
            { repo: "支付系统", command: "mvn compile", passed: false, exit_code: 1, error: "编译错误" },
            { repo: "库存系统", command: "go build ./...", passed: null, inconclusive: true, error: "缺依赖" },
          ],
        }}
      />,
    );
    expect(screen.getByText("✅ 通过 1")).toBeInTheDocument();
    expect(screen.getByText("❌ 未通过 1")).toBeInTheDocument();
    expect(screen.getByText("⚠️ 验不了 1")).toBeInTheDocument();
    expect(screen.getByText("编译错误")).toBeInTheDocument();
    expect(screen.getByText("缺依赖")).toBeInTheDocument();
    expect(screen.getByText(/构建\/编译未通过，违反/)).toBeInTheDocument();
  });

  it("只有验不了时：不出现「未通过」失败提示", () => {
    render(
      <TestVerifyPanel
        testCheck={{
          checked: true,
          per_repo: [
            {
              repo: "订单系统",
              command: "python -m pytest -q",
              passed: null,
              inconclusive: true,
              error: "环境预检未通过：本机缺少 pytest",
            },
          ],
        }}
      />,
    );
    expect(screen.getByText("自动化测试验证")).toBeInTheDocument();
    expect(screen.getByText("⚠️ 验不了 1")).toBeInTheDocument();
    expect(screen.queryByText(/自动化测试未通过，违反/)).toBeNull();
  });
});
