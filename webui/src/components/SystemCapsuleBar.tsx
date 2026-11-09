import { useState } from "react";
import { ChevronDown, Check, GitBranch, ArrowLeftRight } from "lucide-react";
import { cn } from "../lib/utils";
import type { CodebaseBinding, User } from "../lib/api";
// 状态语义定义在 lib 层（纯函数 buildSystemStatuses 产出它），这里只做转出，
// 保持「lib 不反向依赖 components」的分层；已有 import 点无需改动。
import type { SystemStatus } from "../lib/stageView";
export type { SystemStatus };

// 胶囊系统条：把「代码库」从单一下拉按钮升级为常驻可见的「系统切换 + 状态仪表盘」。
// 协作场景：每个代码库（=系统）有各自负责人，确认门按系统分发；本组件让「当前系统」上下文
// 一眼可见、一下点击即可切换，并承载负责人头像 / 执行状态等团队态信息。
//
// 设计要点（与整体「阶段 × 系统」方案对齐）：
//  • 不再提供「全部」汇总胶囊——每个阶段运行/查看都必须落到一个具体系统（代码库）作用域。
//  • 每个代码库一个胶囊，含负责人头像缩写 + 执行状态配色（不用闪烁/脉冲，避免持续干扰）：
//      绿色 = 全部完成（该系统各阶段均已确认且无待重跑）
//      蓝色 = 进行中（有阶段已产出未完成 / 正在运行 / 上游变更需重跑）
//      灰色 = 等待执行（该系统尚未开始任何阶段）
//  • 选中态用「实心填充」区分，而不是靠边框颜色差异——边框颜色留给状态语义，避免两套颜色打架。
//  • 绑定较多（>MAX_VISIBLE）时，多余胶囊收进「更多 ▾」下拉；下拉内保留「管理代码库」入口。

const STATUS_META: Record<
  SystemStatus,
  { label: string; idle: string; active: string; dot: string; text: string }
> = {
  done: {
    label: "全部完成",
    idle: "bg-ok-soft text-ok border-ok/40 hover:border-ok",
    active: "bg-ok text-white border-ok",
    dot: "bg-ok",
    text: "text-ok",
  },
  running: {
    label: "进行中",
    idle: "bg-brand/10 text-brand border-brand/40 hover:border-brand",
    active: "bg-brand text-brand-foreground border-brand",
    dot: "bg-brand",
    text: "text-brand",
  },
  waiting: {
    label: "等待执行",
    idle: "bg-muted/60 text-muted-foreground border-border hover:border-foreground/40",
    active: "bg-brand text-brand-foreground border-brand",
    dot: "bg-muted-foreground/50",
    text: "text-muted-foreground",
  },
};

export function SystemCapsuleBar({
  codebases,
  currentCodebaseId,
  onSelect,
  onManage,
  statuses = {},
  users = [],
  ledger = null,
  onLedger,
}: {
  codebases: CodebaseBinding[];
  currentCodebaseId: string | null;
  onSelect: (id: string | null) => void;
  onManage: () => void;
  statuses?: Record<string, SystemStatus>;
  users?: User[];
  // 跨系统交互契约台账摘要（需求级，不归属任何单一系统）：total=0 时入口胶囊隐藏
  ledger?: { total: number; unclosed: number } | null;
  onLedger?: () => void;
}) {
  const [moreOpen, setMoreOpen] = useState(false);
  const MAX_VISIBLE = 4; // 最多常驻展示的代码库胶囊数（超出收进「更多 ▾」）

  // 把 owner（可能是 user id / username / display_name）解析为可显示的负责人对象
  const resolveOwner = (owner?: string): User | null => {
    if (!owner) return null;
    const o = owner.trim();
    return (
      users.find(
        (u) => u.id === o || u.username === o || u.display_name === o,
      ) ?? null
    );
  };

  // 负责人头像底色：按名字稳定取色，避免每次渲染抖动。
  // 取高饱和、高明度的鲜明色（相邻色相拉开距离，便于一眼分辨不同负责人）；
  // 刻意不用深色/低饱和色——16px 的小圆点在顶栏里会糊成一片灰点。
  const AVATAR_PALETTE = [
    "#1E6BFF", // 亮蓝
    "#00C48C", // 亮绿
    "#8B5CF6", // 亮紫
    "#FF7A00", // 亮橙
    "#FF3D71", // 亮玫红
    "#00BCD4", // 亮青
    "#D946EF", // 亮品红
    "#FFB020", // 亮琥珀
  ];
  const avatarColor = (key: string) => {
    let h = 0;
    for (const ch of key) h = (h * 31 + ch.charCodeAt(0)) >>> 0;
    return AVATAR_PALETTE[h % AVATAR_PALETTE.length];
  };
  // 头像文字色：按底色亮度自动取深/浅，保证高饱和浅色（如琥珀、亮绿）上也有足够对比度
  const avatarTextColor = (hex: string) => {
    const c = hex.replace("#", "");
    const toLin = (v: number) =>
      v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4);
    const L =
      0.2126 * toLin(parseInt(c.slice(0, 2), 16) / 255) +
      0.7152 * toLin(parseInt(c.slice(2, 4), 16) / 255) +
      0.0722 * toLin(parseInt(c.slice(4, 6), 16) / 255);
    return L > 0.45 ? "#17171A" : "#FFFFFF";
  };

  // 单个胶囊：系统名 + 负责人头像 + 状态色（整颗胶囊着色，无闪烁）
  const Capsule = ({
    id,
    label,
    owner,
    status,
    active,
  }: {
    id: string;
    label: string;
    owner?: string;
    status: SystemStatus;
    active: boolean;
  }) => {
    const ow = resolveOwner(owner);
    const initial = (ow?.display_name || ow?.username || owner || "?").trim().charAt(0).toUpperCase();
    const meta = STATUS_META[status];
    const avatarBg = avatarColor(ow?.id || owner || "");
    return (
      <button
        type="button"
        onClick={() => onSelect(id)}
        title={
          `系统：${label}` +
          (ow ? ` · 负责人 ${ow.display_name}` : "") +
          ` · ${meta.label}`
        }
        className={cn(
          "group flex items-center gap-1.5 h-7 pl-2.5 pr-2 rounded-full border text-[12px] font-semibold whitespace-nowrap transition shrink-0",
          // 选中态：跨状态统一的「实心品牌色填充 + 加粗 + 勾选」——所有系统选中都实心蓝，
          // 不再因状态(等待/进行中/完成)而出现强弱差异；状态信息靠未选中时的圆点色区分。
          active ? `${meta.active} shadow-sm font-bold` : meta.idle,
        )}
      >
        {/* 选中时以「勾选」标记替代状态点，配合实心品牌色填充，使「选中」一眼可辨 */}
        {active ? (
          <Check className="h-3 w-3 shrink-0" strokeWidth={3} />
        ) : (
          <span
            className={cn(
              "w-1.5 h-1.5 rounded-full shrink-0",
              meta.dot,
            )}
          />
        )}
        <span className="max-w-[120px] truncate">{label}</span>
        {owner ? (
          <span
            className="flex items-center justify-center w-[18px] h-[18px] rounded-full text-[10px] font-bold shrink-0 ring-1 ring-white/60"
            style={{ background: avatarBg, color: avatarTextColor(avatarBg) }}
            title={ow ? `负责人：${ow.display_name}` : `负责人：${owner}`}
          >
            {initial}
          </span>
        ) : null}
      </button>
    );
  };

  // 保证「当前选中系统」一定出现在常驻条上：若选中项落在 overflow（>MAX_VISIBLE），
  // 把它与最后一个常驻位互换，避免选中后胶囊被收进「更多 ▾」而看不到选中效果。
  const activeIdx = codebases.findIndex((c) => c.id === currentCodebaseId);
  let ordered = codebases;
  if (activeIdx > 0 && activeIdx >= MAX_VISIBLE) {
    ordered = [...codebases];
    const lastVisible = MAX_VISIBLE - 1;
    [ordered[lastVisible], ordered[activeIdx]] = [ordered[activeIdx], ordered[lastVisible]];
  }
  const visible = ordered.slice(0, MAX_VISIBLE);
  const overflow = ordered.slice(MAX_VISIBLE);

  return (
    <div className="min-w-0 max-w-[46vw] overflow-x-auto flex items-center gap-1.5 scrollbar-thin">
      {visible.map((cb) => (
        <Capsule
          key={cb.id}
          id={cb.id}
          label={cb.name || cb.git_url}
          owner={cb.owner}
          status={statuses[cb.id] ?? "waiting"}
          active={currentCodebaseId === cb.id}
        />
      ))}

      {overflow.length > 0 && (
        <div className="relative">
          <button
            type="button"
            onClick={() => setMoreOpen((o) => !o)}
            className={cn(
              "flex items-center gap-1 h-7 px-2.5 rounded-full border text-[12px] font-semibold transition",
              moreOpen
                ? "bg-brand text-brand-foreground border-brand"
                : "bg-muted/60 text-foreground border-border hover:border-brand/60",
            )}
            title="更多系统"
          >
            更多 <span className="opacity-70">({overflow.length})</span>
            <ChevronDown className="h-3.5 w-3.5" />
          </button>
          {moreOpen && (
            <>
              {/* 透明遮罩：点击空白关闭下拉 */}
              <div
                className="fixed inset-0 z-10"
                onClick={() => setMoreOpen(false)}
              />
              <div className="absolute right-0 mt-1 z-20 min-w-[200px] rounded-xl border border-border bg-card shadow-lg p-1 space-y-0.5">
                {overflow.map((cb) => {
                  const ow = resolveOwner(cb.owner);
                  const meta = STATUS_META[statuses[cb.id] ?? "waiting"];
                  const ddBg = avatarColor(ow?.id || cb.owner || "");
                  return (
                    <button
                      key={cb.id}
                      type="button"
                      onClick={() => {
                        onSelect(cb.id);
                        setMoreOpen(false);
                      }}
                      className={cn(
                        "flex items-center gap-2 w-full h-8 px-2 rounded-lg text-[12px] text-left transition",
                        currentCodebaseId === cb.id
                          ? "bg-brand/10 text-brand font-semibold"
                          : "text-foreground hover:bg-muted/60",
                      )}
                    >
                      <span className={cn("w-1.5 h-1.5 rounded-full shrink-0", meta.dot)} />
                      <span className="flex-1 truncate">{cb.name || cb.git_url}</span>
                      <span className={cn("text-[10.5px] shrink-0", meta.text)}>
                        {meta.label}
                      </span>
                      {cb.owner ? (
                        <span
                          className="flex items-center justify-center w-[18px] h-[18px] rounded-full text-[10px] font-bold shrink-0 ring-1 ring-white/60"
                          style={{ background: ddBg, color: avatarTextColor(ddBg) }}
                          title={ow ? `负责人：${ow.display_name}` : `负责人：${cb.owner}`}
                        >
                          {(ow?.display_name || ow?.username || cb.owner).trim().charAt(0).toUpperCase()}
                        </span>
                      ) : null}
                      {currentCodebaseId === cb.id ? (
                        <Check className="h-3.5 w-3.5 text-brand shrink-0" />
                      ) : null}
                    </button>
                  );
                })}
                <div className="h-px bg-border my-1" />
                <button
                  type="button"
                  onClick={() => {
                    setMoreOpen(false);
                    onManage();
                  }}
                  className="flex items-center gap-2 w-full h-8 px-2 rounded-lg text-[12px] text-muted-foreground hover:bg-muted/60"
                >
                  <GitBranch className="h-3.5 w-3.5" /> 管理代码库
                </button>
              </div>
            </>
          )}
        </div>
      )}

      {/* 跨系统交互契约：需求级虚拟产物的入口胶囊（虚线边框区分「实体代码库」）。
          聚合状态点：任一条目待确认 / 争议 → 黄点；全部已确认 → 绿点；暂无条目 → 中性灰点。
          多代码库需求常驻显示（空台账也给出入口，可点开面板 / 触发懒入账）；单库需求由父级不传 ledger。 */}
      {ledger && onLedger && (
        <button
          type="button"
          onClick={onLedger}
          title={
            ledger.total === 0
              ? "跨系统交互契约（暂无条目，各系统 Research 确认后将自动入账，可点开面板手动归并）"
              : `跨系统交互契约 ${ledger.total} 条` +
                (ledger.unclosed > 0
                  ? ` · ${ledger.unclosed} 项未闭环（plan / design 被门禁拦截）`
                  : " · 全部已确认")
          }
          className={cn(
            "flex items-center gap-1.5 h-7 pl-2.5 pr-2 rounded-full border border-dashed text-[12px] font-semibold whitespace-nowrap transition shrink-0",
            ledger.total === 0
              ? "border-border bg-muted/50 text-muted-foreground hover:border-brand/60 hover:text-foreground"
              : ledger.unclosed > 0
                ? "border-amber-400/80 bg-amber-50/70 text-amber-700 hover:border-amber-500"
                : "border-emerald-400/80 bg-emerald-50/70 text-emerald-700 hover:border-emerald-500",
          )}
        >
          <ArrowLeftRight className="h-3 w-3" />
          跨系统契约
          <span
            className={cn(
              "w-1.5 h-1.5 rounded-full shrink-0",
              ledger.total === 0
                ? "bg-muted-foreground/40"
                : ledger.unclosed > 0
                  ? "bg-amber-500"
                  : "bg-emerald-500",
            )}
          />
          {ledger.unclosed > 0 && (
            <span className="inline-flex items-center rounded-full bg-amber-500 px-1.5 text-[10px] font-bold text-white">
              {ledger.unclosed}
            </span>
          )}
        </button>
      )}

      {/* 始终保留一个显式的「管理」入口（溢出场景之外的常规入口） */}
      {overflow.length === 0 && (
        <button
          type="button"
          onClick={onManage}
          className="flex items-center gap-1 h-7 px-2 rounded-full border border-border bg-muted/60 text-[12px] text-muted-foreground hover:border-brand/60 hover:text-foreground transition"
          title="关联 / 管理代码库"
        >
          <GitBranch className="h-3.5 w-3.5" /> 管理
        </button>
      )}
    </div>
  );
}
