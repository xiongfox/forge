/**
 * 骨架屏：替代「居中转圈」的首屏占位。
 *
 * 两个使用场景：
 * 1. `<AppSkeleton />` —— 会话校验 / 首次进入时，用真实布局的轮廓（顶栏 + 侧栏 + 主区）占位，
 *    避免白屏中央孤零零一个 spinner 造成的"页面还没加载"错觉。
 * 2. `<StageSkeleton />` —— 切需求 / 切代码库时的阶段产出加载，保持主区结构不跳动。
 *
 * 延迟淡入：`skeletonIn` 带 120ms 延迟 + `both` 填充，本地接口毫秒级返回时骨架还没显现就已被
 * 真实内容替换，不会出现"闪一下骨架"的抖动。
 */
import { Loader2 } from "lucide-react";
import { cn } from "../lib/utils";

function Bar({ className = "" }: { className?: string }) {
  return <div className={cn("rounded bg-muted animate-pulse", className)} />;
}

/** 主区阶段产出骨架（切需求 / 切系统作用域时用） */
export function StageSkeleton() {
  return (
    <div className="space-y-4" aria-busy="true" aria-label="正在加载阶段产出">
      <div className="flex items-center gap-2 rounded-xl border border-border bg-card px-3 py-2 shadow-sm">
        <Bar className="h-8 w-20" />
        <Bar className="h-3 w-16" />
        <Bar className="h-3 w-24" />
        <Bar className="ml-auto h-8 w-24" />
      </div>
      <div className="rounded-xl border border-border bg-card p-5 shadow-sm">
        <div className="flex items-center gap-2">
          <Bar className="h-4 w-24" />
          <Bar className="h-4 w-14" />
        </div>
        <div className="mt-4 space-y-2.5">
          {[92, 78, 85, 64, 88, 71, 52].map((_, i) => (
            <Bar key={i} className="h-2.5" />
          ))}
        </div>
        <div className="mt-5 flex gap-2">
          <Bar className="h-8 w-24" />
          <Bar className="h-8 w-20" />
        </div>
      </div>
    </div>
  );
}

/**
 * 右侧「流程进度」骨架（切需求 / 切系统时用）。
 *
 * 为什么要它：切换需求时 `setStages([])` 会清空阶段总览，右侧 step 面板原本的渲染条件是
 * `stages.length > 0` —— 于是这一栏在加载期间整块消失，主区先被撑宽、数据回来又被挤回去，
 * 一次切换要重排两次（点击卡片"卡一下 + 抖两下"）。骨架把 212px 栏位与三段结构占住，
 * 加载态与完成态同宽同形，用户只感到"进度正在来"。
 */
export function StageStepperSkeleton() {
  return (
    <aside
      className="w-[212px] shrink-0 border-l border-border bg-card/50 flex flex-col animate-[skeletonIn_.18s_ease_.12s_both]"
      aria-busy="true"
      aria-label="正在加载流程进度"
    >
      <div className="px-3 py-2 border-b border-border shrink-0">
        {/* 头部保留真实标题 + 转圈：纯灰块看不出"这里在加载进度"，用户会以为右侧坏了 */}
        <div className="flex items-center gap-1.5">
          <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin text-brand" />
          <h3 className="text-[12px] font-bold truncate text-foreground">流程进度</h3>
          <span className="ml-auto text-[11px] text-muted-foreground shrink-0">加载中</span>
        </div>
        <Bar className="mt-2 h-1 w-full rounded-full" />
      </div>
      <div className="flex-1 space-y-3 p-2.5">
        {[0, 1, 2, 3, 4].map((i) => (
          <div key={i} className="flex items-start gap-2">
            <Bar className="h-6 w-6 shrink-0 rounded-full" />
            <div className="min-w-0 flex-1 space-y-1">
              <Bar className={cn("h-2.5", i % 2 ? "w-[62%]" : "w-[78%]")} />
              <Bar className="h-2 w-[46%]" />
            </div>
          </div>
        ))}
      </div>
    </aside>
  );
}

/** 整页骨架：顶栏 + 需求侧栏 + 主区，与登录后的实际三栏布局同构 */
export function AppSkeleton() {
  return (
    <div
      className="flex h-screen flex-col bg-background animate-[skeletonIn_.18s_ease_.12s_both]"
      aria-busy="true"
      aria-label="正在加载工作台"
    >
      {/* 顶栏 */}
      <div className="flex shrink-0 items-center gap-3 border-b border-border bg-card px-4 py-2.5">
        <div className="h-8 w-8 shrink-0 rounded-lg bg-muted animate-pulse" />
        <div className="space-y-1.5">
          <Bar className="h-3.5 w-40" />
          <Bar className="h-2.5 w-56" />
        </div>
        <div className="ml-auto flex items-center gap-2">
          <Bar className="h-8 w-28" />
          <Bar className="h-8 w-20" />
          <Bar className="h-8 w-8 rounded-full" />
        </div>
      </div>

      <div className="flex min-h-0 flex-1">
        {/* 需求侧栏 */}
        <div className="flex w-[300px] shrink-0 flex-col border-r border-border bg-card">
          <div className="flex items-center justify-between border-b border-border px-3 py-3">
            <Bar className="h-4 w-12" />
            <Bar className="h-8 w-8" />
          </div>
          <div className="space-y-2 border-b border-border px-3 py-2.5">
            <Bar className="h-8 w-full" />
            <div className="flex gap-1.5">
              {[0, 1, 2, 3].map((i) => (
                <Bar key={i} className="h-6 w-11 rounded-full" />
              ))}
            </div>
          </div>
          <div className="space-y-2 px-2 py-2">
            {[0, 1, 2, 3].map((i) => (
              <div key={i} className="space-y-2 rounded-xl border border-border p-3">
                <Bar className="h-3 w-3/4" />
                <Bar className="h-2.5 w-1/2" />
                <div className="flex items-center justify-between">
                  <Bar className="h-2 w-12" />
                  <Bar className="h-4 w-14 rounded-full" />
                </div>
              </div>
            ))}
          </div>
        </div>

        {/* 主区 */}
        <main className="min-w-0 flex-1 space-y-4 overflow-hidden p-4">
          <StageSkeleton />
        </main>

        {/* 右侧流程节点：宽度必须与真实右栏一致（212px），否则骨架态比真实态宽 68px，
            数据一回来整栏会向左跳一下。 */}
        <div className="hidden w-[212px] shrink-0 border-l border-border bg-card p-4 lg:block">
          <Bar className="mb-3 h-3 w-20" />
          <div className="space-y-3">
            {[0, 1, 2, 3, 4].map((i) => (
              <div key={i} className="flex items-center gap-2">
                <Bar className="h-6 w-6 rounded-full" />
                <Bar className="h-2.5 w-full" />
              </div>
            ))}
          </div>
        </div>
      </div>
    </div>
  );
}
