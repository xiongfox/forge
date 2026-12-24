// 代码库绑定 · 构建环境约定：setup / verify / needs 可在绑定上编辑与展示，
// 展开时自动预检并明示「留空会执行什么 / 缺工具会怎样」。
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { CodebasePanel } from "./CodebasePanel";
import { api, type BuildEnvPreview, type CodebaseBinding } from "../lib/api";

const BOUND: CodebaseBinding[] = [
  {
    id: "requirement_codebases:cb1",
    name: "订单系统",
    git_url: "git@example.com:org/order.git",
    branch: "main",
    local_path: "/repo/order",
    setup: "npm ci --prefer-offline",
    verify: "npm run build",
    needs: "node, npm",
  },
];

const PREVIEW: BuildEnvPreview = {
  path: "/repo/order",
  path_exists: true,
  project: "Node",
  auto_verify: "npm run build",
  auto_needs: "npm",
  auto_missing_tools: [],
  effective_verify: "npm run build",
  source: "auto",
  missing_tools: [],
};

beforeEach(() => {
  vi.spyOn(api, "listCodebases").mockResolvedValue(BOUND);
  vi.spyOn(api, "previewCodebaseEnv").mockResolvedValue(PREVIEW);
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe("CodebasePanel · 构建环境约定", () => {
  it("已配置环境约定的绑定展示徽标，编辑态预填三字段并随保存提交", async () => {
    const updateSpy = vi.spyOn(api, "updateCodebase").mockResolvedValue({} as never);
    render(<CodebasePanel requirementId="requirements:r1" />);
    expect(await screen.findByText("订单系统")).toBeInTheDocument();
    expect(screen.getByText(/环境约定 · 3/)).toBeInTheDocument();

    fireEvent.click(screen.getByTitle("编辑该代码库绑定"));
    // 已配置的绑定默认展开；字段用 <label> 关联，读屏能念出中文名
    const setupInput = screen.getByLabelText(/依赖准备/) as HTMLInputElement;
    const verifyInput = screen.getByLabelText(/验证命令/) as HTMLInputElement;
    const needsInput = screen.getByLabelText(/所需工具/) as HTMLInputElement;
    expect(setupInput.value).toBe("npm ci --prefer-offline");
    expect(verifyInput.value).toBe("npm run build");
    expect(needsInput.value).toBe("node, npm");

    fireEvent.change(setupInput, { target: { value: "pnpm install --frozen-lockfile" } });
    fireEvent.change(verifyInput, { target: { value: "" } });
    fireEvent.click(screen.getByRole("button", { name: /保存/ }));

    await waitFor(() =>
      expect(updateSpy).toHaveBeenCalledWith(
        "requirements:r1",
        "requirement_codebases:cb1",
        expect.objectContaining({
          setup: "pnpm install --frozen-lockfile",
          verify: "",
          needs: "node, npm",
        }),
      ),
    );
  });

  it("新增绑定时可展开环境约定并随绑定提交", async () => {
    vi.spyOn(api, "listCodebases").mockResolvedValue([]);
    const addSpy = vi.spyOn(api, "addCodebase").mockResolvedValue({} as never);
    render(<CodebasePanel requirementId="requirements:r1" />);

    // 默认收起（不干扰原来的紧凑绑定行）；折叠按钮带 aria-expanded，读屏可感知
    expect(screen.queryByLabelText(/依赖准备/)).toBeNull();
    const toggle = screen.getByRole("button", { name: "新增：构建环境约定" });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    fireEvent.change(screen.getByPlaceholderText(/git 地址，如/), {
      target: { value: "git@example.com:org/pay.git" },
    });
    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    fireEvent.change(screen.getByLabelText(/依赖准备/), {
      target: { value: "mvn -q dependency:go-offline" },
    });
    fireEvent.change(screen.getByLabelText(/验证命令/), {
      target: { value: "./mvnw -q -DskipTests compile" },
    });
    fireEvent.change(screen.getByLabelText(/所需工具/), {
      target: { value: "mvn, java" },
    });
    fireEvent.click(screen.getByRole("button", { name: "绑定" }));

    await waitFor(() =>
      expect(addSpy).toHaveBeenCalledWith(
        "requirements:r1",
        expect.objectContaining({
          git_url: "git@example.com:org/pay.git",
          setup: "mvn -q dependency:go-offline",
          verify: "./mvnw -q -DskipTests compile",
          needs: "mvn, java",
        }),
      ),
    );
  });

  it("展开时自动预检：展示识别的工程类型与留空将执行的命令，自定义命令可一键恢复自动识别", async () => {
    const previewSpy = vi.spyOn(api, "previewCodebaseEnv").mockResolvedValue({
      ...PREVIEW,
      project: "Maven",
      auto_verify: "mvn -q -DskipTests compile",
      auto_needs: "mvn",
      effective_verify: "npm run build",
      source: "custom",
      missing_tools: [],
    });
    render(<CodebasePanel requirementId="requirements:r1" />);
    fireEvent.click(await screen.findByTitle("编辑该代码库绑定"));

    await waitFor(
      () => expect(previewSpy).toHaveBeenCalledWith(
        "requirements:r1",
        expect.objectContaining({ local_path: "/repo/order", verify: "npm run build", needs: "node, npm" }),
      ),
      { timeout: 2000 },
    );
    expect(await screen.findByText(/自动识别：/)).toBeInTheDocument();
    expect(screen.getByText("Maven")).toBeInTheDocument();
    expect(screen.getByText("mvn -q -DskipTests compile")).toBeInTheDocument();
    expect(screen.getByText(/当前使用自定义验证命令/)).toBeInTheDocument();

    // 「恢复自动识别」清空自定义 verify / needs，回到留空自动探测
    fireEvent.click(screen.getByRole("button", { name: /恢复自动识别/ }));
    expect((screen.getByLabelText(/验证命令/) as HTMLInputElement).value).toBe("");
    expect((screen.getByLabelText(/所需工具/) as HTMLInputElement).value).toBe("");
    // 仅改环境约定：提示不会作废已有阶段（与后端不标 stale 的新语义一致）
    expect(screen.getByText(/仅调整构建环境约定/)).toBeInTheDocument();
  });

  it("本机缺工具时明确提示会标「验不了」而不是「未通过」", async () => {
    vi.spyOn(api, "listCodebases").mockResolvedValue([
      { ...BOUND[0], setup: "", verify: "", needs: "" },
    ]);
    vi.spyOn(api, "previewCodebaseEnv").mockResolvedValue({
      ...PREVIEW,
      project: "Maven",
      auto_verify: "mvn -q -DskipTests compile",
      auto_needs: "mvn",
      auto_missing_tools: ["mvn"],
      effective_verify: "mvn -q -DskipTests compile",
      source: "auto",
      missing_tools: ["mvn"],
    });
    render(<CodebasePanel requirementId="requirements:r1" />);
    fireEvent.click(await screen.findByTitle("编辑该代码库绑定"));
    // 未配置环境约定时默认收起，需要用户展开
    fireEvent.click(screen.getByRole("button", { name: "编辑：构建环境约定" }));

    expect(await screen.findByText(/自动命令在本机缺少 mvn/)).toBeInTheDocument();
    expect(screen.getByText(/标为「验不了」/)).toBeInTheDocument();
    // 自定义为空 → 没有「恢复自动识别」按钮
    expect(screen.queryByRole("button", { name: /恢复自动识别/ })).toBeNull();
  });
});
