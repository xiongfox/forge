// forge 后端 API 封装。所有请求走相对路径 /api，由 vite 代理到后端 8011。

import {
  withRequestTimeout, isAbortError, ApiTimeoutError, DEFAULT_API_TIMEOUT_MS,
  type ForgeRequestInit,
} from "./requestTimeout";
// type-only 循环引用：stageForm.ts 刻意不 import api.ts，编译后会被擦除
import type { SharedScope } from "./stageForm";

export interface Requirement {
  id: string;
  name: string;
  content?: string;
  created_at?: string;
  updated_at?: string;
  doc_path?: string | null;
  doc_name?: string | null;
  // 需求级「引用」：两种类型——本地文件（通过具体文件路径）/ 外部链接。
  // 引用关系内嵌于需求正文 Markdown：选中文字后插入 [文字](ref:<id>)，
  // references 结构化列表保存 id→地址 映射，供 AI 阶段取用与引用管理。
  references?: RequirementReference[];
  // 协作人员：users 表 record id 列表（谁参与本需求）。
  collaborators?: string[];
}

// 需求级引用：两种类型
//  - kind=url ：外部链接（如 https://pay.weixin.qq.com）
//  - kind=file：本地文件引用（通过具体文件路径，如 /Users/x/y.md 或 ./docs/api.md）
// 引用标记嵌入正文：选中文字 → 添加引用 → 正文生成 [文字](ref:<id>)，references 保存 id→地址 映射。
export interface ReferenceSnapshot {
  status: "ok" | "failed";      // ok=已缓存正文；failed=抓取失败（error 说明原因，可手动重试）
  content?: string;             // 抽取的正文（落库上限 20000 字符）
  fetched_at?: string;          // 抓取时间
  error?: string;
  content_type?: string;
  original_chars?: number;
}

export interface RequirementReference {
  id: string;
  name: string;                 // 展示名（默认取地址最后一段，可自定义）
  kind: "file" | "url";
  path?: string;                // kind=file：本地文件路径
  url?: string;                 // kind=url：外部链接
  description?: string;
  snapshot?: ReferenceSnapshot; // kind=url：服务端预取的快照缓存（注入 prompt 的是快照正文而非裸 URL）
}

export interface StageInfo {
  id: string;
  order: number;
  name: string;
  label?: string;
  kind: string;
  roles: string[];
  doc_type?: string;
  accept_role?: string;
  acceptance: string[];
  input_doc_types: string[];
  status: StageStatus;
  has_draft: boolean;
  confirmed_at?: string;
  confirmed_by?: string;
  stale?: boolean;
  stale_from?: string;
  stale_at?: string;
  // stale 针对性提示语：需求文档/代码库变更 vs 上游阶段变更，后端按 stale_from 生成，
  // 前端优先展示此字段（兜底再用 stale_from 拼旧文案）
  stale_reason?: string;
  minor_version?: number;
  // 本阶段产出所基于的代码库（系统）id：多代码库需求下阶段按系统运行，前端据此按系统
  // 计算进度（胶囊状态：等待执行 / 进行中 / 全部完成）。旧数据或未指定系统时为 null。
  codebase_id?: string | null;
  runnable: boolean;
  gate_missing: string[];
  // 上游阶段（input_doc_types）中仍未确认的待确认事项：确认本阶段前的门禁。
  // {上游阶段 id: {name, items}}；无未确认项时缺省。与后端 confirm_stage 门禁同源，
  // 供前端在卡片上提前提示、点「确认」时直接弹门禁弹窗（后端仍会以 409 兜底校验）。
  upstream_pending?: Record<
    string,
    {
      name: string;
      items: PendingItem[];
    }
  >;
  // 该阶段是否允许「未运行直接确认」（sdlc.yaml: confirm_without_run，目前仅 build）：
  // true 时 pending 态也可点「确认」（二次弹窗说明后标记为外部完成并解锁下游）
  confirm_without_run?: boolean;
  // 该阶段自身产出中的待确认项（含模型建议 / 是否需要用户输入），供看板内联确认入口。
  // review 阶段另含「评审范围 4 要素」（scope_key 非空）：代码分支 / 本地代码库地址 /
  // 代码时间范围 / 提交记录匹配关键字——与其它待确认项同构，建议值可直接采纳、
  // 需输入项支持自定义，且未全部确认前不允许运行 / 确认本阶段。
  pending_items?: PendingItem[];
  // 该阶段已确认项（- [x]），供看板「已确认事项」区渲染与重新确认入口
  confirmed_items?: PendingItem[];
  // 该阶段在 sdlc.yaml 中配置的静态默认 LLM（未配置则为 undefined，回退全局默认）
  provider?: string;
  model?: string;
  // 该阶段生效的执行模式（自研 self / 执行器 shell）与执行器 CLI（claude），
  // 由运行入口的定制弹窗或卡片模式徽章展示；执行器时模型由 CLI 后端决定，不在此展示下拉。
  execution_mode?: string;
  shell_cli?: string;
  // 验收方案（谁判本阶段产出是否达标）：执行器 / 供应商 / 模型 + 来源。
  // 与上面的 provider / model / execution_mode（执行方案）相互独立——执行方案决定谁写产出，
  // 验收方案决定谁判产出。source: requirement=需求定制 / stage=阶段定义 /
  // policy=全局策略 / generator=跟随执行方案（缺省，等价于拆分前行为）。
  reviewer?: {
    execution_mode?: string;
    shell_cli?: string | null;
    provider?: string;
    model?: string;
    source?: string;
    source_label?: string;
    independent?: boolean;
    mode?: string;   // independent=独立裁判 / self_review=同模型自评
  };
  // 本阶段的验收方案是否有需求级覆盖（reviewer_* 任一被定制）
  reviewer_overridden?: boolean;
  // 该阶段是否有「需求级覆盖」（模型 / 验收标准 / 提示词 任一被定制）
  customized?: boolean;
  // 该阶段累计 token 消耗（跨多次运行累加；供应商未返回 usage 时为 0）
  token_usage?: {
    prompt_tokens: number;
    completion_tokens: number;
    total_tokens: number;
    // LLM prompt cache 命中率相关（仅在供应商返回缓存字段时存在）：
    // cache_hit_rate = 缓存命中读 token / 输入 token 总量（0~1）；
    // cache_read_tokens / cache_creation_tokens 分别为累计命中读入 / 新写入缓存的 token。
    cache_hit_rate?: number;
    cache_read_tokens?: number;
    cache_creation_tokens?: number;
  };
  // 构建阶段（执行器直接改码）检测到的「变更文件清单」：新增 / 修改 / 删除。
  // 仅 build 阶段在 shell 模式下写；有值时前端以「变更文件清单」替代全量构建文档展示，
  // 使构建产出于其它文档类阶段（调研/设计/评审）明显区分——构建只列涉及变更的文件名。
  // 未检测（自研构建产出方案文档 / 旧数据）则为 undefined，前端回落为展示构建文档。
  changed_files?: {
    added: string[];
    modified: string[];
    deleted?: string[];
  };
  // 运行后「验收反思」：阶段产出草稿后、保存前，依据本阶段验收标准逐条评审的结构化结论。
  // 每次运行 / 重跑都会重新生成；未生成（反思失败 / 阶段未配置验收标准）为 undefined。
  reflection?: StageReflection;
  // 构建阶段（执行器直接改码）结束后，自动在真实代码库目录执行「本地构建/编译」命令得到的
  // 客观验证结果（零配置自动探测命令；通过 / 未通过 / 跳过）。作为「本地构建/编译通过」这条
  // 验收标准的硬证据，并喂给运行后反思；失败仅标记违规、不阻断确认。仅 build 阶段写，其余为 undefined。
  build_check?: {
    checked: boolean;
    per_repo: {
      repo: string;
      command?: string | null;
      passed?: boolean;
      exit_code?: number;
      stdout_tail?: string;
      stderr_tail?: string;
      output_tail?: string;
      error?: string;
      skipped?: string;
    }[];
  };
  // 测试阶段结束后，自动在真实代码库目录执行「自动化测试」命令得到的客观验证结果
  // （零配置自动探测命令：pytest / unittest / go test / cargo test / npm test / mvn test /
  // gradle test / make test；通过 / 未通过 / 跳过）。作为「已执行自动化测试」「通过率达标」
  // 等验收标准的硬证据，并喂给运行后反思；失败仅标记违规、不阻断确认。仅 test 阶段写，其余为 undefined。
  test_check?: {
    checked: boolean;
    per_repo: {
      repo: string;
      command?: string | null;
      passed?: boolean;
      exit_code?: number;
      stdout_tail?: string;
      stderr_tail?: string;
      output_tail?: string;
      error?: string;
      skipped?: string;
    }[];
  };
  // ───────────────────────── 反思闭环（F1–F8）状态字段 ─────────────────────────
  // 本轮是第几次产出（0=首次运行；>0=第 N 次「改进重跑」）。驱动收敛进度条与「改进重跑」按钮显隐。
  iteration?: number;
  // 收敛轨迹：每轮反思的结构化快照（≤10，最新在末位）。含该轮 unmet 条数、整体判定、生成时间。
  reflection_history?: {
    iteration?: number;
    unmet?: number;
    overall?: string;
    summary?: string;
    at?: string;
  }[];
  // 反思已过期：产出被人工编辑 / 重跑后，既有反思结论不再代表当前产出 → 确认前须先「重新反思」。
  reflection_stale?: boolean;
  // 多轮未收敛：最近两轮反思 unmet 均 >0 且未下降 → 提示人工介入，避免无限自动重跑。
  reflection_stalled?: boolean;
  // 本轮产出模式：run（普通运行）/ reflection_fix（依据上一轮反思改进重跑）。
  fix_mode?: string;
  // 带责豁免记录：仅在用户于反思质量门禁（reflection_unmet）下填理由确认后存在。
  confirm_exemptions?: {
    reason?: string;
    by?: string;
    at?: string;
    unmet_snapshot?: { criterion: string; comment: string }[];
  } | null;
  // 缺章自愈环标记：已执行过一次自动补章（每阶段最多 1 次）后为 true，前端据此隐藏「自动补章」入口。
  section_fill_applied?: boolean;
}

// 运行后验收反思：依据阶段验收标准对产出逐条判定的结构化结论。
export interface StageReflection {
  // 整体判定：pass（全部满足）/ partial（部分满足）/ fail（未满足）/ unknown（解析失败）
  overall: "pass" | "partial" | "fail" | "unknown";
  summary: string;                 // 一句话整体结论
  items: {                         // 逐条验收标准判定
    criterion: string;
    met: boolean;
    comment: string;
    // 确定性来源标签（后端判定，不依赖 LLM 自报）：
    //   met（已满足）/ section_contract（章节契约）/ interaction_gate（交互格式门禁）/
    //   objective（客观验证）/ llm（纯质量残差）。F7 自动修复与问责徽章据此区分。
    source?: "met" | "section_contract" | "interaction_gate" | "objective" | "llm";
  }[];
  suggestions: string[];           // 改进建议
  checked: number;                 // 已判定条数
  unmet: number;                   // 未满足条数
  generated_at?: string;           // 生成时间（ISO）
  model?: string;                  // 执行反思的 provider/model
  narrative?: string;              // overall=unknown 时的原始反思文本（JSON 解析失败兜底）
  revalidated_at?: string;         // 决策确认后对未达标项做过「局部重验」的时间（ISO）
  // 验收裁判身份（G5 独立裁判）：后端记录本次反思由谁判定，以及是否与生成该产出的模型同源。
  // independent=false（同模型自评）时结论可能存在自评偏差，UI 需提示用户。
  reviewer?: {
    provider?: string | null;
    model?: string | null;
    independent?: boolean;
    mode?: "independent" | "self_review";
    // 验收方案使用的执行器：self=自研 / shell=外部 CLI（与执行方案的执行器可不同）
    execution_mode?: string | null;
    shell_cli?: string | null;
    // 该验收方案来自哪一层：requirement / stage / policy / generator
    source?: string;
    source_label?: string;
    // 执行器启动失败时的降级痕迹：requested 为原配置，degraded_to="self" 表示已降级
    requested?: { execution_mode?: string; provider?: string | null; model?: string | null };
    degraded_to?: string;
    generator?: {
      provider?: string | null;
      model?: string | null;
      execution_mode?: string | null;
      shell_cli?: string | null;
    };
  };
}

// 确认 / 重新确认某条待确认或已确认事项后，后端自动对反思中未达标项重验的结果。
export interface ReflectionRevalidation {
  revalidated: boolean;
  // 跳过 / 失败 / 异步原因（no_unmet / virtual_stage / error / async ...）。
  // async = 局部重验超过服务端的等待上限，已转后台继续跑，确认本身早已落库完成。
  reason?: string;
  stage?: string;
  codebase_id?: string;
  before_unmet?: number;
  after_unmet?: number;
  turned_met?: number;             // 本次由「未通过」转为「通过」的条数
  overall?: string;
  error?: string;
  detail?: string;                 // 面向用户的补充提示（如后台重验中）
}

export type StageStatus = "pending" | "draft" | "confirmed" | "rejected";

// 待确认事项：与其它阶段完全同构（text / suggestion / impact / needs_input / input_hint）。
// scope_key 仅 review 阶段的「评审范围 4 要素」携带（如 "0:branch"），用于前端识别
// 「评审范围类」事项（运行门禁只拦这类）与后端路由确认。
export interface PendingItem {
  text: string;
  suggestion?: string;
  impact?: string;
  needs_input?: boolean;
  input_hint?: string;
  confirmation?: string;
  // 已确认项的最终结论（decision 优先）：用户确认时填写的意见，未填写则等于建议原文。
  // 确认动作会把文档里的「建议」改写为「决策意见」，已确认区因此不再展示建议。
  decision?: string;
  scope_key?: string;
  // 可自定义提示（非必填）：建议值可一键采纳，也可填自定义值覆盖
  custom_hint?: string;
}

export interface CodebaseBinding {
  id: string;
  name: string;
  git_url: string;
  branch?: string;
  local_path?: string;
  // 系统负责人（协作人 user id 或展示名）；团队协作场景下每个代码库有各自负责人。
  // 前端胶囊系统条据此展示负责人头像、并作为 stale 通知归属。
  owner?: string;
  created_at?: string;
}

// ---- 跨系统交互契约台账（虚拟阶段 interaction_ledger）----
// 需求级共享产物：由各系统 Research 的「跨代码库数据交互」章节归并而来，条目级确认后放行下游。
// 状态：draft=待确认 / conflict=两侧描述不一致（争议）/ confirmed=已确认。
export type LedgerEntryStatus = "draft" | "conflict" | "confirmed";

export interface LedgerEntry {
  id: string;                       // 条目 ID：路径编码 C-<流码>.<系统路由>.<接口码>（前缀即上游依赖；旧条目可能是 C-序号）
  iface: string;                    // 接口 / 事件（如 POST /api/stock/deduct、topic: order.paid）
  detail: string;                   // 契约要点（字段 / 方向 / 时机 / 幂等补偿；争议时为「甲 ||| 乙」）
  source: string;                   // 来源系统名
  source_id?: string;
  peer: string;                     // 对端系统名（空 = 待标注）
  peer_id?: string;
  pair?: string[];                  // 无序系统对（来源 + 对端）
  systems?: string[];               // 涉及的系统 id（来源 + 对端）
  status: LedgerEntryStatus;
  version: number;
  caller?: string;                  // 调用方系统名（来自契约里声明的方向，不按产出方推断）
  caller_id?: string;
  callee?: string;                  // 被调方系统名
  callee_id?: string;
  direction?: "outbound" | "inbound" | ""; // 相对来源系统：本系统是调用方 / 被调方
  evidence?: string[];              // 代码依据（相对路径 / 接口或 DTO 类名）
  details?: Record<string, string>; // 各系统的原始描述（争议裁决时看双方说法）
  note?: string;                    // 争议说明
  sources?: string[];               // 报出过该条目的系统名
  flow?: string;                    // 所属业务流名（research `flow` 声明；多元链路拆边后保留宏观上下文）
  flow_code?: string;               // 流短码（如 XD）
  route?: string;                   // 流内累积路由（如 PS.OD.PA；无流时为 调用方码.被调方码）
  // 悬空：对端系统（peer_id）已不在绑定代码库列表中——无法在 forge 内闭环，
  // 不投影进任何系统报告、不拦门禁，前端给出提醒，仍作为事实源展示给人工。
  dangling?: boolean;
}

export interface InteractionLedger {
  enabled: boolean;
  stage: string;
  virtual: true;
  status: string;                   // draft / confirmed / pending
  revision: number;
  content: string;
  entries: LedgerEntry[];
  systems: { id: string; name: string }[];
  total: number;
  unclosed: number;
  pending_items: PendingItem[];
  confirmed_items: PendingItem[];
  gate: boolean;
  consumers: string[];
  updated_at?: string | null;
  confirmed_at?: string | null;
  // 清空状态：有 cleared_at 且 total=0 表示台账被主动清空、尚未重建（前端显示「待重建」而非「等 research」）
  cleared_at?: string | null;
  cleared_by?: string | null;
  archived_len?: number;
  removed_count?: number;
  // 当前绑定代码库 id 集合（前端据此判断条目是否「对端未绑定」= 悬空）
  bound_system_ids?: string[];
}

// 评审范围（review 阶段）：从需求绑定的代码库自动确定——整条分支 + 需求名称关键词匹配。
// 评审运行时按此采集 git 变更（见后端 code_review.py），无可用代码库绑定则引导用户先绑定。
export interface ReviewScopeRepo {
  name?: string;
  local_path: string;
  branch: string;
  mode?: string;                 // 'name_keyword'
  since?: string | null;         // 分支最早提交时间
  until?: string | null;         // 当前时间
  requirement_name?: string | null;
  keywords?: string[];           // 需求名称关键词（用于 commit message 匹配）
  total_commits?: number;        // 时间窗内全部提交
  matched_commits?: number;      // 命中关键词被纳入
  excluded_commits?: number;     // 未命中被排除
  commit_count: number;          // 实际纳入（= matched_commits）
  file_count: number;
  insertions?: number;
  deletions?: number;
  truncated?: boolean;
  commits?: { hash: string; author: string; date: string; subject: string }[];
  files?: string[];
  ok?: boolean;                  // 采集失败时存在
  error?: string;
  message?: string;
}

// 评审范围 / 采集预览结果（GET review-scope / POST review/collect）：逐代码库解析 + 总览
export interface ReviewScope {
  ok: boolean;
  reason?: string;               // 无可用代码库绑定时：'no_codebase'
  message?: string;
  repos?: ReviewScopeRepo[];
  total_commit_count?: number;
  total_diff_chars?: number;      // 仅 collect 接口返回
  truncated?: boolean;
  // 评审范围确认门禁：build 结束后，4 个要素（代码分支 / 本地代码库地址 / 代码时间范围 /
  // 提交记录匹配关键字）须用户确认后方可运行评审。绑定变更导致签名不一致时自动回退为 false。
  confirmed?: boolean;
  confirmed_at?: string;
}

// 评审发现（从评审报告抽取「静态审查问题清单」的结构化条目 + 逐条采纳修复状态）
export interface ReviewFinding {
  id: string;
  severity: string;              // 阻塞 / 严重 / 一般 / 建议
  category: string;              // 安全 / 健壮性 / 性能 / 架构
  file: string;
  line: string;
  description: string;
  impact: string;
  suggestion: string;
  fix_status?: "pending" | "fixed" | "failed" | "kept";
  fix_diff?: string;
  fix_error?: string;
  fix_at?: string;
  fix_scope_ok?: boolean;
  fix_extra_files?: string[];
}

// 采纳修复流式事件（与后端 SSE 事件对齐）
export interface AdoptEvent {
  type?: "content" | "tool" | "diff" | "done" | "error" | "cleanup";
  text?: string;
  content?: string;
  diff?: string;
  changed_files?: string[];
  extra_files?: string[];
  scope_ok?: boolean;
  fix_status?: string;
  done?: boolean;
  error?: string;
}

// 管理员阶段模板：内置阶段的内容字段（提示词 / 验收标准 / 技能），仅作「新需求模板」。
// 管理员维护后只影响之后新建的需求（创建时播种），不影响已有需求，也不在运行时即时全局生效。
// 角色（roles）不在模板范围：它是执行该阶段的 agent 人设，由 sdlc.yaml 决定。
export interface StageTemplatePromptItem {
  key: string;                  // doc 类为 "main"；multi_doc 为子阶段角色名
  /** 该提示词挂在哪：multi_doc 为子阶段角色名，doc 阶段为 null */
  role?: string | null;
  label: string;
  default_prompt: string;       // sdlc.yaml 默认
  template_prompt: string | null; // 管理员模板值；null=未定制（沿用默认）
  customized: boolean;
  /** 定制后漏掉系统注入占位符时的健康提示（空对象 / 缺省 = 健康） */
  health?: {
    missing_placeholders?: string[];
    degraded?: boolean;
    warning?: string;
  };
}

/** 提示词里可用的占位符（点一下就插入，省得记语法）。 */
export interface StageTemplatePlaceholder {
  token: string;                // 例如 {inputs.plan}
  desc: string;
}

export interface StageTemplateFieldView<T> {
  default: T;
  template: T | null;           // 管理员模板值；null=未定制
  customized: boolean;
}

export interface StageTemplateEntry {
  stage_id: string;
  name: string;
  kind: string;
  prompts: StageTemplatePromptItem[];
  /** 该阶段提示词可用的占位符（阶段级，一次算好） */
  placeholders?: StageTemplatePlaceholder[];
  acceptance: StageTemplateFieldView<string[]>;
  skills: StageTemplateFieldView<string[]>;
  customized: boolean;          // 任一内容字段相对默认有定制
}

export interface StageTemplateList {
  stages: StageTemplateEntry[];
  total: number;
}

export interface ProviderInfo {
  name: string;
  label: string;
  category?: string;   // lan / cloud / executor（仅前端分组用）
  type: string;
  default_model: string;
  has_api_key: boolean;
  models: string[];
  model_aliases?: Record<string, string>;
  proxy_url?: string;     // 代理地址（LiteLLM 代理，默认 http://127.0.0.1:4000/v1）
  provider_url?: string;  // 供应商真实地址
  route?: string;         // 生效路由：proxy / provider
}

/**
 * 外部 CLI 执行器（阶段执行 / 阶段验收都可能用到）。
 *
 * 与「自研」并列：自研走内置模型调用，执行器借用外部 CLI 干活。
 * `installed` 是本机探测结果——没装就让用户在选之前就看见，而不是跑到一半报
 * FileNotFoundError。`routes_via_proxy=false` 表示该 CLI 自带账号体系与模型配置，
 * forge 不注入 ANTHROPIC_* 代理变量、也不要求配 claude_cli 后端。
 */
export interface ExecutorInfo {
  id: string;
  label: string;
  bins: string[];              // 可执行候选名（国际版 / 国内版不同）
  installed: boolean;
  executable?: string | null;
  install_hint: string;
  docs_url?: string;
  output_mode: string;         // stream-json / text / last-message-file
  supports_tools: boolean;
  routes_via_proxy: boolean;
  env_kind: string;            // anthropic / native
  note?: string;
}

export interface ProviderDetail {
  name: string;
  label: string;
  category?: string;
  type: string;
  base_url: string;       // 实际生效地址（统一为全局 LiteLLM 代理）
  proxy_url: string;      // 全局代理地址（LiteLLM 代理，默认 http://127.0.0.1:4000/v1；供应商页不配置）
  provider_url: string;   // 供应商真实地址（如 https://api.deepseek.com/v1，仅元数据/路由参考）
  route: string;          // 生效路由：恒为 proxy（所有访问经全局代理）
  api_key_masked: string;   // 脱敏后的密钥（首尾各 4 位）；空串=未配置
  default_model: string;
  models: string[];
}

// ============ 认证：令牌管理 + 全局请求拦截 ============
// 登录后后端下发 Bearer 令牌，存于 localStorage；所有 /api 请求自动带 Authorization，
// 并在收到 401 时回调未授权处理器（由 App 设置为跳转登录页）。
let _token: string | null =
  typeof localStorage !== "undefined" ? localStorage.getItem("forge_token") : null;

export function getToken(): string | null {
  return _token;
}

export function setToken(t: string | null): void {
  _token = t;
  if (typeof localStorage !== "undefined") {
    if (t) localStorage.setItem("forge_token", t);
    else localStorage.removeItem("forge_token");
  }
}

let _unauthorizedHandler: () => void = () => {};
export function setUnauthorizedHandler(fn: () => void): void {
  _unauthorizedHandler = fn;
}

// 幂等保护：HMR / 测试重复求值本模块时，不要把「已打补丁的 fetch」再当成原始 fetch，
// 否则会出现双重 Authorization 与双重超时定时器。
const _ORIG_FETCH_KEY = Symbol.for("forge.origFetch");
const _origFetch: typeof fetch =
  (window as any)[_ORIG_FETCH_KEY] ||
  ((window as any)[_ORIG_FETCH_KEY] = window.fetch.bind(window));

window.fetch = async (input: RequestInfo | URL, init: RequestInit = {}) => {
  const url =
    typeof input === "string"
      ? input
      : input instanceof URL
        ? input.href
        : (input as Request).url;
  const isApi = url.startsWith("/api");
  // 剔除内部字段，避免把非标准 init 属性透传给底层 fetch
  const { forgeTimeoutMs, ...rest } = init as ForgeRequestInit;
  let patched: RequestInit = rest;
  if (isApi) {
    const headers = (rest.headers || {}) as Record<string, string>;
    patched = { ...rest, headers: { ...headers, Authorization: `Bearer ${_token ?? ""}` } };
  }
  // A6：普通请求默认 60s 有界；SSE / 采纳修复等长流显式传 forgeTimeoutMs=0 豁免。
  // 合成信号同时尊重调用方传入的 signal（切需求 / 卸载时取消连接）。
  const timeoutMs = forgeTimeoutMs === undefined ? DEFAULT_API_TIMEOUT_MS : forgeTimeoutMs;
  const gate = isApi && timeoutMs > 0
    ? withRequestTimeout(patched.signal ?? null, timeoutMs)
    : null;
  if (gate) patched = { ...patched, signal: gate.signal };
  try {
    const res = await _origFetch(input as any, patched as any);
    if (res.status === 401 && isApi) {
      _unauthorizedHandler();
    }
    return res;
  } catch (e) {
    // 超时给出可诊断文案；外部主动取消（AbortController）保持 AbortError 原样上抛
    if (gate?.timedOut() && isAbortError(e)) {
      throw new ApiTimeoutError(url, timeoutMs);
    }
    throw e;
  } finally {
    gate?.cleanup();
  }
};

// ============ 用户 ============
export interface User {
  id: string;
  username: string;
  display_name: string;
  role: "admin" | "member";
  disabled: boolean;
  created_at?: string;
  updated_at?: string;
}

// 从错误响应中提取服务端 detail（FastAPI 的 {"detail": "..."}），让 401/403/404
// 等场景把明确原因透给用户（如「无权访问该需求：你不在该需求的协作人员中」）。
async function errDetail(r: Response, fallback: string): Promise<string> {
  try {
    const d = await r.json();
    if (d && typeof d.detail === "string" && d.detail) return d.detail;
  } catch {
    /* 非 JSON 响应用兜底文案 */
  }
  return fallback;
}

async function jget(url: string, timeoutMs?: number) {
  // 少数 GET 会触发后端 LLM / 本地代码扫描，允许显著放宽超时而不退回「无限等待」
  const init = timeoutMs === undefined
    ? undefined
    : ({ forgeTimeoutMs: timeoutMs } as ForgeRequestInit);
  const r = await fetch(url, init);
  if (!r.ok) throw new Error(await errDetail(r, `GET ${url} -> ${r.status}`));
  return r.json();
}

/** 写请求通用封装（需求级管道定制用）：统一 JSON 头与错误文案提取。 */
async function jreq(method: string, url: string, body?: unknown) {
  const r = await fetch(url, {
    method,
    headers: body === undefined ? undefined : { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!r.ok) throw new Error(await errDetail(r, `${method} ${url} -> ${r.status}`));
  return r.json();
}

/** 需求级管道配置中的一个生效阶段（顺序 / 启停 / 自定义阶段共用）。 */
/** 自定义 multi_doc 阶段的子阶段定义：提示词随定义落库，运行期按 role 取词。 */
export interface StagePhase {
  role: string;
  label?: string;
  prompt: string;
  /**
   * 依赖的子阶段 role（仅指向声明在它之前的子阶段）。
   * 缺省 = 依赖此前全部子阶段（串行）；`[]` = 无依赖、可与同级并行。
   */
  needs?: string[];
}

export interface PipelineStageConfig {
  id: string;
  order: number;
  name: string;
  label: string;
  kind: string;
  provider?: string;
  model?: string;
  execution_mode?: string;
  prompt?: string;
  /** 仅 kind=multi_doc：子阶段列表（编辑时回填，运行期按 role 取提示词） */
  phases?: StagePhase[];
  acceptance: string[];
  input_doc_types: string[];
  /**
   * 显式上游声明（DAG 的边）：默认没有依赖，`null` / `[]` 都表示无上游（独立节点）；
   * 非空 = 只依赖列出的这些阶段。
   */
  needs?: string[] | null;
  /** 是否显式落库过上游列表（区分「从未编排」与「显式清空」，仅作展示用） */
  needs_declared?: boolean;
  /** 依赖深度（最长路径层号）：同层阶段互为兄弟、可同时运行 */
  layer?: number;
  /**
   * 阶段整体进度（跨系统聚合），后端在 pipeline 视图里算好回传，供编排面板的
   * 流程图节点上色：confirmed=已确认 / draft=有草稿未确认 / running=运行中 /
   * stale=上游已变需重跑 / pending=未开始。
   */
  status?: "pending" | "draft" | "confirmed" | "running" | "stale";
  /**
   * 同层兄弟标记：true = 与同层组首并行（上游相同、互不为上游）。
   * 由后端按 layer 推导后回传，不在自定义阶段定义里持久化。
   */
  parallel?: boolean;
  /** 所属同层组的组首阶段 id；层内首个阶段为空串。 */
  parallel_group?: string;
  required_sections?: Record<string, unknown>[];
  is_custom: boolean;
  enabled: boolean;
  /** 共享范围三态：requirement / private / public（新事实源，见 lib/stageForm.ts） */
  shared_scope?: SharedScope;
  /** 派生兼容字段：public ⇔ true；旧后端 / 旧数据只有这一项 */
  shared?: boolean;
  created_by?: string;
  source_requirement_id?: string;
  roles?: string[];
  skills?: string[];
  shell_cli?: string;
  confirm_without_run?: boolean;
}

export interface PipelineConfig {
  stages: PipelineStageConfig[];
  disabled: string[];
  custom: string[];
  catalog: { id: string; order: number; name: string; label: string }[];
}

/** 新增 / 编辑自定义阶段的表单载荷。 */
export interface CustomStagePayload {
  id: string;
  name: string;
  /** 存量定义的展示名，仅作读取兼容；新建 / 编辑表单不再收集，后端用 name 兜底 */
  label?: string;
  order?: number;
  kind: string;
  execution_mode?: string;
  provider?: string;
  model?: string;
  prompt?: string;
  /** 存量 multi_doc 定义的子阶段，仅作读取兼容；两态执行器表单不再提交此字段 */
  phases?: StagePhase[];
  acceptance: string[];
  // 不提交 input_doc_types：阶段依赖由后端按编排顺序即时推导，不在新建时固定
  doc_type?: string;
  roles?: string[];
  skills?: string[];
  shell_cli?: string;
  required_sections?: Record<string, unknown>[];
  // 阶段级引擎策略：自定义阶段也能受台账门禁 / 定制反思闭环
  accept_role?: string;
  reflection_policy?: Record<string, unknown>;
  require_ledger_confirmed?: boolean;
  confirm_without_run?: boolean;
  /** 共享范围三态；提交时与派生兼容字段 shared 一起写（withShareScope） */
  shared_scope?: SharedScope;
  /** 派生兼容字段：public ⇔ true。只写 scope 也能被后端正确归一化 */
  shared?: boolean;
}

/** 共享阶段库中的一条只读定义（含来源与创建者，用于「复制选用」预填表单）。
 *  private 行的 shared 为 false，靠 shared_scope 判定可见性，故不锁成 true。 */
export interface SharedStage extends CustomStagePayload {
  shared: boolean;
  created_by?: string;
  source_requirement_id?: string;
  source_requirement_name?: string;
}

/** 跨需求列举的自定义阶段定义（⌘K「阶段定义」治理台只读视图）。 */
export interface CustomStageDef {
  requirement_id: string;
  source_requirement_name: string;
  id: string;
  name: string;
  label?: string;
  kind: string;
  /** 共享范围三态；旧数据用 normalizeSharedScope 兜底 */
  shared_scope?: SharedScope;
  shared: boolean;
  created_by: string;
  provider?: string;
  model?: string;
  /** 完整定义（编辑时 prefill 用）：含提示词 / 验收 / 技能 / 执行器等。 */
  definition?: {
    name?: string;
    label?: string;
    order?: number;
    kind?: string;
    execution_mode?: string;
    shell_cli?: string;
    provider?: string;
    model?: string;
    prompt?: string;
    acceptance?: string[];
    phases?: StagePhase[];
    required_sections?: Record<string, unknown>[];
    accept_role?: string;
    reflection_policy?: Record<string, unknown>;
    require_ledger_confirmed?: boolean;
    confirm_without_run?: boolean;
    skills?: string[];
    shared_scope?: SharedScope;
    shared?: boolean;
    roles?: string[];
    doc_type?: string;
  };
}

/** 需求卡片上的管道定义摘要（由 /api/requirements/summary 一次返回）。 */
export interface PipelineDigest {
  total: number;
  custom_count: number;
  disabled_count: number;
  labels: string[];
}

export interface RequirementSummary {
  id: string;
  name: string;
  created_at?: string;
  confirmed: number;
  total: number;
  last_status: StageStatus;
  /** 存在「已执行但未确认」的草稿（任一阶段在任一系统），用于把需求状态从「未开始」切到「进行中」 */
  in_progress?: boolean;
  collaborators?: string[];
  /** 有效管道摘要（顺序 / 自定义 / 停用），供卡片常显「这个需求走什么流程」 */
  pipeline?: PipelineDigest;
  /** 未确认阶段里待确认事项总数（跨系统聚合），用于「待我处理」聚合与卡点提示 */
  pending_count?: number;
  /** 任一系统标 stale 的生效阶段数（上游/需求变更 → 需重跑） */
  stale_count?: number;
  /** 首个有待确认事项的阶段 id：点进去可定位到卡点 */
  pending_stage?: string | null;
}

// ---------------------------------------------------------------
// 阶段间并行（跨系统扇出）返回结构
// ---------------------------------------------------------------
/** 扇出中被处理的一个系统：codebase_id=null 表示「无系统」共享口径。 */
export interface FanoutSystem {
  codebase_id: string | null;
  name: string;
}

/** 被门禁拦下的系统：missing 为未确认的上游阶段 id，missing_names 为其展示名。 */
export interface FanoutBlockedSystem extends FanoutSystem {
  missing: string[];
  missing_names: string[];
}

/** 同系统内并行组：逐阶段启动结果（started / already_running / blocked）。 */
export interface GroupRunStageResult {
  stage: string;
  name: string;
  codebase_id: string | null;
  status: "started" | "already_running" | "blocked";
  missing: string[];
  missing_names: string[];
}

export interface GroupRunResult {
  /** 并行组的组首阶段 id */
  group: string;
  stages: GroupRunStageResult[];
  started: number;
  already_running: number;
  blocked: number;
  total: number;
}

export interface FanoutResult {
  stage: string;
  /** 本次真正启动了后台运行的系统 */
  started: FanoutSystem[];
  /** 已在运行、未重复启动的系统（前端应改为订阅续看，避免双跑） */
  already_running: FanoutSystem[];
  /** 上游未确认而被拦下的系统（不会启动运行） */
  blocked: FanoutBlockedSystem[];
  /** 本次参与扇出的系统总数 */
  total: number;
}

/** 单系统运行状态：idle=从未运行（含已清理），blocked=门禁拦截未真正执行。 */
export interface SystemRunState {
  codebase_id: string | null;
  name: string;
  status: "idle" | "running" | "done" | "error" | "blocked";
  running: boolean;
  error: string | null;
  started_at: string | null;
  finished_at: string | null;
  event_count: number;
}

export interface StageRunStatusAll {
  stage: string;
  /** 是否还有任一系统在运行（前端据此决定是否继续轮询） */
  running: boolean;
  systems: SystemRunState[];
}

export const api = {
  listRequirements: () => jget("/api/requirements").then((d) => d.requirements as Requirement[]),
  // P2-1：列表不含正文，按需按 id 取回（含 content）回填，供编辑器 / 全屏使用。
  getRequirement: (id: string) =>
    jget(`/api/requirements/${encodeURIComponent(id)}`).then((d) => d.requirement as Requirement),

  requirementsSummary: () => jget("/api/requirements/summary").then((d) => d.summaries as RequirementSummary[]),

  // URL 引用快照手动刷新（服务端重新抓取并落库；预取失败重试 / 内容已变化时用）
  refreshReferenceSnapshot: async (reqId: string, refId: string): Promise<ReferenceSnapshot> => {
    const r = await fetch(
      `/api/requirements/${encodeURIComponent(reqId)}/references/${encodeURIComponent(refId)}/refresh`,
      { method: "POST" });
    if (!r.ok) throw new Error(await errDetail(r, `刷新快照失败 (${r.status})`));
    const d = await r.json();
    return d.snapshot as ReferenceSnapshot;
  },

  createRequirement: async (title: string, content: string, collaborators?: string[]) => {
    const r = await fetch("/api/requirements", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ title, content, collaborators: collaborators ?? [] }),
    });
    if (!r.ok) throw new Error(await errDetail(r, `创建需求失败 ${r.status}`));
    return (await r.json()).requirement as Requirement;
  },

  updateRequirement: async (
    requirementId: string,
    title: string,
    content: string,
    references?: RequirementReference[],
    collaborators?: string[],
  ) => {
    const r = await fetch(`/api/requirements/${encodeURIComponent(requirementId)}`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ title, content, references, collaborators }),
    });
    if (!r.ok) throw new Error(await errDetail(r, `更新需求失败 ${r.status}`));
    return (await r.json()).requirement as Requirement;
  },

  // 一步式「上传文档 → 新建需求」：创建主记录 + 文档落盘原子完成，不再有两步式中间态。
  // file 字段是浏览器侧已转换为 Markdown 的纯文本；sourceNames 仅用于标题兜底与日志。
  createRequirementFromDoc: async (
    title: string, markdown: string, collaborators: string[], sourceNames: string[],
  ) => {
    const fd = new FormData();
    // 文件名固定为 .md：后端会拒绝原始二进制扩展名（docx/pdf 已在浏览器侧转换）
    fd.append("file", new Blob([markdown], { type: "text/markdown" }), "requirement.md");
    fd.append("title", title);
    fd.append("collaborators", JSON.stringify(collaborators));
    fd.append("source_name", sourceNames[0] || title);
    const r = await fetch("/api/requirements/from-doc", { method: "POST", body: fd });
    if (!r.ok) throw new Error(await errDetail(r, `上传创建需求失败 ${r.status}`));
    return (await r.json()) as {
      success: boolean; requirement: Requirement; doc_path: string; doc_name: string;
    };
  },

  // 上传需求文档：form-data 的 file 字段为「已转换好的 Markdown」文本，后端落盘为 <需求名称>.md
  uploadRequirementDoc: async (requirementId: string, file: Blob, originalName: string) => {
    const fd = new FormData();
    fd.append("file", file, originalName);
    const r = await fetch(`/api/requirements/${encodeURIComponent(requirementId)}/doc`, {
      method: "POST",
      body: fd,
    });
    // 透出服务端 detail（如「超出 20MB」「含二进制内容」），别只报一个状态码
    if (!r.ok) throw new Error(await errDetail(r, `上传需求文档失败 ${r.status}`));
    return (await r.json()) as { success: boolean; requirement: Requirement; doc_path: string; doc_name: string };
  },

  // 多代码库：返回「聚焦系统」的阶段列表 + 各系统胶囊进度（done/running/waiting）。
  // 阶段产出按 (需求, 阶段, 系统) 独立存储，codebaseId 决定取哪一套产出。
  listStages: (requirementId: string, codebaseId?: string | null) =>
    jget(
      `/api/stages?requirement_id=${encodeURIComponent(requirementId)}` +
        (codebaseId ? `&codebase_id=${encodeURIComponent(codebaseId)}` : "")
    ).then(
      (d) => ({
        stages: d.stages as StageInfo[],
        codebaseStatuses: (d.codebase_statuses || {}) as Record<string, "done" | "running" | "waiting">,
        currentCodebaseId: (d.current_codebase_id ?? null) as string | null,
      })
    ),

  // 管道阶段定义（无需 requirement；供全局提示词维护入口用）
  getPipeline: () =>
    jget("/api/pipeline").then((d) => d.stages as { id: string; order: number; name: string }[]),

  // ---- 需求级管道定制（顺序 / 启停 / 自定义阶段）----
  getPipelineConfig: (requirementId: string) =>
    jget(`/api/requirements/${encodeURIComponent(requirementId)}/pipeline`)
      .then((d) => d as PipelineConfig),

  /** 共享阶段库（只读）：public 所有人可见 + private 仅创建人可见。 */
  getSharedStages: (requirementId: string) =>
    jget(`/api/requirements/${encodeURIComponent(requirementId)}/pipeline/shared`)
      .then((d) => d.stages as SharedStage[]),

  /** 跨需求列举全部自定义阶段定义（⌘K「阶段定义」治理台，须管理员）。 */
  listCustomStageDefs: () =>
    jget("/api/admin/custom-stages").then((d) => d.stages as CustomStageDef[]),

  setPipelineOrder: (requirementId: string, orders: Record<string, number | null>) =>
    jreq("PUT", `/api/requirements/${encodeURIComponent(requirementId)}/pipeline/order`, { orders })
      .then((d) => d as PipelineConfig),

  setStageEnabled: (requirementId: string, stageId: string, enabled: boolean) =>
    jreq("PUT", `/api/requirements/${encodeURIComponent(requirementId)}/pipeline/enabled`,
      { stage_id: stageId, enabled }).then((d) => d as PipelineConfig),

  /** 声明 / 取消阶段级并行（true = 与上一阶段同层，上游取上一阶段的上游）。 */
  setStageParallel: (requirementId: string, stageId: string, parallel: boolean) =>
    jreq("PUT", `/api/requirements/${encodeURIComponent(requirementId)}/pipeline/parallel`,
      { stage_id: stageId, parallel }).then((d) => d as PipelineConfig),

  /**
   * 编辑阶段的显式上游（DAG 的边）。
   * 默认没有任何依赖，`needs=[]` / `null` 都表示无上游（独立节点）。
   */
  setStageNeeds: (requirementId: string, stageId: string, needs: string[] | null) =>
    jreq("PUT", `/api/requirements/${encodeURIComponent(requirementId)}/pipeline/needs`,
      { stage_id: stageId, needs }).then((d) => d as PipelineConfig),

  /** 批量重排依赖：chain = 按顺序串成线性链，clear = 全部断开（独立节点）。 */
  bulkSetStageNeeds: (requirementId: string, mode: "chain" | "clear") =>
    jreq("POST", `/api/requirements/${encodeURIComponent(requirementId)}/pipeline/needs/bulk`,
      { mode }).then((d) => d as PipelineConfig),

  createCustomStage: (requirementId: string, payload: CustomStagePayload) =>
    jreq("POST", `/api/requirements/${encodeURIComponent(requirementId)}/pipeline/stages`, payload)
      .then((d) => d as PipelineConfig),

  updateCustomStage: (requirementId: string, stageId: string, payload: CustomStagePayload) =>
    jreq("PUT",
      `/api/requirements/${encodeURIComponent(requirementId)}/pipeline/stages/${encodeURIComponent(stageId)}`,
      payload).then((d) => d as PipelineConfig),

  deleteCustomStage: (requirementId: string, stageId: string) =>
    jreq("DELETE",
      `/api/requirements/${encodeURIComponent(requirementId)}/pipeline/stages/${encodeURIComponent(stageId)}`)
      .then((d) => d as PipelineConfig),

  resetPipeline: (requirementId: string) =>
    jreq("POST", `/api/requirements/${encodeURIComponent(requirementId)}/pipeline/reset`)
      .then((d) => d as PipelineConfig),

  // 查询某阶段后台运行状态：供前端决定「启动运行」还是「订阅续看」（页面刷新 / 断线重连用）
  getStageRunStatus: async (stage: string, requirementId: string, codebaseId?: string | null) => {
    const r = await fetch(
      `/api/stage/run/${encodeURIComponent(stage)}/status?requirement_id=${encodeURIComponent(requirementId)}` +
        (codebaseId ? `&codebase_id=${encodeURIComponent(codebaseId)}` : "")
    );
    if (!r.ok) return { running: false, status: null, started_at: null, event_count: 0, error: null };
    return (await r.json()) as {
      running: boolean;
      status: string | null;
      started_at: string | null;
      event_count: number;
      error: string | null;
    };
  },

  // ---------------------------------------------------------------
  // 阶段间并行（跨系统扇出）：一次在多个绑定系统上启动同一阶段
  // ---------------------------------------------------------------
  fanoutStageRun: (
    stage: string,
    requirementId: string,
    opts?: {
      provider?: string | null;
      model?: string | null;
      mode?: string | null;
      shellCli?: string | null;
      fixMode?: string | null;
      codebaseIds?: string[] | null;
    }
  ) => {
    const p = new URLSearchParams({ requirement_id: requirementId });
    if (opts?.provider) p.set("provider", opts.provider);
    if (opts?.model) p.set("model", opts.model);
    if (opts?.mode) p.set("mode", opts.mode);
    if (opts?.shellCli) p.set("shell_cli", opts.shellCli);
    if (opts?.fixMode) p.set("fix_mode", opts.fixMode);
    if (opts?.codebaseIds?.length) p.set("codebase_ids", opts.codebaseIds.join(","));
    return jreq("POST", `/api/stage/run/${encodeURIComponent(stage)}/fanout?${p.toString()}`)
      .then((d) => d as FanoutResult);
  },

  /** 跨系统聚合运行状态：逐系统 running / done / error / blocked / idle。 */
  getStageRunStatusAll: (stage: string, requirementId: string) =>
    jget(
      `/api/stage/run/${encodeURIComponent(stage)}/status/all?requirement_id=${encodeURIComponent(requirementId)}`
    ).then((d) => d as StageRunStatusAll),

  /** 取消该阶段所有系统的执行器子进程（自研路径无长驻子进程，不会出现在返回列表）。 */
  cancelStageRunAll: (stage: string, requirementId: string) =>
    jreq(
      "POST",
      `/api/stage/run/${encodeURIComponent(stage)}/cancel/all?requirement_id=${encodeURIComponent(requirementId)}`
    ).then((d) => d as { cancelled: (string | null)[]; count: number }),

  /**
   * 在**同一个系统**内并行启动一组阶段（编排里声明为并行的兄弟阶段）。
   * 各阶段沿用自身配置（供应商 / 模型 / 执行器），后端按阶段逐个走门禁。
   */
  runStageGroup: (requirementId: string, stages: string[], codebaseId?: string | null) => {
    const p = new URLSearchParams({ requirement_id: requirementId, stages: stages.join(",") });
    if (codebaseId) p.set("codebase_id", codebaseId);
    return jreq("POST", `/api/stage/group/run?${p.toString()}`)
      .then((d) => d as GroupRunResult);
  },

  getOutput: (
    requirementId: string,
    stage: string,
    which: "draft" | "confirmed" = "draft",
    codebaseId?: string | null
  ) =>
    jget(
      `/api/stage/output/${stage}?requirement_id=${encodeURIComponent(requirementId)}&which=${which}` +
        (codebaseId ? `&codebase_id=${encodeURIComponent(codebaseId)}` : "")
    ).then((d) => ({ status: d.status as StageStatus, content: d.content as string | null })),

  confirm: async (requirementId: string, stage: string, codebaseId?: string | null, exemptReason?: string | null) => {
    const r = await fetch(
      `/api/stage/confirm/${stage}?requirement_id=${encodeURIComponent(requirementId)}` +
        (codebaseId ? `&codebase_id=${encodeURIComponent(codebaseId)}` : ""),
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(exemptReason ? { by: "human", exempt_reason: exemptReason } : { by: "human" }),
      }
    );
    const body = await r.json().catch(() => ({}));
    // 失败也抛错（此前直接返回 body，调用方无法区分成败）：
    // 409 = 上一阶段尚有未确认的待确认事项，detail.upstream_pending 带结构化清单
    //       或 反思质量门禁（blocked_by=reflection_unmet / reflection_stale），detail.items 带未达标项
    if (!r.ok) {
      const detail: any = body?.detail;
      const err = new Error(
        (detail && typeof detail === "object" ? detail.message : detail) || `确认失败 ${r.status}`
      ) as Error & { status?: number; detail?: any };
      err.status = r.status;
      err.detail = detail;
      throw err;
    }
    return body;
  },

  // F5 重新反思：产出被编辑 / 重跑后既有反思过期 → 仅基于当前产出重跑反思（不改写产出、不进迭代），
  // 返回的 reflection 即最新判定。前端据此清掉「反思已过期」黄条并刷新反思面板。
  reReflect: async (requirementId: string, stage: string, codebaseId?: string | null) => {
    const r = await fetch(
      `/api/stages/${encodeURIComponent(stage)}/re-reflect?requirement_id=${encodeURIComponent(requirementId)}` +
        (codebaseId ? `&codebase_id=${encodeURIComponent(codebaseId)}` : ""),
      { method: "POST" }
    );
    const body = await r.json().catch(() => ({}));
    if (!r.ok) {
      const detail: any = body?.detail;
      throw new Error((detail && typeof detail === "object" ? detail.message : detail) || `重新反思失败 ${r.status}`);
    }
    return body as { reflection?: StageReflection };
  },

  reject: async (requirementId: string, stage: string, codebaseId?: string | null) => {
    const r = await fetch(
      `/api/stage/reject/${stage}?requirement_id=${encodeURIComponent(requirementId)}` +
        (codebaseId ? `&codebase_id=${encodeURIComponent(codebaseId)}` : ""),
      { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ reason: "" }) }
    );
    return r.json();
  },

  saveDraft: async (requirementId: string, stage: string, content: string, codebaseId?: string | null) => {
    const r = await fetch(
      `/api/stage/draft/${stage}?requirement_id=${encodeURIComponent(requirementId)}` +
        (codebaseId ? `&codebase_id=${encodeURIComponent(codebaseId)}` : ""),
      { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ content }) }
    );
    return r.json();
  },

  listProviders: () =>
    jget("/api/providers").then((d) => ({
      default_provider: d.default_provider as string,
      providers: d.providers as ProviderInfo[],
    })),

  listExecutors: () =>
    jget("/api/executors").then((d) => ({
      executors: (d.executors || []) as ExecutorInfo[],
      default: (d.default || "claude") as string,
      selfLabel: (d.self_label || "自研（内置模型）") as string,
    })),

  listModels: (name: string) =>
    jget(`/api/providers/${name}/models`).then((d) => d.models as string[]),

  // ---- 供应商配置维护（base_url / api_key / default_model）----
  getProvider: (name: string) =>
    jget(`/api/providers/${encodeURIComponent(name)}`).then((d) => d as ProviderDetail),

  saveProvider: async (name: string, patch: { api_key?: string; default_model?: string; provider_url?: string; label?: string; category?: string; models?: string[] }) => {
    const r = await fetch(`/api/providers/${encodeURIComponent(name)}`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(patch),
    });
    if (!r.ok) throw new Error((await r.json()).detail || `保存供应商配置失败 ${r.status}`);
    return r.json();
  },

  // 新增供应商（写回 providers.yaml 并热生效；执行器后端不走此接口）
  addProvider: async (spec: {
    name: string;
    label?: string;
    category?: string;   // lan / cloud
    type?: string;
    provider_url?: string;
    api_key?: string;
    default_model: string;
    models?: string[];
  }) => {
    const r = await fetch("/api/providers", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(spec),
    });
    if (!r.ok) throw new Error((await r.json()).detail || `新增供应商失败 ${r.status}`);
    return r.json();
  },

  // 删除供应商（不允许删当前默认供应商；写回 providers.yaml 并热生效）
  deleteProvider: async (name: string) => {
    const r = await fetch(`/api/providers/${encodeURIComponent(name)}`, {
      method: "DELETE",
    });
    if (!r.ok) throw new Error((await r.json()).detail || `删除供应商失败 ${r.status}`);
    return r.json();
  },

  // ---- LiteLLM 代理配置（litellm_config.yaml）----
  // 模型路由表 model_list 在前端以「展平条目」形态展示（只读，不含编辑）：
  //   { model_name, model, api_base, api_key, drop_params }
  // 其中 api_key 仅供只读展示（脱敏后）。路由已改为「请求级动态」——forge 按
  // 供应商+模型从 providers.yaml 取 api_base/api_key 随请求交给代理转发，本表
  // 仅服务执行器(Claude CLI)路径与回落场景，无需人工维护。
  getLitellmConfig: () =>
    jget("/api/litellm-config").then((d) => d as {
      raw: string;
      header: string;
      model_list: { model_name: string; model: string; api_base: string; api_key: string; drop_params: boolean }[];
    }),

  // 代理运行状态（在线探测 + 可用模型数 + 静态别名数）
  getLitellmStatus: () =>
    jget("/api/litellm-status").then((d) => d as {
      proxy_url: string;
      online: boolean;
      models_count: number;
      static_routes: number;
      error: string;
    }),

  // 注：litellm_config.yaml 不再提供页面保存入口（路由改为请求级动态，无需人工维护）；
  // 后端 PUT /api/litellm-config 保留作高级 API（脚本 / 排障时可直接调用）。

  // ---- 需求 ↔ 代码库绑定 ----
  listCodebases: (requirementId: string) =>
    jget(`/api/requirements/${encodeURIComponent(requirementId)}/codebases`).then(
      (d) => d.codebases as CodebaseBinding[]
    ),

  addCodebase: async (requirementId: string, cb: { name?: string; git_url: string; branch?: string; local_path?: string; owner?: string }) => {
    const r = await fetch(`/api/requirements/${encodeURIComponent(requirementId)}/codebases`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(cb),
    });
    if (!r.ok) throw new Error((await r.json()).detail || `绑定失败 ${r.status}`);
    return r.json();
  },

  deleteCodebase: async (requirementId: string, cbId: string) => {
    const r = await fetch(
      `/api/requirements/${encodeURIComponent(requirementId)}/codebases/${encodeURIComponent(cbId)}`,
      { method: "DELETE" }
    );
    if (!r.ok) throw new Error(`解绑失败 ${r.status}`);
    return r.json();
  },

  updateCodebase: async (
    requirementId: string,
    cbId: string,
    cb: { name?: string; git_url: string; branch?: string; local_path?: string; owner?: string }
  ) => {
    const r = await fetch(
      `/api/requirements/${encodeURIComponent(requirementId)}/codebases/${encodeURIComponent(cbId)}`,
      {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(cb),
      }
    );
    if (!r.ok) throw new Error((await r.json()).detail || `更新绑定失败 ${r.status}`);
    return r.json();
  },

  // ---- 评审范围（review 阶段：从需求绑定的代码库自动确定）----
  // 解析评审将覆盖的范围（不调 LLM、不含完整 diff），供前端在评审卡片透明展示
  getReviewScope: (requirementId: string, codebaseId?: string | null) =>
    jget(
      `/api/requirements/${encodeURIComponent(requirementId)}/review-scope` +
        (codebaseId ? `?codebase_id=${encodeURIComponent(codebaseId)}` : "")
    ).then(
      (d) => d as ReviewScope
    ),

  // 预览评审范围：按代码库绑定 + 需求名称关键词采集 commit / 文件统计（不调 LLM）
  collectReview: async (requirementId: string, codebaseId?: string | null) => {
    const r = await fetch(
      `/api/stage/review/collect?requirement_id=${encodeURIComponent(requirementId)}` +
        (codebaseId ? `&codebase_id=${encodeURIComponent(codebaseId)}` : ""),
      { method: "POST", headers: { "Content-Type": "application/json" } }
    );
    const body = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(body.detail || `采集失败 ${r.status}`);
    return body as ReviewScope;
  },

  // 确认评审范围（build 结束后的 4 个待确认事项）：记录确认状态 + 范围签名；  // 绑定被改 / 需求名变化导致签名不一致时，后端自动失效并回退为未确认。
  confirmReviewScope: async (requirementId: string, codebaseId?: string | null) => {
    const r = await fetch(
      `/api/requirements/${encodeURIComponent(requirementId)}/review-scope/confirm` +
        (codebaseId ? `?codebase_id=${encodeURIComponent(codebaseId)}` : ""),
      { method: "POST", headers: { "Content-Type": "application/json" } }
    );
    const body = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(body.detail || `确认失败 ${r.status}`);
    return body as { success: boolean; confirmed: boolean; confirmed_at?: string; signature?: string };
  },

  // 取消评审范围确认（改了代码库绑定 / 想调整范围后重新确认）
  unconfirmReviewScope: async (requirementId: string, codebaseId?: string | null) => {
    const r = await fetch(
      `/api/requirements/${encodeURIComponent(requirementId)}/review-scope/confirm` +
        (codebaseId ? `?codebase_id=${encodeURIComponent(codebaseId)}` : ""),
      { method: "DELETE" }
    );
    const body = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(body.detail || `取消失败 ${r.status}`);
    return body as { success: boolean; confirmed: boolean };
  },

  // ---- 评审发现（静态审查问题清单抽取）+ 逐条采纳修复 ----
  // 读取某需求评审阶段的「静态审查问题清单」结构化发现（含逐条修复状态）
  getReviewFindings: (requirementId: string, codebaseId?: string | null) =>
    jget(
      `/api/requirements/${encodeURIComponent(requirementId)}/review/findings` +
        (codebaseId ? `?codebase_id=${encodeURIComponent(codebaseId)}` : ""),
      180_000   // 该端点内部会调 LLM 抽取发现，允许更长但仍不无限等待
    ).then(
      (d) => ({ ok: d.ok as boolean, findings: (d.findings as ReviewFinding[]) || [], message: d.message as string }) as {
        ok: boolean;
        findings: ReviewFinding[];
        message?: string;
      }
    ),

  // 流式采纳修复单条发现：逐条、范围受限地用 Claude Code 修改真实代码库。
  // onEvent 逐事件回调（content/tool/diff/done/error/cleanup）；流结束（含失败）由调用方
  // 在 adoptFinding 返回的 Promise resolve/reject 后自行处理。
  adoptFinding: async (
    requirementId: string,
    findingId: string,
    onEvent: (ev: AdoptEvent) => void
  ): Promise<void> => {
    const resp = await fetch(
      `/api/requirements/${encodeURIComponent(requirementId)}/review/findings/${encodeURIComponent(findingId)}/adopt`,
      // SSE 长流：不套用普通请求超时（由流自身结束 / 用户取消决定生命周期）
      { method: "POST", forgeTimeoutMs: 0 } as ForgeRequestInit
    );
    if (!resp.ok) {
      let msg = `采纳修复失败 ${resp.status}`;
      try {
        const b = await resp.json();
        if (b?.detail) msg = typeof b.detail === "string" ? b.detail : b.detail?.message || msg;
      } catch {}
      throw new Error(msg);
    }
    if (!resp.body) throw new Error("无响应流");
    const reader = resp.body.getReader();
    const decoder = new TextDecoder();
    let buf = "";
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true });
      const lines = buf.split("\n");
      buf = lines.pop() || "";
      for (const line of lines) {
        const t = line.trim();
        if (!t.startsWith("data:")) continue;
        const json = t.slice(5).trim();
        if (!json) continue;
        try {
          onEvent(JSON.parse(json) as AdoptEvent);
        } catch {}
      }
    }
  },

  // 标记单条发现「保持现状」（不采纳建议、不改代码）。revert=true 时撤销回待处理。
  keepFinding: async (
    requirementId: string,
    findingId: string,
    revert = false
  ): Promise<{ ok: boolean; finding_id: string; fix_status: "pending" | "kept" }> => {
    const resp = await fetch(
      `/api/requirements/${encodeURIComponent(requirementId)}/review/findings/${encodeURIComponent(findingId)}/keep`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ revert }),
      }
    );
    if (!resp.ok) {
      let msg = `保持现状操作失败 ${resp.status}`;
      try {
        const b = await resp.json();
        if (b?.detail) msg = typeof b.detail === "string" ? b.detail : b.detail?.message || msg;
      } catch {}
      throw new Error(msg);
    }
    return (await resp.json()) as { ok: boolean; finding_id: string; fix_status: "pending" | "kept" };
  },

  // ---- 管理员阶段模板（仅内置阶段内容字段；仅新需求模板；须管理员）----
  getStageTemplates: (): Promise<StageTemplateList> =>
    jget("/api/admin/stage-templates").then((d) => d as StageTemplateList),

  saveStageTemplate: async (
    stage: string,
    patch: {
      prompts?: Record<string, string>;
      acceptance?: string[] | null;
      skills?: string[] | null;
      roles?: string[] | null;
    }
  ): Promise<{ success: boolean; stage: string; template: unknown }> => {
    const r = await fetch(`/api/admin/stage-templates/${encodeURIComponent(stage)}`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(patch),
    });
    if (!r.ok) throw new Error((await r.json()).detail || `保存失败 ${r.status}`);
    return r.json();
  },

  deleteStageTemplate: async (stage: string): Promise<{ success: boolean; stage: string; customized: boolean }> => {
    const r = await fetch(`/api/admin/stage-templates/${encodeURIComponent(stage)}`, {
      method: "DELETE",
    });
    if (!r.ok) throw new Error((await r.json()).detail || `恢复默认失败 ${r.status}`);
    return r.json();
  },

  // ---- 每需求 × 每阶段 覆盖层（定制提示词 / 模型 / 验收标准）----
  getStageOverride: (requirementId: string, stage: string) =>
    jget(
      `/api/requirements/${encodeURIComponent(requirementId)}/stages/${encodeURIComponent(stage)}/override`
    ),

  saveStageOverride: async (
    requirementId: string,
    stage: string,
    patch: {
      provider?: string | null;
      model?: string | null;
      execution_mode?: string | null;   // self / shell
      shell_cli?: string | null;         // claude
      // 验收方案（与执行方案解耦）：reviewer_* 前缀，空串 = 清除该字段的覆盖
      reviewer_execution_mode?: string | null;  // self / shell
      reviewer_shell_cli?: string | null;       // claude
      reviewer_provider?: string | null;
      reviewer_model?: string | null;
      acceptance?: string[] | null;
      prompts?: Record<string, string> | null;
      skills?: string[] | null;   // 本阶段生效技能；[]=不使用任何技能；null=恢复默认
    }
  ) => {
    const r = await fetch(
      `/api/requirements/${encodeURIComponent(requirementId)}/stages/${encodeURIComponent(stage)}/override`,
      {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(patch),
      }
    );
    if (!r.ok) throw new Error((await r.json()).detail || `保存覆盖失败 ${r.status}`);
    return r.json();
  },

  deleteStageOverride: async (requirementId: string, stage: string) => {
    const r = await fetch(
      `/api/requirements/${encodeURIComponent(requirementId)}/stages/${encodeURIComponent(stage)}/override`,
      { method: "DELETE" }
    );
    if (!r.ok) throw new Error(`清除覆盖失败 ${r.status}`);
    return r.json();
  },

  // ---- 确认单项待确认事项（勾除上游 - [ ] 项，解锁下游）----
  // input 为「需输入」类事项的确认内容（如标准字典对照）；普通事项可不传
  confirmPending: async (
    requirementId: string,
    stage: string,
    text: string,
    input?: string,
    codebaseId?: string | null
  ): Promise<{ success: boolean; reflection_revalidation?: ReflectionRevalidation }> => {
    const r = await fetch(
      `/api/stage/pending/confirm?requirement_id=${encodeURIComponent(requirementId)}` +
        (codebaseId ? `&codebase_id=${encodeURIComponent(codebaseId)}` : ""),
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ stage, text, input: input ?? null }),
      }
    );
    if (!r.ok) throw new Error(await errDetail(r, `确认失败 ${r.status}`));
    return r.json();
  },

  // ---- 跨系统交互契约台账（需求级虚拟阶段 interaction_ledger）----
  // 台账不是管道阶段：不归属任何单一系统（codebase_id=None 的共享记录），
  // 条目级确认复用上面的 confirmPending（stage="interaction_ledger"）。
  getInteractionLedger: async (
    requirementId: string, codebaseId?: string | null, autoIngest = true
  ) => {
    const qs = new URLSearchParams();
    if (codebaseId) qs.set("codebase_id", codebaseId);
    qs.set("auto_ingest", autoIngest ? "true" : "false");
    const r = await fetch(
      `/api/requirements/${encodeURIComponent(requirementId)}/interaction-ledger?${qs.toString()}`
    );
    if (!r.ok) throw new Error(await errDetail(r, `读取交互契约台账失败 ${r.status}`));
    return (await r.json()) as InteractionLedger;
  },

  ingestInteractionLedger: async (requirementId: string, force = false) => {
    const r = await fetch(
      `/api/requirements/${encodeURIComponent(requirementId)}/interaction-ledger/ingest?force=${force ? "true" : "false"}`,
      { method: "POST" }
    );
    if (!r.ok) throw new Error(await errDetail(r, `归并交互契约失败 ${r.status}`));
    return r.json();
  },

  // 重建台账：清空既有条目（含已确认）后按各系统现有 research 重新入账，ID 从 C-1 重排。
  // 用于历史条目由旧提示词 / 旧解析规则生成（缺方向、缺代码依据、iface 解析错）的场景。
  rebuildInteractionLedger: async (requirementId: string) => {
    const r = await fetch(
      `/api/requirements/${encodeURIComponent(requirementId)}/interaction-ledger/rebuild`,
      { method: "POST" }
    );
    if (!r.ok) throw new Error(await errDetail(r, `重建台账失败 ${r.status}`));
    return r.json();
  },

  // 清空台账：只清空、**不**自动重新入账（对比 rebuild = 清空 + 立刻按 research 重灌）。
  // 破坏性操作：后端要求显式 confirm=true；清空后各系统自 plan 起标 stale、门禁拦住直到重建。
  resetInteractionLedger: async (requirementId: string, operator?: string) => {
    const r = await fetch(
      `/api/requirements/${encodeURIComponent(requirementId)}/interaction-ledger/reset`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ confirm: true, operator: operator || "human" }),
      }
    );
    if (!r.ok) throw new Error(await errDetail(r, `清空台账失败 ${r.status}`));
    return r.json();
  },

  // 一键重置需求：六阶段文档（含待确认 / 已确认事项）+ 跨系统交互契约台账
  // （已确认亦清空、旧条目归档）+ 评审范围待确认事项全部清空，并把需求状态回到「未开始 / 待运行」。
  // 破坏性操作：后端要求显式 confirm=true。
  resetRequirementOutputs: async (
    requirementId: string,
    opts?: { clearLedger?: boolean; operator?: string }
  ) => {
    const r = await fetch(
      `/api/requirements/${encodeURIComponent(requirementId)}/outputs/reset`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          confirm: true,
          clear_ledger: opts?.clearLedger ?? true,
          operator: opts?.operator || "human",
        }),
      }
    );
    if (!r.ok) throw new Error(await errDetail(r, `重置需求失败 ${r.status}`));
    return r.json();
  },

  // 删除单条条目：已确认条目须 allowConfirmed=true（等于单方面废弃一条已对齐的契约，
  // 会传导全部系统 stale）。被删的 C-x 编号不复用。
  deleteInteractionEntry: async (
    requirementId: string,
    entryId: string,
    allowConfirmed = false,
    codebaseId?: string | null
  ) => {
    const qs = new URLSearchParams();
    qs.set("allow_confirmed", allowConfirmed ? "true" : "false");
    if (codebaseId) qs.set("codebase_id", codebaseId);
    const r = await fetch(
      `/api/requirements/${encodeURIComponent(requirementId)}/interaction-ledger/entries/${encodeURIComponent(entryId)}?${qs.toString()}`,
      { method: "DELETE" }
    );
    if (!r.ok) throw new Error(await errDetail(r, `删除契约条目失败 ${r.status}`));
    return r.json();
  },

  // 编辑单条契约内容（接口名 / 契约要点 / 调用方向），不顺带确认。
  // 与「补正 / 裁决」的区别：那个是「改 + 拍板」一步到已确认，这个是纯改内容。
  // 服务端会版本 +1、对端系统 stale、并清掉下游文档里的旧投影与该条目的 [C-x] 引用。
  editInteractionEntry: async (
    requirementId: string,
    entryId: string,
    patch: { iface?: string | null; detail?: string | null; direction?: string | null },
    codebaseId?: string | null
  ) => {
    const r = await fetch(
      `/api/requirements/${encodeURIComponent(requirementId)}/interaction/entries/${encodeURIComponent(entryId)}`,
      {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          iface: patch.iface ?? null,
          detail: patch.detail ?? null,
          direction: patch.direction ?? null,
          codebase_id: codebaseId ?? null,
        }),
      }
    );
    if (!r.ok) throw new Error(await errDetail(r, `编辑契约条目失败 ${r.status}`));
    return (await r.json()) as {
      success: boolean;
      entry_id: string;
      changed: boolean;
      was_confirmed: boolean;
      status: LedgerEntryStatus;
      version: number;
      iface_changed?: boolean;
      direction_changed?: boolean;
      stale_systems?: string[];
      purged_docs?: number;
    };
  },

  // 条目级确认 / 争议裁决：resolution 非空表示人工裁决（覆盖契约要点、版本 +1、传导对端 stale）；
  // iface 非空表示改写「接口/事件」名称（如去掉「（待定）」标注）
  confirmInteractionEntry: async (
    requirementId: string,
    entryId: string,
    resolution?: string | null,
    codebaseId?: string | null,
    iface?: string | null
  ) => {
    const r = await fetch(
      `/api/requirements/${encodeURIComponent(requirementId)}/interaction/${encodeURIComponent(entryId)}/confirm`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          resolution: resolution ?? null,
          codebase_id: codebaseId ?? null,
          iface: iface ?? null,
        }),
      }
    );
    if (!r.ok) throw new Error(await errDetail(r, `确认契约条目失败 ${r.status}`));
    return (await r.json()) as {
      success: boolean;
      entry_id: string;
      status: LedgerEntryStatus;
      version: number;
      version_changed: boolean;
      all_confirmed: boolean;
    };
  },

  // 合并两条「其实是同一个接口」的契约：保留 primaryId，删除 duplicateId（合并要点/依据/来源）
  mergeInteractionEntries: async (
    requirementId: string,
    primaryId: string,
    duplicateId: string,
    codebaseId?: string | null
  ) => {
    const r = await fetch(
      `/api/requirements/${encodeURIComponent(requirementId)}/interaction/merge`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          primary_id: primaryId,
          duplicate_id: duplicateId,
          codebase_id: codebaseId ?? null,
        }),
      }
    );
    if (!r.ok) throw new Error(await errDetail(r, `合并契约条目失败 ${r.status}`));
    return (await r.json()) as {
      success: boolean;
      merged: string;
      into: string;
      status: LedgerEntryStatus;
      was_confirmed: boolean;
      total: number;
    };
  },

  // ---- 认证 ----
  login: async (username: string, password: string): Promise<User> => {
    const r = await fetch("/api/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username, password }),
    });
    const body = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(body.detail || `登录失败 ${r.status}`);
    setToken(body.token);
    return body.user as User;
  },

  logout: async (): Promise<void> => {
    try {
      await fetch("/api/auth/logout", { method: "POST" });
    } catch {
      /* 忽略网络错误，本地清空令牌即可 */
    }
    setToken(null);
  },

  // 当前登录用户（依赖后端中间件注入，无需传 token）
  me: async (): Promise<User> => {
    const r = await fetch("/api/auth/me");
    if (!r.ok) throw new Error("未登录");
    const d = await r.json();
    return d.user as User;
  },

  // ---- 用户管理（list 任意已登录可读，用于协作人选择；增删改需 admin）----
  listUsers: async (): Promise<User[]> => {
    const r = await fetch("/api/users");
    if (!r.ok) throw new Error((await r.json()).detail || `获取用户失败 ${r.status}`);
    const d = await r.json();
    return d.users as User[];
  },

  createUser: async (spec: {
    username: string;
    password: string;
    display_name?: string;
    role?: "admin" | "member";
  }): Promise<User> => {
    const r = await fetch("/api/users", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(spec),
    });
    if (!r.ok) throw new Error((await r.json()).detail || `创建用户失败 ${r.status}`);
    return (await r.json()).user as User;
  },

  updateUser: async (
    id: string,
    patch: {
      display_name?: string;
      password?: string;
      role?: "admin" | "member";
      disabled?: boolean;
    },
  ): Promise<User> => {
    const r = await fetch(`/api/users/${encodeURIComponent(id)}`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(patch),
    });
    if (!r.ok) throw new Error((await r.json()).detail || `更新用户失败 ${r.status}`);
    return (await r.json()).user as User;
  },

  deleteUser: async (id: string): Promise<void> => {
    const r = await fetch(`/api/users/${encodeURIComponent(id)}`, { method: "DELETE" });
    if (!r.ok) throw new Error((await r.json()).detail || `删除用户失败 ${r.status}`);
  },
};
