import { ChevronDown } from "lucide-react";

/**
 * 系统名「可选择 + 可手动输入」组合控件（跨系统交互契约台账的调用方 / 被调方）。
 *
 * 背景：原实现是原生 <select>，候选项只有「已绑定代码库 + 该条目 source/peer」。
 * 但跨系统契约里经常出现**外部系统**（三方渠道、终端、外部 MQ 等），它们不在绑定列表里，
 * 既选不中，也会让「修订」时预填的既有 e.caller / e.callee 因为不匹配任何 option 而显示空白。
 *
 * 这里用 input + datalist：保留下拉候选（可选择），同时允许输入任意系统名（可手输）。
 * 输入值不在候选内时给出明确提示——后端会把未绑定系统名解析为确定性 ext 伪节点，
 * 方向可正常保存，但该条目按「悬空」处理（不投影、不拦门禁），避免用户误以为已闭环。
 *
 * 零新依赖、无下拉开合状态，受控值由调用方持有。
 */
export function SystemCombobox({
  label,
  value,
  onChange,
  options,
  listId,
  placeholder,
}: {
  label: string;
  value: string;
  onChange: (v: string) => void;
  /** 下拉候选（已绑定系统名 + 条目来源/对端） */
  options: string[];
  /** datalist 的 DOM id：同页多个实例必须各不相同 */
  listId: string;
  placeholder?: string;
}) {
  const trimmed = value.trim();
  const isExternal = !!trimmed && !options.some((o) => o.trim() === trimmed);
  return (
    <label className="block space-y-1">
      <span className="text-[11.5px] font-semibold text-amber-900">{label}</span>
      <span className="relative block">
        <input
          list={listId}
          value={value}
          onChange={(ev) => onChange(ev.target.value)}
          placeholder={placeholder ?? "选择或手动输入系统名"}
          className="w-full rounded-md border border-border bg-card px-2 py-1.5 pr-7 text-[12px] outline-none focus:border-brand"
        />
        {/* 装饰性下拉箭头：pointer-events-none 让点击穿透到 input 以唤起 datalist 候选 */}
        <ChevronDown className="pointer-events-none absolute right-2 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-muted-foreground" />
        <datalist id={listId}>
          {options.map((n) => (
            <option key={n} value={n} />
          ))}
        </datalist>
      </span>
      <span
        className={`block text-[10.5px] ${isExternal ? "text-amber-700" : "text-muted-foreground"}`}
      >
        {isExternal
          ? "列表外名称按外部系统记录：方向可保存，但不参与门禁"
          : "可从列表选择，也可直接输入新系统名"}
      </span>
    </label>
  );
}
