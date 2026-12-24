import { Badge, Input } from "./ui";
import { CollaboratorPicker } from "./CollaboratorPicker";
import { Field, GroupHeading, SELECT_CLASS } from "./RequirementEditFields";
import type { User } from "../lib/api";

// 右栏「协作与属性」自治组件：协作人 + 生命周期属性，纯受控、无内部 state。
// 字段层只讲用户语义，不暴露存储格式——负责人从成员里选（值是 id、显示姓名），
// 日期用原生 date 控件自带格式。保存语义由所在栏的位置表达，不再靠 Badge 反复解释。
export interface MetaEditorProps {
  users: User[];
  collaborators: string[];
  owner: string;
  priority: string;
  due: string;
  onCollaboratorsChange: (v: string[]) => void;
  onOwnerChange: (v: string) => void;
  onPriorityChange: (v: string) => void;
  onDueChange: (v: string) => void;
}

export function RequirementMetaEditor({
  users, collaborators, owner, priority, due,
  onCollaboratorsChange, onOwnerChange, onPriorityChange, onDueChange,
}: MetaEditorProps) {
  return (
    <section aria-labelledby="req-edit-meta-group" className="space-y-4">
      <GroupHeading
        id="req-edit-meta-group"
        title="协作与属性"
        badge={<Badge tone="neutral">随「保存配置」提交</Badge>}
      />

      <Field
        label="协作人员"
        count={collaborators.length}
        hint="关联到本需求的成员；在左侧需求列表会以头像展示。仅协作人（及 admin）能看见并操作本需求——取消勾选自己后，本需求将从你的列表中消失。"
      >
        <CollaboratorPicker users={users} selected={collaborators} onChange={onCollaboratorsChange} />
      </Field>

      <div className="rounded-lg border border-border bg-muted/20 p-3">
        <div className="mb-3 flex flex-wrap items-center gap-x-2 gap-y-1">
          <span className="text-[12px] font-medium text-foreground">需求生命周期</span>
          {/* 说明放在组标题这一行，而不是只挂在「负责人」一个字段下：
              否则该字段多出一行 hint，同排三个控件的基线被撑歪。 */}
          <span className="text-[11px] text-fg-3">负责人可留空</span>
        </div>
        <div className="grid grid-cols-1 items-start gap-3 sm:grid-cols-3">
          <Field label="负责人" htmlFor="req-edit-owner">
            {users && users.length > 0 ? (
              <select
                id="req-edit-owner"
                value={owner}
                onChange={(e) => onOwnerChange(e.target.value)}
                className={SELECT_CLASS}
              >
                <option value="">未指定</option>
                {users.filter((u) => !u.disabled).map((u) => (
                  <option key={u.id} value={u.id}>{u.display_name || u.username}</option>
                ))}
                {/* 历史负责人可能已不在成员列表：保留原值，避免打开弹窗就被静默清空 */}
                {owner && !users.some((u) => u.id === owner) && (
                  <option value={owner}>{owner}（历史记录）</option>
                )}
              </select>
            ) : (
              <Input
                id="req-edit-owner"
                value={owner}
                onChange={(e) => onOwnerChange(e.target.value)}
                placeholder="负责人 ID"
              />
            )}
          </Field>
          <Field label="优先级" htmlFor="req-edit-priority">
            <select
              id="req-edit-priority"
              value={priority}
              onChange={(e) => onPriorityChange(e.target.value)}
              className={SELECT_CLASS}
            >
              <option value="">未指定</option>
              <option value="low">低</option>
              <option value="normal">普通</option>
              <option value="high">高</option>
              <option value="urgent">紧急</option>
            </select>
          </Field>
          <Field label="截止日期" htmlFor="req-edit-due">
            <Input
              id="req-edit-due"
              type="date"
              value={due}
              onChange={(e) => onDueChange(e.target.value)}
            />
          </Field>
        </div>
      </div>
    </section>
  );
}
