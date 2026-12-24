import { forwardRef, useImperativeHandle, useRef } from "react";
import { Badge, Button, Hint } from "./ui";
import { CodebasePanel } from "./CodebasePanel";
import type { CodebaseBinding, Requirement, User } from "../lib/api";

// 右栏「关联与操作」自治组件：代码库绑定 + 生命周期状态操作，全部即时生效。
// 两类东西放一起不是因为字段相似，而是因为提交语义相同——都不参与「保存修改」，
// 点击即写回服务端。对外暴露 scrollToCodebase 供「关联代码库」入口直达滚动定位。
export interface StatePanelHandle {
  scrollToCodebase: () => void;
}

export interface StatePanelProps {
  requirement: Requirement;
  users: User[];
  initialCodebasesExpanded: boolean;
  onCodebasesChanged?: (requirementId: string) => void | Promise<void>;
  onCodebasesChange?: (requirementId: string, items: CodebaseBinding[]) => void;
  onCloseRequirement?: (id: string, reason?: string) => Promise<void>;
  onReopenRequirement?: (id: string) => Promise<void>;
  onArchiveRequirement?: (id: string, reason?: string) => Promise<void>;
  onClose: () => void;
  onError: (msg: string) => void;
}

export const RequirementStatePanel = forwardRef<StatePanelHandle, StatePanelProps>(
  function RequirementStatePanel({
    requirement, users, initialCodebasesExpanded,
    onCodebasesChanged, onCodebasesChange,
    onCloseRequirement, onReopenRequirement, onArchiveRequirement,
    onClose, onError,
  }, ref) {
    const codebaseSectionRef = useRef<HTMLDivElement>(null);
    useImperativeHandle(ref, () => ({
      scrollToCodebase: () => {
        const el = codebaseSectionRef.current;
        // jsdom 不实现 scrollIntoView，测试环境需要这层保护
        if (el && typeof el.scrollIntoView === "function") el.scrollIntoView({ block: "start" });
      },
    }), []);

    return (
      <section aria-labelledby="req-edit-state-group" className="space-y-4">
        <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
          <h3 id="req-edit-state-group" className="text-[13px] font-medium text-foreground">代码库与状态操作</h3>
          <Badge tone="info">无需点保存</Badge>
        </div>

        <div ref={codebaseSectionRef}>
          <CodebasePanel
            key={`${requirement.id}:${initialCodebasesExpanded ? "expanded" : "collapsed"}`}
            requirementId={requirement.id}
            users={users}
            defaultCollapsed={!initialCodebasesExpanded}
            onChanged={() => onCodebasesChanged?.(requirement.id)}
            onCodebasesChange={(items) => onCodebasesChange?.(requirement.id, items)}
          />
          <Hint className="mt-2">
            代码库的绑定 / 解绑 / 修改即时生效，不随「保存配置」提交；绑定内容变化会使已执行阶段标记为需重跑，仅调整构建环境约定不影响已有产出。
          </Hint>
        </div>

        {/* 状态组：只读状态用语义徽章；生命周期动作按破坏性分级——归档
            用 destructive，关闭 / 重开用 outline，绝不再伪装成可点文字。 */}
        {(onCloseRequirement || onReopenRequirement || onArchiveRequirement) && (
          <div className="rounded-lg border border-border bg-muted/20 p-3">
            <div className="mb-3 flex flex-wrap items-center gap-x-2 gap-y-1">
              <span className="text-[12px] font-medium text-foreground">状态与操作</span>
              <Badge tone="info">即时生效</Badge>
            </div>
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div className="flex items-center gap-2 text-[12px] text-fg-3">
                当前状态
                <Badge tone={
                  requirement.status === "closed" ? "warn"
                    : requirement.status === "archived" ? "neutral" : "brand"
                }>
                  {requirement.status === "closed" ? "已关闭"
                    : requirement.status === "archived" ? "已归档" : "进行中"}
                </Badge>
              </div>
              <div className="flex flex-wrap items-center gap-2">
                {onCloseRequirement && requirement.status !== "closed" && (
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={async () => {
                      const reason = window.prompt("关闭原因（可选）：");
                      if (reason === null) return;
                      onError("");
                      try {
                        await onCloseRequirement(requirement.id, reason || undefined);
                        onClose();
                      } catch (e) {
                        onError(e instanceof Error ? e.message : "关闭失败");
                      }
                    }}
                  >
                    关闭需求
                  </Button>
                )}
                {onReopenRequirement && requirement.status === "closed" && (
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={async () => {
                      onError("");
                      try {
                        await onReopenRequirement(requirement.id);
                        onClose();
                      } catch (e) {
                        onError(e instanceof Error ? e.message : "重开失败");
                      }
                    }}
                  >
                    重开需求
                  </Button>
                )}
                {onArchiveRequirement && (
                  <Button
                    variant="destructive"
                    size="sm"
                    title="从列表隐藏（关联数据保留，可在回收站恢复）"
                    onClick={async () => {
                      if (!window.confirm("归档需求将从列表隐藏（关联数据保留，可在回收站恢复）。确认归档？")) return;
                      onError("");
                      try {
                        await onArchiveRequirement(requirement.id);
                        onClose();
                      } catch (e) {
                        onError(e instanceof Error ? e.message : "归档失败");
                      }
                    }}
                  >
                    归档
                  </Button>
                )}
              </div>
            </div>
          </div>
        )}
      </section>
    );
  },
);
