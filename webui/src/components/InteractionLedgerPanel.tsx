import { useEffect, useMemo, useRef, useState } from "react";
import {
  ArrowLeftRight, ArrowRight, Check, CheckCircle2, ChevronDown, ChevronRight, ClipboardCheck,
  Eraser, Loader2, Pencil, RefreshCw, Scale, Trash2, TriangleAlert,
} from "lucide-react";
import { Badge, Button } from "./ui";
import { PendingItemCard } from "./PendingItemCard";
import { SystemCombobox } from "./SystemCombobox";
import { renderRich, cleanSysName } from "../lib/richText";
import type { InteractionLedger, LedgerEntry, LedgerEntryStatus, StageInfo } from "../lib/api";

// 跨系统交互契约台账面板（虚拟阶段 interaction_ledger）。
//
// 台账不是管道阶段，而是需求级共享产物：各系统 Research 的「跨代码库数据交互」章节归并而来。
// 本面板做五件事：
//   1. 展示条目表（ID / 对端系统 / 接口·事件 / 契约要点 / 版本 / 状态）——一眼看清系统之间的契约；
//   2. 行内「确认契约」（主按钮）：契约已完整（方向 + 证据齐全）→ 点一下直接采纳（不涨版本、不打扰对端）；
//      契约不完整 → 点击就地展开「补正」表单，补齐方向/证据后确认（版本 +1、对端标 stale）；
//   3. 行内「修订」（次级幽灵按钮，仅契约已完整时出现）：改契约要点 → 版本 +1 → 对端 plan 起标 stale；
//   4. 行内「编辑」（铅笔，**所有状态**可用）：只改内容、不顺带确认 → 版本 +1、对端 stale，
//      并把下游文档里的旧投影与该条目的 [C-x] 引用一并摘除——契约改完不能让阶段确认环节
//      还读到过期内容（已确认条目也走这条路径，改完按「方向 + 证据是否齐全」重判状态）；
//   5. 行内「删除」/ 整体「清空」：脏数据清理（编号不复用；清空不自动回填，需重跑 research 后归并；
//      删除会落墓碑，同内容条目在「重新归并」时不再原样回归）；
//   6. 手动重新归并 / 重建台账（research 重新确认后强制重算；重建会清墓碑，是需要恢复时的逃生口）。
// 门禁：仍有待确认 / 争议条目时，开了 require_ledger_confirmed 的阶段（plan / design）被拦截；
//       台账被清空且未重建时同样拦（否则「清空」会变成绕过门禁的捷径）。
const STATUS_META: Record<LedgerEntryStatus, { label: string; cls: string }> = {
  draft: { label: "待确认", cls: "bg-amber-100 text-amber-700 border-amber-200" },
  conflict: { label: "争议", cls: "bg-rose-100 text-rose-700 border-rose-200" },
  confirmed: { label: "已确认", cls: "bg-emerald-100 text-emerald-700 border-emerald-200" },
};

// 冲突双方的原始描述（`details` 由后端按「系统名 → 描述」给出；`*` 表示人工裁决后的共同基线）
function conflictSides(e: LedgerEntry): [string, string][] {
  return Object.entries(e.details || {}).filter(([k, v]) => k !== "*" && !!v);
}

// 从契约要点里去掉「方向」相关片段（方向改由下拉选择，避免与下拉值重复拼接）。
// 同时兼容两种历史写法：`方向：A → B` 与 `调用方：A；被调方：B`。
function stripDirectionClause(text: string): string {
  if (!text) return "";
  let t = text
    .replace(/方向\s*[:：][^；;。|\n]*/g, "")
    .replace(/调用方\s*[:：][^；;。|\n]*?(?:；\s*)?被调方\s*[:：][^；;。|\n]*/g, "")
    .replace(/调用方\s*[:：][^；;。|\n]*/g, "")
    .replace(/被调方\s*[:：][^；;。|\n]*/g, "")
    .trim();
  t = t.replace(/^[；;。\s]+/, "").replace(/[；;。\s]+$/g, "");
  // 剥离子句后会留下「字段：x；；证据：y」这种连写分隔符（前后两部分本来是
  // 「；方向：…；证据：…」被挖空），压成单个分号，避免回填正文时越改越脏。
  t = t.replace(/[；;]{2,}/g, "；").replace(/。\s*；/g, "。");
  return t;
}

// 方向两侧改为可手动输入后，需挡掉会破坏「方向：A → B；…」结构的分隔符：
// 分号/句号/竖线/换行会截断契约要点分句，箭头会被后端 _ARROW_* 正则误解析成第三节点。
// 仅做结构净化，不改系统名本身（空格保留，由后端 _strip_name_noise 处理）。
function cleanSideName(s: string): string {
  return (s || "").replace(/[；;。|\r\n→←]/g, "").trim();
}

// 展示去重：接口/事件名称已在独立列展示，若契约要点里又原样重复同一接口串
// （如 URL 既作接口名、又写进明细句），去掉首个重复出现，避免「代码与 URL 重复」观感。
// 纯展示处理，不改底层数据。
function dedupeIfaceInDetail(detail: string, iface: string): string {
  const d = detail || "";
  const needle = (iface || "").trim();
  if (!needle) return d;
  const idx = d.indexOf(needle);
  if (idx < 0) return d;
  let out = d.slice(0, idx) + d.slice(idx + needle.length);
  out = out
    .replace(/\s*([、,，;；。.])\s*/g, (_, p) => `${p} `)
    .replace(/\s{2,}/g, " ")
    .trim();
  out = out.replace(/^[、,，;；。.\s]+/, "").replace(/[、,，;；。.\s]+$/, "");
  return out;
}

export function InteractionLedgerPanel({
  data, busy, onConfirm, onReingest, onRebuild, onClear, onDeleteEntry,
  onConfirmEntry, onResolveEntry, onMergeEntry, onEditEntry, stages,
}: {
  data: InteractionLedger;
  busy?: boolean;
  onConfirm: (text: string, input?: string) => void;
  onReingest: () => void;
  /** 按各系统现有 research 重建台账（清空既有条目，含已确认；旧文档会归档） */
  onRebuild: () => void;
  /** 清空台账：只清空、不自动重新入账（弃用旧契约 / 想从零维护时用） */
  onClear: () => void;
  /** 删除单条条目（已确认条目须二次确认：等于单方面废弃一条已对齐的契约） */
  onDeleteEntry: (entryId: string, wasConfirmed: boolean) => void;
  onConfirmEntry: (entryId: string) => void;
  /** 返回是否成功：失败时调用方保留已填的裁决正文，不先清编辑器 */
  onResolveEntry: (entryId: string, resolution: string, iface?: string | null) => Promise<boolean> | boolean;
  /** 合并两条「其实是同一个接口」的契约：保留 primaryId，删除 duplicateId；返回是否成功 */
  onMergeEntry: (primaryId: string, duplicateId: string) => Promise<boolean> | boolean;
  /** 编辑条目内容（接口名 / 方向 / 契约要点），**不顺带确认**；返回是否成功 */
  onEditEntry: (
    entryId: string,
    patch: { iface?: string | null; detail?: string | null; direction?: string | null },
  ) => Promise<boolean> | boolean;
  /** 各阶段生效验收标准（含需求级覆盖）；用于展示「多库阶段按哪些条款验收」 */
  stages?: StageInfo[];
}) {
  const [showConfirmed, setShowConfirmed] = useState(false);
  // 多代码库验收标准区块默认展开：多库需求下用户一进面板就能看到「阶段确认要对照哪些条款」
  const [showAcceptance, setShowAcceptance] = useState(true);
  // 契约补正 / 修订编辑器：entryId + 当前输入 + 模式（fix=补正缺方向/证据，revise=修订已完整契约）
  const [resolveFor, setResolveFor] = useState<string | null>(null);
  const [resolution, setResolution] = useState("");
  // fix=补正缺方向/证据、resolve=裁决争议、edit=纯编辑内容（不顺带确认）
  const [editorMode, setEditorMode] = useState<"fix" | "resolve" | "edit">("fix");
  // 接口/事件名称可改写（如去掉「（待定）」标注），随修订一并提交
  const [ifaceInput, setIfaceInput] = useState("");
  // 编辑器展开后自动滚动定位（已确认区的「修订契约」按钮在表格下方，展开后编辑器在表格下方——
  // 必须主动滚到它，否则用户要上翻才看得到入口）
  const editorRef = useRef<HTMLDivElement | null>(null);
  useEffect(() => {
    if (resolveFor && editorRef.current) {
      editorRef.current.scrollIntoView({ behavior: "smooth", block: "start" });
    }
  }, [resolveFor]);
  // 方向：调用方 / 被调方。既可下拉选已绑定系统，也可手动输入列表外的外部系统名
  // （后端把未绑定名解析为 ext 伪节点：方向可保存，条目按悬空处理、不拦门禁）。
  const [dirCaller, setDirCaller] = useState("");
  const [dirCallee, setDirCallee] = useState("");
  // 合并接口：mergeFor = 当前被操作（将被删除）的重复条目 id；mergeTarget = 选中的主条目 id
  const [mergeFor, setMergeFor] = useState<string | null>(null);
  const [mergeTarget, setMergeTarget] = useState<string>("");
  // 悬空条目：对端系统未绑定代码库——无法在 forge 内闭环，不投影进报告、不拦门禁，
  // 仍展示给人工，并在对应行给出提醒。
  const dangling = data.entries.filter((e) => e.dangling);
  // 各阶段「多代码库」相关验收条款（来自 /api/stages 的生效验收标准，含需求级定制覆盖）。
  // 只保留含「多个代码库 / 跨系统契约」的条款，避免把通用验收项也铺出来。
  const multiClauses = useMemo(
    () =>
      (stages || [])
        .map((s) => ({
          id: s.id,
          name: s.name,
          items: (s.acceptance || []).filter(
            (a) => a.includes("多个代码库") || a.includes("跨系统契约"),
          ),
        }))
        .filter((x) => x.items.length > 0),
    [stages],
  );
  const multiClauseCount = multiClauses.reduce((n, x) => n + x.items.length, 0);
  if (!data.enabled) {
    return (
      <p className="text-[12.5px] text-muted-foreground">
        未启用跨系统交互契约台账（config/sdlc.yaml → sdlc.policies.interaction_ledger.enabled）。
      </p>
    );
  }

  return (
    <div className="space-y-3">
      {/* 概览：条目 / 未闭环 / 归并轮次 / 门禁阶段 */}
      <div className="flex flex-wrap items-center gap-2 rounded-lg border border-border bg-muted/30 px-3 py-2">
        <ArrowLeftRight className="h-4 w-4 text-brand" />
        <span className="text-[12.5px] font-semibold text-foreground">
          {data.total} 条跨系统契约
        </span>
        {data.total === 0 && data.cleared_at ? (
          <Badge className="bg-amber-100 text-amber-700 border-amber-200">已清空 · 待重建</Badge>
        ) : data.pending_items.length > 0 ? (
          <Badge className="bg-amber-100 text-amber-700 border-amber-200">
            {data.pending_items.length} 项待处理
          </Badge>
        ) : (
          <Badge className="bg-emerald-100 text-emerald-700 border-emerald-200">全部闭环</Badge>
        )}
        <span className="text-[11.5px] text-muted-foreground">
          第 {data.revision} 次归并{data.updated_at ? ` · ${data.updated_at.slice(0, 16).replace("T", " ")}` : ""}
        </span>
        <div className="ml-auto flex items-center gap-2">
          {data.consumers.length > 0 && (
            <span className="text-[11px] text-muted-foreground">
              门禁：{data.consumers.join(" / ")}
            </span>
          )}
          <Button size="sm" variant="outline" onClick={onReingest} disabled={busy}>
            {busy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <RefreshCw className="h-3.5 w-3.5" />}
            重新归并
          </Button>
          <Button
            size="sm"
            variant="ghost"
            onClick={onRebuild}
            disabled={busy}
            title="清空当前台账（含已确认），按各系统现有 research 重新生成（契约 ID 重新按自增序号 C-N 派生）。仅在 research 已按新要求（表头 + 方向 + 代码依据）重跑后使用"
          >
            重建台账
          </Button>
          <Button
            size="sm"
            variant="ghost"
            onClick={onClear}
            disabled={busy || (data.total === 0 && !!data.cleared_at)}
            className="text-rose-600 hover:bg-rose-50 hover:text-rose-700"
            title={
              data.total === 0 && data.cleared_at
                ? "台账已是清空状态（清空不会自动回填，重跑 research 后点「重新归并」）"
                : "清空台账（不自动重新入账）：旧文档归档，各系统自 plan 起标为待重跑，重建前门禁会拦住"
            }
          >
            <Eraser className="h-3.5 w-3.5" />
            清空
          </Button>
        </div>
      </div>

      {/* 多代码库验收标准：多库需求下，各阶段确认时须逐条对照的跨系统契约条款。
          来自 /api/stages 的生效验收标准（含需求级定制），只挑含「多个代码库 / 跨系统契约」的项。 */}
      {multiClauseCount > 0 && (
        <div className="rounded-lg border border-border bg-card">
          <button
            type="button"
            onClick={() => setShowAcceptance((v) => !v)}
            className="flex w-full items-center gap-1.5 px-3 py-2 text-left text-[12px] font-semibold text-foreground"
            title="展开 / 收起多代码库验收标准"
          >
            <ClipboardCheck className="h-3.5 w-3.5 text-brand" />
            多代码库验收标准（{multiClauseCount} 条 · 阶段确认时逐条对照）
            {showAcceptance
              ? <ChevronDown className="ml-auto h-3.5 w-3.5 text-muted-foreground" />
              : <ChevronRight className="ml-auto h-3.5 w-3.5 text-muted-foreground" />}
          </button>
          {showAcceptance && (
            <div className="space-y-2.5 border-t border-border px-3 py-2.5">
              <p className="text-[11px] text-muted-foreground">
                台账未闭环（仍有待确认 / 争议条目）时，plan / design 的运行与确认会被拦截；
                条目确认后，各阶段按下列条款验收（research 产出契约表格，design / build 须与已确认条目一致，
                review / test 须核查 / 覆盖）。
              </p>
              {multiClauses.map(({ id, name, items }) => (
                <div key={id}>
                  <div className="text-[11.5px] font-semibold text-muted-foreground">{name}</div>
                  <ul className="mt-1 space-y-1">
                    {items.map((it, i) => (
                      <li key={i} className="flex gap-1.5 text-[11.5px] leading-relaxed text-foreground">
                        <span className="mt-[3px] h-1 w-1 shrink-0 rounded-full bg-brand/60" />
                        <span>{it}</span>
                      </li>
                    ))}
                  </ul>
                </div>
              ))}
            </div>
          )}
        </div>
      )}

      {data.total === 0 && (
        data.cleared_at ? (
          <div className="rounded-lg border border-amber-200 bg-amber-50/60 px-3 py-2.5 text-[12px] leading-relaxed text-amber-900">
            <div className="flex items-center gap-1.5 font-semibold">
              <Eraser className="h-3.5 w-3.5" />
              台账已清空{data.cleared_by ? `（${data.cleared_by}）` : ""}
              <span className="font-normal text-amber-700">
                {data.cleared_at.slice(0, 16).replace("T", " ")}
              </span>
            </div>
            <p className="mt-1">
              清空<strong>不会自动回填</strong>：{data.archived_len
                ? `旧文档已归档（${data.archived_len} 字符，可追溯）`
                : "旧文档无可归档内容"}
              ，各系统已自 plan 起标记为待重跑。
              请先重跑各系统 <b>Research</b>（产出「跨代码库数据交互」章节），再点
              <b>「重新归并」</b>或<b>「重建台账」</b>。
              重建前 plan / design 的契约门禁会拦住运行与确认，避免下游拿不到契约静默通过。
            </p>
          </div>
        ) : (
          <p className="text-[12.5px] text-muted-foreground">
            暂无跨系统交互条目。台账由各系统 <b>Research 确认</b> 后自动从其「跨代码库数据交互」章节
            归并而来；若各系统调研尚未确认，或需求只绑定了一个代码库，则台账为空。
          </p>
        )
      )}

      {/* 悬空条目提醒：对端系统不在绑定列表，只作事实源展示，不进各系统报告 / 不拦门禁 */}
      {dangling.length > 0 && (
        <div className="rounded-lg border border-amber-200 bg-amber-50/60 px-3 py-2.5 text-[12px] leading-relaxed text-amber-900">
          <div className="flex items-center gap-1.5 font-semibold">
            <TriangleAlert className="h-3.5 w-3.5" />
            有 {dangling.length} 条契约的「对端系统」未绑定代码库
          </div>
          <p className="mt-1">
            这些条目（{dangling.map((e) => e.id).join("、")}）的对端系统
            「{dangling.map((e) => e.peer || "待标注").join("、")}」不在本需求绑定的代码库列表中，
            因此<strong>不会投影进任何系统的报告</strong>、也<strong>不会拦截 plan / design 门禁</strong>
            （否则需求会被一条永远无法确认的契约卡住）。若它确属跨系统契约，请先在需求中
            <b>绑定对应代码库</b>，再点「重新归并」使其生效。
          </p>
        </div>
      )}

      {/* 条目表：ID | 对端系统 | 接口/事件 | 契约要点 | 版本 | 状态 | 操作 */}
      {data.total > 0 && (
        <div className="overflow-x-auto rounded-lg border border-border">
          <table className="w-full border-collapse text-[12px]">
            <thead>
              <tr className="bg-muted/40 text-left text-muted-foreground">
                <th className="px-2.5 py-1.5 font-semibold whitespace-nowrap">ID</th>
                <th
                  className="px-2.5 py-1.5 font-semibold whitespace-nowrap"
                  title="展示调用方向「调用方 → 被调方」；右侧（箭头末端）即「对端系统 / 被调方」，契约确认归属该方（调用方只是消费方，不在其待确认清单出现）。方向来自契约里声明的「方向：」，未声明则标「方向待标注」"
                >
                  调用方向（对端系统）
                </th>
                <th className="px-2.5 py-1.5 font-semibold whitespace-nowrap">接口/事件</th>
                <th className="px-2.5 py-1.5 font-semibold">契约要点</th>
                <th className="px-2.5 py-1.5 font-semibold whitespace-nowrap">版本</th>
                <th className="px-2.5 py-1.5 font-semibold whitespace-nowrap">状态</th>
                <th className="sticky right-0 z-10 border-l border-border bg-card px-2.5 py-1.5 font-semibold whitespace-nowrap">
                  操作
                </th>
              </tr>
            </thead>
            <tbody>
              {data.entries.map((e: LedgerEntry) => {
                const meta = STATUS_META[e.status] || STATUS_META.draft;
                // 清洗 markdown 噪声（**加粗** / 反引号）后再判定方向，避免「** →」这类脏文本
                const caller = cleanSysName(e.caller);
                const callee = cleanSysName(e.callee);
                // 与后端 direction_complete 同口径：以解析出的系统 id 为准（两侧都有 id 才算方向齐备）。
                // 只看名字会把「外部三方伪节点」（有名字无绑定）误判为方向齐备，掩盖待补正状态。
                const hasDir = !!(e.caller_id && e.callee_id);
                // 展示口径与后端 _direction 一致：caller/callee 名字齐全即显示「调用方 → 被调方」，
                // 名字缺失才退回「peer（方向待标注）」——否则旧数据（名字在、id 缺）会错显示 peer 列的残留值
                const hasNames = !!(caller && callee);
                const detailHasEvidence = (e.detail || "").includes("证据");
                // 是否需要人工处理：争议 / 缺方向 / 缺证据 → 才出现按钮；否则视为已自动闭环
                const needsAction = e.status === "conflict" || !hasDir || !detailHasEvidence;
                return (
                  <tr key={e.id} className="border-t border-border align-top">
                    <td className="px-2.5 py-1.5 whitespace-nowrap">
                      <div className="font-mono text-[11px] text-muted-foreground" title="契约唯一键 C-N（自增序号）：依赖/链路关系见「调用方 → 被调方」列，不编码进 ID">
                        {e.id}
                      </div>
                    </td>
                    <td className="px-2.5 py-1.5 whitespace-nowrap">
                      {hasNames ? (
                        <span
                          className="inline-flex items-center gap-1"
                          title={hasDir
                            ? "调用方向（来自契约里声明的「方向：调用方 → 被调方」）；箭头末端为「对端系统 / 被调方」，契约确认归属该方"
                            : "方向已声明，但对端尚未解析到绑定的代码库（外部系统或名称不匹配）——点「补正」或重新归并后可闭环"}
                        >
                          <span className="text-foreground">{caller}</span>
                          <ArrowRight className="h-3 w-3 text-muted-foreground" />
                          <span className="inline-flex items-center gap-1 font-semibold text-foreground">
                            {callee}
                            <span className="rounded bg-brand/10 px-1 py-0.5 text-[9px] font-medium leading-none text-brand">
                              对端·被调方
                            </span>
                          </span>
                        </span>
                      ) : (
                        <span
                          className={
                            e.status === "confirmed"
                              ? "inline-flex items-center gap-1 text-muted-foreground"
                              : "inline-flex items-center gap-1 text-amber-600"
                          }
                          title={
                            e.status === "confirmed"
                              ? "已确认：契约未声明方向，但已人工确认接受（方向非必填项）"
                              : "契约要点里未声明「方向：调用方 → 被调方」，系统无法判定谁调谁（不会按产出方猜）"
                          }
                        >
                          {e.status !== "confirmed" && <TriangleAlert className="h-3 w-3" />}
                          {e.peer || "待标注"}（方向待标注）
                        </span>
                      )}
                      {e.dangling ? (
                        <div
                          className={
                            e.status === "confirmed"
                              ? "mt-1 inline-flex max-w-[180px] items-center gap-1 rounded bg-muted px-1.5 py-0.5 text-[10px] font-medium text-muted-foreground"
                              : "mt-1 inline-flex max-w-[180px] items-center gap-1 rounded bg-amber-100 px-1.5 py-0.5 text-[10px] font-medium text-amber-800"
                          }
                          title={
                            e.status === "confirmed"
                              ? "已确认：对端系统未绑定代码库，已接受该契约（不投影进报告 / 不拦门禁）；如需闭环请绑定对端代码库后重新归并"
                              : "对端系统未绑定代码库：此契约不会投影进任何系统报告、也不拦门禁（须先绑定对端代码库再重新归并）"
                          }
                        >
                          {e.status !== "confirmed" && <TriangleAlert className="h-3 w-3" />}
                          对端未绑定{e.status === "confirmed" ? "（已确认）" : ""}
                        </div>
                      ) : null}
                    </td>
                    <td className="px-2.5 py-1.5 align-top">
                      <div className="max-w-[200px] break-words font-mono text-[11.5px] text-foreground">
                        {renderRich(e.iface)}
                      </div>
                    </td>
                    <td className="px-2.5 py-1.5 align-top">
                      <div className="max-w-[340px] break-words text-foreground">
                        {renderRich(dedupeIfaceInDetail(e.detail || "", e.iface))}
                      </div>
                      {(e.evidence && e.evidence.length > 0 && !detailHasEvidence) ? (
                        <div className="mt-1 max-w-[340px] break-all text-[10.5px] text-muted-foreground">
                          代码依据：{e.evidence.join("、")}
                        </div>
                      ) : (!e.evidence || e.evidence.length === 0) ? (
                        <div className="mt-1 text-[10.5px] text-amber-600">
                          ⚠ 缺代码依据：须从对端 DTO / 请求体定义或校验逻辑补出处后方可确认
                        </div>
                      ) : null}
                    </td>
                    <td className="px-2.5 py-1.5 text-muted-foreground whitespace-nowrap">v{e.version}</td>
                    <td className="px-2.5 py-1.5 whitespace-nowrap">
                      <span className={`inline-flex items-center rounded border px-1.5 py-0.5 text-[10.5px] font-semibold ${meta.cls}`}>
                        {meta.label}
                      </span>
                    </td>
                    <td className="sticky right-0 z-10 border-l border-border bg-card px-2.5 py-1.5 whitespace-nowrap">
                      <div className="flex items-center gap-1">
                        {e.status === "confirmed" ? null : needsAction ? (
                          <Button
                            size="sm"
                            variant="primary"
                            disabled={busy}
                            onClick={() => {
                              setResolveFor(e.id);
                              setDirCaller(cleanSysName(e.caller) || "");
                              setDirCallee(cleanSysName(e.callee) || "");
                              setResolution(stripDirectionClause(e.detail || ""));
                              setIfaceInput(e.iface || "");
                              setEditorMode(e.status === "conflict" ? "resolve" : "fix");
                            }}
                            title={e.status === "conflict"
                              ? "双方描述不一致：填写统一后的契约（版本 +1，对端系统 plan 起标待重跑）"
                              : "契约缺方向 / 证据：补齐后确认（版本 +1，对端系统 plan 起标待重跑）"}
                          >
                            {e.status === "conflict" ? "裁决" : "补正"}
                          </Button>
                        ) : (
                          <Button
                            size="sm"
                            variant="primary"
                            disabled={busy}
                            onClick={() => onConfirmEntry(e.id)}
                            title="该契约方向 / 证据已齐备，点此确认（确认后归属对端系统 / 被调方，下游即可放行；不涨版本、不打扰对端）"
                          >
                            <CheckCircle2 className="h-3.5 w-3.5" />
                            确认契约
                          </Button>
                        )}
                        <Button
                          size="sm"
                          variant="ghost"
                          disabled={busy}
                          onClick={() => {
                            setResolveFor(e.id);
                            setDirCaller(cleanSysName(e.caller) || "");
                            setDirCallee(cleanSysName(e.callee) || "");
                            setResolution(stripDirectionClause(e.detail || ""));
                            setIfaceInput(e.iface || "");
                            setEditorMode("edit");
                          }}
                          className="text-muted-foreground hover:bg-slate-100 hover:text-slate-700"
                          title="编辑契约内容（接口名 / 方向 / 契约要点）：只改内容、不顺带确认；保存后版本 +1，对端系统自 plan 起待重跑，下游文档里的旧投影与该条目的引用会一并摘除"
                        >
                          <Pencil className="h-3.5 w-3.5" />
                        </Button>
                        <Button
                          size="sm"
                          variant="ghost"
                          disabled={busy}
                          onClick={() => onDeleteEntry(e.id, e.status === "confirmed")}
                          className="text-muted-foreground hover:bg-rose-50 hover:text-rose-600"
                          title={
                            e.status === "confirmed"
                              ? "删除该条目：它已确认，删除等于单方面废弃一条已对齐的契约，全部系统将自 plan 起标为待重跑"
                              : "删除该条目（ID 由内容派生：若 research 仍声明该契约，重新归并会以同一 ID 回归）"
                          }
                        >
                          <Trash2 className="h-3.5 w-3.5" />
                        </Button>
                        <Button
                          size="sm"
                          variant="ghost"
                          disabled={busy || mergeFor !== null}
                          onClick={() => { setMergeFor(e.id); setMergeTarget(""); }}
                          className="text-muted-foreground hover:bg-sky-50 hover:text-sky-600"
                          title="合并接口：选中后将本条并入另一条「同一接口」的契约（保留目标条目的接口名，删除本条并合并要点/依据/来源）"
                        >
                          <ArrowLeftRight className="h-3.5 w-3.5" />
                        </Button>
                      </div>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}

      {/* 契约补正 / 修订编辑器：方向 = 调用方 / 被调方，既可下拉选已绑定代码库，
          也可手动输入列表外的外部系统名（三方渠道 / 终端等）；其余契约要点
          （字段 / 时机 / 幂等 / 证据）在下方文本框补充。
          方向值 + 文本框内容合成 `方向：A → B；…` 作为 resolution 提交。 */}
      {resolveFor && (() => {
        const e = data.entries.find((x) => x.id === resolveFor);
        if (!e) return null;
        const sides = conflictSides(e);
        // 下拉选项：已绑定代码库系统名 + 该条目的来源 / 对端（防 systems 为空时无从选择）
        const sysNames = Array.from(
          new Set(
            [
              ...(data.systems || []).map((s) => s.name),
              e.source,
              e.peer,
            ].filter(Boolean) as string[],
          ),
        );
        const cName = cleanSideName(dirCaller);
        const dName = cleanSideName(dirCallee);
        const dirClause = cName && dName ? `方向：${cName} → ${dName}` : "";
        const composed = [dirClause, stripDirectionClause(resolution)]
          .filter(Boolean)
          .join("；");
        const isFix = editorMode === "fix";
        const isEdit = editorMode === "edit";
        const dirMissing = !(cName && dName);
        // 后端证据门禁校验的是「即将提交的裁决文本」final_detail，故预警也以 composed
        // 为准：用户在下方补了 `证据：…` 应立即消掉警告，不能只看原条目。
        const CODE_EVIDENCE_RE = /证据\s*[:：]|\.(?:java|kt|py|tsx?|jsx?|go|xml|ya?ml|sql)\b/;
        const submittedHasEvidence = CODE_EVIDENCE_RE.test(composed);
        // 原契约带依据时后端会自动继承（mixin_confirm 的证据继承），无需重复粘贴。
        const originalHasEvidence = !!((e.evidence && e.evidence.length > 0)
          || CODE_EVIDENCE_RE.test(e.detail || ""));
        const hasEvC = submittedHasEvidence || originalHasEvidence;
        // 历史「已确认但无依据」条目（旧提示词产物）：只补方向 / 接口名、契约正文未改
        // → 后端存量豁免放行。此时不能显示「提交会被拦」的警告，改为说明性引导。
        const bodyChanged = stripDirectionClause(resolution).trim()
          !== stripDirectionClause(e.detail || "").trim();
        const legacyWaived = e.status === "confirmed" && !originalHasEvidence && !bodyChanged;
        return (
          <div ref={editorRef} className="rounded-lg border border-amber-200 bg-amber-50/60 p-3 space-y-2">
            <div className="flex items-center gap-1.5 text-[12px] font-semibold text-amber-800">
              <Scale className="h-3.5 w-3.5" />
              {isFix
                ? "补正契约条目"
                : isEdit
                  ? "编辑契约条目（接口/事件名称 / 方向 / 契约要点）"
                  : "修订契约条目（可改接口/事件名称 / 方向 / 对端）"} {e.id}
              {e.iface ? <span className="font-mono text-[11px] text-amber-700">· {e.iface}</span> : null}
            </div>
            {sides.length > 0 ? (
              <ul className="space-y-1">
                {sides.map(([sys, text]) => (
                  <li key={sys} className="text-[11.5px] text-foreground">
                    <span className="font-semibold">{sys}</span>：{text}
                  </li>
                ))}
              </ul>
            ) : (
              <p className="text-[11.5px] text-muted-foreground">当前契约：{renderRich(dedupeIfaceInDetail(e.detail || "", e.iface))}</p>
            )}

            {/* 方向：既可从已绑定系统下拉选，也可手动输入列表外的外部系统名 */}
            <div className="grid grid-cols-2 gap-2 items-start">
              <SystemCombobox
                label="调用方（发起方 / MQ producer）"
                value={dirCaller}
                onChange={setDirCaller}
                options={sysNames}
                listId="ledger-dir-caller-options"
                placeholder="选择或输入调用方系统名"
              />
              <SystemCombobox
                label="被调方（接口提供方 / MQ consumer）"
                value={dirCallee}
                onChange={setDirCallee}
                options={sysNames}
                listId="ledger-dir-callee-options"
                placeholder="选择或输入被调方系统名"
              />
            </div>

            {/* 接口/事件名称：可改写（如去掉「（待定）」标注、统一 URL 与方法名）；
                方向已定但名称还带「待定」会误导下游阶段，故放开编辑 */}
            <label className="space-y-1">
              <span className="text-[11.5px] font-semibold text-amber-900">接口/事件名称</span>
              <input
                value={ifaceInput}
                onChange={(ev) => setIfaceInput(ev.target.value)}
                placeholder="如 POST /pos/pay、topic: order.paid、余额查询接口"
                className="w-full rounded-md border border-border bg-card px-2 py-1.5 text-[12px] outline-none focus:border-brand"
              />
            </label>

            {(!hasEvC || dirMissing || legacyWaived) && (
              <div className="space-y-1 rounded-md border border-amber-300 bg-amber-100/70 p-2">
                <div className="text-[11.5px] font-semibold text-amber-900">
                  {isFix ? "待补齐项：" : "提交提示："}
                </div>
                {dirMissing && (
                  <div className="text-[11.5px] text-amber-900">
                    ⚠ 缺少调用方向：请在上方选择或手动输入「调用方」与「被调方」（Controller 侧为被调方、Feign 客户端侧为调用方；MQ producer 为调用方、consumer 为被调方；列表外的外部系统可直接输入名称）
                  </div>
                )}
                {!hasEvC && !legacyWaived && (
                  <div className="text-[11.5px] text-amber-900">
                    ⚠ 缺少代码依据：请在下方补充 <code className="rounded bg-amber-50 px-1">证据：&lt;相对路径&gt;:&lt;类名/方法&gt;</code>
                    （字段须取自对端 DTO / 请求体定义或校验逻辑）
                  </div>
                )}
                {legacyWaived && (
                  <div className="text-[11.5px] text-amber-900">
                    ℹ 此条为历史已确认契约、未附代码依据：<strong>仅补调用方向 / 改接口名可直接提交</strong>；
                    若要改写契约要点（字段 / 时机 / 幂等），请一并补上{" "}
                    <code className="rounded bg-amber-50 px-1">证据：&lt;相对路径&gt;:&lt;类名/方法&gt;</code>。
                  </div>
                )}
              </div>
            )}
            <p className="text-[11.5px] text-amber-900">
              以<strong>事实代码</strong>为准：仅改措辞可不重复粘贴证据（自动沿用原出处）。
              {isEdit
                ? "保存后：版本 +1、对端系统自 plan 起待重跑，下游文档里该条目的旧投影与 [C-x] 引用会一并摘除；这是纯编辑，不会顺带确认。"
                : "改动后会版本 +1 并对端 plan 起标待重跑、评审范围签名失效。"}
            </p>
            <textarea
              value={resolution}
              onChange={(ev) => setResolution(ev.target.value)}
              rows={4}
              placeholder="字段：orderNo/amount（PayDeductReq）；时机：…；幂等：…；证据：pay-api/src/main/java/…/PayDeductReq.java（调用方向请在上方选择或手动输入，无需在此重复）"
              className="w-full rounded-md border border-border bg-card px-2 py-1.5 text-[12px] outline-none focus:border-brand"
            />
            <div className="flex items-center gap-2">
              <Button
                size="sm"
                disabled={busy || (!composed.trim() && !(ifaceInput.trim() && ifaceInput.trim() !== (e.iface || "")))}
                onClick={async () => {
                  // 服务端成功后才清空：失败保留手输的契约正文 / 接口名 / 方向供重试
                  const ok = isEdit
                    ? await onEditEntry(e.id, {
                        detail: composed.trim() || null,
                        iface: ifaceInput.trim() || null,
                        // 方向单独传：后端据此重算 caller/callee/pair，并把正文里的方向子句
                        // 统一替换为新值；没填就沿用条目既有方向。
                        direction: dirClause ? `${cName} → ${dName}` : null,
                      })
                    : await onResolveEntry(e.id, composed.trim(), ifaceInput.trim() || null);
                  if (!ok) return;
                  setResolveFor(null);
                  setResolution("");
                  setIfaceInput("");
                  setDirCaller("");
                  setDirCallee("");
                }}
              >
                {isFix ? "补正并确认" : isEdit ? "保存修改（版本 +1）" : "提交修订（版本 +1）"}
              </Button>
              <Button size="sm" variant="ghost" onClick={() => { setResolveFor(null); setResolution(""); setIfaceInput(""); setDirCaller(""); setDirCallee(""); }}>
                取消
              </Button>
            </div>
          </div>
        );
      })()}

      {/* 合并接口：把一条「其实是同一个接口」的契约并入另一条（保留目标接口名，删除本条并合并要点/依据/来源）。
          用于兜底：REST 接口已统一按 path 标识，但个别 research 仍只给类名.方法名、与纯 path 条目无法自动归并时，人工点合并。 */}
      {mergeFor && (() => {
        const dup = data.entries.find((x) => x.id === mergeFor);
        if (!dup) return null;
        const targets = (data.entries || []).filter((x) => x.id !== mergeFor);
        return (
          <div className="rounded-lg border border-sky-200 bg-sky-50/60 p-3 space-y-2">
            <div className="flex items-center gap-1.5 text-[12px] font-semibold text-sky-800">
              <ArrowLeftRight className="h-3.5 w-3.5" />
              合并接口：将 <span className="font-mono">{dup.id}</span>（{renderRich(dup.iface)}）并入另一条
            </div>
            <div className="flex items-center gap-2">
              <select
                value={mergeTarget}
                onChange={(ev) => setMergeTarget(ev.target.value)}
                className="flex-1 rounded-md border border-border bg-card px-2 py-1.5 text-[12px] outline-none focus:border-brand"
              >
                <option value="">选择保留的主条目（接口名沿用它）…</option>
                {targets.map((t) => (
                  <option key={t.id} value={t.id}>
                    {t.id} · {t.iface}
                  </option>
                ))}
              </select>
            </div>
            <p className="text-[11.5px] text-muted-foreground">
              合并后：主条目保留其接口名，{dup.id} 的契约要点 / 代码依据 / 来源系统并入主条目，{dup.id} 删除（编号不复用）；
              若任一曾确认，主条目回落待重确认、全部系统自 plan 起标待重跑。
            </p>
            <div className="flex items-center gap-2">
              <Button
                size="sm"
                disabled={busy || !mergeTarget}
                onClick={async () => {
                  // 失败保留已选的合并目标，用户可直接重试
                  const ok = await onMergeEntry(mergeTarget, mergeFor);
                  if (!ok) return;
                  setMergeFor(null);
                  setMergeTarget("");
                }}
              >
                确认合并
              </Button>
              <Button size="sm" variant="ghost" onClick={() => { setMergeFor(null); setMergeTarget(""); }}>
                取消
              </Button>
            </div>
          </div>
        );
      })()}

      {/* 真正需要人工处理的条目（争议 / 缺方向 / 缺证据）；无争议的干净契约已自动闭环，不在此列 */}
      {data.pending_items.length > 0 && (
        <div className="space-y-2">
          <div className="flex items-center gap-1.5 text-[12px] font-semibold text-amber-700">
            <TriangleAlert className="h-3.5 w-3.5" />
            待处理条目（争议 / 缺方向 / 缺证据；未闭环前接口提供方的 plan / design 会被拦截）
            <span
              className="ml-1 font-normal text-[11px] text-muted-foreground"
              title="待确认事项归接口提供方（被调方）：契约由提供方定义与确认；调用方只是消费方，契约确认后经投影送达其各阶段，不在其待确认清单中出现"
            >
              待确认项归接口提供方（被调方）
            </span>
          </div>
          {data.pending_items.map((p, i) => (
            <PendingItemCard
              key={`${p.text}-${i}`}
              item={p}
              disabled={busy}
              onConfirm={(text, input) => onConfirm(text, input)}
            />
          ))}
        </div>
      )}

      {/* 已确认条目（含无争议自动闭环的干净契约）：默认折叠；需改对端/方向时进入修订编辑器 */}
      {(data.entries || []).some((e) => e.status === "confirmed") && (
        <div className="space-y-2">
          <button
            type="button"
            onClick={() => setShowConfirmed((v) => !v)}
            className="flex items-center gap-1.5 text-[12px] font-semibold text-emerald-700"
          >
            <CheckCircle2 className="h-3.5 w-3.5" />
            已确认 {(data.entries || []).filter((e) => e.status === "confirmed").length} 条
            {showConfirmed ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronRight className="h-3.5 w-3.5" />}
          </button>
          {showConfirmed &&
            (data.entries || [])
              .filter((e) => e.status === "confirmed")
              .map((e) => {
                const cC = cleanSysName(e.caller);
                const dC = cleanSysName(e.callee);
                const danglingC = e.dangling;
                return (
                  <div
                    key={e.id}
                    className="rounded-lg border border-emerald-300/60 bg-emerald-50/40 p-3 space-y-1.5"
                  >
                    <div className="flex items-center gap-1.5 text-[12px] font-bold text-emerald-700">
                      <Check className="h-3.5 w-3.5" />
                      {e.id} · {e.iface}
                    </div>
                    <div className="flex items-center gap-1 text-[12px] text-foreground">
                      <span>{cC || "—"}</span>
                      <ArrowRight className="h-3 w-3 text-muted-foreground" />
                      <span className="inline-flex items-center gap-1 font-semibold">
                        {dC || "—"}
                        <span className="rounded bg-brand/10 px-1 py-0.5 text-[9px] font-medium leading-none text-brand">
                          对端·被调方
                        </span>
                      </span>
                      {danglingC && (
                        <span className="ml-1 rounded bg-muted px-1.5 py-0.5 text-[10px] text-muted-foreground">
                          对端未绑定（外部系统）
                        </span>
                      )}
                    </div>
                    <p className="text-[11.5px] leading-5 text-muted-foreground">
                      {renderRich(dedupeIfaceInDetail(e.detail || "", e.iface))}
                    </p>
                    <div className="flex items-center gap-2 pt-0.5">
                      <Button
                        size="sm"
                        variant="outline"
                        disabled={busy}
                        onClick={() => {
                          setResolveFor(e.id);
                          setDirCaller(cleanSysName(e.caller) || "");
                          setDirCallee(cleanSysName(e.callee) || "");
                          setResolution(stripDirectionClause(e.detail || ""));
                          setIfaceInput(e.iface || "");
                          setEditorMode("resolve");
                        }}
                        title="修订契约：可改正「接口/事件名称 / 方向 / 对端系统」与契约要点（版本 +1，对端系统 plan 起标待重跑）"
                      >
                        <Pencil className="h-3 w-3" />
                        修订契约（改接口/方向）
                      </Button>
                    </div>
                  </div>
                );
              })}
        </div>
      )}
    </div>
  );
}
