import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, act } from "@testing-library/react";
import { GateFixDialog, parseGateIssue } from "./GateFixDialog";

/**
 * 截图事故（2026-12-02）：驳回弹窗把「规则 + 问题 + 系统补的证据行」整段纯文本铺开，
 * 长路径被硬断行、横向滚动条、可抄的证据沉在末尾——用户看不出「哪几条要改、改成什么」。
 * 本组用例锁住结构化改造：问题条目 / 证据行 / 规则折叠三层各自独立可读，
 * 且解析失败时原文完整保留（不许为了好看而吞信息）。
 */

const ISSUE =
  "以下交互的代码引用缺行号或行号对不上（须写 `证据：<相对路径>:<行号>`，行号是上方"
  + "「关键源码」片段里 L<n>: 的真实行号，且该行附近须有接口列的方法）："
  + "「配送单状态回推（鲸品云履约状态变更）」→ jy-oms-sdk/src/main/java/com/jy/oms/callback/"
  + "delivery/SoDeliveryExpressLogDto.java（缺行号）；"
  + "「缺发/少发退款单推送」→ jy-oms-service-refund/src/main/java/com/jy/oms/biz/refund/"
  + "biz/IOrderRefundAfterService.java（缺行号）等。"
  + "行号越界 / 该行无此符号一律判臆造；读不到方法签名就只写接口类名并标「方法签名待代码核对」，"
  + "不得按语义编造。下面的证据行由系统直接从绑定代码库读源码算出行号（等同于你亲眼看到），"
  + "请把你上一轮写的那条路径**整行替换**为它："
  + "证据：jy-oms-sdk/src/main/java/com/jy/oms/callback/delivery/SoDeliveryExpressLogDto.java:14(SoDeliveryExpressLogDto)；"
  + "证据：jy-oms-service-refund/src/main/java/com/jy/oms/biz/refund/biz/IOrderRefundAfterService.java:6(IOrderRefundAfterService)";

const target = {
  stageId: "research",
  blockedBy: "research_interaction_format",
  issues: [ISSUE],
};

describe("parseGateIssue", () => {
  it("拆出两条问题条目（交互名 / 路径 / 问题标签）", () => {
    const p = parseGateIssue(ISSUE);
    expect(p.items).toHaveLength(2);
    expect(p.items[0].iface).toBe("配送单状态回推（鲸品云履约状态变更）");
    expect(p.items[0].path).toContain("SoDeliveryExpressLogDto.java");
    expect(p.items[0].note).toBe("缺行号");
    expect(p.items[1].iface).toBe("缺发/少发退款单推送");
    expect(p.items[1].path).toContain("IOrderRefundAfterService.java");
  });

  it("证据行解析出行号与括号内符号（DTO 是类名不是方法名）", () => {
    const p = parseGateIssue(ISSUE);
    expect(p.evidence).toHaveLength(2);
    expect(p.evidence[0].line).toBe(14);
    expect(p.evidence[0].symbol).toBe("SoDeliveryExpressLogDto");
    expect(p.evidence[1].line).toBe(6);
    expect(p.evidence[1].symbol).toBe("IOrderRefundAfterService");
  });

  it("规则段与证据说明分开：规则进折叠区，不会混进问题列表", () => {
    const p = parseGateIssue(ISSUE);
    expect(p.rules).toContain("行号越界");
    expect(p.rules).not.toContain("证据：jy-oms-sdk");
    expect(p.lead).toContain("以下交互的代码引用缺行号");
    expect(p.lead).not.toContain("配送单状态回推");
  });

  it("句式不匹配时返回空结构，由调用方回退原文（不猜测、不丢字）", () => {
    const p = parseGateIssue("评审结论为「不合格」：综合评审结论命中 不通过");
    expect(p.items).toHaveLength(0);
    expect(p.evidence).toHaveLength(0);
  });
});

describe("GateFixDialog 渲染", () => {
  beforeEach(() => {
    // 复制按钮走 clipboard；jsdom 没有实现，按项目其它用例的方式补一个桩
    Object.assign(navigator, {
      clipboard: { writeText: vi.fn().mockResolvedValue(undefined) },
    });
  });

  it("问题条目不铺原文：逐条显示交互名 + 文件名，标签写明「缺行号」", () => {
    render(<GateFixDialog gateFix={target} onClose={() => {}} onRerun={() => {}} />);
    expect(screen.getByText("2 处代码引用待修正")).toBeInTheDocument();
    expect(screen.getByText("配送单状态回推（鲸品云履约状态变更）")).toBeInTheDocument();
    // 文件名在「问题」和「证据」两处各出现一次，说明两处都拆到了 basename
    expect(screen.getAllByText("SoDeliveryExpressLogDto.java").length).toBe(2);
    // 目录与文件名分开渲染，长路径不靠硬断行
    expect(
      screen.getAllByText(/jy-oms-sdk\/src\/main\/java\/com\/jy\/oms\/callback\/delivery\//).length,
    ).toBe(2);
    expect(screen.getAllByText("缺行号").length).toBe(2);
  });

  it("证据行给出可复制的整行，行号高亮显示", async () => {
    render(<GateFixDialog gateFix={target} onClose={() => {}} onRerun={() => {}} />);
    expect(screen.getByText("14")).toBeInTheDocument();
    expect(screen.getByText("6")).toBeInTheDocument();
    const copy = screen.getByLabelText("复制证据：SoDeliveryExpressLogDto.java:14");
    // 复制成功会 setState（图标切 ✓）：用 act 包住微任务，避免收尾时更新警告
    await act(async () => { fireEvent.click(copy); });
    expect(navigator.clipboard.writeText).toHaveBeenCalledWith(
      expect.stringContaining(":14(SoDeliveryExpressLogDto)"),
    );
  });

  it("判定规则默认折叠，展开后可见", () => {
    const { container } = render(
      <GateFixDialog gateFix={target} onClose={() => {}} onRerun={() => {}} />,
    );
    const details = container.querySelector("details");
    expect(details).toBeTruthy();
    expect(details!.open).toBe(false);
    expect(screen.getByText("判定规则（为什么这样拦）")).toBeInTheDocument();
  });

  it("解析不出结构时原文照排——不许因为排版好看而丢信息", () => {
    const raw = "评审结论为「不合格」：综合评审结论命中 不通过，请补充整改方案后再提交。";
    render(
      <GateFixDialog
        gateFix={{ stageId: "review", blockedBy: "stage_verdict", issues: [raw] }}
        onClose={() => {}}
        onRerun={() => {}}
      />,
    );
    expect(screen.getByText(raw)).toBeInTheDocument();
  });

  it("多条 issue 的重复证据去重后再展示", () => {
    render(
      <GateFixDialog
        gateFix={{ ...target, issues: [ISSUE, ISSUE] }}
        onClose={() => {}}
        onRerun={() => {}}
      />,
    );
    // 两条 issue 内容相同 → 问题与证据各留一份，不是四份
    expect(screen.getByText("2 处代码引用待修正")).toBeInTheDocument();
    expect(screen.getAllByLabelText("复制证据：SoDeliveryExpressLogDto.java:14")).toHaveLength(1);
  });

  it("主操作回调带 stageId（带反馈重跑）", () => {
    const onRerun = vi.fn();
    render(<GateFixDialog gateFix={target} onClose={() => {}} onRerun={onRerun} />);
    fireEvent.click(screen.getByText("带反馈重跑"));
    expect(onRerun).toHaveBeenCalledWith("research");
  });
});
