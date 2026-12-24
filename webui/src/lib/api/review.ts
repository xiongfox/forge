// 评审范围 / 静态发现 / 采纳修复（由 api.ts 机械拆分而来，方法体零改写）。

import type { ForgeRequestInit } from "../requestTimeout";
import { jget } from "./http";
import type {
  AdoptEvent,
  ReviewFinding,
  ReviewScope,
} from "./types";

export const reviewApi = {
  // 解析评审将覆盖的范围（不调 LLM、不含完整 diff），供前端在评审卡片透明展示
  getReviewScope: (requirementId: string, codebaseId?: string | null) =>
    jget(
      `/api/requirements/${encodeURIComponent(requirementId)}/review-scope` +
        (codebaseId ? `?codebase_id=${encodeURIComponent(codebaseId)}` : "")
    ).then(
      (d) => d as ReviewScope
    ),

  // 预览评审范围：按代码库绑定 + 需求名称关键词采集 commit / 文件统计（不调 LLM）
  collectReview: async (requirementId: string, codebaseId?: string | null) => {
    const r = await fetch(
      `/api/stage/review/collect?requirement_id=${encodeURIComponent(requirementId)}` +
        (codebaseId ? `&codebase_id=${encodeURIComponent(codebaseId)}` : ""),
      { method: "POST", headers: { "Content-Type": "application/json" } }
    );
    const body = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(body.detail || `采集失败 ${r.status}`);
    return body as ReviewScope;
  },

  // 确认评审范围（build 结束后的 4 个待确认事项）：记录确认状态 + 范围签名；  // 绑定被改 / 需求名变化导致签名不一致时，后端自动失效并回退为未确认。
  confirmReviewScope: async (requirementId: string, codebaseId?: string | null) => {
    const r = await fetch(
      `/api/requirements/${encodeURIComponent(requirementId)}/review-scope/confirm` +
        (codebaseId ? `?codebase_id=${encodeURIComponent(codebaseId)}` : ""),
      { method: "POST", headers: { "Content-Type": "application/json" } }
    );
    const body = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(body.detail || `确认失败 ${r.status}`);
    return body as { success: boolean; confirmed: boolean; confirmed_at?: string; signature?: string };
  },

  // 取消评审范围确认（改了代码库绑定 / 想调整范围后重新确认）
  unconfirmReviewScope: async (requirementId: string, codebaseId?: string | null) => {
    const r = await fetch(
      `/api/requirements/${encodeURIComponent(requirementId)}/review-scope/confirm` +
        (codebaseId ? `?codebase_id=${encodeURIComponent(codebaseId)}` : ""),
      { method: "DELETE" }
    );
    const body = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(body.detail || `取消失败 ${r.status}`);
    return body as { success: boolean; confirmed: boolean };
  },

  // 编辑单个评审范围参数（时间窗 / 匹配关键字）：写入即生效，重跑评审按新值采集。
  // value 留空 = 清除自定义值、回到自动建议值。与逐项确认同一存储，运行门禁自动消费。
  editReviewScopeItem: async (
    requirementId: string,
    scopeKey: string,
    value: string,
    itemText?: string,
    codebaseId?: string | null
  ) => {
    const r = await fetch(
      `/api/requirements/${encodeURIComponent(requirementId)}/review-scope/item` +
        (codebaseId ? `?codebase_id=${encodeURIComponent(codebaseId)}` : ""),
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ scope_key: scopeKey, value, item_text: itemText || "" }),
      }
    );
    const body = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(body.detail || `保存失败 ${r.status}`);
    return body as { success: boolean; scope_key: string; all_confirmed?: boolean };
  },

  // ---- 评审发现（静态审查问题清单抽取）+ 逐条采纳修复 ----
  // 读取某需求评审阶段的「静态审查问题清单」结构化发现（含逐条修复状态）
  getReviewFindings: (requirementId: string, codebaseId?: string | null) =>
    jget(
      `/api/requirements/${encodeURIComponent(requirementId)}/review/findings` +
        (codebaseId ? `?codebase_id=${encodeURIComponent(codebaseId)}` : ""),
      180_000   // 该端点内部会调 LLM 抽取发现，允许更长但仍不无限等待
    ).then(
      (d) => ({ ok: d.ok as boolean, findings: (d.findings as ReviewFinding[]) || [], message: d.message as string }) as {
        ok: boolean;
        findings: ReviewFinding[];
        message?: string;
      }
    ),

  // 流式采纳修复单条发现：逐条、范围受限地用 Claude Code 修改真实代码库。
  // onEvent 逐事件回调（content/tool/diff/done/error/cleanup）；流结束（含失败）由调用方
  // 在 adoptFinding 返回的 Promise resolve/reject 后自行处理。
  adoptFinding: async (
    requirementId: string,
    findingId: string,
    onEvent: (ev: AdoptEvent) => void
  ): Promise<void> => {
    const resp = await fetch(
      `/api/requirements/${encodeURIComponent(requirementId)}/review/findings/${encodeURIComponent(findingId)}/adopt`,
      // SSE 长流：不套用普通请求超时（由流自身结束 / 用户取消决定生命周期）
      { method: "POST", forgeTimeoutMs: 0 } as ForgeRequestInit
    );
    if (!resp.ok) {
      let msg = `采纳修复失败 ${resp.status}`;
      try {
        const b = await resp.json();
        if (b?.detail) msg = typeof b.detail === "string" ? b.detail : b.detail?.message || msg;
      } catch {}
      throw new Error(msg);
    }
    if (!resp.body) throw new Error("无响应流");
    const reader = resp.body.getReader();
    const decoder = new TextDecoder();
    let buf = "";
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true });
      const lines = buf.split("\n");
      buf = lines.pop() || "";
      for (const line of lines) {
        const t = line.trim();
        if (!t.startsWith("data:")) continue;
        const json = t.slice(5).trim();
        if (!json) continue;
        try {
          onEvent(JSON.parse(json) as AdoptEvent);
        } catch {}
      }
    }
  },

  // 标记单条发现「保持现状」（不采纳建议、不改代码）。revert=true 时撤销回待处理。
  keepFinding: async (
    requirementId: string,
    findingId: string,
    revert = false
  ): Promise<{ ok: boolean; finding_id: string; fix_status: "pending" | "kept" }> => {
    const resp = await fetch(
      `/api/requirements/${encodeURIComponent(requirementId)}/review/findings/${encodeURIComponent(findingId)}/keep`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ revert }),
      }
    );
    if (!resp.ok) {
      let msg = `保持现状操作失败 ${resp.status}`;
      try {
        const b = await resp.json();
        if (b?.detail) msg = typeof b.detail === "string" ? b.detail : b.detail?.message || msg;
      } catch {}
      throw new Error(msg);
    }
    return (await resp.json()) as { ok: boolean; finding_id: string; fix_status: "pending" | "kept" };
  },
};
