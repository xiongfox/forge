// 阶段产出文档的「待确认事项」章节，按 checkbox 勾选状态分成两组展示：
//   未勾选 `- [ ]` → 「仍待确认」；已勾选 `- [x]` → 「已确认」。
// 消除「待确认标题下混排已确认项」的歧义（用户可一眼看出哪些还要自己拍板）。
//
// 提供两种出口，职责互补：
//   1) splitPendingSection —— 纯字符串版（向后兼容）：仅在该章节内重排条目并插入小组标题，
//      不改动原始文档的数据结构；交给 ReactMarkdown 整体渲染。
//   2) segmentPending —— 结构化版：把文档切成「普通 markdown 片段」与「待确认章节片段」，
//      供 MarkdownView 将待确认章节渲染为带「采纳」按钮的交互区（所有阶段正文统一获得采纳入口）。
//
// 与看板下方结构化的「待确认 / 已确认事项」卡片区（后端 pending_items / confirmed_items）
// 职责互补：正文保留完整记录与上下文并支持内联采纳，卡片区负责聚合的逐项确认操作。

const HEADING_RE = /^(#{1,6})\s+(.*\S)\s*$/;
// GFM task list 主项：`- [ ] 标题` / `- [x] 标题`（允许前导缩进与 [X]）。
const CHECKBOX_RE = /^(\s*)-\s\[([ xX])\]\s*(.*)$/;

// 标题识别与后端 forge/stage_constants._PENDING_HEADING_RE / _CONFIRMED_HEADING_RE 保持
// 完全一致：覆盖「待确认事项 / 待确认清单 / 待确认项 / 待确认」与「已确认事项 / 确认结论 /
// 已确认清单 / 已确认项 / 已确认」等变体。否则前端漏识别某变体会把该章节当成普通 markdown
// 渲染成「原始勾选框」，同时又触发下方「合成章节」用权威列表再渲染一次，形成双处重复展示。
// 二者首字「待」vs「已」互斥，不存在交叉误命中（见 stage_constants 注释）。
const PENDING_HEADING_RE = /待确认事项|待确认清单|待确认项|待确认/;
const CONFIRMED_HEADING_RE = /已确认事项|确认结论|已确认清单|已确认项|已确认/;

/** 标题行是否为「待确认事项」章节（含"待确认"等变体）。"已确认事项"等不含"待确认"序列，天然不误命中。 */
function pendingHeading(line: string): RegExpMatchArray | null {
  const m = HEADING_RE.exec(line);
  return m && PENDING_HEADING_RE.test(m[2]) ? m : null;
}

/** 标题行是否为「已确认事项」章节（含"已确认事项 / 确认结论"等变体）。
 *  该章节承载已闭环的 - [x] 决策项，须与「待确认事项」同构渲染为可重新确认的交互卡片，
 *  而非静态 markdown 勾选框；且评审范围 4 要素等独立事实源（不在文档正文里）也并入此处展示。 */
function confirmedHeading(line: string): RegExpMatchArray | null {
  const m = HEADING_RE.exec(line);
  return m && CONFIRMED_HEADING_RE.test(m[2]) ? m : null;
}

export interface PendingEntry {
  checked: boolean;
  text: string;        // checkbox 标题（去前缀）
  lines: string[];     // 该条目全部原始行（标题行 + 子行），用于非采纳信息的完整展示
  suggestion?: string; // 子行里的「建议：xxx」
  needsInput?: boolean;// 子行含「需输入：」（需用户补充资料，无建议可采纳）
  impact?: string;     // 子行里的「影响：xxx」（决策影响说明）
  customHint?: string; // 子行里的「可自定义：xxx」（建议值可一键采纳，也可填自定义值覆盖）
}

export interface PendingGroup {
  label: string;       // "仍待确认（N 项）" / "已确认（M 项）"
  entries: PendingEntry[];
}

export interface PendingSectionData {
  preamble: string[];
  groups: PendingGroup[];
}

/** 把待确认章节体内的 checkbox 条目解析为结构化数据（按勾选状态分组）。无 checkbox 则原样返回。 */
function regroupPending(body: string[]): PendingSectionData {
  const firstCb = body.findIndex((l) => CHECKBOX_RE.test(l));
  if (firstCb === -1) return { preamble: body, groups: [] }; // 无 checkbox（表格清单等）→ 原样

  // 首个 checkbox 之前：尾部连续的标题行 / 空行（如编号子标题 "### 6.1 xxx"）归属第一个条目，
  // 更早的普通引导文字（如"以下事项需…已确认标记为 [x]"）留作 preamble 置于章节顶部。
  let k = firstCb;
  const firstPrefix: string[] = [];
  while (k > 0) {
    const ln = body[k - 1];
    if (ln.trim() === "" || HEADING_RE.test(ln)) {
      firstPrefix.unshift(ln);
      k--;
    } else break;
  }
  const preamble = body.slice(0, k);
  const raws: { checked: boolean; lines: string[] }[] = [];
  let cur: { checked: boolean; lines: string[] } | null = null;
  let prefix: string[] = firstPrefix; // 尚未归属某个 checkbox 的前缀（编号子标题等）

  const flush = () => {
    if (cur) {
      raws.push(cur);
      cur = null;
    }
  };

  for (const ln of body.slice(firstCb)) {
    const cb = CHECKBOX_RE.exec(ln);
    if (cb) {
      flush();
      cur = { checked: /[xX]/.test(cb[2]), lines: [...prefix, ln] };
      prefix = [];
    } else if (cur) {
      // 缩进子行 / 空行 → 归当前条目；非缩进新内容 → 收尾当前条目并作为下一条目前缀
      if (/^\s+/.test(ln) || ln.trim() === "") cur.lines.push(ln);
      else {
        flush();
        prefix.push(ln);
      }
    } else {
      prefix.push(ln);
    }
  }
  flush();

  const parsed: PendingEntry[] = raws.map((e) => {
    const titleLine = e.lines.find((l) => CHECKBOX_RE.test(l))!;
    const text = (CHECKBOX_RE.exec(titleLine)?.[3] || "").trim();
    let suggestion: string | undefined;
    let needsInput = false;
    let impact: string | undefined;
    let customHint: string | undefined;
    for (const l of e.lines) {
      const sm = /^\s*[-*]\s*建议[：:]\s*(.*)$/.exec(l);
      if (sm) { suggestion = sm[1].trim(); continue; }
      if (/^\s*[-*]\s*需输入[：:]/.test(l)) { needsInput = true; continue; }
      // 影响 / 可自定义：允许有无项目符号前缀（文档里可能写为纯文本行或子项）
      const im = /^\s*(?:[-*]\s*)?影响[：:]\s*(.*)$/.exec(l);
      if (im) { impact = im[1].trim(); continue; }
      const cm = /^\s*(?:[-*]\s*)?可自定义[：:]\s*(.*)$/.exec(l);
      if (cm) { customHint = cm[1].trim(); continue; }
    }
    return { checked: e.checked, text, lines: e.lines, suggestion, needsInput, impact, customHint };
  });

  const pending = parsed.filter((e) => !e.checked);
  const confirmed = parsed.filter((e) => e.checked);
  const groups: PendingGroup[] = [];
  if (pending.length) groups.push({ label: `仍待确认（${pending.length} 项）`, entries: pending });
  if (confirmed.length) groups.push({ label: `已确认（${confirmed.length} 项）`, entries: confirmed });
  return { preamble, groups };
}

/**
 * 纯字符串版（向后兼容）：将文档中所有「待确认事项」章节内的 checkbox 条目按状态分区，
 * 重新拼回 markdown 字符串。非待确认章节 / 无 checkbox 的待确认章节均原样保留。
 */
export function splitPendingSection(content: string): string {
  if (!content) return content;
  const lines = content.split("\n");
  const out: string[] = [];
  let i = 0;
  const n = lines.length;
  while (i < n) {
    const hm = pendingHeading(lines[i]);
    if (hm) {
      const level = hm[1].length;
      out.push(lines[i]); // 保留原标题（如 "## 六、待确认事项"）
      let j = i + 1;
      const body: string[] = [];
      while (j < n) {
        const mj = HEADING_RE.exec(lines[j]);
        if (mj && mj[1].length <= level) break; // 下一个同级 / 更高级标题 → 章节结束
        body.push(lines[j]);
        j++;
      }
      const data = regroupPending(body);
      const b: string[] = [...data.preamble];
      const pushGroup = (label: string, group: PendingEntry[]) => {
        if (!group.length) return;
        while (b.length && b[b.length - 1].trim() === "") b.pop();
        b.push("", `**${label}**`, "");
        for (const e of group) {
          b.push(...e.lines);
          if (b[b.length - 1].trim() !== "") b.push("");
        }
      };
      pushGroup("仍待确认", data.groups.find((g) => g.label.startsWith("仍待确认"))?.entries || []);
      pushGroup("已确认", data.groups.find((g) => g.label.startsWith("已确认"))?.entries || []);
      out.push(...b);
      i = j;
    } else {
      out.push(lines[i]);
      i++;
    }
  }
  return out.join("\n");
}

// MarkdownView 的片段：普通 markdown 文本，或已结构化的「待确认事项」章节。
export type ContentSegment = string | PendingSectionSegment;
export interface PendingSectionSegment {
  kind: "pending-section";
  mode: "pending" | "confirmed";  // 章节性质：待确认（仍待拍板）/ 已确认（已闭环可重新确认）
  heading: string;     // 原 heading 行（含 #），如 "## 六、待确认事项" / "## 七、已确认事项"
  preamble: string[];  // 首个 checkbox 之前的引导文字 / 编号子标题（无 checkbox 时为空）
  groups: PendingGroup[];
}

/**
 * 将文档切成片段：连续的普通 markdown 合并为字符串片段，「待确认事项」章节抽成结构化片段。
 * 供 MarkdownView 把待确认章节渲染为带「采纳」按钮的交互区，其余正文仍按原样 markdown 渲染。
 * 注：无 checkbox 的「待确认」章节（如表格清单 / 纯说明）不抽成交互区，保持原样渲染。
 */
export function segmentPending(content: string): ContentSegment[] {
  if (!content) return [content];
  const lines = content.split("\n");
  const segs: ContentSegment[] = [];
  let buf: string[] = [];
  const flushBuf = () => {
    if (buf.length) {
      segs.push(buf.join("\n"));
      buf = [];
    }
  };
  let i = 0;
  const n = lines.length;
  while (i < n) {
    const ph = pendingHeading(lines[i]);
    const ch = confirmedHeading(lines[i]);
    const hm = ph || ch;
    if (hm) {
      const mode: "pending" | "confirmed" = ph ? "pending" : "confirmed";
      const level = hm[1].length;
      flushBuf();
      let j = i + 1;
      const body: string[] = [];
      while (j < n) {
        const mj = HEADING_RE.exec(lines[j]);
        if (mj && mj[1].length <= level) break;
        body.push(lines[j]);
        j++;
      }
      const data = regroupPending(body);
      if (data.groups.length === 0) {
        // 无 checkbox（如表格清单 / 纯说明）：保持原样，作为普通 markdown 渲染，不抽成交互区。
        // 但**彻底空白的章节**（只剩标题 + 空行 / 分隔线）直接丢弃：历史产出里「待确认事项」
        // 的条目已被确认迁走（或后端 separate_confirmed 清理过），残留的空标题没有任何信息量，
        // 渲染出来只会让用户以为「还有一章待确认却什么都没有」。
        // 分隔线（--- / *** / ___）也算填充物——模型常把章节用横线隔开，它不是内容。
        const isFiller = (l: string) => !l.trim() || /^\s*(?:[-*_]\s*){3,}$/.test(l);
        if (!body.every(isFiller)) {
          buf.push(lines[i]);
          buf.push(...body);
        }
      } else {
        segs.push({ kind: "pending-section", mode, heading: lines[i], preamble: data.preamble, groups: data.groups });
      }
      i = j;
    } else {
      buf.push(lines[i]);
      i++;
    }
  }
  flushBuf();
  return segs;
}
