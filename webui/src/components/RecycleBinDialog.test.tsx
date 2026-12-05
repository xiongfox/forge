import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor, fireEvent } from "@testing-library/react";
import type { Requirement } from "../lib/api";

const { apiMock } = vi.hoisted(() => ({
  apiMock: {
    listArchivedRequirements: vi.fn(),
    restoreRequirement: vi.fn(),
  },
}));

vi.mock("../lib/api", () => ({ api: apiMock }));

import { RecycleBinDialog } from "./RecycleBinDialog";

const archived = (id: string, name: string, reason?: string): Requirement => ({
  id, name, content: "", status: "archived",
  closed_reason: reason, updated_at: "2026-11-30T10:00:00",
} as Requirement);

function renderBin(onRestored = vi.fn()) {
  return {
    onRestored,
    ...render(<RecycleBinDialog open onClose={vi.fn()} onRestored={onRestored} />),
  };
}

describe("回收站：归档需求必须可见且可恢复", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    apiMock.listArchivedRequirements.mockResolvedValue([
      archived("r1", "误删的需求", "建错了"),
      archived("r2", "另一个归档需求"),
    ]);
    apiMock.restoreRequirement.mockResolvedValue({ success: true });
  });

  it("打开即加载归档列表，展示标题与归档原因", async () => {
    renderBin();
    expect(await screen.findByText("误删的需求")).toBeTruthy();
    expect(screen.getByText(/原因：建错了/)).toBeTruthy();
    expect(apiMock.listArchivedRequirements).toHaveBeenCalledTimes(1);
  });

  it("点击恢复调用恢复接口、移出列表并通知父层刷新", async () => {
    const { onRestored } = renderBin();
    const btn = (await screen.findAllByText("恢复"))[0];
    fireEvent.click(btn);
    await waitFor(() => {
      expect(apiMock.restoreRequirement).toHaveBeenCalledWith("r1");
    });
    await waitFor(() => expect(onRestored).toHaveBeenCalledWith("r1"));
    await waitFor(() => expect(screen.queryByText("误删的需求")).toBeNull());
  });

  it("恢复失败时留在列表并展示错误，不假装成功", async () => {
    apiMock.restoreRequirement.mockRejectedValueOnce(new Error("无权恢复"));
    renderBin();
    const btn = (await screen.findAllByText("恢复"))[0];
    fireEvent.click(btn);
    expect(await screen.findByText("无权恢复")).toBeTruthy();
    expect(screen.getByText("误删的需求")).toBeTruthy();
  });

  it("归档列表为空时给出明确空态", async () => {
    apiMock.listArchivedRequirements.mockResolvedValue([]);
    renderBin();
    expect(await screen.findByText("回收站是空的")).toBeTruthy();
  });
});
