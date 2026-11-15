/**
 * 模型方案配置区共享契约。
 *
 * 卡片上的 select 是「选择即写后端」（saveStageOverride → refreshStages），没有二段式
 * 保存。调用方必须能知道这次写入是否真的落库，才能在失败时把本地的供应商筛选态
 * 回滚，否则下拉会停在「显示 A、后端生效 B」的错位状态。
 */
/** true=已落库；false=写入失败需回滚本地态；void=未接后端（只读卡片 / 测试替身） */
export type PlanWriteResult = boolean | Promise<boolean> | void;

/**
 * 配置区所有 select 的统一外观。
 *
 * 原实现用 `h-6 bg-transparent font-semibold outline-none`：index.css 里
 * 「裸输入焦点兜底」只覆盖 input/textarea，不带 focus 变体的 select 会把原生焦点环
 * 一起抹掉，键盘用户完全看不出焦点在哪。这里改用实色容器 + focus-visible 实色环，
 * 颜色走 --info-* / --input / --select token，明暗主题都能读。
 */
export const PLAN_SELECT_CLASS =
  "h-7 max-w-[180px] truncate rounded-md border border-input bg-select px-2 text-[11px] " +
  "font-normal text-foreground outline-none " +
  "focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-1 focus-visible:outline-info " +
  "disabled:cursor-not-allowed disabled:opacity-50";
