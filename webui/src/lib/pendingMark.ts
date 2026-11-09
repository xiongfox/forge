// 待确认项的「本地即时勾选」实现。
//
// 为什么在前端也做一遍：用户在看板内联确认某条待确认事项时，若等后端往返再重刷整篇文档，
// 卡片会闪一下并丢失滚动位置。这里先在本地草稿上完成「勾选 + 建议→决策意见」改写，
// 立即可见；随后后端 `confirm_pending_item` 以同一口径落库，两边结果一致。
//
// 口径（与后端 confirm_pending_item 一致）：
// - 决策值 = 用户输入；未填写则沿用原有「决策意见 / 确认 / 建议」中的首个非空值；
// - 旧的「建议 / 确认 / 决策意见」子行统一收敛成一行 `  - 决策意见：<值>`；
// - 同一事项可能在多个子阶段重复出现，全部匹配行都处理；
// - 从后往前遍历，避免 splice 改变已计算的下标。

const MAIN = /^\s*[-*]\s*\[[ xX]\]\s+(.*)$/;
const SUB = /^\s*[-*]\s*(建议|确认|决策意见)[：:]\s*(.*)$/;

export function markPendingConfirmed(content: string, text: string, input?: string): string {
  const lines = content.split("\n");
  const idxs: number[] = [];
  for (let i = 0; i < lines.length; i++) {
    const m = MAIN.exec(lines[i]);
    if (m && m[1].trim() === text.trim()) idxs.push(i);
  }
  if (idxs.length === 0) return content; // 极端情况：未找到，原样返回
  const val = (input || "").trim();
  for (let k = idxs.length - 1; k >= 0; k--) {
    const idx = idxs[k];
    // 勾选框归一为 [x]（常规确认改 [ ]→[x]；重新确认已是 [x]，幂等）
    lines[idx] = lines[idx].replace(/\[\s\]/, "[x]");
    // 本条目的子行区间 [idx+1, end)
    let end = idx + 1;
    while (end < lines.length) {
      const ln = lines[end];
      if (!ln.trim() || /^\s*#{1,6}\s+/.test(ln) || MAIN.test(ln)) break;
      if (!/^\s+/.test(ln) && !/^\s*[-*]\s*(建议|影响|需输入|确认|决策意见)[：:]/.test(ln)) break;
      end++;
    }
    const pick = (re: RegExp): string => {
      for (let j = idx + 1; j < end; j++) {
        const m = re.exec(lines[j]);
        if (m) return m[1].trim();
      }
      return "";
    };
    const decision = val
      || pick(/^\s*[-*]\s*决策意见[：:]\s*(.*)$/)
      || pick(/^\s*[-*]\s*确认[：:]\s*(.*)$/)
      || pick(/^\s*[-*]\s*建议[：:]\s*(.*)$/);
    const kept: string[] = [];
    for (let j = idx + 1; j < end; j++) {
      if (SUB.test(lines[j])) continue; // 由「决策意见」统一承载
      kept.push(lines[j]);
    }
    lines.splice(idx + 1, end - idx - 1, ...(decision ? ["  - 决策意见：" + decision, ...kept] : kept));
  }
  return lines.join("\n");
}
