import { Wand2 } from "lucide-react";
import { Modal, Button } from "../ui";

/**
 * 缺章自愈环入口。
 *
 * 触发：确认被章节契约门禁（blocked_by=research_sections）拦下，且失败项**全部**为
 * kind=missing（标题都不存在、属纯缺失）且本阶段尚未自愈过。此时提供一键「自动补章」，
 * 后台以 fix_mode=section_fill 重跑该阶段，仅补写缺失章节并合并回原文。
 *
 * 任一失败项为 malformed（有标题但形态不符，属内容质量问题）时不走此路径，转人工补写。
 */

export type SectionFillTarget = {
  stageId: string;
  entries: { section_id: string; guidance: string; kind?: string }[];
};

export function SectionFillDialog({
  sectionFill, onClose, onFill,
}: {
  sectionFill: SectionFillTarget | null;
  onClose: () => void;
  /** 触发自动补章：由调用方关闭弹窗并 run_stage(fix_mode="section_fill") */
  onFill: (stageId: string) => void;
}) {
  return (
    <Modal
      open={!!sectionFill}
      onClose={onClose}
      title="缺章自愈：自动补写缺失章节"
      description="以下必备章节为「纯缺失」（标题都不存在），可一键自动补写。补写仅新增缺失章节、不改动其余内容，每阶段最多执行 1 次。"
      width="max-w-lg"
      footer={
        <>
          <Button size="sm" variant="ghost" onClick={onClose}>取消</Button>
          <Button
            size="sm"
            variant="primary"
            onClick={() => sectionFill && onFill(sectionFill.stageId)}
          >
            <Wand2 className="h-3.5 w-3.5" /> 自动补章
          </Button>
        </>
      }
    >
      {sectionFill && (
        <div className="space-y-3">
          <div className="rounded-lg border border-sky-300/60 bg-sky-50/60 p-3 space-y-1.5">
            <div className="flex items-center gap-1.5 text-[12px] font-bold text-sky-700">
              <Wand2 className="h-3.5 w-3.5" /> 待自动补写的缺失章节（{sectionFill.entries.length} 项）
            </div>
            <ul className="space-y-1">
              {sectionFill.entries.map((e, i) => (
                <li key={i} className="text-[12px] leading-relaxed text-foreground/90">
                  <span className="font-mono text-sky-700 mr-1">{e.section_id}</span>
                  {e.guidance && <span className="text-muted-foreground"> —— {e.guidance}</span>}
                </li>
              ))}
            </ul>
          </div>
          <p className="text-[12px] leading-relaxed text-muted-foreground">
            点击「自动补章」将基于当前产出重新运行该阶段，仅补写上述缺失章节并自动合并回原文；
            运行后系统会重新校验，若仍缺章将停止自愈（最多 1 次）并提示人工补写。
          </p>
        </div>
      )}
    </Modal>
  );
}
