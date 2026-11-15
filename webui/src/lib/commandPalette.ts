/**
 * 命令面板（Cmd/Ctrl+K）的检索纯函数。
 *
 * 单独成模块的理由：面板里真正容易出错的不是 UI，而是「排序是否稳定、分组是否被搜索打散」。
 * 抽成纯函数后可以脱开 React 测（见 commandPalette.test.ts），组件只负责渲染与键盘导航。
 */

/** 参与检索的最小字段集：标题 + 分组 + 可选的别名（中英混排、缩写、拼音式关键词） */
export interface CommandLike {
  id: string;
  title: string;
  group?: string;
  keywords?: string;
}

/**
 * 单条匹配得分（0 = 不匹配）。
 * 分档而不是打分：用户输入「需求」时，标题就叫「需求」的必须排第一，
 * 其次是「新建需求」这种前缀命中，再之后才是别名/分组命中，避免最近使用之类的权重搅乱直觉。
 */
export function commandScore(item: CommandLike, query: string): number {
  const q = query.trim().toLowerCase();
  if (!q) return 1;
  const title = item.title.toLowerCase();
  if (title === q) return 100;
  if (title.startsWith(q)) return 80;
  if (title.includes(q)) return 60;
  if ((item.keywords ?? "").toLowerCase().includes(q)) return 40;
  // 分组名也参与匹配：输入「操作」/「需求」可整组列出
  if ((item.group ?? "").toLowerCase().includes(q)) return 20;
  return 0;
}

export interface CommandGroup<T> {
  group: string;
  items: T[];
}

/**
 * 过滤 + 分组 + 组内排序。
 *
 * - 空查询：保持传入顺序（调用方已把「操作」排在「需求」之前），组间顺序即原顺序。
 * - 有查询：按**组内最佳得分**决定组间顺序，组内按得分降序；同分保持原顺序（Array#sort 稳定）。
 *   这样搜索不会把同一组拆成多段，列表不会在输入时上下跳动。
 */
export function filterGrouped<T extends CommandLike>(items: T[], query: string): CommandGroup<T>[] {
  const q = query.trim();
  const scored = items
    .map((item, idx) => ({ item, idx, score: commandScore(item, q) }))
    .filter((x) => x.score > 0);
  if (scored.length === 0) return [];
  if (!q) {
    // 空查询：按原始顺序聚合相邻同组项（不做重排，避免首屏顺序随数据抖动）
    const out: CommandGroup<T>[] = [];
    for (const { item } of scored) {
      const g = item.group ?? "";
      const last = out[out.length - 1];
      if (last && last.group === g) last.items.push(item);
      else out.push({ group: g, items: [item] });
    }
    return out;
  }

  const byGroup = new Map<string, { item: T; idx: number; score: number }[]>();
  for (const s of scored) {
    const g = s.item.group ?? "";
    const arr = byGroup.get(g);
    if (arr) arr.push(s);
    else byGroup.set(g, [s]);
  }
  return [...byGroup.entries()]
    .map(([group, arr]) => {
      const sorted = [...arr].sort((a, b) => b.score - a.score || a.idx - b.idx);
      return { group, items: sorted.map((s) => s.item), best: sorted[0].score, firstIdx: sorted[0].idx };
    })
    // 组间：先看该组能否整组精准命中（best），再看该组在原始列表中的位置（保持「操作」靠前）
    .sort((a, b) => b.best - a.best || a.firstIdx - b.firstIdx)
    .map(({ group, items: gItems }) => ({ group, items: gItems }));
}

/** 分组拉平为线性列表：键盘上下键在跨组时也要连续移动 */
export function flattenGroups<T>(groups: CommandGroup<T>[]): T[] {
  return groups.flatMap((g) => g.items);
}

/** 环形移动选中项：到底部回到顶部，空列表保持 0 */
export function stepIndex(current: number, delta: number, length: number): number {
  if (length <= 0) return 0;
  return ((current + delta) % length + length) % length;
}
