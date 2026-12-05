import { useMemo, useState } from "react";
import type { ReactNode } from "react";
import { Check, ChevronRight, Copy, RefreshCw, ShieldAlert } from "lucide-react";
import { Modal, Button, Badge } from "../ui";

/**
 * 确认门驳回反馈闭环入口。
 *
 * 触发：确认被人工确认门的结构类门禁（research_interaction_format 交互格式 /
 * research_sections 章节形态 / stage_verdict 结论值）拦下。对话框逐条展示驳回意见，
 * 并提供「带反馈重跑」：后台以 fix_mode=gate_fix 重跑该阶段，后端会把意见 + 上一轮
 * 产出注入提示词，让模型定向修订而非空白重写。
 *
 * 与 SectionFillDialog 的分工：缺章自愈只处理「纯缺章」（kind=missing）的确定性补写，
 * 最多 1 次；这里处理所有「改产出能解决」的驳回（含形态不符 / 结论不合格），重跑次数
 * 不设硬上限——每轮重跑后门禁重新裁决，仍不合格会带着新意见再次进入闭环。
 *
 * 排版约定（2026-12-02）：后端一条 issue 常常是「判定规则 + 若干问题 + 系统补的
 * 证据行」揉成的一整段纯文本。原样铺开就是一面文字墙——路径被硬断行、横向滚动、
 * 关键的可抄证据埋在末尾，用户根本扫不出「哪几条要改、改成什么」。这里拆成三层：
 *   ① 问题条目（交互名 / 文件 / 问题标签）——回答「改哪里」；
 *   ② 证据行（`:行号(符号)` 高亮 + 一键复制）——回答「改成什么」，直接替换即可；
 *   ③ 判定规则（默认折叠）——回答「为什么拦」，需要时再展开。
 * 解析不到时原文完整保留在折叠区，绝不吞信息。
 */
export type GateFixTarget = {
  stageId: string;
  blockedBy: string;
  issues: string[];
};

/** issue 文本里的一条「证据：<相对路径>:<行号>(<符号>)」。 */
export type GateEvidence = {
  raw: string;
  path: string;
  line: number;
  symbol?: string;
};

/** issue 文本里的一条「「交互名」→ <相对路径>（问题）」。 */
export type GateIssueItem = {
  iface: string;
  path: string;
  note?: string;
};

export type GateIssueParts = {
  lead: string;
  items: GateIssueItem[];
  evidence: GateEvidence[];
  rules: string;
};

const SRC_EXT =
  "java|kt|kts|scala|py|ts|tsx|js|jsx|go|rb|php|cs|xml|yaml|yml|sql|properties";

// 路径里不含空白与中文标点，避免把「（缺行号）」「；」吃进路径
const PATH_CHARS = "[^\\s，,；;。、（）()「」]+?";

/**
 * 把一条驳回意见拆成结构化三段。纯文本解析，不依赖后端改协议：
 * 只要 issue 文案保持现有句式（后端 `ledger/research.py` 生成），这里就能拆开；
 * 句式变了也只是退化成原文展示，不会报错或丢内容。
 */
export function parseGateIssue(text: string): GateIssueParts {
  const src = (text || "").trim();
  if (!src) return { lead: "", items: [], evidence: [], rules: "" };

  // ① 证据行：`证据：path:14(SoDeliveryExpressLogDto)`
  const evidence: GateEvidence[] = [];
  const evRe = new RegExp(
    `证据\\s*[：:]\\s*(${PATH_CHARS}\\.(?:${SRC_EXT}))[：:](\\d{1,6})` +
    `(?:\\s*[（(]\\s*([A-Za-z_$][\\w$]*)\\s*[）)])?`,
    "gi",
  );
  for (const m of src.matchAll(evRe)) {
    const path = m[1];
    const line = Number(m[2]);
    if (!Number.isFinite(line)) continue;
    if (evidence.some((e) => e.path === path && e.line === line)) continue;
    evidence.push({ raw: m[0], path, line, symbol: m[3] || undefined });
  }

  // ② 问题条目：`「交互名」→ path（缺行号）`
  const items: GateIssueItem[] = [];
  let firstItemAt = -1;
  const itemRe =
    /「([^」]{1,120})」\s*(?:→|->)\s*([^\s，,；;。、（）()]+)(?:\s*[（(]([^）)]{1,28})[）)])?/g;
  for (const m of src.matchAll(itemRe)) {
    if (firstItemAt < 0) firstItemAt = m.index ?? -1;
    const path = m[2].trim();
    if (!path) continue;
    // 证据行里也会出现 `「」`？不会；但同一条目重复出现时只留一条
    if (items.some((it) => it.iface === m[1].trim() && it.path === path)) continue;
    items.push({ iface: m[1].trim(), path, note: m[3]?.trim() });
  }

  // ③ 前导句：第一个「之前的判定语（如「以下交互的代码引用缺行号…」）
  let lead = (firstItemAt > 0 ? src.slice(0, firstItemAt) : "")
    .replace(/[：:]\s*$/, "")
    .trim();
  // 括号里的「格式要求」从句扒到规则区：它讲的是怎么写，不是「错在哪」。
  // 留在汇总条里会把一句话撑成三四行，反而看不清真正的问题。
  let ruleHead = "";
  const parenAt = lead.search(/[（(]/);
  if (parenAt > 8 && lead.length - parenAt > 24) {
    ruleHead = lead.slice(parenAt).trim();
    lead = lead.slice(0, parenAt).replace(/[：:]\s*$/, "").trim();
  }

  // ④ 规则段：从「行号越界 / 读不到方法签名 / 未调研对端」起，到证据说明之前
  let rules = "";
  const ruleAt = src.search(/行号越界|读不到方法签名|未调研对端/);
  if (ruleAt >= 0) {
    const hintAt = src.search(/下面(?:的)?证据行|系统已在|已在绑定代码库/);
    const evAt = evidence.length ? src.indexOf(evidence[0].raw) : -1;
    const end = [hintAt, evAt].filter((n) => n > ruleAt).sort((a, b) => a - b)[0];
    rules = src
      .slice(ruleAt, end ?? src.length)
      .replace(/[；;，,、]\s*$/, "")
      .trim();
  }
  rules = [ruleHead, rules].filter(Boolean).join(" ");

  return { lead, items, evidence, rules };
}

/** 把路径拆成「目录 / 文件名」：文件名给等宽强调，目录弱化，长路径才不会炸版。 */
function splitPath(p: string): { dir: string; base: string } {
  const i = p.lastIndexOf("/");
  return i < 0 ? { dir: "", base: p } : { dir: p.slice(0, i + 1), base: p.slice(i + 1) };
}

function CopyButton({ text, label }: { text: string; label: string }) {
  const [done, setDone] = useState(false);
  return (
    <button
      type="button"
      aria-label={label}
      title={label}
      onClick={() => {
        void navigator.clipboard?.writeText(text).then(
          () => {
            setDone(true);
            window.setTimeout(() => setDone(false), 1200);
          },
          () => {},
        );
      }}
      className="shrink-0 rounded-md p-1 text-fg-3 opacity-50 transition-opacity hover:bg-muted hover:text-foreground hover:opacity-100 focus-visible:opacity-100 group-hover:opacity-100"
    >
      {done ? <Check className="h-3.5 w-3.5 text-ok" /> : <Copy className="h-3.5 w-3.5" />}
    </button>
  );
}

/** 小标题：全弹窗统一，靠字距 + 字号建立层级，不额外画线。 */
function SectionLabel({ children, extra }: { children: ReactNode; extra?: string }) {
  return (
    <div className="flex items-baseline justify-between gap-2">
      <span className="text-[11px] font-medium uppercase tracking-[.08em] text-fg-3">
        {children}
      </span>
      {extra && <span className="text-[11px] text-fg-3">{extra}</span>}
    </div>
  );
}

/** 去掉 markdown 行内标记（`code` / **粗体**）：后端 issue 文案带这些符号，
 *  纯文本渲染时原样显示很像排版事故（截图里就出现了字面 **整行替换**）。 */
function plain(s: string): string {
  return (s || "").replace(/`/g, "").replace(/\*\*/g, "");
}

export function GateFixDialog({
  gateFix, onClose, onRerun,
}: {
  gateFix: GateFixTarget | null;
  onClose: () => void;
  /** 触发带反馈重跑：由调用方关闭弹窗并 run_stage(fix_mode="gate_fix") */
  onRerun: (stageId: string) => void;
}) {
  const parts = useMemo(
    () => (gateFix?.issues || []).map(parseGateIssue),
    [gateFix],
  );
  const items = useMemo(() => {
    const seen = new Set<string>();
    return parts.flatMap((p) => p.items).filter((it) => {
      const k = `${it.iface}\u0000${it.path}`;
      if (seen.has(k)) return false;
      seen.add(k);
      return true;
    });
  }, [parts]);
  const evidence = useMemo(() => {
    const seen = new Set<string>();
    return parts.flatMap((p) => p.evidence).filter((e) => {
      const k = `${e.path}\u0000${e.line}`;
      if (seen.has(k)) return false;
      seen.add(k);
      return true;
    });
  }, [parts]);
  const rules = useMemo(
    () => parts.map((p) => p.rules).filter(Boolean).map(plain).join("\n\n"),
    [parts],
  );
  const leads = useMemo(
    () => Array.from(new Set(parts.map((p) => p.lead).filter(Boolean))).map(plain),
    [parts],
  );
  // 有些门禁的 issue 本身就是完整一句（章节契约 / 结论值），没有「判定语 + 清单」结构，
  // 汇总条只剩一个标题会显得空；按门禁给一句动作说明，别让人盯着光头衔发呆。
  const fallbackLead = gateFix?.blockedBy === "research_sections"
    ? "这些章节由本阶段声明的章节契约要求，按下方指引补写后即可重新确认"
    : gateFix?.blockedBy === "stage_verdict"
      ? "评审结论未达标，按下方意见修订后再提交"
      : "逐条处理下列问题后即可重新确认";
  // 一条都没解析出来（句式和预期不同）→ 原文直出，绝不改写成可能失真的摘要
  const unparsed = !!gateFix && items.length === 0 && evidence.length === 0;
  const allEvidenceText = evidence.map((e) => e.raw).join("\n");

  return (
    <Modal
      open={!!gateFix}
      onClose={onClose}
      title="确认门驳回：带反馈重跑"
      description="上一轮产出未通过人工确认门。重跑会把下述意见与上一轮产出一并注入提示词，模型在既有产出上定向修订，不空白重写、不丢弃已通过的部分。"
      width="max-w-4xl"
      footer={
        <>
          <Button size="sm" variant="ghost" onClick={onClose}>取消</Button>
          <Button
            size="sm"
            variant="primary"
            onClick={() => gateFix && onRerun(gateFix.stageId)}
          >
            <RefreshCw className="h-3.5 w-3.5" /> 带反馈重跑
          </Button>
        </>
      }
    >
      {gateFix && (
        <div className="space-y-5">
          {/* 汇总条：一句话说清「拦了什么、几处、怎么办」 */}
          <div className="flex items-start gap-2.5 rounded-lg border border-warn-line/40 bg-warn-soft/50 px-3 py-2.5">
            <ShieldAlert className="mt-[3px] h-4 w-4 shrink-0 text-warn-text" aria-hidden="true" />
            <div className="min-w-0 flex-1">
              <div className="text-[13px] font-medium text-warn-text">
                {items.length > 0
                  ? `${items.length} 处代码引用待修正`
                  : `${gateFix.issues.length} 条驳回意见待处理`}
                {evidence.length > 0 && (
                  <span className="ml-1.5 font-normal text-warn-text/75">
                    · 系统已定位 {evidence.length} 条可直接照抄的证据
                  </span>
                )}
              </div>
              {(leads.length ? leads : [fallbackLead]).map((s, i) => (
                <p
                  key={i}
                  className="mt-1 whitespace-pre-wrap break-words text-[12px] leading-relaxed text-warn-text/85"
                >
                  {s}
                </p>
              ))}
            </div>
          </div>

          {/* ① 问题清单：改哪里 */}
          {items.length > 0 ? (
            <section className="space-y-2">
              <SectionLabel extra="逐条修正后再确认">待修正引用</SectionLabel>
              <ol className="divide-y divide-border overflow-hidden rounded-lg border border-border">
                {items.map((it, i) => {
                  const { dir, base } = splitPath(it.path);
                  const ev = evidence.find((e) => e.path === it.path);
                  return (
                    <li key={`${it.iface}-${it.path}-${i}`} className="group px-3 py-2.5">
                      <div className="flex items-start gap-2">
                        <span className="mt-[2px] w-5 shrink-0 text-right font-mono text-[11px] tabular-nums text-fg-3">
                          {i + 1}
                        </span>
                        <div className="min-w-0 flex-1">
                          <div className="flex items-start justify-between gap-2">
                            <span className="min-w-0 break-words text-[13px] font-medium leading-5 text-foreground">
                              {it.iface}
                            </span>
                            {it.note && (
                              <Badge
                                tone="warn"
                                title={it.note}
                                className="shrink-0 whitespace-nowrap"
                              >
                                <span className="block max-w-[9rem] truncate">{it.note}</span>
                              </Badge>
                            )}
                          </div>
                          <div className="mt-1 font-mono text-[12px] leading-5">
                            <span className="break-all text-fg-3">{dir}</span>
                            {/* 文件名与行号整体不拆行：否则窄宽度下 `:14` 会孤零零掉到下一行 */}
                            <span className="inline-flex items-baseline whitespace-nowrap">
                              <span className="font-medium text-foreground">{base}</span>
                              {ev && (
                                <span className="ml-1.5 rounded bg-brand/10 px-1 text-[11px] font-semibold leading-4 text-brand">
                                  L{ev.line}
                                </span>
                              )}
                            </span>
                          </div>
                        </div>
                      </div>
                    </li>
                  );
                })}
              </ol>
            </section>
          ) : unparsed ? (
            /* 句式不匹配时（章节 guidance / 结论值说明等）：仍逐条成行，只把
               `【section_id】` 提成 chip——比整段文字墙好扫，也不会吞信息。 */
            <section className="space-y-2">
              <SectionLabel extra="逐条补写后再确认">驳回意见</SectionLabel>
              <ol className="divide-y divide-border overflow-hidden rounded-lg border border-border">
                {gateFix.issues.map((s, i) => {
                  const seg = plain(s).split(/【([^】]+)】/);
                  return (
                    <li key={i} className="flex items-start gap-2 px-3 py-2.5">
                      <span className="mt-[2px] w-5 shrink-0 text-right font-mono text-[11px] tabular-nums text-fg-3">
                        {i + 1}
                      </span>
                      <p className="min-w-0 flex-1 whitespace-pre-wrap break-words text-[12px] leading-relaxed text-foreground/90">
                        {seg.length >= 3
                          ? (
                            <>
                              {seg[0]}
                              <Badge tone="neutral" className="mx-1 align-baseline font-mono">
                                {seg[1]}
                              </Badge>
                              {seg.slice(2).join("")}
                            </>
                          )
                          : seg[0]}
                      </p>
                    </li>
                  );
                })}
              </ol>
            </section>
          ) : null}

          {/* ② 证据：改成什么（一键复制） */}
          {evidence.length > 0 && (
            <section className="space-y-2">
              <div className="flex items-baseline gap-2">
                <span className="shrink-0 text-[11px] font-medium uppercase tracking-[.08em] text-fg-3">
                  照抄证据
                </span>
                <span className="min-w-0 flex-1 truncate text-[11px] text-fg-3">
                  系统已从绑定代码库读到该行，直接替换旧路径
                </span>
                <button
                  type="button"
                  onClick={() => { void navigator.clipboard?.writeText(allEvidenceText); }}
                  className="shrink-0 rounded-md px-1.5 py-0.5 text-[11px] text-fg-3 transition-colors hover:bg-muted hover:text-foreground"
                >
                  复制全部
                </button>
              </div>
              <div className="divide-y divide-border overflow-hidden rounded-lg border border-border bg-muted/30">
                {evidence.map((e) => {
                  const { dir, base } = splitPath(e.path);
                  return (
                    <div key={`${e.path}-${e.line}`} className="group flex items-start gap-2 px-3 py-2">
                      {/* 「证据」做成左侧固定列：路径折行后仍从同一列起，不会左侧锯齿 */}
                      <span className="mt-px w-8 shrink-0 text-[11px] leading-5 text-fg-3">证据</span>
                      <code className="min-w-0 flex-1 font-mono text-[12px] leading-5">
                        <span className="break-all text-muted-foreground">{dir}</span>
                        {/* 文件名整体不拆行——`AbstractOrderDe|livery…` 这种腰斩最难读 */}
                        <span className="whitespace-nowrap font-medium text-foreground">{base}</span>
                        <span className="text-fg-3">:</span>
                        <span className="rounded bg-brand/10 px-1 font-semibold text-brand">
                          {e.line}
                        </span>
                        {e.symbol && (
                          <span className="whitespace-nowrap text-fg-3">({e.symbol})</span>
                        )}
                      </code>
                      <CopyButton text={e.raw} label={`复制证据：${base}:${e.line}`} />
                    </div>
                  );
                })}
              </div>
              <p className="text-[11px] leading-relaxed text-fg-3">
                每行末尾的复制按钮给出完整的「证据：路径:行号(符号)」整串；替换时保留完整相对路径、
                行号与括号内符号——三者任一改动都会再次被判「行号对不上」。
              </p>
            </section>
          )}

          {/* ③ 判定规则：为什么拦（默认收起，避免抢注意力） */}
          {rules && (
            <details className="group rounded-lg border border-border bg-card">
              <summary className="flex cursor-pointer list-none items-center gap-1.5 rounded-lg px-3 py-2.5 text-[12px] text-fg-3 transition-colors hover:bg-muted/50 hover:text-foreground">
                <ChevronRight className="h-3.5 w-3.5 shrink-0 transition-transform group-open:rotate-90" />
                判定规则（为什么这样拦）
              </summary>
              <div className="border-t border-border px-3 py-2.5">
                <p className="whitespace-pre-wrap break-words text-[12px] leading-relaxed text-muted-foreground">
                  {rules}
                </p>
              </div>
            </details>
          )}

          <p className="text-[11px] leading-relaxed text-fg-3">
            点击「带反馈重跑」会重新运行该阶段，完成后请再次点「确认」，门禁按新产出重新裁决；
            若仍不合格，会带着新意见再次进入本闭环。
          </p>
        </div>
      )}
    </Modal>
  );
}
