// 待确认项的「本地即时勾选」实现。
//
// 为什么在前端也做一遍：用户在看板内联确认某条待确认事项时，若等后端往返再重刷整篇文档，
// 卡片会闪一下并丢失滚动位置。这里先在本地草稿上完成与后端 `confirm_pending_item`
// **完全同口径**的改写，立即可见；随后再用响应里的 `confirmed_content` 做一次权威校正。
//
// 口径（与后端 confirm_pending_item 逐条对齐）：
// - 常规确认（`- [ ]`）：**整块迁入「## 已确认事项」章节**（不存在则新建于文末），
//   而不是原地把 `[ ]` 改成 `[x]` 留在「待确认事项」里——否则页面会出现
//   「待确认事项 → 已确认（1 项）」这种标题与内容自相矛盾的渲染（真实缺陷）。
// - 重新确认（`- [x]`）：已在已确认章节，原地归一块内子行（幂等保 `[x]`）。
// - 决策值 = 用户输入 > 既有决策意见 > 确认 > 建议；旧的「建议 / 确认」子行收敛成一行
//   `  - 决策意见：<值>`；其余子行（影响 / 需输入 / 缩进正文）原样保留。
// - 同一事项可能在多个子阶段重复出现，全部匹配行都处理。
// - 从后往前遍历，避免 splice 改变已计算的下标。

const MAIN = /^\s*[-*]\s*\[[ xX]\]\s+(.*)$/;
const HEADING = /^(#{1,6})\s+(.*\S)\s*$/;
// 与 pendingDisplay / 后端 stage_constants 保持一致：待确认与已确认标题首字互斥，不会交叉命中。
const PENDING_HEADING = /待确认事项|待确认清单|待确认项|待确认/;
const CONFIRMED_HEADING = /已确认事项|确认结论|已确认清单|已确认项|已确认/;
const DECISION_SUB = /^\s*[-*]\s*决策意见[：:]\s*(.*)$/;
const CONFIRM_SUB = /^\s*[-*]\s*确认[：:]\s*(.*)$/;
const SUGGEST_SUB = /^\s*[-*]\s*建议[：:]\s*(.*)$/;
// 承载「结论」的子行：迁移进已确认区后统一由「决策意见」一行表达，不再重复。
const CONCLUSION_SUB = /^\s*[-*]\s*(建议|确认|决策意见)[：:]/;
// 未缩进但语义上仍属于本条目块的子行（后端 _collect_item_block 同一判定）。
const ORPHAN_SUB = /^\s*[-*]\s*(建议|影响|需输入|确认|决策意见)[：:]/;

/** 收集 `idx` 处主项（`- [ ]` / `- [x]`）的完整条目块：主项行 + 后续子行。
 *  返回 [blockLines, end)；遇到空行 / 标题 / 下一条主项即结束。 */
function collectBlock(lines: string[], idx: number): [string[], number] {
  const block: string[] = [lines[idx]];
  let j = idx + 1;
  while (j < lines.length) {
    const ln = lines[j];
    if (!ln.trim() || HEADING.test(ln)) break;
    if (/^\s+/.test(ln) || ORPHAN_SUB.test(ln)) {
      block.push(ln);
      j++;
      continue;
    }
    break;
  }
  return [block, j];
}

function pickSub(block: string[], re: RegExp): string {
  for (const ln of block.slice(1)) {
    const m = re.exec(ln);
    if (m) return m[1].trim();
  }
  return "";
}

/** 待确认块 → 已确认块：勾选形状不变（调用方已归一），结论行收敛为唯一「决策意见」。 */
function toConfirmedBlock(block: string[], decisionInput: string): string[] {
  const decision = (decisionInput || "").trim()
    || pickSub(block, DECISION_SUB)
    || pickSub(block, CONFIRM_SUB)
    || pickSub(block, SUGGEST_SUB);
  const out: string[] = [block[0]];
  if (decision) {
    // 用户输入可能来自 textarea（含换行），压成单行以免破坏 Markdown 列表结构
    out.push("  - 决策意见：" + decision.replace(/\s*\n+\s*/g, " ").trim());
  }
  for (const ln of block.slice(1)) {
    if (CONCLUSION_SUB.test(ln)) continue; // 已由「决策意见」统一承载
    out.push(ln);
  }
  return out;
}

/** 把若干条目块追加到文档的「## 已确认事项」章节（不存在则新建于文末）。 */
function appendConfirmed(lines: string[], blocks: string[][]): void {
  if (!blocks.length) return;
  let hi = -1;
  let level = 0;
  for (let i = 0; i < lines.length; i++) {
    const m = HEADING.exec(lines[i]);
    if (m && CONFIRMED_HEADING.test(m[2])) {
      hi = i;
      level = m[1].length;
      break;
    }
  }
  if (hi === -1) {
    while (lines.length && !lines[lines.length - 1].trim()) lines.pop();
    lines.push("", "## 已确认事项");
    for (const b of blocks) {
      lines.push(...b, "");
    }
    while (lines.length && !lines[lines.length - 1].trim()) lines.pop();
    return;
  }
  // 章节末尾：下一个同级 / 更高级标题之前；先剔掉尾随空行，再整体插入
  let end = lines.length;
  for (let i = hi + 1; i < lines.length; i++) {
    const m = HEADING.exec(lines[i]);
    if (m && m[1].length <= level) {
      end = i;
      break;
    }
  }
  while (end > hi + 1 && !lines[end - 1].trim()) end--;
  const ins: string[] = [];
  for (const b of blocks) ins.push("", ...b);
  lines.splice(end, 0, ...ins);
}

/** 删除指定区块后，若「## 待确认事项」章节只剩标题 / 空行，整段清掉。
 *  与后端 separate_confirmed 的「空壳章节删除」同一效果，避免页面只剩一个空标题。
 *  章节内仍有表格（台账）或仍有未确认项时保留。 */
function dropEmptiedPendingSection(lines: string[]): void {
  let i = 0;
  while (i < lines.length) {
    const hm = HEADING.exec(lines[i]);
    if (!hm || !PENDING_HEADING.test(hm[2])) {
      i++;
      continue;
    }
    const level = hm[1].length;
    let end = lines.length;
    for (let j = i + 1; j < lines.length; j++) {
      const m = HEADING.exec(lines[j]);
      if (m && m[1].length <= level) {
        end = j;
        break;
      }
    }
    const body = lines.slice(i + 1, end);
    const hasItem = body.some((ln) => MAIN.test(ln) || /^\s*\|/.test(ln));
    if (!hasItem && body.every((ln) => !ln.trim())) {
      lines.splice(i, end - i);
      continue; // 删除后同一下标即下一段内容
    }
    i = end;
  }
}

export function markPendingConfirmed(content: string, text: string, input?: string): string {
  const lines = content.split("\n");
  const hits: { idx: number; checked: boolean }[] = [];
  for (let i = 0; i < lines.length; i++) {
    const m = MAIN.exec(lines[i]);
    if (m && m[1].trim() === text.trim()) {
      hits.push({ idx: i, checked: /\[[xX]\]/.test(lines[i]) });
    }
  }
  if (hits.length === 0) return content; // 极端情况：未找到，原样返回

  const val = (input || "").trim();
  const moved: string[][] = [];
  for (const h of [...hits].reverse()) {
    const [block, end] = collectBlock(lines, h.idx);
    // 勾选框归一为 [x]（常规确认改 [ ]→[x]；重新确认已是 [x]，幂等）
    block[0] = block[0].replace(/\[\s\]/, "[x]");
    const confirmed = toConfirmedBlock(block, val);
    if (h.checked) {
      // 重新确认：已在「已确认事项」中 → 原地归一块内子行
      lines.splice(h.idx, end - h.idx, ...confirmed);
    } else {
      // 常规确认：从「待确认事项」整块摘除，稍后统一迁入「已确认事项」
      lines.splice(h.idx, end - h.idx);
      moved.unshift(confirmed); // reverse 遍历，unshift 还原文档顺序
    }
  }
  if (moved.length) {
    appendConfirmed(lines, moved);
    dropEmptiedPendingSection(lines);
  }
  return lines.join("\n");
}
