import { useState } from "react";
import { Check, Lightbulb, PenLine, RotateCcw } from "lucide-react";
import { Button } from "./ui";
import { renderRich } from "../lib/richText";

export interface PendingItemLike {
  text: string;
  suggestion?: string;
  impact?: string;
  // 「需输入」类事项：模型无法替用户决策，需用户提供具体资料（如标准字典对照）
  needs_input?: boolean;
  input_hint?: string;
  // 用户此前已填入的确认内容（旧字段，仅历史文档 / 评审范围项会用）
  confirmation?: string;
  // 已确认项的最终结论：用户在确认时填写的意见；未填写则等于该项的「建议」原文
  // （后端确认动作会把「建议」改写为「决策意见」写入文档，已确认区不再展示建议）
  decision?: string;
  // 可自定义提示（非必填）：建议值可一键采纳，也可填自定义值覆盖（如评审范围的时间窗 / 关键字）
  custom_hint?: string;
  // 模型在文档里已写成「已确认」（预勾选 `- [x]` 或写进已确认事项章节），但无人工确认痕。
  // 门禁只认人工确认（红线「自述不是证据」），此类条目仍须人工复核后才算闭环。
  checked?: boolean;
  // 条目来源章节：pending=待确认事项章节；confirmed=已确认事项章节（无人工痕的自述项）
  source_section?: string;
  // 来源绑定（pending_scope=requirement 的需求级聚合才有）：条目产自其它代码库绑定，
  // 确认动作须路由到该绑定（后端确认按 (需求, 阶段, 绑定) 定位草稿）。
  codebase_id?: string;
  codebase_name?: string;
}

// 待确认 / 已确认事项单条卡片。
// - 普通事项：输入框可选——用户可填写自己的决策意见 / 补充说明，留空则仅勾选确认；
// - 「需输入」类事项（needs_input）：输入框必填（如标准字典对照、字段映射），填写后才能确认。
// - confirmed=true（已确认项重新确认）：展示绿色「已确认」样式与用户此前的确认内容，
//   按钮变为「重新确认」；用户可选填新意见覆盖，留空则原确认意见保持不变。
export function PendingItemCard({
  item, onConfirm, disabled, confirmed,
}: {
  item: PendingItemLike;
  onConfirm: (text: string, input?: string) => void;
  disabled?: boolean;
  confirmed?: boolean;   // 已确认项（重新确认场景）
}) {
  const [input, setInput] = useState("");
  const trimmed = input.trim();
  const required = !!item.needs_input && !confirmed; // 已确认项不再强制必填（可保持原确认）
  const canConfirm = !disabled && (!required || !!trimmed);
  // 已确认项的结论行：决策意见优先，历史数据回退「确认 / 建议」（后端已按同一口径归一）
  const decision = (item.decision || item.confirmation || item.suggestion || "").trim();
  return (
    <div className={
      confirmed
        ? "rounded-md border border-emerald-300 bg-emerald-50/60 p-2.5"
        : "rounded-md border border-amber-200 bg-card/70 p-2.5"
    }>
      <div className="flex items-start gap-2">
        <span className={
          confirmed
            ? "mt-1.5 h-1.5 w-1.5 shrink-0 rounded-full bg-emerald-500"
            : "mt-1.5 h-1.5 w-1.5 shrink-0 rounded-full bg-amber-500"
        } />
        <div className="min-w-0 flex-1">
          <div className="text-[13px] leading-6 text-foreground">{renderRich(item.text)}</div>
          {confirmed && (
            <span className="mt-0.5 inline-flex items-center rounded px-1.5 py-0.5 text-[11px] font-semibold text-emerald-700 bg-emerald-100">
              已确认
            </span>
          )}
          {/* 模型自述已确认但无人工确认痕：提示为什么已勾选的条目仍需要确认 */}
          {!confirmed && item.checked && (
            <span
              className="mt-0.5 inline-flex items-center rounded px-1.5 py-0.5 text-[11px] font-semibold text-amber-700 bg-amber-100"
              title="该条目由模型在产出中标记为已确认，但没有人工确认记录。按「自述不是证据」原则，须人工复核确认后才算闭环。"
            >
              模型自述已确认 · 需人工复核
            </span>
          )}
          {/* 需求级聚合：条目来自其它代码库绑定。该阶段待确认决策按需求级归属，
              换绑定绕不过门禁；确认会写回来源绑定的产出文档。 */}
          {!confirmed && item.codebase_id && (
            <span
              className="mt-0.5 inline-flex items-center rounded px-1.5 py-0.5 text-[11px] font-semibold text-sky-700 bg-sky-100"
              title="该条目产自其它代码库绑定的同阶段产出。该阶段待确认决策按需求级归属：未确认前所有绑定都不能运行本阶段，在此确认即可闭环（会写回来源绑定的产出）。"
            >
              来自绑定{item.codebase_name ? `：${item.codebase_name}` : ""}
            </span>
          )}
          {/* 建议只在「待确认」时展示；已确认项展示的是最终结论（决策意见） */}
          {!confirmed && item.suggestion && (() => {
            // 提取局部变量：TS 对属性窄化不跨闭包保持
            const suggestion = item.suggestion;
            return (
            <div className="mt-1 flex items-start gap-1.5 text-[12px] leading-5 text-muted-foreground">
              <Lightbulb className="h-3.5 w-3.5 shrink-0 mt-0.5 text-amber-500" />
              <span className="flex-1 min-w-0"><span className="font-semibold text-amber-700">建议：</span>{renderRich(suggestion)}</span>
              {/* 采纳：非「需输入」事项 = 一键按建议确认（等同于留空确认，沿用建议原文）；
                  「需输入」事项 = 把建议填入输入框作草稿——必填项不能只靠建议直接确认，
                  用户在草稿上补充所需资料后再提交（此前无入口，只能手动复制建议全文）。 */}
              {item.needs_input ? (
                <Button
                  size="sm"
                  variant="ghost"
                  className="shrink-0 px-2"
                  onClick={() => setInput(suggestion)}
                  title="把建议填入下方确认信息，作为草稿继续补充所需资料"
                >
                  <Check className="h-3 w-3" /> 采纳
                </Button>
              ) : (
                <Button
                  size="sm"
                  variant="ghost"
                  disabled={disabled}
                  className="shrink-0 px-2"
                  onClick={() => onConfirm(item.text, undefined)}
                  title="采纳该建议作为决策意见（等同于留空确认，沿用建议原文）"
                >
                  <Check className="h-3 w-3" /> 采纳
                </Button>
              )}
            </div>
            );
          })()}
          {item.needs_input && (
            <div className="mt-1 flex items-start gap-1.5 text-[12px] leading-5 text-amber-700">
              <PenLine className="h-3.5 w-3.5 shrink-0 mt-0.5 text-amber-600" />
              <span><span className="font-semibold">需输入：</span>{item.input_hint || "请提供确认所需的信息"}</span>
            </div>
          )}
          {!item.needs_input && item.custom_hint && (
            <div className="mt-1 flex items-start gap-1.5 text-[12px] leading-5 text-muted-foreground">
              <PenLine className="h-3.5 w-3.5 shrink-0 mt-0.5 text-amber-600" />
              <span><span className="font-semibold text-amber-700">可自定义：</span>{item.custom_hint}</span>
            </div>
          )}
          {confirmed && decision && (
            <div className="mt-1 flex items-start gap-1.5 text-[12px] leading-5 text-emerald-700">
              <Check className="h-3.5 w-3.5 shrink-0 mt-0.5 text-emerald-600" />
              <span><span className="font-semibold">决策意见：</span>{renderRich(decision)}</span>
            </div>
          )}
          {item.impact && (
            <div className="mt-0.5 text-[12px] leading-5 text-muted-foreground">影响：{renderRich(item.impact)}</div>
          )}
        </div>
      </div>
      {/* 只读（disabled，如全屏预览 / 需求文档）：隐藏输入框与按钮，仅展示决策信息，
          避免出现「能输入却无法提交」的禁用控件 */}
      {!disabled && (
        <>
          <textarea
            value={input}
            onChange={(e) => setInput(e.target.value)}
            rows={2}
            placeholder={
              confirmed
                ? "重新确认可填写新意见覆盖（可选，留空则保留原决策意见）…"
                : required
                  ? "请输入确认信息（必填）：如标准字典对照、字段映射…"
                  : item.custom_hint
                    ? "留空则按建议值确认；也可填写自定义值覆盖…"
                    : "输入你的决策意见 / 补充说明（可选，留空则仅勾选确认）…"
            }
            className="mt-2 w-full resize-y rounded-md border border-input bg-background px-2.5 py-1.5 text-[13px] leading-6 outline-none focus:border-brand focus-visible:ring-2 focus-visible:ring-ring"
          />
          <div className="mt-1.5 flex items-center justify-end gap-2">
            {required && !trimmed && (
              <span className="text-[11px] text-amber-600">需填写确认信息后才能确认</span>
            )}
            {/* 重新确认按钮：用实心绿色 ok 变体（ghost 是灰弱化、outline 会与自带 border-border 冲突），
                确保视觉上「明显可点」，不呈置灰态；靠 RotateCcw 图标 + 文案与首次确认区分 */}
            <Button
              size="sm"
              variant="ok"
              disabled={!canConfirm}
              onClick={() => onConfirm(item.text, trimmed || undefined)}
            >
              {confirmed ? <RotateCcw className="h-3 w-3" /> : <Check className="h-3 w-3" />}
              {confirmed ? "重新确认" : (trimmed ? "确认并提交" : "确认此项")}
            </Button>
          </div>
        </>
      )}
    </div>
  );
}
