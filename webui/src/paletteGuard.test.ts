// 色阶守卫：components 下的状态色只允许语义类（ok/warn/bad/info/pending-* 与
// index.css @theme 映射），不再新写 Tailwind 原生色阶（emerald/amber/red-xxx/...）。
//
// 背景（2026-12-06 多维度评审 P1-5）：index.css 是语义色单一事实源，但「兼容桥」
// 策略留下 370+ 处遗留色阶散布在 26 个组件（暗色下未映射档位实测对比度 1.61:1）。
// 一次性清退风险大，改为**棘轮**：各文件存量计数封顶（只许减不许增）、
// 新文件零容忍。清退一个文件就把 BASELINE 里对应条目改成 0 并删该行。
//
// 注意：本测试只扫**源码文本**中的 `色名-数字` 记号，不解析 className 语义——
// 误报可接受（把误报改成语义类正是本守卫的目的），漏报由计数棘轮兜底。

import { readFileSync, readdirSync, statSync } from "node:fs";
import { join, relative } from "node:path";
import { describe, expect, it } from "vitest";

const RAW_COLOR_RE =
  /\b(?:emerald|amber|red|rose|sky|indigo|cyan|violet|teal|orange|pink|yellow|lime|fuchsia|blue|green|slate|gray|zinc|stone)-\d{2,3}\b/g;

// 现存遗留（2026-12-06 计数快照）：只许减少；减到 0 后删掉该行视为「已清退」。
const BASELINE: Record<string, number> = {
  "components/BuildChangesPanel.tsx": 18,
  // 原 StageTemplateAdminDialog 的 5 处色阶随受控编辑字段拆到 stageTemplateFields（棘轮总额不变）
  "components/stageTemplateFields.tsx": 5,
  "components/CodebasePanel.tsx": 6,
  "components/SystemCombobox.tsx": 2,
  "components/SystemCapsuleBar.tsx": 11,
  "components/InteractionLedgerPanel.tsx": 136,
  "components/StageCard.tsx": 30,
  "components/ReflectionPanel.tsx": 44,
  "components/Mermaid.tsx": 7,
  "components/MarkdownView.tsx": 2,
  "components/ReviewFindingsPanel.tsx": 20,
  "components/ThoughtPanel.tsx": 5,
  "components/ConvergenceBar.tsx": 3,
  "components/PendingItemCard.tsx": 20,
  "components/CitationList.tsx": 4,
  "components/ProviderDialog.tsx": 10,
  "components/BuildVerifyPanel.tsx": 14,
  "components/PipelineFlowchart.tsx": 4,
  "components/modelPlan/ModelPlanRow.tsx": 4,
  "components/modelPlan/ModelPlanSummary.tsx": 2,
  "components/dialogs/StageCardDialogs.tsx": 4,
  "components/dialogs/ResetRequirementDialog.tsx": 5,
  "components/dialogs/ReflectionExemptionDialog.tsx": 4,
  "components/dialogs/SectionFillDialog.tsx": 4,
};

function listTsx(dir: string): string[] {
  const out: string[] = [];
  for (const name of readdirSync(dir)) {
    const p = join(dir, name);
    if (statSync(p).isDirectory()) {
      out.push(...listTsx(p));
    } else if (name.endsWith(".tsx") && !name.endsWith(".test.tsx")) {
      out.push(p);
    }
  }
  return out;
}

describe("色阶守卫 · components 只允许语义状态色", () => {
  const files = listTsx(join(__dirname, "components"));

  it("新文件零容忍：不在基线清单里的组件不得出现原生色阶", () => {
    const unknown: string[] = [];
    for (const p of files) {
      const rel = relative(__dirname, p).replaceAll("\\", "/");
      if (rel in BASELINE) continue;
      const n = (readFileSync(p, "utf-8").match(RAW_COLOR_RE) ?? []).length;
      if (n > 0) unknown.push(`${rel}（${n} 处）`);
    }
    expect(unknown).toEqual([]);
  });

  it("棘轮：基线清单里的文件只许减少，不许新增", () => {
    const grown: string[] = [];
    for (const [rel, cap] of Object.entries(BASELINE)) {
      const p = join(__dirname, rel);
      let n = 0;
      try {
        n = (readFileSync(p, "utf-8").match(RAW_COLOR_RE) ?? []).length;
      } catch {
        // 文件被删除 / 重命名：视为已清退，跳过
        continue;
      }
      if (n > cap) grown.push(`${rel}：${n} > 基线 ${cap}`);
    }
    expect(grown).toEqual([]);
  });
});
