import { afterEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import { api } from "./api";
import { PlaneContext, PlaneProvider, isControlRole, usePlane } from "./plane";

/**
 * 部署角色的前端镜像契约（`lib/plane.tsx`）：
 * - 只有明确的 control 才关执行入口，缺失 / 未知值一律按可用处理；
 * - 探针失败不能把单机版功能藏起来；
 * - 默认值让组件脱离 Provider（绝大多数既有单测）时行为完全不变。
 */
afterEach(() => vi.restoreAllMocks());

function Probe() {
  const { role, executionAvailable } = usePlane();
  return <span data-testid="plane">{role ?? "unset"}:{String(executionAvailable)}</span>;
}

describe("角色判定", () => {
  it("只认明确的 control，大小写与空白容错", () => {
    expect(isControlRole("control")).toBe(true);
    expect(isControlRole(" CONTROL ")).toBe(true);
    expect(isControlRole("standalone")).toBe(false);
    expect(isControlRole(null)).toBe(false);
    expect(isControlRole("")).toBe(false);
    expect(isControlRole("node")).toBe(false);
  });
});

describe("PlaneProvider", () => {
  it("control 角色广播为不可执行", async () => {
    vi.spyOn(api, "getHealth").mockResolvedValue({ status: "ok", role: "control" });
    render(<PlaneProvider><Probe /></PlaneProvider>);
    await waitFor(() => expect(screen.getByTestId("plane").textContent).toBe("control:false"));
    expect(api.getHealth).toHaveBeenCalledTimes(1);
  });

  it("standalone 角色保持可用", async () => {
    vi.spyOn(api, "getHealth").mockResolvedValue({ status: "ok", role: "standalone" });
    render(<PlaneProvider><Probe /></PlaneProvider>);
    await waitFor(() => expect(screen.getByTestId("plane").textContent).toBe("standalone:true"));
  });

  it("探针失败保持未知角色但不藏功能", async () => {
    vi.spyOn(api, "getHealth").mockRejectedValue(new Error("探针挂了"));
    render(<PlaneProvider><Probe /></PlaneProvider>);
    // role 保持 null（未探明，不冒充 standalone 写进状态），executionAvailable 仍为 true。
    await waitFor(() => expect(screen.getByTestId("plane").textContent).toBe("unset:true"));
  });

  it("后端未带 role 字段时按单机处理", async () => {
    vi.spyOn(api, "getHealth").mockResolvedValue({ status: "ok" });
    render(<PlaneProvider><Probe /></PlaneProvider>);
    await waitFor(() => expect(screen.getByTestId("plane").textContent).toBe("standalone:true"));
  });

  it("脱离 Provider 渲染时默认可用（既有组件测试不受影响）", () => {
    render(<Probe />);
    expect(screen.getByTestId("plane").textContent).toBe("unset:true");
  });

  it("显式 Provider 也能直接注入 control（组件级测试用）", () => {
    render(
      <PlaneContext.Provider value={{ role: "control", executionAvailable: false }}>
        <Probe />
      </PlaneContext.Provider>,
    );
    expect(screen.getByTestId("plane").textContent).toBe("control:false");
  });
});
