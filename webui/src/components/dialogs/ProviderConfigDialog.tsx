import { Modal } from "../ui";
import { ProviderDialog } from "../ProviderDialog";
import type { ProviderInfo } from "../../lib/api";

/**
 * 「LLM 配置」弹窗：所有大模型访问统一经 LiteLLM 代理转发到真实地址，本弹窗维护 providers.yaml。
 * 只提供弹窗外框与标题，表单与密钥维护在 ProviderDialog 内。
 */
export function ProviderConfigDialog({
  open, onClose, providers, current, onChanged, onSaved,
}: {
  open: boolean;
  onClose: () => void;
  providers: ProviderInfo[];
  current: string;
  onChanged: () => void | Promise<void>;
  onSaved: (name: string) => void;
}) {
  return (
    <Modal
      open={open}
      onClose={onClose}
      title="LLM 配置"
      description="所有大模型访问统一经 LiteLLM 代理,转发到真实地址"
      width="max-w-2xl"
    >
      <ProviderDialog
        providers={providers}
        current={current}
        onChanged={onChanged}
        onSaved={onSaved}
      />
    </Modal>
  );
}
