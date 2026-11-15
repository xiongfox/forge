// 需求卡片排序：前端 localStorage 排序覆盖（草稿态，无后端持久化）。
//
// 后端 requirements 表按 created_at 倒序返回；此模块在不改动后端存储模型的前提下，
// 让用户在侧栏拖拽得到的顺序持久化到浏览器，刷新 / 重开仍保持。
// 后续若需多端同步，可平滑升级为后端 display_order 字段 + 批量写接口，调用方无需变动。

const KEY = "forge:requirement-order:v1";

/** 读取已保存的顺序（需求 id 数组）；无 / 损坏则返回空数组。 */
export function loadOrder(): string[] {
  try {
    const raw = localStorage.getItem(KEY);
    if (!raw) return [];
    const arr = JSON.parse(raw);
    return Array.isArray(arr) ? arr.filter((x) => typeof x === "string") : [];
  } catch {
    return [];
  }
}

/** 持久化顺序。写入失败（隐私模式等）静默忽略。 */
export function saveOrder(ids: string[]): void {
  try {
    localStorage.setItem(KEY, JSON.stringify(ids));
  } catch {
    /* noop */
  }
}

/** 清除自定义顺序，恢复后端默认（created_at 倒序）。 */
export function clearOrder(): void {
  try {
    localStorage.removeItem(KEY);
  } catch {
    /* noop */
  }
}

export function hasCustomOrder(order: string[]): boolean {
  return order.length > 0;
}

/**
 * 把已知顺序应用到列表：
 * order 中命中的 id 优先按 order 排；未命中的（如新需求）按 created_at 倒序补在末尾。
 * 这样既保留用户拖拽结果，又不会丢失后端新增的需求。
 */
export function applyOrder<T extends { id: string; created_at?: string }>(
  items: T[],
  order: string[],
): T[] {
  if (order.length === 0) return items;
  const byId = new Map(items.map((it) => [it.id, it]));
  const known: T[] = [];
  for (const id of order) {
    const it = byId.get(id);
    if (it) {
      known.push(it);
      byId.delete(id);
    }
  }
  const rest = Array.from(byId.values()).sort((a, b) =>
    (b.created_at || "").localeCompare(a.created_at || ""),
  );
  return [...known, ...rest];
}

/**
 * 将 fromId 移动到 overId 所在位置（用于拖拽落点）。
 * 返回新的顺序数组（已剔除重复 fromId，并插入到 overId 之前）。
 */
export function moveId(order: string[], fromId: string, overId: string): string[] {
  if (fromId === overId) return order;
  const next = order.filter((x) => x !== fromId);
  const idx = next.indexOf(overId);
  if (idx === -1) next.push(fromId);
  else next.splice(idx, 0, fromId);
  return next;
}
