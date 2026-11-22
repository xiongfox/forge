/**
 * 需求级分桶（首页概览 / 侧栏筛选 / 顶栏摘要共用同一判据源）。
 *
 * 背景：同一件事此前有三份判定，且口径不一致——
 *   ① 顶栏摘要  inProgressCount = deriveRequirementExec ∈ {doing, error}
 *   ② 侧栏筛选  doing = started && confirmed < total（不含 stale / 已驳回）
 *   ③ 首页概览  doing = confirmed > 0 || in_progress（不含 stale / 已驳回）
 * 结果：顶栏说「2 个进行中」，首页概览说「0 个进行中」，侧栏筛选说「1 个进行中」，
 * 同一屏三个数字互相打架（违反硬约束 3「单一判据源」）。
 *
 * 现在统一到 lib/stageState.ts 的 deriveRequirementExec：
 *   todo   未开始（无任何阶段产出）
 *   doing  进行中（已有产出且未收口）
 *   done   已完成（total > 0 且全部已确认）
 *   error  异常（需重跑 / 已驳回）——卡片上是红点，属于「未收口」，归入 doing 桶
 *
 * 分桶口径与顶栏完全一致：doing + error = 未收口 = 进行中。
 * 「未收口」是 UI 概念，代码里仍叫 doing，注释标明即可。
 *
 * 约束：本模块只做只读聚合，不改写 summary、不改写任何阶段状态。
 */

import { deriveRequirementExec, type RequirementExec } from "./stageState";
import type { RequirementSummary } from "./api";

export interface RequirementBuckets {
  /** 需求总数 */
  total: number;
  /** 未开始 */
  todo: number;
  /** 进行中（含异常：需重跑 / 已驳回都属于未收口） */
  doing: number;
  /** 已完成 */
  done: number;
  /** 异常子集（需重跑 / 已驳回），已计入 doing */
  error: number;
}

/** 单个需求的分桶：直接取需求级唯一判据源 */
export function bucketOf(s: RequirementSummary): RequirementExec {
  return deriveRequirementExec(s).key;
}

/**
 * 批量分桶。summaries 来自后端 summary，实时反映当前状态；
 * 页面任何一处要显示「进行中多少个」都必须走这里，不得自行组合 confirmed/total。
 */
export function summarizeRequirements(summaries: RequirementSummary[]): RequirementBuckets {
  const b: RequirementBuckets = { total: summaries.length, todo: 0, doing: 0, done: 0, error: 0 };
  for (const s of summaries) {
    switch (bucketOf(s)) {
      case "done": b.done++; break;
      case "todo": b.todo++; break;
      case "error": b.error++; b.doing++; break;
      default: b.doing++; break;
    }
  }
  return b;
}
