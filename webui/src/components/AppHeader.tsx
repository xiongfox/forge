import { useState } from "react";
import {
  ChevronDown, Settings2, Sun, Moon, Users, LogOut, Search, MessageSquareCode, UserCog, PanelLeft,
} from "lucide-react";
import { Button } from "./ui";
import { avatarColor } from "../lib/avatar";
import type { User } from "../lib/api";
import { usePlane } from "../lib/plane";

// 顶栏：品牌标识 + 搜索 / LLM 配置 / 主题 / 用户菜单。
//
// 设计约束：**顶栏不再提供「全局默认供应商 / 模型」切换入口**。全局默认值由 providers.yaml
// 决定、在「LLM 配置」弹窗里维护；真正需要换模型时在各阶段卡片的「定制」里按阶段覆盖
// （需求覆盖 > 阶段静态默认 > 全局默认）。顶栏再放一个全局下拉只会与阶段卡片形成两套口径。
//
// 「LLM 配置」是系统级设置，用一个 ico-only 齿轮一步直达：它是修服务地址与密钥的入口，
// 不能依赖供应商数据是否加载成功，也不能藏在任何下拉里。⌘K 里有同名命令作为第二条路径。
//
// 「阶段模板管理」提升为一级入口：此前只藏在用户菜单 / ⌘K 里，而它决定所有新需求的
// 默认提示词 / 验收标准 / 关联技能，是最该被看见的治理能力。顶栏常驻按钮仅管理员可见，
// 文案与 title 都写明「仅影响新需求」，与阶段卡片「定制」（本需求 × 本阶段）区分作用域；
// 首页「默认阶段管道」区块另有同功能入口。用户菜单里的重复项已移除，⌘K 命令保留为
// 键盘路径、阶段定制弹窗的「改默认模板」保留为上下文跳转。
//
// 注意：「全局提示词」本身仍不在顶栏常驻（并列常驻会被当成同一个功能），
// 顶栏保留「搜索 ⌘K」作为可见发现点。
//
// 本组件只自持用户菜单这一个纯展示态——放在 App 里会平白增加容器组件的重渲染范围。

/** 未选中需求时的副标题：把静态口号换成环境摘要，让顶栏也有信息量 */
function summaryLine(reqCount?: number, inProgress?: number, pending?: number): string {
  if (reqCount === undefined) return "流程可按需求编排";
  if (reqCount === 0) return "还没有需求，从一个需求开始";
  const parts = [`${reqCount} 个需求`];
  if (inProgress) parts.push(`${inProgress} 进行中`);
  if (pending) parts.push(`${pending} 项待确认`);
  return parts.join(" · ");
}
export function AppHeader({
  onOpenProviderConfig,
  dark,
  onToggleDark,
  authUser,
  onOpenUserManagement,
  onOpenStageTemplates,
  onOpenRoleAdmin,
  onLogout,
  pipelineLabel,
  pipelineCustomized,
  onOpenPalette,
  reqCount,
  inProgressCount,
  pendingCount,
  onBackToOverview,
  onToggleSidebar,
}: {
  onOpenProviderConfig: () => void;
  dark: boolean;
  onToggleDark: () => void;
  authUser: User;
  onOpenUserManagement: () => void;
  /** 管理员一级入口回调；未传（非管理员 / 测试桩）时不渲染按钮 */
  onOpenStageTemplates?: () => void;
  /** 管理员角色人格管理入口；未传时不渲染按钮 */
  onOpenRoleAdmin?: () => void;
  onLogout: () => void | Promise<void>;
  // 选中需求的有效管道链（如 "规划 → 设计 → 合规审查 → 评审 → 测试"）；无选中时为 null。
  pipelineLabel?: string | null;
  // 该需求是否做过结构定制（自定义阶段 / 移除阶段 / 改序），用于展示「已定制」徽标。
  pipelineCustomized?: boolean;
  // 打开命令面板（Cmd/Ctrl+K）：顶栏留一个可见入口，否则快捷键只能靠口口相传
  onOpenPalette?: () => void;
  // 未选中需求时的环境摘要（替代静态口号）：需求总数 / 进行中 / 全站待确认事项
  reqCount?: number;
  inProgressCount?: number;
  pendingCount?: number;
  // 选中需求时传入：点击左上角 F 回到工作台概览（首页看板）
  onBackToOverview?: () => void;
  // 窄屏需求列表入口：抽屉模式下侧栏收起后整条让出（见 Sidebar 的 overlay 分支），
  // 展开入口必须由顶栏承担，否则窄屏用户再也打不开需求列表。
  onToggleSidebar?: () => void;
}) {
  // 控制面实例不提供本机 LLM 配置（providers.yaml 与密钥都在执行节点）。
  const { executionAvailable } = usePlane();
  const [userMenuOpen, setUserMenuOpen] = useState(false);

  return (
    <header className="flex items-center gap-3 px-4 py-2.5 border-b border-border bg-card shrink-0">
      {/* 左上角 F：选中需求时是「回到工作台概览」的入口（此前选中是单向的，
          进过需求就再也回不到首页看板，刷新还会被自动恢复到上次的需求）。 */}
      {onBackToOverview ? (
        <button
          type="button"
          onClick={onBackToOverview}
          title="返回工作台概览"
          aria-label="返回工作台概览"
          className="w-8 h-8 rounded-lg bg-brand text-brand-foreground flex items-center justify-center font-medium shrink-0 transition hover:opacity-90 focus:outline-none focus-visible:ring-2 focus-visible:ring-brand/40"
        >
          F
        </button>
      ) : (
        <div className="w-8 h-8 rounded-lg bg-brand text-brand-foreground flex items-center justify-center font-medium shrink-0">F</div>
      )}
      {/* 窄屏需求列表入口：抽屉收起后侧栏不占位，展开只能从这里进（桌面常驻侧栏，故隐藏） */}
      {onToggleSidebar && (
        <button
          type="button"
          onClick={onToggleSidebar}
          title="需求列表"
          aria-label="打开需求列表"
          className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg border border-border text-muted-foreground transition hover:bg-muted hover:text-foreground focus:outline-none focus-visible:ring-2 focus-visible:ring-brand/40 md:hidden"
        >
          <PanelLeft className="h-4 w-4" />
        </button>
      )}
      <div className="flex min-w-0 flex-1 items-center gap-2">
        <div className="min-w-0 flex-1">
          <h1 className="text-[15px] font-medium leading-tight truncate">forge · 产研一体智能工作台</h1>
          <p className="text-[11px] text-muted-foreground leading-tight truncate">
            AI Native SDLC · {pipelineLabel ?? summaryLine(reqCount, inProgressCount, pendingCount)}
          </p>
        </div>
        {pipelineCustomized && (
          <span className="shrink-0 rounded border border-brand/40 px-1.5 py-0.5 text-[11px] font-medium text-brand"
            title="该需求已自定义管道（新增阶段 / 移除阶段 / 调整顺序）">
            已定制
          </span>
        )}
      </div>

      <div className="ml-auto flex items-center gap-2 shrink-0">
        {onOpenPalette && (
          <button
            type="button"
            onClick={onOpenPalette}
            title="搜索需求 / 执行命令（⌘K 或 Ctrl+K）"
            className="flex h-8 items-center gap-1.5 rounded-lg border border-border bg-background px-2 text-[12px] text-muted-foreground transition hover:border-brand/40 hover:text-foreground"
          >
            <Search className="h-3.5 w-3.5" />
            <span className="hidden sm:inline">搜索</span>
            <kbd className="hidden h-4 items-center rounded border border-border bg-muted/60 px-1 text-[11px] font-medium md:inline-flex">
              ⌘K
            </kbd>
          </button>
        )}
        {/* 一级入口：阶段模板决定所有新需求的默认提示词 / 验收 / 技能，不能藏在下拉里。
            仅管理员可见；窄屏收为图标，aria-label 保证读屏与键盘都能识别。
            窄屏（<768）整体隐藏：顶栏放不下，⌘K 与用户菜单里都有同一入口。 */}
        {authUser.role === "admin" && onOpenStageTemplates && (
          <div className="hidden shrink-0 md:block">
            <Button
              size="sm"
              variant="outline"
              onClick={onOpenStageTemplates}
              aria-label="阶段模板管理"
              title="阶段模板管理 · 定义新需求的默认阶段提示词 / 验收标准 / 关联技能（仅管理员，不影响已有需求）"
            >
              <MessageSquareCode className="h-3.5 w-3.5" />
              <span className="hidden md:inline">阶段模板</span>
            </Button>
          </div>
        )}
        {/* 角色人格管理：仅管理员可见，维护各阶段执行角色的人格 */}
        {authUser.role === "admin" && onOpenRoleAdmin && (
          <div className="hidden shrink-0 md:block">
            <Button
              size="sm"
              variant="outline"
              onClick={onOpenRoleAdmin}
              aria-label="角色人格管理"
              title="角色人格管理 · 维护内置角色的 system_prompt（仅管理员）"
            >
              <UserCog className="h-3.5 w-3.5" />
              <span className="hidden md:inline">角色管理</span>
            </Button>
          </div>
        )}
        {/* LLM 配置直达：ico-only ghost 按钮，不依赖供应商数据，也不占用任何下拉层级。
            控制面实例里本机 providers.yaml / 密钥不在这一侧，入口直接不渲染。 */}
        {executionAvailable && (
          <div className="hidden shrink-0 md:block">
            <Button
              size="sm"
              variant="ghost"
              onClick={onOpenProviderConfig}
              aria-label="LLM 配置"
              title="LLM 配置 · 服务地址与密钥 / 供应商清单"
              className="px-2"
            >
              <Settings2 className="h-4 w-4" />
            </Button>
          </div>
        )}
        <Button size="sm" variant="ghost" onClick={onToggleDark} title="主题">
          {dark ? <Sun className="h-4 w-4" /> : <Moon className="h-4 w-4" />}
        </Button>
        {/* 用户信息：头像 + 姓名 + 角色，点击展开菜单（用户管理 / 退出登录） */}
        <div className="relative pl-2 ml-1 border-l border-border">
          <button
            type="button"
            onClick={() => setUserMenuOpen((o) => !o)}
            className="flex items-center gap-2 h-9 pl-1.5 pr-2 rounded-lg hover:bg-muted transition"
            title={authUser.display_name}
          >
            <span
              className="flex items-center justify-center h-7 w-7 rounded-full text-[12px] font-medium text-white shrink-0"
              style={{ background: avatarColor(authUser.username || authUser.display_name) }}
            >
              {(authUser.display_name || authUser.username || "?").trim().charAt(0).toUpperCase()}
            </span>
            {/* 窄屏只留头像：姓名 + 角色两行在 390px 会让按钮被压到换行、右缘被切。
                用户名与角色仍在 title 与展开菜单里可见。 */}
            <span className="hidden min-w-0 flex-col items-start leading-tight sm:flex">
              <span className="text-[12px] font-medium text-foreground truncate max-w-[96px]">
                {authUser.display_name}
              </span>
              <span className="text-[11px] text-muted-foreground whitespace-nowrap">
                {authUser.role === "admin" ? "管理员" : "成员"}
              </span>
            </span>
            <ChevronDown className="hidden h-3.5 w-3.5 text-muted-foreground sm:block" />
          </button>

          {userMenuOpen && (
            <>
              <div className="fixed inset-0 z-40" onClick={() => setUserMenuOpen(false)} />
              <div className="absolute right-0 top-full mt-2 z-50 w-48 rounded-xl border border-border bg-card shadow-xl py-1.5 animate-[fadeIn_.12s_ease]">
                <div className="px-3 py-2 border-b border-border">
                  <div className="text-[13px] font-medium text-foreground truncate">{authUser.display_name}</div>
                  <div className="text-[11px] text-muted-foreground truncate">@{authUser.username}</div>
                </div>
                {authUser.role === "admin" && (
                  <button
                    type="button"
                    onClick={() => { setUserMenuOpen(false); onOpenUserManagement(); }}
                    className="flex items-center gap-2 w-full px-3 py-2 text-[13px] text-foreground hover:bg-muted/60"
                  >
                    <Users className="h-4 w-4 text-muted-foreground" /> 用户管理
                  </button>
                )}
                {/* 阶段模板已升为顶栏一级入口，用户菜单不再重复放同一功能 */}
                <button
                  type="button"
                  onClick={async () => { setUserMenuOpen(false); await onLogout(); }}
                  className="flex items-center gap-2 w-full px-3 py-2 text-[13px] text-bad hover:bg-bad/10"
                >
                  <LogOut className="h-4 w-4" /> 退出登录
                </button>
              </div>
            </>
          )}
        </div>
      </div>
    </header>
  );
}
