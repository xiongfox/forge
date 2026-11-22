/**
 * 需求占用（requirement_locks）的展示判据 —— **唯一来源**。
 *
 * 背景：同一把锁有两个能看见它的入口，必须收敛成一条提示，否则同一屏上会出现
 * 「点了运行弹一句 + 顶部一条」两处说同一件事（项目里已有同类事故，见
 * PipelineProblemCard 的口径注释）：
 *
 *   1. **显式冲突**：用户点了「运行 / 并行运行」，建任务或启动返回 409
 *      `{code: "requirement_locked", message, holder}`；
 *   2. **旁观发现**：轮询 `GET /api/agent/locks` 得知别人已经占着（用户没点任何按钮）。
 *
 * 三条硬约定：
 * - **文案只用后端给的**（`lock_message` 唯一实现）。前端不拼「某某在跑」这类句子，
 *   否则 409 文案与轮询文案必然漂移成两种说法。拿不到 message 就不展示（不编）。
 * - **自己占着不吵自己**：轮询发现持有者就是当前用户（另一个标签页 / 本机另一次运行）
 *   时不弹占用条——他知道自己刚点了运行，弹出来只是噪音。但**显式冲突**照弹：
 *   他确实点了运行却什么也没发生，必须解释原因。
 * - 只输出「要不要显示 + 显示什么」，不碰任何 React 状态，便于单测覆盖边界。
 */

import type { RequirementLock } from "./api";

/** 显式 409 携带的占用信息（结构见 api.ts 的 RequirementLockDetail）。 */
export interface LockBlock {
  message?: string | null;
  holder?: RequirementLock | null;
}

export interface LockView {
  /** 占用说明（后端原文，前端不改写、不截断拼接） */
  message: string;
  /** 持有者明细；缺字段时由组件逐项降级展示 */
  holder: RequirementLock | null;
  /** 持有者就是当前登录用户（另一个标签页 / 本机另一次运行） */
  mine: boolean;
  /** 是否由「点了运行被拒」触发（决定是否显示「重试」） */
  fromAttempt: boolean;
}

/**
 * 合并两个来源，得出「现在该不该显示占用条、显示什么」。
 *
 * 优先级：显式冲突 > 轮询结果。理由：显式冲突是用户刚做的事的直接后果，
 * 轮询结果最多晚 15s；反过来会让「点了运行没反应」多等一个轮询周期。
 */
export function lockView(opts: {
  block?: LockBlock | null;
  lock?: RequirementLock | null;
  meId?: string | null;
}): LockView | null {
  const { block, lock, meId } = opts;

  if (block) {
    // 显式冲突：一定显示。message 缺了就退回轮询那条的文案，两者都缺则不显示（不编句子）。
    const message = (block.message || "").trim() || (lock?.message || "").trim();
    if (!message) return null;
    return {
      message,
      holder: block.holder || lock || null,
      mine: isMine(block.holder || lock, meId),
      fromAttempt: true,
    };
  }

  if (lock) {
    const message = (lock.message || "").trim();
    if (!message) return null;      // 后端没给说明 → 不展示，绝不前端编一句
    if (isMine(lock, meId)) return null;   // 自己占着：不吵自己
    return { message, holder: lock, mine: false, fromAttempt: false };
  }

  return null;
}

function isMine(holder: RequirementLock | null | undefined, meId?: string | null): boolean {
  if (!holder || !meId) return false;
  return !!holder.holder_user && holder.holder_user === meId;
}
