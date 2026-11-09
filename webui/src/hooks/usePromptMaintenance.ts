import { useState } from "react";
import { api } from "../lib/api";

/**
 * usePromptMaintenance：从 App 上帝组件中抽出的「提示词 / 供应商配置维护」入口 hook（P1-4）。
 *
 * 负责：顶栏「提示词」维护弹窗（promptOpen / pipeline / promptStage / openPrompts /
 * promptStageName）与「LLM 配置（供应商密钥）」维护弹窗（providerOpen）的开关态与加载。
 * 纯前端状态 + 一次性拉取 pipeline 阶段定义，无跨切面依赖（仅需 push 报错出口）。
 */
export interface PromptMaintenanceDeps {
  push: (m: string, k?: "ok" | "err" | "info") => void;
}

export function usePromptMaintenance(deps: PromptMaintenanceDeps) {
  const { push } = deps;

  // 全局提示词维护入口（顶栏按钮）：无需选中需求即可维护任意阶段提示词
  const [promptOpen, setPromptOpen] = useState(false);
  // 供应商配置维护（顶栏齿轮）：在线编辑 base_url / api_key / default_model
  const [providerOpen, setProviderOpen] = useState(false);
  const [pipeline, setPipeline] = useState<{ id: string; order: number; name: string }[]>([]);
  const [promptStage, setPromptStage] = useState<string>("");

  const openPrompts = async () => {
    setPromptOpen(true);
    try {
      if (pipeline.length === 0) {
        const sts = await api.getPipeline();
        setPipeline(sts);
        if (!promptStage && sts.length > 0) setPromptStage(sts[0].id);
      }
    } catch (e) { push("加载阶段定义失败：" + (e as Error).message, "err"); }
  };

  const promptStageName = pipeline.find((s) => s.id === promptStage)?.name || promptStage;

  return {
    promptOpen, setPromptOpen,
    providerOpen, setProviderOpen,
    pipeline, setPipeline,
    promptStage, setPromptStage,
    openPrompts,
    promptStageName,
  };
}
