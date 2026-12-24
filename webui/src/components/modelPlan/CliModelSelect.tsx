import { useEffect, useRef, useState } from "react";
import type { ExecutorModels } from "../../lib/api";
import { PLAN_SELECT_CLASS } from "./modelPlanSelect";

/**
 * 执行器「内建模型」下拉（仅用于**未开启网关**的 native 执行器）。
 *
 * 数据源是 `GET /api/executors/{id}/models`——各 CLI 自己认识的模型 ID
 * （codebuddy 的 `deepseek-v4-pro`、`custom-local:chat`），与 providers.yaml 里的
 * LiteLLM 别名是两套命名空间。执行器默认走网关（仅显式 use_gateway:false 退出），
 * 走网关时这里会被供应商/模型下拉取代，调用方据此分流，不要混用两种清单。
 *
 * 三种降级形态（都不该阻塞卡片渲染）：
 *   - 清单未加载 → 禁用下拉 + 「加载中…」
 *   - 该 CLI 没有模型参数（dsh headless）→ 只展示说明，不给假入口
 *   - 探测失败 / 清单为空（trae 未登录）→ 仍可手填？不——给空下拉 + 提示原因，
 *     因为乱填模型 ID 会让 CLI 启动即失败，不如留空用默认
 */
export function CliModelSelect({
  cli, value, disabled, meta, onLoad, onRefresh, onChange, ariaLabel,
}: {
  cli: string;
  value: string;
  disabled?: boolean;
  /** 该执行器的清单结果（未加载为 undefined） */
  meta?: ExecutorModels;
  /** 选中执行器时懒加载清单（内部按 id 去重，可安全重复调用） */
  onLoad: (cli: string) => void;
  /** 绕过后端缓存重新探测（换账号登录 / 改了自定义模型后）。返回探测结果时用于回显结果 */
  onRefresh?: (cli: string) => void | Promise<ExecutorModels | null | void>;
  onChange: (model: string) => void;
  ariaLabel?: string;
}) {
  // 选中执行器即拉清单。用 ref 持有 onLoad：父组件（StageCard）传的是内联箭头函数，
  // 每次渲染都是新引用，直接放进依赖会让 effect 跟着父组件重渲染反复触发请求。
  const onLoadRef = useRef(onLoad);
  onLoadRef.current = onLoad;
  useEffect(() => {
    if (cli) onLoadRef.current(cli);
  }, [cli]);

  // 重新探测必须有进行中/结果反馈：探测要 fork 一次 CLI（约 6~10s），
  // 无反馈时点了 ↻ 看起来像「没触发」；同时进行中/成功失败都以本地状态显式告知。
  const [refreshing, setRefreshing] = useState(false);
  const [refreshNote, setRefreshNote] = useState("");
  const refreshingRef = useRef(false);
  const handleRefresh = async () => {
    if (!onRefresh || refreshingRef.current) return;
    refreshingRef.current = true;
    setRefreshing(true);
    setRefreshNote("");
    try {
      const res = await onRefresh(cli);
      // 只有拿到真实探测结果才回显结论；返回 undefined 的只读调用方不编结果
      if (res && typeof res === "object") {
        const logged = (res as ExecutorModels).auth?.logged_in;
        if (logged === true) setRefreshNote("已重新探测：登录态正常");
        else if (logged === false) setRefreshNote("已重新探测：仍未检测到登录态");
        else setRefreshNote("已重新探测");
      } else if (res === null) {
        setRefreshNote("重新探测失败，请重试");
      }
    } catch {
      setRefreshNote("重新探测失败，请重试");
    } finally {
      refreshingRef.current = false;
      setRefreshing(false);
    }
  };

  const loading = !meta;
  const canSelect = !!meta?.supports_model_selection;
  const models = meta?.models || [];
  const current = value || "";
  // 用户之前选的模型已不在清单里（换了账号 / 模型下线）：仍要显示出来，
  // 否则下拉会静默跳回第一项，让人以为选择丢了。
  const staleCurrent = current && !models.some((m) => m.id === current);

  const hint = meta?.error || meta?.hint || "";
  // 本机未登录（codebuddy 的免费模型依赖终端 `/login`）：探测明确判否才提示，
  // 无法判定（logged_in=null，超时/CLI 版本差异）不告警也不挡选择。
  const auth = meta?.auth;
  const loginBlocked = auth?.logged_in === false;
  const guidance = auth?.guidance;
  const loginHint = loginBlocked
    ? (guidance?.hint || `请先在本机终端运行 ${cli} 并输入 /login 完成登录`)
    : "";
  const title = [
    loginBlocked ? guidance?.text : "",
    loginBlocked ? "登录后在终端完成授权，再点 ↻ 重新探测；登录态保存在本机，forge 不代持凭据" : "",
    hint,
    meta?.source === "account" ? "清单来自该 CLI 当前账号实际可用的模型（随登录账号变化）" : "",
    meta?.source === "help" ? "清单来自该 CLI 的 --help 候选（未登录时如此，可能不等于账号实际可用）" : "",
    meta?.source === "cli" ? "清单来自该 CLI 的 models 命令" : "",
    onRefresh ? "点击 ↻ 重新探测" : "",
  ].filter(Boolean).join("；");

  if (meta && !canSelect) {
    return (
      <span className="text-[11px] text-fg-3" title={title || undefined}>
        · {hint || "该 CLI 不支持命令行指定模型"}
      </span>
    );
  }

  return (
    <>
      <span>/</span>
      <select
        value={current}
        disabled={disabled || loading}
        onChange={(e) => onChange(e.target.value)}
        className={PLAN_SELECT_CLASS}
        aria-label={ariaLabel || `${cli} 模型`}
        title={title || "该 CLI 的内建模型（不经 LiteLLM 代理）"}
      >
        <option value="">
          {loading
            ? "加载中…"
            : meta?.default_model
              ? `（默认：${meta.default_model}）`
              : "（CLI 默认模型）"}
        </option>
        {staleCurrent && (
          <option value={current}>{current}（已不在清单）</option>
        )}
        {models.map((m) => (
          <option key={m.id} value={m.id}>
            {m.label && m.label !== m.id ? `${m.label} · ${m.id}` : m.id}
          </option>
        ))}
      </select>
      {loginBlocked && (
        <span
          className="rounded bg-warn-soft px-1 text-[11px] text-warn-text"
          title={guidance?.text || loginHint}
          role="status"
        >
          ⛔ 未登录 · {loginHint}
        </span>
      )}
      {onRefresh && (
        <>
          <button
            type="button"
            // 只有外部写入中（如模型方案保存中）或本次探测进行中才禁用；
            // 不再依赖 `loading = !meta`：首次探测失败/超时后 meta 永远缺失，
            // 旧条件会让 ↻ 永久置灰，用户明知已登录也无入口重新探测（2026-12-18 实测）。
            disabled={disabled || refreshing}
            aria-busy={refreshing || undefined}
            onClick={() => void handleRefresh()}
            className="rounded px-1 text-[11px] text-fg-3 hover:text-fg-1 disabled:opacity-40"
            title="重新探测模型清单（换账号登录后使用）"
            aria-label="刷新模型清单"
          >
            {refreshing ? "探测中…" : "↻"}
          </button>
          {refreshNote && (
            <span className="text-[11px] text-fg-2" aria-live="polite">{refreshNote}</span>
          )}
        </>
      )}
    </>
  );
}
