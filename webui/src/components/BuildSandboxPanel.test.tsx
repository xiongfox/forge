// 构建副本面板（P0，2026-12-19）：副本可见 + 未合入状态 + 显式合入/丢弃。
// 红线：合入只落盘，不得暗示「等于阶段验收通过」；失败保留副本、不得丢改动。
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { BuildSandboxPanel } from "./BuildSandboxPanel";
import { jget, jreq } from "../lib/api/http";
import type { BuildSandboxInfo } from "../lib/api/types";

vi.mock("../lib/api/http", () => ({
  jget: vi.fn(),
  jreq: vi.fn(),
}));

const mockGet = vi.mocked(jget);
const mockReq = vi.mocked(jreq);

const SB: BuildSandboxInfo = {
  codebase_id: "codebase:order",
  name: "订单系统",
  path: "/tmp/forge_sandbox/req1/codebase-order",
  branch: "forge/req1-codebase-order",
  base_branch: "main",
  alive: true,
  dirty: true,
  dirty_files: 1,
  commits_ahead: 0,
  unapplied: true,
  created_at: "2026-12-19T11:00:00",
};

beforeEach(() => {
  vi.clearAllMocks();
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe("BuildSandboxPanel · 构建副本可见与显式处理", () => {
  it("展示副本路径/分支/未合入改动，并明确「合入 ≠ 阶段通过」", () => {
    render(
      <BuildSandboxPanel
        requirementId="requirements:r1"
        initial={SB}
        currentCodebaseId="codebase:order"
      />,
    );
    expect(screen.getByText("构建副本（隔离区）")).toBeInTheDocument();
    expect(screen.getByText("有未合入改动")).toBeInTheDocument();
    expect(screen.getByText("/tmp/forge_sandbox/req1/codebase-order")).toBeInTheDocument();
    expect(screen.getByText("forge/req1-codebase-order")).toBeInTheDocument();
    expect(screen.getByText("工作区 1 个文件")).toBeInTheDocument();
    expect(screen.getByText(/不等于阶段验收通过/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /合入到 main/ })).toBeEnabled();
    expect(screen.getByRole("button", { name: /丢弃副本/ })).toBeEnabled();
  });

  it("点「合入到 main」调用 apply 接口并回显合入结果（带 codebase_id 限定）", async () => {
    mockReq.mockResolvedValue({
      applied: true,
      reason: "",
      details: [{ status: "applied", commit: "abcdef1234567890", branch: "main" }],
    });
    mockGet.mockResolvedValue({ sandboxes: [] });
    render(
      <BuildSandboxPanel
        requirementId="requirements:r1"
        initial={SB}
        currentCodebaseId="codebase:order"
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: /合入到 main/ }));
    await waitFor(() => {
      expect(mockReq).toHaveBeenCalledWith(
        "POST",
        "/api/requirements/requirements%3Ar1/build-sandbox/apply?codebase_id=codebase%3Aorder",
      );
    });
    await waitFor(() => {
      expect(screen.getByText(/已合入到 main（abcdef12）/)).toBeInTheDocument();
    });
    // 合入成功后刷新状态：副本已清理，面板收起
    await waitFor(() => {
      expect(screen.queryByText("构建副本（隔离区）")).not.toBeInTheDocument();
    });
  });

  it("合入失败（如原分支前进 ff_failed）回显错误并保留副本", async () => {
    mockReq.mockRejectedValue(new Error("main 已前进或有本地改动，无法快进合并"));
    render(
      <BuildSandboxPanel
        requirementId="requirements:r1"
        initial={SB}
        currentCodebaseId="codebase:order"
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: /合入到 main/ }));
    await waitFor(() => {
      expect(screen.getByText(/操作失败：main 已前进/)).toBeInTheDocument();
    });
    // 未调用刷新前提：状态仍是副本存在；按钮恢复可点
    expect(screen.getByText("构建副本（隔离区）")).toBeInTheDocument();
    await waitFor(() => {
      expect(screen.getByRole("button", { name: /合入到 main/ })).toBeEnabled();
    });
  });

  it("丢弃需二次确认；取消确认则不调用接口", () => {
    const confirmSpy = vi.spyOn(window, "confirm").mockReturnValue(false);
    render(
      <BuildSandboxPanel
        requirementId="requirements:r1"
        initial={SB}
        currentCodebaseId="codebase:order"
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: /丢弃副本/ }));
    expect(confirmSpy).toHaveBeenCalled();
    expect(String(confirmSpy.mock.calls[0][0])).toContain(SB.path);
    expect(mockReq).not.toHaveBeenCalled();
  });

  it("确认后调用 discard 接口并回显「原工程目录保持不变」", async () => {
    vi.spyOn(window, "confirm").mockReturnValue(true);
    mockReq.mockResolvedValue({ discarded: [{ codebase_id: "codebase:order" }] });
    mockGet.mockResolvedValue({ sandboxes: [] });
    render(
      <BuildSandboxPanel
        requirementId="requirements:r1"
        initial={SB}
        currentCodebaseId="codebase:order"
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: /丢弃副本/ }));
    await waitFor(() => {
      expect(mockReq).toHaveBeenCalledWith(
        "POST",
        "/api/requirements/requirements%3Ar1/build-sandbox/discard?codebase_id=codebase%3Aorder",
      );
    });
    await waitFor(() => {
      expect(screen.getByText(/已丢弃构建副本，原工程目录保持不变/)).toBeInTheDocument();
    });
  });

  it("绑定分支名缺失时按钮兜底显示「合入绑定分支」", () => {
    render(
      <BuildSandboxPanel
        requirementId="requirements:r1"
        initial={{ ...SB, base_branch: "" }}
        currentCodebaseId="codebase:order"
      />,
    );
    expect(screen.getByRole("button", { name: /合入绑定分支/ })).toBeEnabled();
  });

  it("未合入任何副本时不渲染面板", () => {
    const { container } = render(
      <BuildSandboxPanel requirementId="requirements:r1" initial={null} />,
    );
    expect(container.firstChild).toBeNull();
  });
});

describe("BuildSandboxPanel · 依赖准备（setup）状态", () => {
  it("setup 失败时展示原因（构建继续，但后续验证会标「验不了」）", () => {
    render(
      <BuildSandboxPanel
        requirementId="requirements:r1"
        initial={{ ...SB, setup: { command: "npm ci", ok: false, error: "退出码 1" } }}
      />,
    );
    expect(screen.getByText(/依赖准备（setup）未成功：退出码 1/)).toBeInTheDocument();
  });

  it("setup 成功且复用时展示已就绪", () => {
    render(
      <BuildSandboxPanel
        requirementId="requirements:r1"
        initial={{ ...SB, setup: { command: "npm ci", ok: true, reused: true } }}
      />,
    );
    expect(screen.getByText(/依赖准备已就绪（复用副本内上次结果）：npm ci/)).toBeInTheDocument();
  });
});
