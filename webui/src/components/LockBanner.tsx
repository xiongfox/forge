import { Lock, X, Play } from "lucide-react";
import { Button } from "./ui";
import { cn } from "../lib/utils";
import type { LockView } from "../lib/lockView";

/**
 * 需求占用提示条：说明「现在谁占着这个需求、在哪台机器上、什么时候开始的」。
 *
 * 为什么它必须存在，而不是只弹一个 toast：
 * 占用是**别人的执行**造成的，用户自己没有任何操作痕迹。只弹 3 秒 toast 的话，
 * 用户回头看见「运行」按钮亮着、点下去又被拒，会认为按钮坏了——这是他无从自救的
 * 死胡同（项目里同类事故的根因，见 lib/runStatus.ts 的开头注释）。
 *
 * 样式沿用工作台的**虚线提示语言**（PipelineProblemCard / DocMetaBar 空态同源），
 * 不另造红色告警块；同时用「图标 + 文字」双编码，不靠颜色单独传达状态。
 *
 * 文案口径：`message` 一律来自后端（`lock_message` 唯一实现），组件不拼句子。
 */
export function LockBanner({
  view, onRetry, onDismiss, onForceRelease, canForceRelease, releasing, stageName, className,
}: {
  view: LockView;
  /** 重试当前阶段运行（仅「点了运行被拒」时给，旁观发现时没东西可重试） */
  onRetry?: () => void;
  onDismiss?: () => void;
  /** 管理员强制释放（节点失联时唯一出路）；非 admin 不传 = 不显示 */
  onForceRelease?: () => void;
  canForceRelease?: boolean;
  releasing?: boolean;
  /** 当前阶段名：用于区分「是这一次运行被拒」而不是整个需求不可用 */
  stageName?: string | null;
  className?: string;
}) {
  const holder = view.holder;
  const node = holder?.holder_node || null;
  const mine = view.mine;

  return (
    <div
      role="status"
      data-testid="lock-banner"
      className={cn(
        "flex flex-wrap items-start gap-2 rounded-lg border border-dashed border-warn-line bg-warn-soft px-3 py-2",
        className,
      )}
    >
      <Lock className="mt-0.5 h-4 w-4 shrink-0 text-warn-text" aria-hidden />
      <div className="min-w-0 flex-1 space-y-0.5">
        <p className="text-[12px] font-medium text-foreground">
          需求被占用{mine ? "（你自己在另一处运行）" : ""}
          {stageName && view.fromAttempt ? `，本次「${stageName}」未能启动` : ""}
        </p>
        <p className="text-[12px] leading-5 text-muted-foreground break-words">{view.message}</p>
        {node && !mine && (
          <p className="text-[11px] text-muted-foreground">执行节点：{node}</p>
        )}
      </div>
      <div className="ml-auto flex shrink-0 items-center gap-1.5">
        {view.fromAttempt && onRetry && (
          <Button size="xs" variant="outline" onClick={onRetry}>
            <Play className="h-3 w-3" />重试
          </Button>
        )}
        {canForceRelease && onForceRelease && (
          <Button
            size="xs"
            variant="outline"
            loading={releasing}
            onClick={onForceRelease}
            title="仅当确认对方执行已失联时使用：会解开别人正在跑的任务，并留下审计记录"
          >
            强制释放
          </Button>
        )}
        {onDismiss && (
          <Button
            size="xs"
            variant="ghost"
            aria-label="知道了"
            title="知道了（占用仍在，下次交互会再次提示）"
            onClick={onDismiss}
          >
            <X className="h-3 w-3" />
          </Button>
        )}
      </div>
    </div>
  );
}
