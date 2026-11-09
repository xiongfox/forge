import { Modal } from "../ui";
import { CodebasePanel } from "../CodebasePanel";
import type { CodebaseBinding, User } from "../../lib/api";

/**
 * 「关联代码库」弹窗（导航条「代码库」入口）。维护与主区版面解耦，关闭时由调用方
 * 重算评审范围——绑定增删改会改变范围签名，后端据此把过期确认自动失效。
 */
export function CodebaseDialog({
  open, onClose, requirementId, users, onChanged, onCodebasesChange,
}: {
  open: boolean;
  onClose: () => void;
  requirementId: string | null;
  users: User[];
  /** 绑定变更后刷新阶段总览 / 元信息 / 代码库列表 */
  onChanged: () => Promise<void>;
  onCodebasesChange: (list: CodebaseBinding[]) => void;
}) {
  return (
    <Modal
      open={open}
      onClose={onClose}
      title="关联代码库"
      description="绑定 git 地址 / 分支 / 本地路径；Plan 现状分析、Build 改码、Review 评审范围均基于此"
      width="max-w-2xl"
    >
      {requirementId && (
        <CodebasePanel
          requirementId={requirementId}
          users={users}
          onChanged={onChanged}
          onCodebasesChange={onCodebasesChange}
        />
      )}
    </Modal>
  );
}
