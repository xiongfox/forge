import type { InteractionLedger } from "./api";

/**
 * 主看板系统条上「跨系统契约」入口胶囊的可见性判据。
 *
 * 三个条件缺一不可：
 * 1. 后端返回了台账数据；
 * 2. 全局台账开关打开（sdlc.yaml → interaction_ledger.enabled）；
 * 3. 至少有一个**生效阶段**实际消费台账（ledger_mode != off）——用户 2026-11-17 选定
 *    口径：只有把全部阶段都设成「不涉及」时入口才隐藏，单个阶段 off 不隐藏。
 *
 * 绑定代码库数量由调用方另行判断（<2 不显示，规格「单库零感知」）。
 *
 * 兼容：旧后端未下发 active_stages 字段时退回 enabled 判定（保持升级前行为，
 * 不因后端新旧不一致而凭空隐藏入口）。
 */
export function ledgerEntryVisible(ledger: InteractionLedger | null): boolean {
  if (!ledger || !ledger.enabled) return false;
  if (typeof ledger.active_stages !== "number") return true;
  return ledger.active_stages > 0;
}
