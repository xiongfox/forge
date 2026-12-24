/**
 * 自定义阶段表单的单一契约来源。
 *
 * 「流程编排页」的「新建 / 编辑阶段」与「阶段模板管理 → 自定义阶段」治理台的
 * 新建 / 编辑表单共用这里的选项与映射规则，避免两处各写一套又漂移。
 *
 * 两个曾经重复 / 含混的维度在这里收口：
 * 1. **执行器**（2026-11-14 定稿，2026-11-15 扩展）：类型只有两种——「自研执行器」与
 *    「外部 CLI 执行器」；外部 CLI 现在可选 claude / codebuddy / trae / dsh
 *    （`shell_cli` 字段，取值见 config/executors.yaml）。存量「Claude CLI 执行器」等价于
 *    `shell_cli: claude`，语义与旧数据完全兼容。
 *    早期 UI 给过「执行器」+「执行模式」两个下拉，后来合并成三选一的「运行方式」
 *    （doc / multi_doc / shell），其中前两个其实都是自研、只差产出结构。现按用户
 *    拍板彻底删除多角色（multi_doc）路径，执行器严格二选一：
 *      - 自研执行器        → kind=doc,         execution_mode=self
 *      - Claude CLI 执行器 → kind=claude_code, execution_mode=shell
 *    落库仍是这两个字段，**payload 契约不变、零后端改动**。后端 VALID_STAGE_KINDS
 *    仍保留 multi_doc，是因为内置阶段（sdlc.yaml stage_catalog）依赖它；自定义阶段
 *    不再新建 / 编辑这类定义，存量记录保存时由 validate_custom_stage 的
 *    `d.pop("phases")` 自然收敛成单文档（表单会显式警示，不静默丢配置）。
 * 2. **共享范围**：从布尔 `shared` 升级为三态 `shared_scope`；`shared` 保留为派生兼容
 *    字段（public ⇔ true），旧数据只有 bool 时由 `normalizeSharedScope` 归一化。
 */

/* -------------------------------------------------------------------------- */
/* 共享范围                                                                     */
/* -------------------------------------------------------------------------- */

export type SharedScope = "requirement" | "private" | "public";

/** 徽标色档：与 ui.tsx 的 BadgeTone 字面量子集对齐（刻意不 import 组件层，避免反向依赖）。 */
type ScopeTone = "neutral" | "info" | "ok";

export interface ShareScopeOption {
  value: SharedScope;
  /** 下拉框里的完整文案 */
  label: string;
  /** 列表徽标短文案 */
  short: string;
  hint: string;
  tone: ScopeTone;
}

export const SHARE_SCOPES: readonly ShareScopeOption[] = [
  {
    value: "requirement",
    label: "仅当前需求可用",
    short: "仅本需求",
    hint: "只属于当前需求，不会进入任何共享库",
    tone: "neutral",
  },
  {
    value: "private",
    label: "私有 · 自己的所有需求可用",
    short: "私有",
    hint: "只有你自己能在其它需求里复制选用，其他人看不到",
    tone: "info",
  },
  {
    value: "public",
    label: "共享 · 所有人、所有需求可用",
    short: "共享",
    hint: "所有人都能从共享库复制选用；复制后是独立定义，改动互不影响",
    tone: "ok",
  },
] as const;

const SCOPE_MAP = new Map<SharedScope, ShareScopeOption>(
  SHARE_SCOPES.map((s) => [s.value, s]),
);

function isSharedScope(v: unknown): v is SharedScope {
  return v === "requirement" || v === "private" || v === "public";
}

/** 旧数据兼容：新字段优先；只有 bool 时 true→public / false→requirement（不擅自扩大可见范围）。 */
export function normalizeSharedScope(d?: {
  shared?: boolean | null;
  shared_scope?: string | null;
} | null): SharedScope {
  const raw = (d?.shared_scope ?? "").trim();
  if (isSharedScope(raw)) return raw;
  return d?.shared ? "public" : "requirement";
}

export function shareScopeOption(scope: SharedScope): ShareScopeOption {
  return SCOPE_MAP.get(scope) || SHARE_SCOPES[0];
}

/** 提交时同时写两份：scope 是新事实源，shared 兼容旧的后端 / 旧客户端读取。 */
export function withShareScope<T extends object>(payload: T, scope: SharedScope) {
  return { ...payload, shared_scope: scope, shared: scope === "public" };
}

/* -------------------------------------------------------------------------- */
/* 执行器                                                                       */
/* -------------------------------------------------------------------------- */

/** 自定义阶段只有两种执行器；产出结构恒为单文档（doc 或 claude_code）。 */
export type Executor = "self" | "claude_cli";

export interface ExecutorOption {
  value: Executor;
  label: string;
  hint: string;
}

export const EXECUTORS: readonly ExecutorOption[] = [
  {
    value: "self",
    label: "自研执行器",
    hint: "由 forge 自研调用器执行（默认）；构建阶段可用工具直接改代码库",
  },
  {
    value: "claude_cli",
    label: "Claude CLI 执行器",
    hint: "借用 Claude Code CLI 直接执行（含改码）；不走 forge 自研 LLM",
  },
] as const;

/**
 * 外部 CLI 的展示名。执行器从「claude 一种」扩到 4 种后，共享库 / 编排列表里
 * 不能再把 shell 阶段一律显示成「Claude CLI 执行器」——那会让用户以为改不了。
 */
export const CLI_LABELS: Record<string, string> = {
  claude: "Claude CLI",
  codebuddy: "CodeBuddy CLI",
  trae: "Trae CLI",
  dsh: "dsh（DeepSeek Harness）",
  // 历史别名：早期把 CodeBuddy CLI 记作 workbuddy（本机并无该可执行文件）。
  // 旧配置里可能残留该值，展示层统一显示为 CodeBuddy，避免出现不存在的 CLI 名。
  workbuddy: "CodeBuddy CLI",
};

/** 阶段定义的执行器展示名（列表 / 摘要用；表单选择请用 EXECUTORS）。 */
export function executorLabel(stage: StageExecutorLike & { shell_cli?: string | null }): string {
  if (stage.execution_mode !== "shell" && stage.kind !== "claude_code") return "自研执行器";
  const cli = (stage.shell_cli || "claude").toLowerCase();
  return `${CLI_LABELS[cli] || cli} 执行器`;
}

export function executorOption(executor: Executor): ExecutorOption {
  return EXECUTORS.find((e) => e.value === executor) || EXECUTORS[0];
}

export interface StageExecutorLike {
  kind?: string | null;
  execution_mode?: string | null;
}

/**
 * 从落库字段推导执行器：只有外部 CLI 是第二种，其余（含存量 multi_doc）都归自研。
 * 存量 `doc+shell` 记录也能被正确识别为 Claude CLI——不依赖 kind 单独判断。
 */
export function executorOf(stage: StageExecutorLike): Executor {
  return stage.execution_mode === "shell" || stage.kind === "claude_code"
    ? "claude_cli"
    : "self";
}

export interface ExecutorFields {
  kind: "doc" | "claude_code";
  execution_mode: "self" | "shell";
}

/** 执行器 → 落库的两个字段。恒为 doc+self 或 claude_code+shell，不再产出 multi_doc。 */
export function applyExecutor(executor: Executor): ExecutorFields {
  return executor === "claude_cli"
    ? { kind: "claude_code", execution_mode: "shell" }
    : { kind: "doc", execution_mode: "self" };
}
