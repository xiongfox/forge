import { useEffect, useRef, useState } from "react";
import { Sparkles, ArrowDown } from "lucide-react";

// 思考过程折叠面板：Qwen3 / DeepSeek-R1 等模型的 reasoning，默认折叠、不计入草稿正文。
// 两种形态：running=true 为运行中实时流（跟随输出）；完成后仍挂在产出上方供回看——
// 标题标注「（本次运行）」，不随 running 结束消失，直到下次运行或切换阶段被重置。
// 展开后自动滚动到最新输出：与「实时产出」同款跟随逻辑（默认贴底；用户主动上滑查看
// 历史时暂停，回到底部附近恢复，并提供「回到底部」浮动按钮）；用户点开（toggle）
// 或新一轮思考到达时，立即定位到最新内容。
export function ThoughtPanel({ thought, running, autoOpen }: { thought: string; running: boolean; autoOpen?: boolean }) {
  const preRef = useRef<HTMLPreElement>(null);
  // 跟随态：true = 自动滚动到最新输出；用户上滑查看历史时置 false，回到底部恢复
  const [follow, setFollow] = useState(true);
  // 展开态：运行期由父组件按进度（autoOpen）自动展开/收起；默认折叠（回看态 / 未指定时）
  const [open, setOpen] = useState<boolean>(autoOpen ?? false);
  // 新一次运行开始时 thought 被 App 重置为空 → 恢复跟随
  useEffect(() => { if (!thought) setFollow(true); }, [thought]);
  // 运行期随 autoOpen 意图自动切换一次（S0 思考中展开、S1 产出中收起）；仅在意图变化那一刻触发，
  // 不覆盖用户运行结束后的手动展开/收起操作。
  useEffect(() => {
    if (running && autoOpen !== undefined) setOpen(autoOpen);
  }, [running, autoOpen]);

  const jumpToBottom = () => {
    const el = preRef.current;
    if (el) el.scrollTop = el.scrollHeight;
    setFollow(true);
  };

  // 新思考内容到达：展开态（有布局）且仍贴底时才自动滚动，避免折叠态空转 / 抢占阅读位置
  useEffect(() => {
    const el = preRef.current;
    if (!el || !el.offsetParent || !follow) return;   // offsetParent 为 null 即折叠态
    el.scrollTop = el.scrollHeight;
  }, [thought, follow]);

  return (
    <details
      className="group rounded-lg border border-border overflow-hidden"
      open={open}
      onToggle={(e) => {
        const isOpen = e.currentTarget.open;
        setOpen(isOpen);
        if (isOpen) {
          // 展开时定位到最新输出：等一帧布局完成（details 展开后 pre 才有高度）再滚动
          setFollow(true);
          requestAnimationFrame(() => {
            const el = preRef.current;
            if (el) el.scrollTop = el.scrollHeight;
          });
        }
      }}
    >
      <summary
        className="flex items-center gap-1.5 px-3 py-1.5 bg-slate-900 text-[11px] font-semibold text-slate-300 cursor-pointer select-none border-b border-border"
        title={running ? "模型思考过程（实时，不计入草稿正文；展开后自动滚动到最新）" : "本次运行的模型思考过程（已结束，仍可回看；不计入草稿正文）"}
      >
        <Sparkles className="h-3.5 w-3.5 text-violet-400" />
        思考过程{running ? "" : "（本次运行）"}
        <span className="ml-auto flex items-center gap-1 text-[10px] font-normal text-muted-foreground">
          {running ? "实时" : "可回看"} · {thought.length} 字
          <span className="text-muted-foreground group-open:hidden">▸ 展开</span>
          <span className="text-muted-foreground hidden group-open:inline">▾ 收起</span>
        </span>
      </summary>
      <div className="relative">
        <pre
          ref={preRef}
          onScroll={(e) => {
            const el = e.currentTarget;
            const dist = el.scrollHeight - el.scrollTop - el.clientHeight;
            setFollow(dist < 48);   // 距底 <48px 视为贴底，恢复自动滚动
          }}
          className="text-[11.5px] leading-5 font-mono whitespace-pre-wrap text-slate-300 max-h-[220px] overflow-auto thin-scroll bg-slate-950 p-4"
        >
{thought}
        </pre>
        {/* 用户上滑查看历史后出现「回到底部」浮动按钮（与「实时产出」面板一致） */}
        {!follow && (
          <button
            onClick={jumpToBottom}
            title="回到最新思考输出"
            className="absolute bottom-2 right-2 z-10 flex items-center gap-1 rounded-full bg-brand px-2.5 py-1 text-[10.5px] font-medium text-white shadow-lg hover:bg-brand/90"
          >
            <ArrowDown className="h-3 w-3" /> 回到底部
          </button>
        )}
      </div>
    </details>
  );
}
