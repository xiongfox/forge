import { describe, it, expect, vi } from "vitest";
import { useState } from "react";
import { render, screen, fireEvent } from "@testing-library/react";
import { ReflectionExemptionDialog } from "./ReflectionExemptionDialog";
import type { ReflectionExemption } from "./ReflectionExemptionDialog";

const base: ReflectionExemption = {
  stageId: "review",
  blockedBy: "reflection_unmet",
  items: [{ criterion: "验收标准 A 未满足" }],
  suggestions: ["建议重跑反思"],
  reason: "",
};

// 该弹窗是「纯展示 + 回调」组件：reason 状态由父层（App / useStageRun）持有，
// 因此用一个小 Harness 在测试内模拟父层把 onReasonChange 回写进 props。
function Harness({
  initialReason = "",
  onConfirm,
  onReReflect,
}: {
  initialReason?: string;
  onConfirm?: () => void;
  onReReflect?: (stageId: string) => void;
}) {
  const [exemption, setExemption] = useState<ReflectionExemption>({ ...base, reason: initialReason });
  return (
    <ReflectionExemptionDialog
      exemption={exemption}
      onClose={() => {}}
      onReasonChange={(v) => setExemption((e) => ({ ...e, reason: v }))}
      onConfirm={onConfirm ?? (() => {})}
      onReReflect={onReReflect ?? (() => {})}
    />
  );
}

describe("ReflectionExemptionDialog", () => {
  it("无 exemption 时不渲染内容", () => {
    render(
      <ReflectionExemptionDialog
        exemption={null}
        onClose={() => {}}
        onReasonChange={() => {}}
        onConfirm={() => {}}
        onReReflect={() => {}}
      />,
    );
    expect(screen.queryByText("带责确认放行")).not.toBeInTheDocument();
  });

  it("列出未达标项，且未填理由时确认按钮禁用", () => {
    render(<Harness />);
    expect(screen.getByText("验收标准 A 未满足")).toBeInTheDocument();
    expect(screen.getByText("带责确认放行")).toBeDisabled();
  });

  it("填写理由后确认按钮可用并触发 onConfirm", () => {
    const onConfirm = vi.fn();
    render(<Harness onConfirm={onConfirm} />);
    const textarea = screen.getByPlaceholderText(/说明为何跳过/);
    fireEvent.change(textarea, { target: { value: "经评审可接受" } });
    const confirm = screen.getByText("带责确认放行");
    // 父层回写 reason 后，按钮由禁用转为可用（反思质量门禁不会被无理由放行）
    expect(confirm).toBeEnabled();
    fireEvent.click(confirm);
    expect(onConfirm).toHaveBeenCalledTimes(1);
  });

  it("stale 场景提供「重新反思」入口并回调 onReReflect(stageId)", () => {
    const onReReflect = vi.fn();
    render(
      <ReflectionExemptionDialog
        exemption={{ ...base, blockedBy: "reflection_stale" }}
        onClose={() => {}}
        onReasonChange={() => {}}
        onConfirm={() => {}}
        onReReflect={onReReflect}
      />,
    );
    const reReflect = screen.getByText(/重试「重新反思」后再确认/);
    fireEvent.click(reReflect);
    expect(onReReflect).toHaveBeenCalledWith("review");
  });
});
