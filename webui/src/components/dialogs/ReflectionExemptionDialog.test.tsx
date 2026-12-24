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

  // 结论值门禁（评审判「不通过」/ 通过率不达标）与反思质量门禁动作同为「带责放行」，
  // 但语义不同：这里**没有**「重新反思」这条路（反思过了，是结论不合格）。
  it("结论值门禁：按原因码给标题，且不出现「重新反思」入口", () => {
    render(
      <ReflectionExemptionDialog
        exemption={{
          ...base, blockedBy: "stage_verdict", kind: "verdict",
          verdictCodes: ["verdict_reject"],
          items: [{ text: "结论为「不合格」：综合评审结论命中 不通过" }],
          suggestions: [],
        }}
        onClose={() => {}}
        onReasonChange={() => {}}
        onConfirm={() => {}}
        onReReflect={() => {}}
      />,
    );
    expect(screen.getByText(/评审结论为「不合格」/)).toBeInTheDocument();
    expect(screen.getByText(/综合评审结论命中/)).toBeInTheDocument();
    expect(screen.queryByText(/重新反思/)).not.toBeInTheDocument();
    // 占位文案要说清这是「结论不合格」而不是「漏写章节」
    expect(screen.getByPlaceholderText(/结论不合格/)).toBeInTheDocument();
  });

  it("结论值门禁：通过率不达标时标题指明通过率", () => {
    render(
      <ReflectionExemptionDialog
        exemption={{
          ...base, blockedBy: "stage_verdict", kind: "verdict",
          verdictCodes: ["pass_rate_low"],
          items: [{ text: "通过率 82% 低于阈值 90%" }],
          suggestions: [],
        }}
        onClose={() => {}}
        onReasonChange={() => {}}
        onConfirm={() => {}}
        onReReflect={() => {}}
      />,
    );
    expect(screen.getByText(/通过率未达标/)).toBeInTheDocument();
  });

  it("结论值门禁：证据冲突（报告说通过但实跑失败）标题与说明指向客观记录", () => {
    render(
      <ReflectionExemptionDialog
        exemption={{
          ...base, blockedBy: "stage_verdict", kind: "verdict",
          verdictCodes: ["evidence_conflict"],
          items: [{ text: "报告与客观测试记录冲突" }],
          suggestions: [],
        }}
        onClose={() => {}}
        onReasonChange={() => {}}
        onConfirm={() => {}}
        onReReflect={() => {}}
      />,
    );
    expect(screen.getByText(/执行记录与报告结论冲突/)).toBeInTheDocument();
    expect(screen.getByText(/系统真实跑出的执行记录里有失败用例/)).toBeInTheDocument();
  });

  it("结论值门禁：无客观执行证据时自述通过率提示补充真实记录", () => {
    render(
      <ReflectionExemptionDialog
        exemption={{
          ...base, blockedBy: "stage_verdict", kind: "verdict",
          verdictCodes: ["unverified_claim"],
          items: [{ text: "报告给出通过率 100%，但系统没有真实执行记录" }],
          suggestions: [],
        }}
        onClose={() => {}}
        onReasonChange={() => {}}
        onConfirm={() => {}}
        onReReflect={() => {}}
      />,
    );
    expect(screen.getByText(/缺少客观执行证据/)).toBeInTheDocument();
    expect(screen.getByText(/自述通过率不能作为达标依据/)).toBeInTheDocument();
  });

  it("代码引用门禁：提供「带反馈重跑」入口并回调 onRerunWithFeedback(stageId)", () => {
    const onRerun = vi.fn();
    render(
      <ReflectionExemptionDialog
        exemption={{
          ...base, blockedBy: "code_fact_alignment", kind: "refs",
          items: [{
            text: "t_payment_service/src/main/java/com/jy/payment/service/manager/MerchantInfoManager.java:141",
            comment: "该行附近没有引用里写的类 / 方法",
          }],
          suggestions: ["优先「带反馈重跑」：本次驳回意见已落库"],
        }}
        onClose={() => {}}
        onReasonChange={() => {}}
        onConfirm={() => {}}
        onReReflect={() => {}}
        onRerunWithFeedback={onRerun}
      />,
    );
    const rerun = screen.getByText("带反馈重跑");
    fireEvent.click(rerun);
    expect(onRerun).toHaveBeenCalledWith("review");
  });

  it("长路径条目不溢出：条目与建议都允许任意位置断行", () => {
    const longPath = "t_payment_service/src/main/java/com/jy/payment/service/manager/MerchantInfoManager.java:141";
    render(
      <ReflectionExemptionDialog
        exemption={{
          ...base, blockedBy: "code_fact_alignment", kind: "refs",
          items: [{ text: longPath, comment: "该行附近没有引用里写的类 / 方法" }],
          suggestions: [`形态问题照上一行补：\`order-core/src/${"deep/".repeat(20)}Foo.java:42\``],
        }}
        onClose={() => {}}
        onReasonChange={() => {}}
        onConfirm={() => {}}
        onReReflect={() => {}}
        onRerunWithFeedback={() => {}}
      />,
    );
    const item = screen.getByText(/MerchantInfoManager\.java:141/).closest("li")!;
    expect(item.className).toContain("break-words");
    expect(item.className).toContain("[overflow-wrap:anywhere]");
    const sug = screen.getByText(/形态问题照上一行补/).closest("li")!;
    expect(sug.className).toContain("[overflow-wrap:anywhere]");
  });

  it("结论值门禁同样提供「带反馈重跑」（驳回意见已落库 gate_feedback）", () => {
    const onRerun = vi.fn();
    render(
      <ReflectionExemptionDialog
        exemption={{
          ...base, blockedBy: "stage_verdict", kind: "verdict",
          verdictCodes: ["verdict_reject"],
          items: [{ text: "结论为「不合格」" }],
          suggestions: [],
        }}
        onClose={() => {}}
        onReasonChange={() => {}}
        onConfirm={() => {}}
        onReReflect={() => {}}
        onRerunWithFeedback={onRerun}
      />,
    );
    fireEvent.click(screen.getByText("带反馈重跑"));
    expect(onRerun).toHaveBeenCalledWith("review");
  });
});
