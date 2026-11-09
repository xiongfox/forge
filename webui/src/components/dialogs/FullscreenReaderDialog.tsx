import { Download } from "lucide-react";
import { Modal, Button } from "../ui";
import { MarkdownView } from "../MarkdownView";
import { downloadMarkdown, buildStageDocName } from "../../lib/utils";
import type { RequirementReference } from "../../lib/api";

/**
 * 全屏 Markdown 阅读器（需求原文 / 阶段产出的主动放大）。
 *
 * 文件名按「<需求标题>_<阶段><版本>」生成，未选中具体系统时回落原格式（见 buildStageDocName）。
 */

export type FullscreenDoc = {
  content: string;
  title: string;
  docLabel?: string;
  reqName?: string;
  version?: string;
  codebaseName?: string;
};

export function FullscreenReaderDialog({
  doc, onClose, references,
}: {
  doc: FullscreenDoc | null;
  onClose: () => void;
  references?: RequirementReference[];
}) {
  return (
    <Modal
      open={!!doc}
      onClose={onClose}
      title={doc?.title || "全屏阅读"}
      description="Markdown 沉浸式阅读"
      width="max-w-4xl"
      actions={doc?.content ? (
        <Button
          size="sm"
          variant="ghost"
          onClick={() => downloadMarkdown(
            doc.content,
            buildStageDocName(doc.reqName, doc.docLabel || doc.title || "document", doc.version, doc.codebaseName),
          )}
          title="下载当前文档（Markdown 文件）"
        >
          <Download className="h-4 w-4" />
        </Button>
      ) : null}
    >
      <div className="max-h-[70vh] overflow-y-auto thin-scroll bg-muted/40 rounded-lg p-5">
        <MarkdownView content={doc?.content || ""} references={references} />
      </div>
    </Modal>
  );
}
