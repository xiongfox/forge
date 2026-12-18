import { useCallback, useState } from "react";
import { api, type InteractionLedger, type LedgerUnregistered } from "../lib/api";

/**
 * useLedger：从 App 上帝组件中抽出的「跨系统交互契约台账」hook（P1-4）。
 *
 * 负责：台账数据（ledger）/ 弹窗开关（ledgerOpen）/ 操作繁忙态（ledgerBusy）、
 * 台账刷新 refreshLedger，以及全部条目级操作（确认 / 重新归并 / 重建 / 清空 /
 * 删条目 / 确认条目 / 裁决条目）。
 * 这些操作在确认/裁决后会刷新台账并刷新阶段总览（含各系统进度），故以 refreshStages
 * 作为跨切面依赖一并传入；对外暴露与原组件同名的 state 与 handler，调用点零改动。
 */
export interface LedgerDeps {
  selectedId: string | null;
  currentCodebaseId: string | null;
  push: (m: string, k?: "ok" | "err" | "info") => void;
  refreshStages: (id: string, codebaseId?: string | null) => Promise<unknown>;
}

export function useLedger(deps: LedgerDeps) {
  const { selectedId, currentCodebaseId, push, refreshStages } = deps;

  // 跨系统交互契约台账（虚拟阶段 interaction_ledger）：需求级共享产物，独立弹窗展示。
  // 不放进 stages 数组——它不是管道阶段，不参与环节导航 / 顺序门禁。
  const [ledger, setLedger] = useState<InteractionLedger | null>(null);
  const [ledgerOpen, setLedgerOpen] = useState(false);
  const [ledgerBusy, setLedgerBusy] = useState(false);

  // 刷新跨系统交互契约台账（失败静默：台账是横向增强，不应打断主流程）
  const refreshLedger = useCallback(async (id: string, cb?: string | null) => {
    try { setLedger(await api.getInteractionLedger(id, cb ?? null)); }
    catch { setLedger(null); }
  }, []);

  // ---- 跨系统交互契约台账（虚拟阶段 interaction_ledger）----
  // 条目级确认完全复用 confirmPending（stage=interaction_ledger），后端会强制全局作用域；
  // 确认后刷新台账（表格状态列 / 版本号由后端回写）+ 阶段总览（门禁提示随之更新）。
  const handleConfirmLedgerItem = async (text: string, input?: string) => {
    if (!selectedId) return;
    setLedgerBusy(true);
    try {
      await api.confirmPending(selectedId, "interaction_ledger", text, input, null);
      await refreshLedger(selectedId, currentCodebaseId);
      await refreshStages(selectedId, currentCodebaseId);
      push("已确认契约：" + text.slice(0, 40), "ok");
    } catch (e) {
      push("确认契约失败：" + (e as Error).message, "err");
    } finally {
      setLedgerBusy(false);
    }
  };

  const handleReingestLedger = async () => {
    if (!selectedId) return;
    setLedgerBusy(true);
    try {
      const r = await api.ingestInteractionLedger(selectedId, true);
      await refreshLedger(selectedId, currentCodebaseId);
      push(`已重新归并：共 ${r.total ?? 0} 条（新增 ${r.added ?? 0} / 修订 ${r.revised ?? 0} / 冲突 ${r.conflict ?? 0}）`, "ok");
    } catch (e) {
      push("重新归并失败：" + (e as Error).message, "err");
    } finally {
      setLedgerBusy(false);
    }
  };

  // 台账「重建」：清空既有条目（含已确认）后按各系统现有 research 重新入账。
  // 历史条目若由旧提示词 / 旧解析规则生成（缺方向、缺代码依据、iface 解析错），
  // 继续归并只会留下无法确认的僵尸条目 —— 重跑 research 后用它一次性重建。
  const handleRebuildLedger = async () => {
    if (!selectedId) return;
    if (!window.confirm(
      "重建台账会清空当前全部条目（含已确认），并按各系统现有 research 重新生成，ID 从 C-1 重排。\n\n" +
      "建议仅在 research 已按新要求（表头 + 方向 + 代码依据）重跑后使用。是否继续？"
    )) return;
    setLedgerBusy(true);
    try {
      const r = await api.rebuildInteractionLedger(selectedId);
      await refreshLedger(selectedId, currentCodebaseId);
      push(`台账已重建：${r.total ?? 0} 条（新增 ${r.added ?? 0} / 冲突 ${r.conflict ?? 0}）`, "ok");
    } catch (e) {
      push("重建台账失败：" + (e as Error).message, "err");
    } finally {
      setLedgerBusy(false);
    }
  };

  // 台账「校准」：按「双方系统代码佐证」口径重判存量条目状态。
  // 规则变更（单侧证据不再算闭环）后，历史条目里会留下一批「状态=已确认、正文却写着对端
  // 未验证」的机器自证条目。前端只在检测到这类条目（rejudge_needed）时给入口。
  // 两步：先 dry_run 拿到影响面给人看（哪些会回落待确认、缺口是什么），确认后才落库。
  const handleRejudgeLedger = async () => {
    if (!selectedId) return;
    setLedgerBusy(true);
    try {
      const dry = await api.rejudgeInteractionLedger(selectedId, true, true);
      if (dry.to_draft === 0 && dry.to_confirmed === 0) {
        push("校准完成：没有需要变更的条目", "ok");
        return;
      }
      const lines = (dry.changed || []).slice(0, 8).map(
        (c) => `· ${c.id} ${c.from} → ${c.to}：${(c.missing || []).join("、") || "—"}`);
      const more = (dry.changed?.length ?? 0) > 8 ? `\n… 另有 ${(dry.changed?.length ?? 0) - 8} 条` : "";
      const tail = dry.note ? `\n\n⚠ ${dry.note}` : "";
      if (!window.confirm(
        `按「双方系统代码佐证」口径校准台账：\n\n${lines.join("\n")}${more}\n\n` +
        `合计：回落待确认 ${dry.to_draft} 条、转为已确认 ${dry.to_confirmed} 条。\n` +
        `回落会让下游系统自 plan 起标记待重跑。是否落库？${tail}`
      )) return;
      const r = await api.rejudgeInteractionLedger(selectedId, false, true);
      await refreshLedger(selectedId, currentCodebaseId);
      await refreshStages(selectedId, currentCodebaseId);
      push(`校准已落库：回落待确认 ${r.to_draft} 条、转为已确认 ${r.to_confirmed} 条`, "ok");
    } catch (e) {
      push("校准台账失败：" + (e as Error).message, "err");
    } finally {
      setLedgerBusy(false);
    }
  };

  // 台账「清空」：只清空、不自动重新入账（与「重建」的区别就在这里）。  // 用于弃用旧契约 / 想从零维护 / research 要从头再跑；清空后后端落 cleared_at
  // 阻止懒入账回填，并把各系统自 plan 起标 stale，门禁在重建前继续拦。
  const handleClearLedger = async () => {
    if (!selectedId) return;
    const n = ledger?.total ?? 0;
    const c = ledger?.entries.filter((e) => e.status === "confirmed").length ?? 0;
    if (!window.confirm(
      `清空台账会丢弃全部 ${n} 条契约（其中已确认 ${c} 条），且**不会**自动重新生成。\n\n` +
      "清空后：旧文档归档留存、各系统 Plan 起的产出标记为待重跑、plan/design 契约门禁会拦住" +
      "直到重新归并。\n\n如果只是想让 research 重新生成台账，请改用「重建台账」。是否继续清空？"
    )) return;
    setLedgerBusy(true);
    try {
      const r = await api.resetInteractionLedger(selectedId);
      await refreshLedger(selectedId, currentCodebaseId);
      await refreshStages(selectedId, currentCodebaseId);
      push(`台账已清空：丢弃 ${r.entries_before ?? 0} 条，已归档 ${r.archived_len ?? 0} 字符` +
        (r.purged_docs ? `；已联动清理 ${r.purged_docs} 份系统文档中的台账投影` : "") +
        "。重跑 research 后点「重新归并」", "ok");
    } catch (e) {
      push("清空台账失败：" + (e as Error).message, "err");
    } finally {
      setLedgerBusy(false);
    }
  };

  // 台账行内「删除」：删单条（编号不复用）。已确认条目删除 = 单方面废弃合约，
  // 后端要求 allow_confirmed=true，且会传导全部系统 stale —— 这里做二次确认。
  const handleDeleteLedgerEntry = async (entryId: string, wasConfirmed: boolean) => {
    if (!selectedId) return;
    if (!window.confirm(
      wasConfirmed
        ? `条目 ${entryId} 已确认。删除它等于单方面废弃一条已对齐的契约：\n全部系统将自 plan 起标记为待重跑，评审范围确认同时失效。\n\n是否继续？`
        : `删除条目 ${entryId}？编号 C-xx 不会回收复用。`
    )) return;
    setLedgerBusy(true);
    try {
      const r = await api.deleteInteractionEntry(selectedId, entryId, wasConfirmed, currentCodebaseId);
      await refreshLedger(selectedId, currentCodebaseId);
      await refreshStages(selectedId, currentCodebaseId);
      push(`已删除契约条目 ${entryId}` +
        ((r && r.purged_docs) ? `；已联动清理 ${r.purged_docs} 份系统文档中的台账投影` : ""), "ok");
    } catch (e) {
      push("删除契约条目失败：" + (e as Error).message, "err");
    } finally {
      setLedgerBusy(false);
    }
  };

  // 台账表格行内「确认」：采纳台账契约（不涨版本、不打扰对端）
  const handleConfirmLedgerEntry = async (entryId: string) => {
    if (!selectedId) return;
    setLedgerBusy(true);
    try {
      await api.confirmInteractionEntry(selectedId, entryId, null, currentCodebaseId);
      await refreshLedger(selectedId, currentCodebaseId);
      await refreshStages(selectedId, currentCodebaseId);
      push(`已确认契约 ${entryId}`, "ok");
    } catch (e) {
      push("确认契约条目失败：" + (e as Error).message, "err");
    } finally {
      setLedgerBusy(false);
    }
  };

  // 台账表格行内「裁决」：填写统一后的契约 → 版本 +1 → 对端系统 plan 起 stale + 评审范围失效；
  // iface 非空表示同时改写「接口/事件」名称
  // 返回是否成功：行内编辑器据此决定「成功后才清空用户输入」，失败保留长文本供重试。
  const handleResolveLedgerEntry = async (
    entryId: string, resolution: string, iface?: string | null,
  ): Promise<boolean> => {
    if (!selectedId) return false;
    setLedgerBusy(true);
    try {
      const r = await api.confirmInteractionEntry(selectedId, entryId, resolution, currentCodebaseId, iface);
      await refreshLedger(selectedId, currentCodebaseId);
      await refreshStages(selectedId, currentCodebaseId);
      push(
        r.version_changed
          ? `已裁决 ${entryId}（v${r.version}）：对端系统产出已标记待重跑`
          : `已确认契约 ${entryId}`,
        "ok",
      );
      return true;
    } catch (e) {
      push("裁决契约条目失败：" + (e as Error).message, "err");
      return false;
    } finally {
      setLedgerBusy(false);
    }
  };

  // 台账行内「编辑」：只改内容（接口名 / 方向 / 契约要点），不顺带确认。
  // 与上面 handleResolveLedgerEntry 的分工：那个是「改 + 拍板」一步到已确认，
  // 这个纯粹修正写错的契约；后端会版本 +1、对端 stale，并清掉下游文档里的旧投影与
  // 该条目的 [C-x] 引用 —— 所以这里必须连带刷新阶段列表，别让用户看着旧门禁状态。
  const handleEditLedgerEntry = async (
    entryId: string,
    patch: { iface?: string | null; detail?: string | null; direction?: string | null },
  ): Promise<boolean> => {
    if (!selectedId) return false;
    setLedgerBusy(true);
    try {
      const r = await api.editInteractionEntry(selectedId, entryId, patch, currentCodebaseId);
      await refreshLedger(selectedId, currentCodebaseId);
      await refreshStages(selectedId, currentCodebaseId);
      if (!r.changed) {
        push(`契约 ${entryId} 内容未变化，未做修改`, "ok");
      } else {
        const bits = [`已更新契约 ${entryId}（v${r.version}）`];
        if (r.direction_changed) bits.push("调用方向已改");
        if (r.stale_systems && r.stale_systems.length > 0) {
          bits.push(`${r.stale_systems.length} 个系统自 plan 起待重跑`);
        }
        if (r.purged_docs) bits.push(`已清理 ${r.purged_docs} 份系统文档中的旧投影/引用`);
        push(bits.join("；"), "ok");
      }
      return true;
    } catch (e) {
      push("编辑契约条目失败：" + (e as Error).message, "err");
      return false;
    } finally {
      setLedgerBusy(false);
    }
  };

  // 台账「合并接口」：把 duplicateId 合并进 primaryId（保留主条目，删除重复条目）
  const handleMergeLedgerEntry = async (
    primaryId: string, duplicateId: string,
  ): Promise<boolean> => {
    // 静默返回会让界面「点了没反应」——无法区分「没选中条目」与「合并成功但没刷新」。
    if (!selectedId) {
      push("合并契约条目失败：未选中需求（请先打开一个需求的跨系统交互契约台账）", "err");
      return false;
    }
    if (primaryId === duplicateId) {
      push("合并契约条目失败：主条目与被合并条目不能相同", "err");
      return false;
    }
    setLedgerBusy(true);
    try {
      const r = await api.mergeInteractionEntries(selectedId, primaryId, duplicateId, currentCodebaseId);
      await refreshLedger(selectedId, currentCodebaseId);
      await refreshStages(selectedId, currentCodebaseId);
      push(
        r.was_confirmed
          ? `已将 ${r.merged} 合并进 ${r.into}（曾确认，主条目回落待重确认、对端系统起标待重跑）`
          : `已将 ${r.merged} 合并进 ${r.into}（主条目保留，重复条目删除）`,
        "ok",
      );
      return true;
    } catch (e) {
      push("合并契约条目失败：" + (e as Error).message, "err");
      return false;
    } finally {
      setLedgerBusy(false);
    }
  };

  // 候选池：转正（人工背书进契约表）/ 忽略（本条不再提示）
  const handlePromoteCandidate = async (candidateId: string): Promise<boolean> => {
    if (!selectedId) {
      push("候选转正失败：未选中需求", "err");
      return false;
    }
    setLedgerBusy(true);
    try {
      const r = await api.promoteInteractionCandidate(selectedId, candidateId);
      await refreshLedger(selectedId, currentCodebaseId);
      await refreshStages(selectedId, currentCodebaseId);
      push(`已把候选 ${r.promoted} 转正为契约（仍需确认才会放行下游）`, "ok");
      return true;
    } catch (e) {
      push("候选转正失败：" + (e as Error).message, "err");
      return false;
    } finally {
      setLedgerBusy(false);
    }
  };

  const handleDismissCandidate = async (candidateId: string): Promise<boolean> => {
    if (!selectedId) {
      push("忽略候选失败：未选中需求", "err");
      return false;
    }
    setLedgerBusy(true);
    try {
      await api.dismissInteractionCandidate(selectedId, candidateId);
      await refreshLedger(selectedId, currentCodebaseId);
      push(`已忽略候选 ${candidateId}（重跑 research 若再出现会重新列出）`, "info");
      return true;
    } catch (e) {
      push("忽略候选失败：" + (e as Error).message, "err");
      return false;
    } finally {
      setLedgerBusy(false);
    }
  };

  // 人工改判「是否属于本需求范围」：相关性是提示不是判决，标题看不出时人要能改回来
  const handleSetScope = async (entryId: string, scope: "in" | "out" | "auto"): Promise<boolean> => {
    if (!selectedId) {
      push("设置范围失败：未选中需求", "err");
      return false;
    }
    setLedgerBusy(true);
    try {
      await api.setLedgerEntryScope(selectedId, entryId, scope);
      await refreshLedger(selectedId, currentCodebaseId);
      await refreshStages(selectedId, currentCodebaseId);
      push(
        scope === "in"
          ? `已把 ${entryId} 纳入本次需求范围`
          : scope === "out"
            ? `已把 ${entryId} 标记为与本次需求无关`
            : `已把 ${entryId} 交回链路判定`,
        "ok",
      );
      return true;
    } catch (e) {
      push("设置范围失败：" + (e as Error).message, "err");
      return false;
    } finally {
      setLedgerBusy(false);
    }
  };

  // 代码反查「台账漏写」：走仓库扫描（后端按仓库缓存 10 分钟），所以只在用户点按钮时调用；
  // 与 refreshLedger 分开——打开面板不该等它，刷新台账也不该把它清掉。
  const handleScanUnregistered = async (force = true): Promise<LedgerUnregistered | null> => {
    if (!selectedId) return null;
    try {
      return await api.getUnregisteredInteractions(selectedId, force);
    } catch (e) {
      push("反查漏写交互失败：" + (e as Error).message, "err");
      return null;
    }
  };

  // 漏写清单的人工决定（采纳 / 忽略 / 撤销）：留痕后立刻重扫一次，让面板与
  // discover_adopt_rate 的分母同源。决定落库在台账状态的 discover_decisions（按 stable key）。
  const handleDecideUnregistered = async (
    item: { kind?: string; caller_id?: string; callee_id?: string; iface: string },
    decision: "adopted" | "ignored" | "clear",
  ): Promise<LedgerUnregistered | null> => {
    if (!selectedId) return null;
    try {
      await api.setUnregisteredDecision(selectedId, { ...item, decision });
      push(decision === "adopted" ? "已采纳：请让产出侧 research 补写这条交互"
        : decision === "ignored" ? "已忽略：该提示不再出现（可撤销）"
        : "已撤销决定", "ok");
      return await api.getUnregisteredInteractions(selectedId, false);
    } catch (e) {
      push("记录漏写决定失败：" + (e as Error).message, "err");
      return null;
    }
  };

  // 构建依赖覆盖（pom / SDK）：面板展开时才调用。要走仓库，首次约数秒（后端按仓库缓存
  // 10 分钟），所以不并进 refreshLedger——否则每次打开台账都等它。

  return {
    ledger, setLedger,
    ledgerOpen, setLedgerOpen,
    ledgerBusy, setLedgerBusy,
    refreshLedger,
    handleConfirmLedgerItem,
    handleReingestLedger,
    handleRebuildLedger,
    handleRejudgeLedger,
    handleClearLedger,
    handleDeleteLedgerEntry,
    handleEditLedgerEntry,
    handleConfirmLedgerEntry,
    handleResolveLedgerEntry,
    handleMergeLedgerEntry,
    handlePromoteCandidate,
    handleDismissCandidate,
    handleSetScope,
    handleScanUnregistered,
    handleDecideUnregistered,
  };
}
