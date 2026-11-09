import { useState } from "react";
import {
  Cpu, ChevronDown, Settings2, MessageSquareCode, Sun, Moon, Users, LogOut,
} from "lucide-react";
import { Button } from "./ui";
import { avatarColor } from "../lib/avatar";
import type { ProviderInfo, User } from "../lib/api";

// 顶栏：品牌标识 + 全局模型单一入口 + 提示词 / 主题 / 用户菜单。
//
// 设计约束：顶栏只保留**一个**模型入口。供应商 / 模型切换与「服务地址与密钥」维护收进同一个
// 浮层，避免顶栏常驻两个下拉 + 齿轮按钮（与阶段卡片上的逐阶段模型选择形成重复视觉噪音）。
// 逐阶段的模型覆盖仍在阶段卡片上直接选。
//
// 本组件自持两个纯展示态（模型浮层 / 用户菜单）——它们只服务于顶栏，放在 App 里会平白增加
// 容器组件的状态与重渲染范围。
export function AppHeader({
  providers,
  provider,
  model,
  models,
  onProviderChange,
  onModelChange,
  onOpenProviderConfig,
  onOpenPrompts,
  dark,
  onToggleDark,
  authUser,
  onOpenUserManagement,
  onLogout,
}: {
  providers: ProviderInfo[];
  provider: string;
  model: string;
  models: string[];
  onProviderChange: (name: string) => void;
  onModelChange: (model: string) => void;
  onOpenProviderConfig: () => void;
  onOpenPrompts: () => void;
  dark: boolean;
  onToggleDark: () => void;
  authUser: User;
  onOpenUserManagement: () => void;
  onLogout: () => void | Promise<void>;
}) {
  const [modelMenuOpen, setModelMenuOpen] = useState(false);
  const [userMenuOpen, setUserMenuOpen] = useState(false);
  // 执行器后端（claude_cli）不参与"全局模型"选择：它由各阶段「定制 → 执行模式（CLI）」决定。
  const chatProviders = providers.filter((p) => p.type !== "claude_cli");

  return (
    <header className="flex items-center gap-3 px-4 py-2.5 border-b border-border bg-card shrink-0">
      <div className="w-8 h-8 rounded-lg bg-brand text-brand-foreground flex items-center justify-center font-bold shrink-0">F</div>
      <div className="min-w-0">
        <h1 className="text-[15px] font-bold leading-tight truncate">forge · 产研一体智能工作台</h1>
        <p className="text-[11px] text-muted-foreground leading-tight truncate">AI Native SDLC — Research → Plan → Design → Build → Review → Test</p>
      </div>

      <div className="ml-auto flex items-center gap-2 shrink-0">
        {chatProviders.length > 0 && (
          <div className="relative">
            <Button
              size="sm"
              variant="ghost"
              onClick={() => setModelMenuOpen((o) => !o)}
              title={`全局默认：${providers.find((p) => p.name === provider)?.label || provider || "—"} / ${model || "—"}（点击切换或维护配置）`}
            >
              <Cpu className="h-4 w-4" />
              <span className="max-w-[110px] truncate">{model || provider || "模型"}</span>
              <ChevronDown className="h-3 w-3 opacity-60" />
            </Button>

            {modelMenuOpen && (
              <>
                <div className="fixed inset-0 z-40" onClick={() => setModelMenuOpen(false)} />
                <div className="absolute right-0 top-full mt-2 z-50 w-64 rounded-xl border border-border bg-card shadow-xl p-3 space-y-2.5 animate-[fadeIn_.12s_ease]">
                  <div className="text-[11px] text-muted-foreground leading-snug">
                    全局默认 · 各阶段可在阶段卡片上单独覆盖
                  </div>
                  <label className="block space-y-1">
                    <span className="text-[11px] font-semibold text-foreground">供应商</span>
                    <select
                      value={provider}
                      onChange={(e) => onProviderChange(e.target.value)}
                      className="w-full h-8 rounded-md border border-border bg-background px-2 text-[12px] outline-none"
                    >
                      {chatProviders.map((p) => <option key={p.name} value={p.name}>{p.label}</option>)}
                    </select>
                  </label>
                  <label className="block space-y-1">
                    <span className="text-[11px] font-semibold text-foreground">模型</span>
                    <select
                      value={model}
                      onChange={(e) => onModelChange(e.target.value)}
                      className="w-full h-8 rounded-md border border-border bg-background px-2 text-[12px] outline-none"
                    >
                      {models.map((m) => <option key={m} value={m}>{m}</option>)}
                    </select>
                  </label>
                  <button
                    type="button"
                    onClick={() => { setModelMenuOpen(false); onOpenProviderConfig(); }}
                    className="flex items-center gap-1.5 w-full pt-2 border-t border-border text-[12px] text-muted-foreground hover:text-foreground"
                  >
                    <Settings2 className="h-3.5 w-3.5" /> 维护服务地址与密钥
                  </button>
                </div>
              </>
            )}
          </div>
        )}
        <Button size="sm" variant="ghost" onClick={onOpenPrompts} title="维护各阶段提示词（自定义后运行即生效）">
          <MessageSquareCode className="h-4 w-4" /> 提示词
        </Button>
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
              className="flex items-center justify-center h-7 w-7 rounded-full text-[12px] font-bold text-white shrink-0"
              style={{ background: avatarColor(authUser.username || authUser.display_name) }}
            >
              {(authUser.display_name || authUser.username || "?").trim().charAt(0).toUpperCase()}
            </span>
            <span className="flex flex-col items-start leading-tight min-w-0">
              <span className="text-[12px] font-semibold text-foreground truncate max-w-[96px]">
                {authUser.display_name}
              </span>
              <span className="text-[10px] text-muted-foreground">
                {authUser.role === "admin" ? "管理员" : "成员"}
              </span>
            </span>
            <ChevronDown className="h-3.5 w-3.5 text-muted-foreground" />
          </button>

          {userMenuOpen && (
            <>
              <div className="fixed inset-0 z-40" onClick={() => setUserMenuOpen(false)} />
              <div className="absolute right-0 top-full mt-2 z-50 w-48 rounded-xl border border-border bg-card shadow-xl py-1.5 animate-[fadeIn_.12s_ease]">
                <div className="px-3 py-2 border-b border-border">
                  <div className="text-[13px] font-semibold text-foreground truncate">{authUser.display_name}</div>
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
