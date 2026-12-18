import { useEffect, useMemo, useRef, useState } from "react";
import {
  ArrowLeftRight, ArrowRight, Check, CheckCircle2, ChevronDown, ChevronRight, ClipboardCheck,
  Eraser, EyeOff, Hourglass, Inbox, Loader2, Pencil, RefreshCw, Scale, Trash2,
  TriangleAlert, Waypoints,
} from "lucide-react";
import { cn } from "../lib/utils";
import { usePlane } from "../lib/plane";
import { Badge, Button } from "./ui";
import { PendingItemCard } from "./PendingItemCard";
import { SystemCombobox } from "./SystemCombobox";
import { renderRich, cleanSysName } from "../lib/richText";
import type {
  InteractionLedger, LedgerCandidate, LedgerEntry, LedgerEntryStatus, LedgerUnregistered,
  LedgerVerdict, StageInfo,
} from "../lib/api";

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

// 三态结论的样式：全表唯一的判据（后端 verdict.state）。
const VERDICT_META: Record<LedgerVerdict["state"], { cls: string }> = {
  confirmed: { cls: "bg-emerald-100 text-emerald-700 border-emerald-200" },
  pending: { cls: "bg-amber-100 text-amber-700 border-amber-200" },
  problem: { cls: "bg-rose-100 text-rose-700 border-rose-200" },
};

// 旧响应（缺 verdict 字段）的兜底结论：只用于兼容，不参与判定。
function fallbackVerdict(e: LedgerEntry): LedgerVerdict {
  const state = e.status === "confirmed" ? "confirmed" : e.status === "conflict" ? "problem" : "pending";
  return {
    state,
    label: STATUS_META[e.status]?.label || "待确认",
    reason: (e.missing && e.missing.length ? "待补齐：" + e.missing.join("、") : ""),
    action: "",
    iface: { kind: "", key: "", verified: null, note: "" },
    sides: {},
    caller: { id: e.caller_id || "", name: e.caller || "" },
    callee: { id: e.callee_id || "", name: e.callee || "" },
    dangling: !!e.dangling,
    confirmed_by: "",
  };
}

// 候选条目的「为什么还不算契约」：单侧依据 / 有库不可查 / 代码中查不到（疑似杜撰）。
const CANDIDATE_META: Record<string, { label: string; cls: string }> = {
  single: { label: "单侧依据", cls: "bg-amber-100 text-amber-700 border-amber-200" },
  unreadable: { label: "有库不可查", cls: "bg-sky-100 text-sky-700 border-sky-200" },
  absent: { label: "代码中查不到", cls: "bg-rose-100 text-rose-700 border-rose-200" },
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
  onConfirmEntry, onResolveEntry, onMergeEntry, onEditEntry, onRejudge, stages,
  onPromoteCandidate, onDismissCandidate, onSetScope, onScanUnregistered,
  onDecideUnregistered,
}: {
  data: InteractionLedger;
  busy?: boolean;
  onConfirm: (text: string, input?: string) => void;
  onReingest: () => void;
  /** 按各系统现有 research 重建台账（清空既有条目，含已确认；旧文档会归档） */
  onRebuild: () => void;
  /** 清空台账：只清空、不自动重新入账（弃用旧契约 / 想从零维护时用） */
  onClear: () => void;
  /** 按「双方系统代码佐证」口径校准存量条目状态（先预览影响面，确认后落库） */
  onRejudge?: () => void;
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
  /** 候选 → 正式契约（人工背书）；返回是否成功 */
  onPromoteCandidate?: (candidateId: string) => Promise<boolean> | boolean;
  /** 忽略一条候选（本就不是契约，重跑 research 会重新列出） */
  onDismissCandidate?: (candidateId: string) => Promise<boolean> | boolean;
  /** 人工改判「是否属于本需求范围」：链路判定只是提示，人可以改回来（auto = 交回链路） */
  onSetScope?: (entryId: string, scope: "in" | "out" | "auto") => Promise<boolean> | boolean;
  /**
   * 代码反查「台账漏写」的交互（只读提示）。要 walk 全部绑定仓库，冷启动数秒，
   * 因此做成按需触发，不并进打开面板时的台账读取。
   */
  onScanUnregistered?: (force?: boolean) => Promise<LedgerUnregistered | null>;
  /**
   * 漏写清单的人工决定：采纳（要补录）/ 忽略（确认不是漏写）/ 撤销。
   * 没有这个动作，「反查提示准不准」永远没有分母（discover_adopt_rate）。
   */
  onDecideUnregistered?: (
    item: { kind?: string; caller_id?: string; callee_id?: string; iface: string },
    decision: "adopted" | "ignored" | "clear",
  ) => Promise<LedgerUnregistered | null>;
}) {
  // 校准/重建要读本机源码，控制面实例没有这个能力（服务端 501）。
  const { executionAvailable } = usePlane();
  const [showConfirmed, setShowConfirmed] = useState(false);
  // 候选池默认收起：它是「这条为什么还不算契约」的解释入口，但默认铺开会把主表挤下去，
  // 让首屏看起来像一堆「问题」。标题上带条数，需要的人点开即可。
  const [showCandidates, setShowCandidates] = useState(false);
  // 诊断（悬空 / 覆盖矩阵 / 疑似重复）：默认收起。这些是「调研是否漏了」的机器推测，
  // 不是契约本身；和主表平铺在一起时，用户要在一屏里同时消化事实与推测。
  const [showDiagnostics, setShowDiagnostics] = useState(false);
  // 代码反查结果：null = 还没扫过（只显示按钮），扫过才展示统计与清单。
  // 与台账数据分开存：它是一次显式动作的结果，刷新台账（入账 / 确认）不该把它清掉。
  const [scan, setScan] = useState<LedgerUnregistered | null>(null);
  const [scanning, setScanning] = useState(false);
  // 「与需求无关」的条目：默认折叠。它们不是错，只是不属于本次需求——
  // 平铺会把范围内的几条挤散，用户还得逐条判断哪条跟自己有关。
  const [showOutOfScope, setShowOutOfScope] = useState(false);
  // 契约要点常含「字段 / 方向 / 时机 / 幂等 / 补偿 / 证据」数百字，整段铺开会撑爆行高。
  // 默认 3 行截断，按条目 id 记录展开态——只影响展示，不碰底层数据。
  const [expandedDetails, setExpandedDetails] = useState<Set<string>>(new Set());
  // 多代码库验收标准默认收起：条款是参考性长文本，一进面板就铺开会挤掉条目表首屏；
  // 标题里已带条款数，需要逐条对照时点一下即可展开（与「已确认 N 条」同一折叠交互）。
  const [showAcceptance, setShowAcceptance] = useState(false);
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
  // 合并面板与编辑器同理：它渲染在表格之后（条目多时远在视口外），点开必须主动滚到它，
  // 否则「点了没反应」——这正是用户报的「合并功能不可用」。
  const mergeRef = useRef<HTMLDivElement | null>(null);
  useEffect(() => {
    if (mergeFor && mergeRef.current) {
      mergeRef.current.scrollIntoView({ behavior: "smooth", block: "center" });
    }
  }, [mergeFor]);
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
  // 旧口径遗留条目（状态=已确认，但既无双方代码佐证、也无人工背书）——由后端派生
  // （rejudge_needed），前端只做计数与提示，不自己判断「谁算旧口径」。
  const rejudgeNeeded = useMemo(
    () => data.entries.filter((e) => e.rejudge_needed).length,
    [data.entries],
  );
  // 三态计数：以后端 counts 为准（与门禁同一口径）；旧响应按 verdict 现算
  const counts = useMemo(() => {
    if (data.counts) return data.counts;
    const out = { confirmed: 0, pending: 0, problem: 0 };
    for (const e of data.entries) out[e.verdict?.state ?? fallbackVerdict(e).state] += 1;
    return out;
  }, [data.counts, data.entries]);
  // 按需求范围分组：主表只放本次需求内的契约；无关的折叠等人工确认（可一键纳入）
  const outOfScope = useMemo(() => data.entries.filter((e) => e.scope === "out"), [data.entries]);
  const visibleEntries = useMemo(() => data.entries.filter((e) => e.scope !== "out"), [data.entries]);
  // 需求链路（research 声明的业务流）：台账的骨架。相关性按「落在链路第几跳」判，
  // 没有链路声明时才退回标题特征词（弱判据）。
  const chains = useMemo(() => data.scope?.chains ?? [], [data.scope?.chains]);
  // 诊断里的可看项（悬空 + 疑似重复）：只用来在按钮上提示「有没有值得一看的推测」
  const diagCount = dangling.length + (data.suspects?.length ?? 0);
  if (!data.enabled) {
    return (
      <p className="text-[13px] text-muted-foreground">
        未启用跨系统交互契约台账（config/sdlc.yaml → sdlc.policies.interaction_ledger.enabled）。
      </p>
    );
  }

  return (
    <div className="space-y-3">
      {/* 概览：条目 / 未闭环 / 归并轮次 / 门禁阶段 */}
      <div className="flex flex-wrap items-center gap-2 rounded-lg border border-border bg-muted/30 px-3 py-2">
        <ArrowLeftRight className="h-4 w-4 text-brand" />
        <span className="text-[13px] font-semibold text-foreground">
          {data.total} 条跨系统契约
        </span>
        {data.total === 0 && data.cleared_at ? (
          <Badge className="bg-amber-100 text-amber-700 border-amber-200">已清空 · 待重建</Badge>
        ) : data.total === 0 && (data.candidate_count ?? 0) > 0 ? (
          <Badge className="bg-sky-100 text-sky-700 border-sky-200">
            {data.candidate_count} 条候选 · 待转正
          </Badge>
        ) : data.total === 0 ? (
          <Badge className="bg-muted text-muted-foreground border-border">暂无契约</Badge>
        ) : (
          <>
            {/* 三态计数直接铺开：这比「全部闭环 / N 项待处理」更能说明台账现在到底卡在哪 */}
            {counts.problem > 0 && (
              <Badge className="bg-rose-100 text-rose-700 border-rose-200">
                {counts.problem} 条有问题
              </Badge>
            )}
            {counts.pending > 0 && (
              <Badge className="bg-amber-100 text-amber-700 border-amber-200">
                {counts.pending} 条待确认
              </Badge>
            )}
            {counts.confirmed > 0 && (
              <Badge className="bg-emerald-100 text-emerald-700 border-emerald-200">
                {counts.confirmed} 条已确认
              </Badge>
            )}
            {data.phase === "provisional" && (
              <Badge
                className="bg-muted text-muted-foreground border-border"
                title="还有系统没完成 research 调研：这是门禁的时序原因，不是这几条契约不可信——条目结论仍按代码事实给出"
              >
                待定稿
              </Badge>
            )}
          </>
        )}
        <span className="text-[12px] text-muted-foreground">
          {data.revision > 0 ? `第 ${data.revision} 次归并` : "尚未归并"}
          {data.updated_at ? ` · ${data.updated_at.slice(0, 16).replace("T", " ")}` : ""}
        </span>
        <div className="ml-auto flex items-center gap-2">
          {data.consumers.length > 0 && (
            <span className="text-[11px] text-muted-foreground">
              门禁：{data.consumers.join(" / ")}
            </span>
          )}
          {rejudgeNeeded > 0 && onRejudge && (
            <Button
              size="sm"
              variant="outline"
              onClick={onRejudge}
              disabled={busy || !executionAvailable}
              className="text-amber-700 border-amber-300 hover:bg-amber-50"
              title="按「双方系统代码佐证」口径校准存量条目：先预览哪些已确认会回落待确认，确认后才落库（人工确认过的条目不会被推翻）"
            >
              <Scale className="h-3.5 w-3.5" />
              校准 {rejudgeNeeded} 条旧口径确认
            </Button>
          )}
          <Button
            size="sm"
            variant="ghost"
            onClick={() => setShowDiagnostics((v) => !v)}
            aria-expanded={showDiagnostics}
            className={cn("gap-1", showDiagnostics && "bg-muted/60")}
            title="诊断（悬空条目 / 系统对覆盖 / 疑似重复）：机器的推测，不是契约本身，默认收起"
          >
            {showDiagnostics ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronRight className="h-3.5 w-3.5" />}
            诊断{diagCount > 0 ? `（${diagCount}）` : ""}
          </Button>
          <Button size="sm" variant="outline" onClick={onReingest} disabled={busy}>
            {busy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <RefreshCw className="h-3.5 w-3.5" />}
            重新归并
          </Button>
          <Button
            size="sm"
            variant="ghost"
            onClick={onRebuild}
            disabled={busy || !executionAvailable}
            title="清空当前台账（含已确认），按各系统现有 research 重新生成（契约 ID 重新按自增序号 C-N 派生）。仅在 research 已按新要求（表头 + 方向 + 代码依据）重跑后使用"
          >
            重建台账
          </Button>
          <Button
            size="sm"
            variant="ghost"
            onClick={onClear}
            disabled={busy || (data.total === 0 && (data.candidate_count ?? 0) === 0)}
            className="text-rose-600 hover:bg-rose-50 hover:text-rose-700"
            title={
              data.total === 0 && (data.candidate_count ?? 0) === 0
                ? (data.cleared_at
                    ? "台账已是清空状态（清空不会自动回填，重跑 research 后点「重新归并」）"
                    : "台账为空，没有可清空的契约")
                : "清空台账（不自动重新入账）：旧文档归档，各系统自 plan 起标为待重跑，重建前门禁会拦住"
            }
          >
            <Eraser className="h-3.5 w-3.5" />
            清空
          </Button>
        </div>
      </div>

      {/* 需求链路 = 台账的骨架。
          research 显式声明的业务流（`flow X = A → B → C`）就是本次需求的实现路径，
          契约按「落在第几跳」归属——这才是相关性判据。用标题关键词判是错的：需求多是
          新功能，实现路径在存量代码里压根不存在，标题词自然不会出现在「订单系统 →
          支付系统 /api/pay/sync」这种契约里（真实案例 f50f55f4）。
          没有链路声明（老文档）时才退回标题特征词，并在下方写明判据较弱。 */}
      {(chains.length > 0 || data.scope?.terms?.basis === "title") && (
        <div className="rounded-lg border border-border bg-card px-3 py-2">
          <div className="flex flex-wrap items-center gap-2">
            <Waypoints className="h-3.5 w-3.5 text-brand" />
            <span className="text-[12px] font-semibold text-foreground">需求链路</span>
            {chains.length === 0 ? (
              <span className="text-[11px] text-muted-foreground">
                research 还没声明业务流（<code className="font-mono">flow X = A → B → C</code>），
                暂按需求标题特征词判定
                {data.scope?.terms?.core?.length
                  ? `（${data.scope.terms.core.slice(0, 4).join("、")}…）`
                  : "（标题没有可用特征词，不做折叠）"}
                ——判据较弱，条目需人工复核
              </span>
            ) : (
              chains.map((c) => (
                <span
                  key={c.name}
                  className="inline-flex max-w-full flex-wrap items-center gap-1.5 rounded border border-brand/25 bg-brand/5 px-2 py-0.5"
                  title={[
                    `链路：${c.topo}`,
                    (c.variants?.length ?? 0) > 1
                      ? `各系统写法：\n${(c.variants || []).join("\n")}`
                      : "",
                    c.sources?.length ? `声明来源：${c.sources.join("、")}` : "",
                  ].filter(Boolean).join("\n\n")}
                >
                  <span className="text-[12px] font-semibold text-brand">{c.name}</span>
                  <span className="font-mono text-[11px] text-foreground">{c.topo}</span>
                  {(c.variants?.length ?? 0) > 1 && (
                    <span className="text-[11px] text-muted-foreground">
                      {c.variants?.length} 种写法
                    </span>
                  )}
                </span>
              ))
            )}
            <span className="text-[11px] text-muted-foreground">
              契约按「落在第几跳」归属；同一条边上的其它业务动作也算相关，确实无关的在下方人工折叠
            </span>
            {(data.scope?.locked ?? 0) > 0 && (
              <Badge className="ml-auto border-border bg-muted text-muted-foreground">
                {data.scope?.locked} 条人工改判
              </Badge>
            )}
          </div>
        </div>
      )}

      {/* 代码核验的前提被破坏：绑定的分支和本地检出的不是同一条。
          这是最危险的失真——不报错、没痕迹，结论看起来跟真的一样（真实案例：
          绑 yas-master_yeshang、工作区停在 yas-master_jpy，两分支互差 10 / 29 个提交）。
          横幅只陈述事实与两种修法，不替用户动仓库。 */}
      {(data.binding_health?.length ?? 0) > 0 && (
        <div className="rounded-lg border border-amber-300 bg-amber-50 px-3 py-2 text-[12px] text-amber-900">
          <div className="flex items-start gap-1.5">
            <TriangleAlert className="mt-0.5 h-3.5 w-3.5 shrink-0" />
            <div className="space-y-1">
              <div className="font-semibold">
                接口核验读的不是绑定分支的代码，结论仅供参考
              </div>
              <ul className="space-y-0.5">
                {(data.binding_health || []).map((b) => (
                  <li key={b.id} className="font-mono text-[11px]">
                    {b.name}：检出 <b>{b.local_branch || "游离 HEAD"}</b> ≠ 绑定{" "}
                    <b>{b.bound_branch || "（未指定）"}</b>
                    {b.state === "branch_missing" ? "（绑定分支不存在，分支名可能写错）" : ""}
                  </li>
                ))}
              </ul>
              <div className="text-amber-800">
                修正：在对应仓库执行 <code className="font-mono">git checkout &lt;绑定分支&gt;</code>，
                或把绑定的分支改成实际检出的那条。
              </div>
            </div>
          </div>
        </div>
      )}

      {/* 未定稿（时序闸门）：还有绑定系统没跑完 research → 台账里只有单侧说法。
          这不是「条目没确认」，而是「契约还不成立」：动作是去把那几家调研完，
          而不是在这里逐条点确认（那些条目此刻无从判断真假）。
          仅在**账面上真有契约**时提示：0 条（从未入账 / 重置需求后尚未重建）没有单侧说法
          需要保护，给「待定稿 + 会被拦」只会让人以为需求被永久卡住。 */}
      {data.phase === "provisional" && data.total > 0 && (
        <div className="rounded-lg border border-amber-200 bg-amber-50 px-3 py-2">
          <div className="flex items-center gap-1.5 text-[12px] font-semibold text-amber-800">
            <Hourglass className="h-3.5 w-3.5" />
            台账待定稿 · {(data.pending_systems || []).length} 个系统还没完成
            {data.source_stage || "research"}调研
          </div>
          <p className="mt-1 text-[12px] leading-relaxed text-amber-800/90">
            {(data.pending_systems || []).map((s) => s.name).join("、")}
            {" "}的代码尚未核对，此刻台账里的契约只是对端系统的「单侧说法」——因此
            <b> 不会自动闭环</b>，plan / design 的运行与确认也会被拦。
            把这些系统的 {data.source_stage || "research"} 跑完并确认后，台账会自动定稿并做一次
            全量对账（双侧合并 · 接口存在性核验 · 存量校准），届时再逐条确认才有依据。
          </p>
        </div>
      )}

      {/* 多代码库验收标准：多库需求下，各阶段确认时须逐条对照的跨系统契约条款。
          来自 /api/stages 的生效验收标准（含需求级定制），只挑含「多个代码库 / 跨系统契约」的项。 */}
      {multiClauseCount > 0 && (
        <div className="overflow-hidden rounded-lg border border-border bg-card">
          <button
            type="button"
            onClick={() => setShowAcceptance((v) => !v)}
            aria-expanded={showAcceptance}
            aria-controls="ledger-multi-acceptance"
            className="flex w-full items-center gap-1.5 px-3 py-2 text-left text-[12px] font-semibold text-foreground hover:bg-muted/40 transition-colors"
            title={showAcceptance ? "收起多代码库验收标准" : "展开多代码库验收标准"}
          >
            <ClipboardCheck className="h-3.5 w-3.5 text-brand" />
            多代码库验收标准（{multiClauseCount} 条 · 阶段确认时逐条对照）
            {showAcceptance
              ? <ChevronDown className="ml-auto h-3.5 w-3.5 text-muted-foreground" />
              : <ChevronRight className="ml-auto h-3.5 w-3.5 text-muted-foreground" />}
          </button>
          {showAcceptance && (
            <div id="ledger-multi-acceptance" className="space-y-2.5 border-t border-border px-3 py-2.5">
              <p className="text-[11px] text-muted-foreground">
                台账未闭环（仍有待确认 / 争议条目）时，plan / design 的运行与确认会被拦截；
                条目确认后，各阶段按下列条款验收（research 产出契约表格，design / build 须与已确认条目一致，
                review / test 须核查 / 覆盖）。
              </p>
              {multiClauses.map(({ id, name, items }) => (
                <div key={id}>
                  <div className="text-[12px] font-semibold text-muted-foreground">{name}</div>
                  <ul className="mt-1 space-y-1">
                    {items.map((it, i) => (
                      <li key={i} className="flex gap-1.5 text-[12px] leading-relaxed text-foreground">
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
          <p className="text-[13px] text-muted-foreground">
            暂无跨系统交互条目。台账由各系统 <b>Research 确认</b> 后自动从其「跨代码库数据交互」章节
            归并而来；若各系统调研尚未确认，或需求只绑定了一个代码库，则台账为空。
          </p>
        )
      )}

      {/* 诊断（默认收起）：悬空 / 系统对覆盖 / 疑似重复——都是「调研是否漏了」的机器推测，
          不是契约本身。与主表平铺会让首屏变成一堵警告墙，见 oneshot 的 2026-11-17 评估。 */}
      {showDiagnostics && (
        <>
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

        {/* 代码反查漏写：现有核验全是「写了 → 核它真不真」，漏写的没有任何机制发现
            （一个方向里漏掉 1 条、写了 3 条时，系统对覆盖矩阵仍显示有契约）。
            这里从代码事实（@FeignClient 的映射方法 / 同名 topic 的生产与消费两侧）
            反查交互，与台账已记条目比对。只提示、不拦门禁——Feign 服务名
            （order-service）与仓库名（t-order）对不上时无法判定，宁可不报。 */}
        {onScanUnregistered && (
          <div className="rounded-lg border border-border bg-card px-3 py-2">
            <div className="flex items-start justify-between gap-2">
              <div>
                <div className="text-[12px] font-semibold text-foreground">
                  代码反查：台账有没有漏记的交互
                </div>
                <p className="mt-0.5 text-[11px] leading-relaxed text-muted-foreground">
                  从各绑定库的 <span className="font-mono">@FeignClient</span> 映射方法与同名 topic
                  的生产 / 消费两侧反查，再与已有条目比对。只提示，不拦门禁。
                </p>
              </div>
              <Button
                size="sm"
                variant="outline"
                disabled={scanning || busy}
                className="h-6 shrink-0 rounded-md px-1.5 text-[11px]"
                onClick={async () => {
                  setScanning(true);
                  const r = await onScanUnregistered(true);
                  setScanning(false);
                  if (r) setScan(r);
                }}
              >
                {scanning
                  ? <><Loader2 className="mr-1 h-3 w-3 animate-spin" />反查中</>
                  : <><RefreshCw className="mr-1 h-3 w-3" />{scan ? "重新反查" : "开始反查"}</>}
              </Button>
            </div>
            {scan && (
              <div className="mt-2 space-y-1.5">
                <div className="text-[11px] leading-relaxed text-muted-foreground">
                  已扫 {scan.scanned.length} 个库（{scan.scanned.join("、") || "无"}）
                  {scan.skipped.length > 0
                    && `；${scan.skipped.length} 个库没有本地目录、无法反查（${scan.skipped.join("、")}）`}
                  {scan.unresolved_peer > 0
                    && `；${scan.unresolved_peer} 条调用的服务名落不到绑定系统，未计入`}
                  {(scan.ignored ?? 0) > 0 && `；${scan.ignored} 条已被人工忽略`}
                </div>
                {/* 落不到绑定的明细：只报一个整数时用户无法判断「这是真漏写，还是服务名
                    对不上仓库名」——后者才是最常见的原因（Feign name 是注册中心名）。 */}
                {(scan.unresolved_detail?.length ?? 0) > 0 && (
                  <details className="text-[11px] text-muted-foreground">
                    <summary className="cursor-pointer select-none">
                      待配对：{scan.unresolved_detail!.length} 条调用对不上绑定系统（可点开看明细）
                    </summary>
                    <div className="mt-1 space-y-0.5">
                      {scan.unresolved_detail!.map((u, i) => (
                        <div key={`${u.caller_id}-${u.iface}-${i}`} className="font-mono">
                          {u.caller} · {u.peer_hint || "?"} · {u.iface}
                          {u.file ? ` · ${u.file}` : ""}
                        </div>
                      ))}
                    </div>
                  </details>
                )}
                {scan.items.length === 0 ? (
                  <div className="rounded-md border border-dashed border-border px-2 py-1.5 text-[11px] text-muted-foreground">
                    没有发现漏记的跨系统交互。
                  </div>
                ) : (
                  <>
                    <div className="flex items-center gap-1.5 text-[12px] font-semibold text-amber-700">
                      <TriangleAlert className="h-3.5 w-3.5" />
                      发现 {scan.total} 条代码里存在、台账未记（或方向记反）的交互
                      {scan.truncated > 0 && `，此处只展示前 ${scan.items.length} 条`}
                    </div>
                    {scan.items.map((it) => (
                      <div
                        key={`${it.kind}-${it.caller_id}-${it.callee_id}-${it.iface}`}
                        className="rounded-md border border-amber-200/70 bg-amber-50/50 px-2 py-1.5 text-[11px] leading-relaxed"
                      >
                        <div className="flex flex-wrap items-center gap-1.5">
                          <span
                            className={cn(
                              "rounded border px-1 py-0.5 text-[11px]",
                              it.status === "reversed"
                                ? "border-rose-200 bg-rose-100 text-rose-700"
                                : "border-amber-200 bg-amber-100 text-amber-800"
                            )}
                          >
                            {it.status === "reversed" ? "方向记反" : "台账未记"}
                          </span>
                          <span className="font-medium text-foreground">
                            {it.caller} → {it.callee}
                          </span>
                          <span className="font-mono text-foreground">{it.iface}</span>
                          {it.decision === "adopted" && (
                            <span className="rounded border border-emerald-200 bg-emerald-100 px-1 py-0.5 text-[11px] text-emerald-800">
                              已采纳（待补录）
                            </span>
                          )}
                        </div>
                        <div className="mt-0.5 text-muted-foreground">{it.evidence}</div>
                        <div className="mt-0.5 text-muted-foreground">
                          {it.status === "reversed" ? (
                            <>台账里 <span className="font-mono">{it.reverse_entry}</span> 的方向与此相反，
                              在条目行内「修订」方向即可（不要新加一条）。</>
                          ) : (
                            <>补录方式：让 <b>{it.caller}</b> 的 research 补写这条交互后点「重新归并」；
                              若代码里的端点是新增的，先确认契约要点（字段 / 时机 / 幂等）再补。</>
                          )}
                        </div>
                        {/* 采纳 / 忽略：留痕是「反查准不准」唯一的度量来源。忽略不再展示，
                            但可撤销；采纳的条目保留到 research 补写后自然消失。 */}
                        {onDecideUnregistered && it.status !== "reversed" && (
                          <div className="mt-1 flex items-center gap-1.5">
                            {it.decision === "adopted" ? (
                              <button
                                type="button"
                                className="text-[11px] text-muted-foreground hover:underline"
                                onClick={async () => {
                                  const r = await onDecideUnregistered(
                                    { kind: it.kind, caller_id: it.caller_id, callee_id: it.callee_id, iface: it.iface },
                                    "clear");
                                  if (r) setScan(r);
                                }}
                              >
                                撤销采纳
                              </button>
                            ) : (
                              <>
                                <button
                                  type="button"
                                  className="text-[11px] text-brand hover:underline"
                                  onClick={async () => {
                                    const r = await onDecideUnregistered(
                                      { kind: it.kind, caller_id: it.caller_id, callee_id: it.callee_id, iface: it.iface },
                                      "adopted");
                                    if (r) setScan(r);
                                  }}
                                >
                                  采纳（去补录）
                                </button>
                                <span className="text-muted-foreground">·</span>
                                <button
                                  type="button"
                                  className="text-[11px] text-muted-foreground hover:underline"
                                  onClick={async () => {
                                    const r = await onDecideUnregistered(
                                      { kind: it.kind, caller_id: it.caller_id, callee_id: it.callee_id, iface: it.iface },
                                      "ignored");
                                    if (r) setScan(r);
                                  }}
                                >
                                  忽略（不是漏写）
                                </button>
                              </>
                            )}
                          </div>
                        )}
                      </div>
                    ))}
                  </>
                )}
              </div>
            )}
          </div>
        )}

        {/* 系统对覆盖：多库场景下「哪两个系统之间一条契约都没有」必须可见——
            门禁只能拦「写错了」，拦不住「压根没写」，漏调研只能靠人看一眼。
            零契约的对照样列出，明确说明不拦门禁（哪两个系统真没交互无法先验判定）。 */}
        {!!data.coverage?.length && (
          <div className="rounded-lg border border-border bg-card px-3 py-2">
            <div className="text-[12px] font-semibold text-foreground">
              系统对覆盖（{data.coverage.filter((r) => r.total > 0).length}/{data.coverage.length} 个方向有契约）
            </div>
            <div className="mt-1.5 flex flex-wrap gap-1.5">
              {data.coverage.map((r) => (
                <span
                  key={`${r.caller_id}->${r.callee_id}`}
                  className={cn(
                    "rounded border px-1.5 py-0.5 text-[11px]",
                    r.total === 0
                      ? "border-dashed border-border text-muted-foreground"
                      : r.pending + r.conflict > 0
                        ? "border-amber-200 bg-amber-50 text-amber-800"
                        : "border-emerald-200 bg-emerald-50 text-emerald-800"
                  )}
                  title={r.total === 0
                    ? "该方向暂无任何契约：可能是真没有交互，也可能是本轮漏调研——请人工确认，不拦门禁"
                    : `已确认 ${r.confirmed} / 待确认 ${r.pending} / 争议 ${r.conflict}`}
                >
                  {r.caller} → {r.callee}：
                  {r.total === 0
                    ? "无契约"
                    : `${r.total} 条（✓${r.confirmed}${r.pending ? ` · 待${r.pending}` : ""}${r.conflict ? ` · 争${r.conflict}` : ""}）`}
                </span>
              ))}
            </div>
          </div>
        )}

        {/* 疑似同一交互被记成两条：两侧叫法天然不同（Kafka topic vs DTO 类名），三级归并认不出。
            只提示、不自动合并——误并两条不同契约的代价远高于多一条待确认。 */}
        {!!data.suspects?.length && (
          <div className="rounded-lg border border-amber-200 bg-amber-50/60 px-3 py-2.5 text-[12px] leading-relaxed text-amber-900">
            <div className="flex items-center gap-1.5 font-semibold">
              <TriangleAlert className="h-3.5 w-3.5" />
              有 {data.suspects.length} 组条目疑似是同一条交互
            </div>
            {data.suspects.map((s) => (
              <p key={`${s.a}-${s.b}`} className="mt-1">
                <span className="font-mono">{s.a}</span>「{s.a_iface}」与{" "}
                <span className="font-mono">{s.b}</span>「{s.b_iface}」——{s.reason}。
                若确认是同一条，直接在这里选保留哪一条（保留方沿用其接口名，另一条删除）：
                {/* 一键发起：预置 mergeFor / mergeTarget，滚到合并面板再点「确认合并」。
                    不直接合并——误并两条不同契约的代价远高于多一次点击。 */}
                <span className="ml-1 inline-flex flex-wrap items-center gap-1.5 align-middle">
                  <Button
                    size="sm"
                    variant="outline"
                    disabled={busy || mergeFor !== null}
                    className="h-6 rounded-md border-amber-300 bg-card px-1.5 text-[11px] text-amber-900 hover:bg-amber-100"
                    onClick={() => { setMergeFor(s.b); setMergeTarget(s.a); }}
                    title={`保留 ${s.a}，把 ${s.b} 并入它（${s.b} 删除、编号不复用；要点/依据/来源取并集）`}
                    aria-label={`合并这两条·保留 ${s.a}`}
                  >
                    保留 {s.a}，并入 {s.b}
                  </Button>
                  <Button
                    size="sm"
                    variant="outline"
                    disabled={busy || mergeFor !== null}
                    className="h-6 rounded-md border-amber-300 bg-card px-1.5 text-[11px] text-amber-900 hover:bg-amber-100"
                    onClick={() => { setMergeFor(s.a); setMergeTarget(s.b); }}
                    title={`保留 ${s.b}，把 ${s.a} 并入它（${s.a} 删除、编号不复用；要点/依据/来源取并集）`}
                    aria-label={`合并这两条·保留 ${s.b}`}
                  >
                    保留 {s.b}，并入 {s.a}
                  </Button>
                </span>
              </p>
            ))}
          </div>
        )}
        {/* 台账自检（lint）：记重 / 悬挂 / 方向自相矛盾 / 无证据 / 未裁决争议。
            它回答的是「这本账本身干不干净」，不是「某条契约对不对」——只提示不拦门禁，
            拿它拦门禁只会把用户逼去删条目。重复率与效果度量同一分母来源（后端唯一算）。 */}
        {!!data.lint && Object.values(data.lint.counts).some((n) => n > 0) && (
          <div className="rounded-lg border border-border bg-card px-3 py-2 text-[12px]">
            <div className="flex flex-wrap items-center justify-between gap-1">
              <span className="font-semibold text-foreground">台账自检（lint）</span>
              <span className="text-[11px] text-muted-foreground">
                {data.lint.duplicate_rate.value === null
                  ? "重复率：无条目，无法计算"
                  : `重复率 ${(data.lint.duplicate_rate.value * 100).toFixed(1)}%`
                    + `（冗余 ${data.lint.duplicate_rate.numerator}/${data.lint.duplicate_rate.denominator} 条）`}
              </span>
            </div>
            <div className="mt-1 flex flex-wrap gap-1.5">
              {Object.entries(data.lint.counts).filter(([, n]) => n > 0).map(([rule, n]) => (
                <span
                  key={rule}
                  title={data.lint!.rules[rule] || rule}
                  className={cn(
                    "rounded border px-1.5 py-0.5 text-[11px]",
                    rule === "duplicate_key" || rule === "direction_conflict"
                      ? "border-amber-200 bg-amber-50 text-amber-800"
                      : "border-border bg-muted/50 text-muted-foreground"
                  )}
                >
                  {data.lint!.rules[rule] || rule}：{n}
                </span>
              ))}
            </div>
            <p className="mt-1 text-[11px] leading-relaxed text-muted-foreground">
              只提示，不拦门禁。「记重」优先用「合并接口」收敛；「方向自相矛盾」按代码事实修订。
            </p>
          </div>
        )}
        </>
      )}

      {/* 条目表：ID | 对端系统 | 接口/事件 | 契约要点 | 版本 | 状态 | 操作 */}
      {visibleEntries.length > 0 && (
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
                <th
                  className="px-2.5 py-1.5 font-semibold whitespace-nowrap"
                  title="后端算出的唯一结论：已确认 / 待确认 / 有问题，各带一句原因。准入、置信度、缺口、悬空等判据仍在（诊断与投影要用），但不再并排渲染"
                >
                  结论
                </th>
                <th className="sticky right-0 z-10 border-l border-border bg-card px-2.5 py-1.5 font-semibold whitespace-nowrap">
                  操作
                </th>
              </tr>
            </thead>
            <tbody>
              {visibleEntries.map((e: LedgerEntry) => {
                // 结论由后端统一给出（三态 + 原因 + 动作）；旧响应走兜底
                const verdict = e.verdict ?? fallbackVerdict(e);
                const vmeta = VERDICT_META[verdict.state];
                // 清洗 markdown 噪声（**加粗** / 反引号）后再判定方向，避免「** →」这类脏文本
                const caller = cleanSysName(e.caller);
                const callee = cleanSysName(e.callee);
                // 与后端 direction_complete 同口径：以解析出的系统 id 为准（两侧都有 id 才算方向齐备）。
                // 只看名字会把「外部三方伪节点」（有名字无绑定）误判为方向齐备，掩盖待补正状态。
                const hasDir = !!(e.caller_id && e.callee_id);
                // 展示口径与后端 _direction 一致：caller/callee 名字齐全即显示「调用方 → 被调方」，
                // 名字缺失才退回「peer（方向待标注）」——否则旧数据（名字在、id 缺）会错显示 peer 列的残留值
                const hasNames = !!(caller && callee);
                // 展示去重后的契约正文：既用于 3 行截断后的展开判断，也避免重复计算
                const detailText = dedupeIfaceInDetail(e.detail || "", e.iface);
                const detailHasEvidence = (e.detail || "").includes("证据");
                // 「确认」按钮只在要素齐备时直接给；缺方向 / 缺证据 / 有硬错误时先走「修订」。
                // 上一版把它写成「needs_action ? 补正 : 确认」，而 needs_action 恒等于「未确认」，
                // 于是 draft 条目永远显示「补正」——主按钮从未可达。
                const needsFix = verdict.state === "problem" || !hasDir || !detailHasEvidence;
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
                            <span className="rounded bg-brand/10 px-1 py-0.5 text-[11px] font-medium leading-none text-brand">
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
                              ? "mt-1 inline-flex max-w-[180px] items-center gap-1 rounded bg-muted px-1.5 py-0.5 text-[11px] font-medium text-muted-foreground"
                              : "mt-1 inline-flex max-w-[180px] items-center gap-1 rounded bg-amber-100 px-1.5 py-0.5 text-[11px] font-medium text-amber-800"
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
                      {/* 链路归属：这条契约落在需求链路（research 声明的业务流）的第几跳。
                          它是「相关性判据」的可视化——不是给机器看的元数据，而是让人一眼确认
                          「这条确实在这次需求要打通的那条路上」。 */}
                      {e.scope_chain?.name ? (
                        <div
                          className="mt-1 inline-flex max-w-[180px] items-center gap-1 rounded bg-brand/10 px-1.5 py-0.5 text-[11px] font-medium text-brand"
                          title={[
                            `链路：${e.scope_chain.name}`,
                            e.scope_chain.nodes ? `路径：${e.scope_chain.nodes}` : "",
                            e.scope_chain.hop ? `位置：第 ${e.scope_chain.hop} 跳` : "",
                          ].filter(Boolean).join("\n")}
                        >
                          <Waypoints className="h-3 w-3" />
                          {e.scope_chain.hop ? `链路 ${e.scope_chain.hop} 跳` : "在需求链路上"}
                        </div>
                      ) : null}
                    </td>
                    <td className="px-2.5 py-1.5 align-top">
                      <div className="max-w-[200px] break-words font-mono text-[12px] text-foreground">
                        {renderRich(e.iface)}
                      </div>
                    </td>
                    <td className="px-2.5 py-1.5 align-top">
                      <div className={cn(
                        "max-w-[340px] break-words text-foreground",
                        !expandedDetails.has(e.id) && "line-clamp-3"
                      )}>
                        {renderRich(detailText)}
                      </div>
                      {/* 契约维度（后端把自由文本拆成结构后下发）：让人一眼看到这条契约
                          「字段 / 时机 / 幂等 / 补偿」分别说了什么；两侧说法不一致时单独告警——
                          整体相似度只回答「像不像同一件事」，不回答「异步还是同步」。 */}
                      {e.contract?.structured && (
                        <div className="mt-1 flex max-w-[340px] flex-wrap gap-1">
                          {Object.entries(e.contract.dims).map(([dim, vals]) => {
                            const text = vals.join("；");
                            return (
                              <span
                                key={dim}
                                className="rounded border border-border bg-muted/50 px-1 py-0.5 text-[11px] text-muted-foreground"
                                title={text}
                              >
                                {dim}：{text.length > 18 ? `${text.slice(0, 18)}…` : text}
                              </span>
                            );
                          })}
                        </div>
                      )}
                      {(e.contract?.divergent?.length ?? 0) > 0 && (
                        <div className="mt-1 max-w-[340px] rounded border border-amber-200 bg-amber-50/60 px-1.5 py-1 text-[11px] leading-relaxed text-amber-900">
                          ⚠ 两侧说法不一致：
                          {e.contract!.divergent
                            .map((d) => `${d.dim}（${d.values.join(" / ")}）`)
                            .join("；")}
                        </div>
                      )}
                      {/* 单侧漏写核心维度：比措辞差异更该看见——「对端根本没考虑幂等」照着
                          半份契约施工，联调时才发现。只提示，不拦门禁。 */}
                      {(e.contract?.absent_dims?.length ?? 0) > 0 && (
                        <div className="mt-1 max-w-[340px] text-[11px] text-amber-700">
                          对端未说明：{e.contract!.absent_dims!.join("、")}
                        </div>
                      )}
                      {/* 规则表盲区：两侧写法不同但没命中任何规则（同义表没覆盖）。低调展示，
                          不并进「矛盾」——把它当矛盾报，用户只会学会无视整个面板。 */}
                      {(e.contract?.unclassified?.length ?? 0) > 0 && (
                        <div className="mt-1 max-w-[340px] text-[11px] text-muted-foreground">
                          未归类差异：{e.contract!.unclassified!
                            .map((d) => `${d.dim}（${d.values.join(" / ")}）`).join("；")}
                        </div>
                      )}
                      {detailText.length > 120 && (
                        <button
                          type="button"
                          aria-expanded={expandedDetails.has(e.id)}
                          onClick={() => setExpandedDetails((prev) => {
                            const next = new Set(prev);
                            if (next.has(e.id)) next.delete(e.id); else next.add(e.id);
                            return next;
                          })}
                          className="mt-1 text-[11px] text-brand hover:underline"
                        >
                          {expandedDetails.has(e.id) ? "收起" : `展开全文（${detailText.length} 字）`}
                        </button>
                      )}
                      {(e.evidence && e.evidence.length > 0 && !detailHasEvidence) ? (
                        <div className="mt-1 max-w-[340px] break-all text-[11px] text-muted-foreground">
                          代码依据：{e.evidence.join("、")}
                        </div>
                      ) : (!e.evidence || e.evidence.length === 0) ? (
                        <div className="mt-1 text-[11px] text-amber-600">
                          ⚠ 缺代码依据：须从对端 DTO / 请求体定义或校验逻辑补出处后方可确认
                        </div>
                      ) : null}
                      {/* 还差什么才能自动闭环（后端算好下发）：不在正文写「未验证」，
                          不确定的语义一律落在这里，已确认条目因此不会自相矛盾 */}
                      {e.missing && e.missing.length > 0 && (
                        <div className="mt-1 max-w-[340px] text-[11px] text-muted-foreground">
                          待补齐：{e.missing.join("、")}
                        </div>
                      )}
                    </td>
                    <td className="px-2.5 py-1.5 text-muted-foreground whitespace-nowrap">v{e.version}</td>
                    <td className="px-2.5 py-1.5 align-top">
                      {/* 结论：三态 + 一句原因。全表只有这一套判据。
                          准入 / 置信度 / 缺口 / 悬空 / 待重判 这些字段仍随 API 下发（诊断与
                          投影要用），但不再并排渲染成五组徽标——同一个事实用五种口径讲五遍，
                          用户只会学会无视全部徽标。 */}
                      <span className={cn(
                        "inline-flex items-center gap-1 rounded border px-1.5 py-0.5 text-[11px] font-semibold",
                        vmeta.cls)}>
                        {verdict.state === "confirmed" ? <CheckCircle2 className="h-3 w-3" />
                          : verdict.state === "problem" ? <TriangleAlert className="h-3 w-3" /> : null}
                        {verdict.label}
                      </span>
                      {verdict.reason && (
                        <div className="mt-1 max-w-[260px] break-words text-[11px] leading-relaxed text-muted-foreground">
                          {verdict.reason}
                        </div>
                      )}
                      {verdict.state !== "confirmed" && verdict.action && (
                        <div className="mt-0.5 max-w-[260px] text-[11px] text-muted-foreground/80">
                          → {verdict.action}
                        </div>
                      )}
                      {/* 已确认但无人工背书：三态说不了「这条是谁背的书」，而它决定要不要
                          跑一次校准（把机器自证的历史条目拉回「双侧代码佐证」口径） */}
                      {e.rejudge_needed && (
                        <div
                          className="mt-0.5 text-[11px] text-amber-700"
                          title="状态是已确认，但没有人工背书、也没有双侧代码佐证——点顶部「校准」按新口径重判"
                        >
                          旧口径自动确认·待校准
                        </div>
                      )}
                    </td>
                    <td className="sticky right-0 z-10 border-l border-border bg-card px-2.5 py-1.5 whitespace-nowrap">
                      <div className="flex items-center gap-1">
                        {verdict.state === "confirmed" ? null : needsFix ? (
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
                              setEditorMode(verdict.state === "problem" ? "resolve" : "fix");
                            }}
                            title={`${verdict.reason}——在这里补齐并确认（版本 +1，对端系统 plan 起标待重跑）`}
                          >
                            {verdict.state === "problem" ? "裁决" : "补正"}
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
                          disabled={busy || mergeFor !== null || data.entries.length < 2}
                          onClick={() => { setMergeFor(e.id); setMergeTarget(""); }}
                          className="gap-1 text-muted-foreground hover:bg-sky-50 hover:text-sky-600"
                          title={
                            data.entries.length < 2
                              ? "合并接口：台账里只有这一条，没有可合并的对象"
                              : "合并接口：把本条并入另一条「同一接口」的契约（保留目标条目的接口名，删除本条并合并要点/依据/来源）"
                          }
                          aria-label={`合并 ${e.id}`}
                        >
                          <ArrowLeftRight className="h-3.5 w-3.5" />
                          合并
                        </Button>
                        {/* 忽略 ≠ 删除：条目留在库里（可纳回），但立刻从台账文档 / 门禁 / 投影 /
                            概览里消失——阶段文档是确认面，留着它会变成一条永远确认不掉的待确认项 */}
                        {onSetScope && (
                          <Button
                            size="sm"
                            variant="ghost"
                            disabled={busy}
                            onClick={() => onSetScope(e.id, "out")}
                            className="text-muted-foreground hover:bg-slate-100 hover:text-slate-700"
                            title="忽略该契约：判定为与本次需求无关——从台账文档、门禁、投影与概览中移除（不删除，可在「不在需求链路上」纳回）"
                            aria-label={`忽略 ${e.id}`}
                          >
                            <EyeOff className="h-3.5 w-3.5" />
                          </Button>
                        )}
                      </div>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}

      {/* 不在需求链路上：research 按「跨代码库数据交互」章节如实交出整章，里面可能夹着
          本次需求链路没经过的既有交互。默认折叠、不计入门禁与概览——但不是删除：
          链路判定也有边界（同一条边上的其它业务动作、链路漏声明），人一键就能纳回来。 */}
      {outOfScope.length > 0 && (
        <div className="overflow-hidden rounded-lg border border-dashed border-border bg-muted/20">
          <button
            type="button"
            onClick={() => setShowOutOfScope((v) => !v)}
            aria-expanded={showOutOfScope}
            className="flex w-full items-center gap-1.5 px-3 py-2 text-left text-[12px] font-semibold text-foreground hover:bg-muted/40 transition-colors"
            title={
              chains.length > 0
                ? `判据：需求链路（${chains.map((c) => `${c.name} = ${c.topo}`).join("；")}）——两端系统都不在链路上`
                : `判据：需求标题特征词（${(data.scope?.terms?.core || []).slice(0, 4).join("、")}…）——无链路声明时的兜底`
            }
          >
            <Inbox className="h-3.5 w-3.5 text-muted-foreground" />
            不在需求链路上 · {outOfScope.length} 条（不计数 / 不投影 / 不拦门禁）
            {showOutOfScope
              ? <ChevronDown className="ml-auto h-3.5 w-3.5 text-muted-foreground" />
              : <ChevronRight className="ml-auto h-3.5 w-3.5 text-muted-foreground" />}
          </button>
          {showOutOfScope && (
            <div className="space-y-1 border-t border-border px-3 py-2">
              {outOfScope.map((e) => (
                <div key={e.id} className="flex items-start gap-2 rounded border border-border bg-card px-2 py-1.5">
                  <span className="mt-0.5 shrink-0 font-mono text-[11px] text-muted-foreground">{e.id}</span>
                  <div className="min-w-0 flex-1">
                    <div className="truncate text-[12px] font-semibold text-foreground">{e.iface}</div>
                    <div className="mt-0.5 text-[11px] text-muted-foreground">{e.scope_reason}</div>
                  </div>
                  {onSetScope && (
                    <div className="flex shrink-0 items-center gap-1">
                      {e.scope_locked && (
                        <Button
                          size="sm"
                          variant="ghost"
                          disabled={busy}
                          onClick={() => onSetScope(e.id, "auto")}
                          className="text-[11px] text-muted-foreground"
                          title="撤掉人工结论，交回需求链路重新判定"
                        >
                          交回自动
                        </Button>
                      )}
                      <Button
                        size="sm"
                        variant="ghost"
                        disabled={busy}
                        onClick={() => onSetScope(e.id, "in")}
                        className="text-[11px] text-brand hover:bg-brand/10"
                        title="这条其实属于本次需求：纳入后照常计数、投影、拦门禁（人工结论不会被重新归并覆盖）"
                      >
                        纳入范围
                      </Button>
                    </div>
                  )}
                </div>
              ))}
              <div className="pt-0.5 text-[11px] text-muted-foreground">
                相关性按需求链路判断（research 声明的业务流），只是提示——链路没覆盖到某条交互时，在这里纳回来即可，且会被记住。
              </div>
            </div>
          )}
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
                  <li key={sys} className="text-[12px] text-foreground">
                    <span className="font-semibold">{sys}</span>：{text}
                  </li>
                ))}
              </ul>
            ) : (
              <p className="text-[12px] text-muted-foreground">当前契约：{renderRich(dedupeIfaceInDetail(e.detail || "", e.iface))}</p>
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
              <span className="text-[12px] font-semibold text-amber-900">接口/事件名称</span>
              <input
                value={ifaceInput}
                onChange={(ev) => setIfaceInput(ev.target.value)}
                placeholder="如 POST /pos/pay、topic: order.paid、余额查询接口"
                className="w-full rounded-md border border-border bg-card px-2 py-1.5 text-[12px] outline-none focus:border-brand"
              />
            </label>

            {(!hasEvC || dirMissing || legacyWaived) && (
              <div className="space-y-1 rounded-md border border-amber-300 bg-amber-100/70 p-2">
                <div className="text-[12px] font-semibold text-amber-900">
                  {isFix ? "待补齐项：" : "提交提示："}
                </div>
                {dirMissing && (
                  <div className="text-[12px] text-amber-900">
                    ⚠ 缺少调用方向：请在上方选择或手动输入「调用方」与「被调方」（Controller 侧为被调方、Feign 客户端侧为调用方；MQ producer 为调用方、consumer 为被调方；列表外的外部系统可直接输入名称）
                  </div>
                )}
                {!hasEvC && !legacyWaived && (
                  <div className="text-[12px] text-amber-900">
                    ⚠ 缺少代码依据：请在下方补充 <code className="rounded bg-amber-50 px-1">证据：&lt;相对路径&gt;:&lt;类名/方法&gt;</code>
                    （字段须取自对端 DTO / 请求体定义或校验逻辑）
                  </div>
                )}
                {legacyWaived && (
                  <div className="text-[12px] text-amber-900">
                    ℹ 此条为历史已确认契约、未附代码依据：<strong>仅补调用方向 / 改接口名可直接提交</strong>；
                    若要改写契约要点（字段 / 时机 / 幂等），请一并补上{" "}
                    <code className="rounded bg-amber-50 px-1">证据：&lt;相对路径&gt;:&lt;类名/方法&gt;</code>。
                  </div>
                )}
              </div>
            )}
            <p className="text-[12px] text-amber-900">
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

      {/* 候选池：解析出来了、但证据不足以称为「契约」的线索。不投影、不拦门禁、不能被确认。
          分开列出的意义：单侧说法如果直接当契约，就会以「待确认」身份卡住 plan/design，
          逼用户在一个不具备判断力的时点裁决（实测 C-1/C-3 的杜撰端点就是这么产生的）。 */}
      {!!(data.candidates?.length) && (
        <div className="overflow-hidden rounded-lg border border-dashed border-border bg-muted/20">
          <button
            type="button"
            onClick={() => setShowCandidates((v) => !v)}
            aria-expanded={showCandidates}
            title={showCandidates ? "收起候选池" : "展开候选池"}
            className="flex w-full items-center gap-1.5 px-3 py-2 text-left text-[12px] font-semibold text-foreground hover:bg-muted/40 transition-colors"
          >
            <Inbox className="h-3.5 w-3.5 text-muted-foreground" />
            候选池 · {data.candidates.length} 条（证据不足以称为契约，不计入门禁）
            {showCandidates
              ? <ChevronDown className="ml-auto h-3.5 w-3.5 text-muted-foreground" />
              : <ChevronRight className="ml-auto h-3.5 w-3.5 text-muted-foreground" />}
          </button>
          {showCandidates && (
            <div className="divide-y divide-border border-t border-border">
              {data.candidates.map((c: LedgerCandidate) => (
                <div key={c.id} className="space-y-1 px-3 py-2">
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span className="font-mono text-[11px] text-muted-foreground">{c.id}</span>
                    <Badge className={CANDIDATE_META[c.admission]?.cls
                      || "bg-muted text-muted-foreground border-border"}>
                      {c.admission_label || CANDIDATE_META[c.admission]?.label || "候选"}
                    </Badge>
                    <span className="text-[12px] text-foreground">{renderRich(c.iface)}</span>
                    <span className="ml-auto flex items-center gap-1">
                      {onPromoteCandidate && (
                        <Button
                          size="sm"
                          variant="outline"
                          disabled={busy}
                          onClick={() => onPromoteCandidate(c.id)}
                          title="转正：人工背书后移入契约表（仍要正常确认才会放行下游）。适合「人已经看过对端文档 / 与对端确认过接口约定」的情形"
                        >
                          转正
                        </Button>
                      )}
                      {onDismissCandidate && (
                        <Button
                          size="sm"
                          variant="ghost"
                          disabled={busy}
                          onClick={() => onDismissCandidate(c.id)}
                          title="忽略这条候选（不写墓碑：它本就不是契约，重跑 research 若再出现会重新列出）"
                        >
                          忽略
                        </Button>
                      )}
                    </span>
                  </div>
                  {c.admission_reason && (
                    <p className="text-[12px] leading-relaxed text-muted-foreground">
                      {c.admission_reason}
                    </p>
                  )}
                  <p className="text-[11px] text-muted-foreground">
                    {cleanSysName(c.source) || "?"} → {cleanSysName(c.peer) || c.peer_id || "?"}
                    {c.detail ? ` · ${c.detail.slice(0, 120)}${c.detail.length > 120 ? "…" : ""}` : ""}
                  </p>
                </div>
              ))}
            </div>
          )}
        </div>
      )}

      {/* 合并接口：把一条「其实是同一个接口」的契约并入另一条（保留目标接口名，删除本条并合并要点/依据/来源）。
          用于兜底：REST 接口已统一按 path 标识，但个别 research 仍只给类名.方法名、与纯 path 条目无法自动归并时，人工点合并。 */}
      {mergeFor && (() => {
        const dup = data.entries.find((x) => x.id === mergeFor);
        if (!dup) return null;
        const targets = (data.entries || []).filter((x) => x.id !== mergeFor);
        if (!targets.length) {
          return (
            <div ref={mergeRef} className="rounded-lg border border-amber-200 bg-amber-50/60 p-3 text-[12px] text-amber-900">
              台账里只有 <span className="font-mono">{dup.id}</span> 这一条，没有可合并的对象。
              <Button size="sm" variant="ghost" className="ml-2 h-6 text-[11px]" onClick={() => { setMergeFor(null); setMergeTarget(""); }}>
                关闭
              </Button>
            </div>
          );
        }
        return (
          <div ref={mergeRef} className="rounded-lg border border-sky-200 bg-sky-50/60 p-3 space-y-2">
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
            {mergeTarget && (() => {
              const keep = targets.find((t) => t.id === mergeTarget);
              return (
                <p className="text-[12px] font-medium text-sky-900">
                  结果：保留 <span className="font-mono">{mergeTarget}</span>
                  {keep ? `「${keep.iface}」` : ""}，{dup.id} 删除。
                </p>
              );
            })()}
            <p className="text-[12px] text-muted-foreground">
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
                        <span className="rounded bg-brand/10 px-1 py-0.5 text-[11px] font-medium leading-none text-brand">
                          对端·被调方
                        </span>
                      </span>
                      {danglingC && (
                        <span className="ml-1 rounded bg-muted px-1.5 py-0.5 text-[11px] text-muted-foreground">
                          对端未绑定（外部系统）
                        </span>
                      )}
                    </div>
                    <p className="text-[12px] leading-5 text-muted-foreground">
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
