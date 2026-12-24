// forge 后端 API 类型定义（由 api.ts 机械拆分而来，内容零改写）。

// type-only 循环引用：stageForm.ts 刻意不 import api.ts，编译后会被擦除
import type { SharedScope } from "../stageForm";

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
  // ---- 需求生命周期字段（open / closed / archived）----
  // owner：需求负责人（users 表 record id，如 users:admin）
  owner?: string;
  // priority：优先级（normal / high / urgent，默认 normal）
  priority?: string;
  // due：截止日期（YYYY-MM-DD），无则未设
  due?: string;
  // status：open（进行中）/ closed（已关闭）/ archived（已归档，软删）
  status?: string;
  // closed_reason：关闭 / 归档原因
  closed_reason?: string;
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

/**
 * 需求流程编排的健康度（GET /api/stages 随阶段总览下发）。
 * 后端读有效管道 + 原始 needs 声明判定；ok=false 表示用户配的节点 / 依赖
 * 被静默收敛（空流程、自指、悬空 / 后序上游、环、子阶段 DAG 非法）。
 */
export interface PipelineHealthIssue {
  code: string;
  message: string;
  stage?: string;
  upstream?: string;
}
export interface PipelineHealth {
  ok: boolean;
  issues: PipelineHealthIssue[];
}

/** 节点上报的确认门结论（GET /api/agent/gate-results）。只读，服务端不再现算。 */
export interface GateResult {
  stage?: string;
  codebase_id?: string;
  passed: boolean;
  blockers?: Array<{
    code?: string;
    detail?: string;
    blocked_by?: string;
    items?: Array<{ text?: string }>;
    entries?: unknown[];
    upstream_stage?: string;
  }>;
  evaluated_at?: string;
  node_id?: string;
  config_version?: string;
  input_fingerprint?: string;
  scope?: string;
  /** 结论是否仍对当前状态有效（后端按指纹判定）；false 表示产出/台账在节点跑完后又变了。 */
  fresh?: boolean;
}
export interface GateResults {
  requirement_id: string;
  results: Record<string, GateResult>;
}

/**
 * 「最近一次运行」的归一化结果（后端 forge/store/runs_store.py:summarize_run 产出）。
 *
 * 这是运行维度的结论，与阶段产出状态（StageInfo.status：未运行 / 草稿待确认 /
 * 已确认 / 已驳回）**正交**：一次失败运行不会把阶段状态改成「已驳回」，
 * 但它必须留痕——否则失败只剩一枚 3 秒 toast，事后无从追问「为什么失败、试了几次」。
 */
export interface RunSummary {
  /** 归一化结论（后端唯一事实源，前端不自行组合 status/outcome） */
  result:
    | "running"
    | "success"
    | "partial"
    | "degraded"
    | "failed"
    | "blocked"
    | "cancelled"
    | "interrupted"
    | "unknown";
  status?: string | null;
  outcome?: string | null;
  /** 失败归因（后端 10 值闭集之一）；中断不带此字段 */
  failure_reason?: string | null;
  /** 失败细节（截断后的原始信息） */
  reason_detail?: string | null;
  /** 被拦截的类型（如契约台账） */
  blocked_type?: string | null;
  attempt_no?: string | null;
  /** 该阶段累计尝试次数（去重 attempt_no 条数） */
  attempts: number;
  started_at?: string | null;
  finished_at?: string | null;
  /** 耗时（毫秒）；起止时间缺失时为 null，不猜不填 0 */
  duration_ms?: number | null;
  /**
   * 本次运行有几条产出被判并发冲突（正文留在「待决」版本、没进当前版本）。
   * 由服务端落库时回填——执行面不知道自己跑的时候别人也跑过。缺省 0。
   */
  result_conflicts?: number | null;
}

// 构建隔离副本（git worktree）：阶段在副本里改码，确认前原工程目录不动。
// unapplied=true 表示副本里还有未合入改动（工作区脏或领先基线提交）；前端据此提示并
// 提供「合入绑定分支 / 丢弃副本」入口——合入只落盘，不等于本阶段验收通过。
export interface BuildSandboxInfo {
  codebase_id: string;
  name: string;
  path: string;
  branch: string;
  base_branch: string;
  alive: boolean;
  dirty: boolean;
  dirty_files?: number;
  commits_ahead: number;
  unapplied?: boolean;
  created_at?: string;
  // 依赖准备（setup）结果：{command, ok, error?, exit_code?, reused?}；未配置为 null/undefined
  setup?: {
    command?: string;
    ok?: boolean;
    error?: string;
    exit_code?: number;
    reused?: boolean;
  } | null;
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
  // 最近一次运行的归一化结果（失败 / 中断 / 被拦截的痕迹据此常驻在卡片上）；
  // 无运行历史时为 null。字段含义见 RunSummary。
  last_run?: RunSummary | null;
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
  /**
   * 产出署名（谁 / 哪个节点 / 哪个模型 / 第几版）。
   * 为 null 表示**没有版本记录**（历史数据或单机直跑），不要渲染成「第 0 版」。
   */
  doc_meta?: DocMeta | null;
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
  // 是否为写码阶段（sdlc.yaml: writes_code，与后端 stage_writes_code 同一判据）。
  // 前端的变更清单 / 客观验证面板、上游门禁提示与确认按钮一律以它为准，不硬编码
  // stage_id === "build"——自定义写码阶段声明了 writes_code 就具备同一套能力。
  writes_code?: boolean;
  // 该阶段自身产出中的待确认项（含模型建议 / 是否需要用户输入），供看板内联确认入口。
  // 注意：评审范围（review 前置条件）不再混入此列表，见 precondition。
  pending_items?: PendingItem[];
  // 该阶段是否声明「评审范围」前置条件（sdlc.yaml: review_scope 声明式开关）。
  // 前端据此渲染前置条件面板（不按 stage.id 硬编码）。
  review_scope?: boolean;
  // 评审范围前置条件快照（仅 review 且上游已确认时返回；否则 null）：
  // state 状态机 + 生效范围 + 命中提交摘要，由卡片顶部前置条件面板承载并一次确认。
  precondition?: ReviewScope | null;
  // 该阶段已确认项（- [x]），供看板「已确认事项」区渲染与重新确认入口
  confirmed_items?: PendingItem[];
  // 该阶段在 sdlc.yaml 中配置的静态默认 LLM（未配置则为 undefined，回退全局默认）
  provider?: string;
  model?: string;
  // 该阶段生效的执行模式（自研 self / 执行器 shell）与执行器 CLI（claude），
  // 由运行入口的定制弹窗或卡片模式徽章展示；执行器时模型由 CLI 后端决定，不在此展示下拉。
  execution_mode?: string;
  shell_cli?: string;
  /**
   * 执行器 CLI 的内建模型（native 执行器专用，如 `deepseek-v4-pro`）。
   * 与 `model` 是两套命名空间：`model` 是自研 / LiteLLM 别名（`chat`），
   * 传给 codebuddy 之类的 CLI 会被当未知模型拒绝。
   */
  shell_model?: string;
  // 验收方案（谁判本阶段产出是否达标）：执行器 / 供应商 / 模型 + 来源。
  // 与上面的 provider / model / execution_mode（执行方案）相互独立——执行方案决定谁写产出，
  // 验收方案决定谁判产出。source: requirement=需求定制 / stage=阶段定义 /
  // policy=全局策略 / generator=跟随执行方案（缺省，等价于拆分前行为）。
  reviewer?: {
    execution_mode?: string;
    shell_cli?: string | null;
    provider?: string;
    model?: string;
    /** 验收侧 CLI 内建模型（native 验收执行器）；空 = 跟随该 CLI 的默认模型 */
    shell_model?: string;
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
  // 未检测（自研构建模型未实际写文件 / 旧数据）则为 undefined，前端回落为展示构建文档。
  changed_files?: {
    added: string[];
    modified: string[];
    deleted?: string[];
  };
  // 构建隔离副本（仅写码阶段可能有）：不落库，随 /api/stages 由控制面读取本机 manifest
  // 现算下发；未隔离 / 已合入 / 无副本时为 null / undefined，前端不渲染构建副本卡片。
  build_sandbox?: BuildSandboxInfo | null;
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
      // passed=null + inconclusive=true：缺依赖/工具或 setup 未成功「验不了」，不是「未通过」
      passed?: boolean | null;
      inconclusive?: boolean;
      // 环境预检缺失的工具链（inconclusive 时给出，便于用户照着装/配置 needs）
      missing_tools?: string[];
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
      // passed=null + inconclusive=true：缺依赖/工具或 setup 未成功「验不了」，不是「未通过」
      passed?: boolean | null;
      inconclusive?: boolean;
      // 环境预检缺失的工具链（inconclusive 时给出，便于用户照着装/配置 needs）
      missing_tools?: string[];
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
  // 来源绑定（pending_scope=requirement 的需求级聚合才有）：条目产自其它代码库绑定，
  // 确认动作须路由到该绑定；当前绑定 / 绑定级阶段的条目无此字段。
  codebase_id?: string;
  codebase_name?: string;
}

// 绑定代码库的本地实况（后端算，不是存的）。
// 上一版前端把「local_path 非空」当成「本地就绪」：绑着 yas-master_yeshang、工作区停在
// yas-master_jpy 时界面照样一片绿，台账拿错分支核验却没有任何痕迹。
export type LocalRepoState =
  | "no_path"          // 未配置本地路径
  | "missing"          // 路径不存在
  | "not_git"          // 不是 git 仓库
  | "branch_missing"   // 绑定分支在本地/远端都不存在
  | "branch_mismatch"  // 检出分支 ≠ 绑定分支（核验读的不是这份代码）
  | "detached"         // HEAD 游离
  | "ready";

export interface CodebaseLocalState {
  state: LocalRepoState;
  local_branch?: string;   // 实际检出的分支
  bound_branch?: string;   // 绑定里写的分支
  path?: string;
  note?: string;           // 一句话说清「为什么不可信 / 该怎么办」
}

export interface CodebaseBinding {
  id: string;
  name: string;
  git_url: string;
  branch?: string;
  local_path?: string;
  local_state?: CodebaseLocalState;
  // 系统负责人（协作人 user id 或展示名）；团队协作场景下每个代码库有各自负责人。
  // 前端胶囊系统条据此展示负责人头像、并作为 stale 通知归属。
  owner?: string;
  // ---- 构建环境约定（P1，选填；留空走零配置自动探测）----
  // setup：隔离副本内、构建前执行的依赖准备命令（如 npm ci --prefer-offline）
  setup?: string;
  // verify：编译/构建验证命令覆盖（如 ./mvnw -q -DskipTests compile）
  verify?: string;
  // needs：验证前预检的必需工具链（逗号分隔，如 "mvn, node"）
  needs?: string;
  created_at?: string;
}

/** 构建环境约定的即时预览（GET .../codebases/env-preview，只读探测、不执行命令） */
export interface BuildEnvPreview {
  path: string;
  path_exists: boolean;
  /** 自动识别的工程类型（Maven / Gradle / Node / Go / Rust / Python / Makefile），空串=未识别 */
  project: string;
  /** 留空时将执行的自动识别验证命令；无法自动识别时为 null */
  auto_verify: string | null;
  auto_needs: string;
  auto_missing_tools: string[];
  /** 当前生效的验证命令：自定义 verify 优先，否则自动识别；都没有为空串 */
  effective_verify: string;
  source: "custom" | "auto" | "none";
  /** 生效命令 + needs 在本机缺失的工具（缺工具 → 验证标「验不了」而非「未通过」） */
  missing_tools: string[];
}

// ---- 跨系统交互契约台账（虚拟阶段 interaction_ledger）----
// 需求级共享产物：由各系统 Research 的「跨代码库数据交互」章节归并而来，条目级确认后放行下游。
// 状态：draft=待确认 / conflict=两侧描述不一致（争议）/ confirmed=已确认。
export type LedgerEntryStatus = "draft" | "conflict" | "confirmed";

// 一条契约的结论（后端 verdict.evaluate 产出，读一次算一次）。
// 全表只有这一个判据：state 三选一 + 一句原因 + 一句动作，界面不再并排渲染
// 准入 / 置信度 / 缺口 / 悬空 / 准入待重判 五套徽标。
export interface LedgerVerdict {
  state: "confirmed" | "pending" | "problem";
  label: string;                    // 已确认 / 待确认 / 有问题
  reason: string;                   // 一句话说清为什么
  action: string;                   // 该做什么（已确认时为空）
  iface: {
    kind: string;                   // rest / mq / rpc / ""（识别不出）
    key: string;
    verified: boolean | null;       // null = 无从核实（不是「不存在」）
    note: string;
  };
  sides: Record<string, { name: string; code: boolean }>;
  caller: { id: string; name: string };
  callee: { id: string; name: string };
  dangling: boolean;                // 对端系统未绑定代码库
  stale_bindings?: { name: string; state: LocalRepoState; local_branch?: string; bound_branch?: string }[];
  confirmed_by: "human" | "code" | "";  // 谁背的书
}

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
  // 以下派生字段由后端统一计算（前端不得本地推导，否则会与门禁口径漂移）
  needs_action?: boolean;           // 仍需人工拍板（含悬空条目的「接受契约」）
  blocking?: boolean;               // 是否拦门禁（悬空条目不拦）
  confidence?: "both_sides_code" | "adjudicated" | "single_side" | "conflict";
  missing?: string[];               // 还差什么才能自动闭环（方向 / 某侧代码依据 / 某维度待确认）
  // 契约要点结构化（后端只读派生，正文被编辑后自动跟随）：
  //   dims      = 跨侧合并的「维度 → 值」（字段 / 方向 / 时机 / 幂等 / 补偿 / 接口 / 证据）
  //   divergent = 两侧同维度但说法不同（异步 vs 同步这类，是施工会踩的坑）
  //   missing   = structured=true 时缺的必备维度（提示补写，不拦门禁）
  //   structured= false 表示正文没按「维度：值」写——那不是「缺所有维度」，别据此告警
  contract?: {
    dims: Record<string, string[]>;
    // 命中 breaking / warn 规则的差异（带规则 id 与人读文案）。dim/values 保持兼容旧渲染。
    divergent: LedgerContractFinding[];
    // 两侧说法不同、但没有具体规则命中（同义表还没覆盖）：只展示，不并进「矛盾」
    unclassified?: LedgerContractFinding[];
    // 某一侧完全没写的核心维度（对端根本没考虑幂等，最该看见）
    absent_dims?: string[];
    findings?: LedgerContractFinding[];
    severity?: { breaking: number; warn: number; unclassified: number };
    missing: string[];
    structured: boolean;
  };
  both_sides_code?: boolean;        // 双方系统代码都已佐证
  // 接口声明能否在绑定代码库里核到：true=核到；false=所有可查库都没有（疑似杜撰）；
  // null/缺省=无法判定（库未 clone / 识别不出接口形态）。false 时不自动闭环、不可施工式采用。
  iface_verified?: boolean | null;
  // 准入通道（bilateral / designed / external / unverifiable / accepted）：
  // 说明这条凭什么算契约。designed=本轮新增、external=外部系统，二者没有代码可核属正常。
  admission?: string;
  // 该准入结论是**读侧补算**的（旧条目没有这个字段）：条目仍留在契约表里，
  // 「重建台账」才会真正按准入把它搬进候选池
  admission_pending?: boolean;
  // 代码反推的方向（哪侧是 Feign Client / producer）
  code_direction?: { caller?: { id: string; name: string }; callee?: { id: string; name: string } } | null;
  // 双侧结论来自哪条证据链："" / 缺省 = 代码索引命中；"sdk" = 被调方发布的 SDK 请求类
  // （调用方源码里没有 URL 字面量，靠「引用了哪个请求类」补齐调用方一侧）
  // 旧口径遗留：状态=已确认，但既无双方代码佐证、也无人工背书（机器自证）。
  // 只作提示，不改状态——走一次「校准」重判即可修正。
  rejudge_needed?: boolean;
  // 台账尚未定稿（还有绑定系统没跑完 research）：只影响投影措辞的保守程度，
  // **不再压低条目结论**（上一版据此把已确认条目显示成「单侧待确认」，与事实相反）。
  provisional?: boolean;
  // 与需求的相关性（后端判，见 ledger/chain.py）：主判据是**需求链路**——
  // research 声明的 `flow X = A → B → C` 就是本需求的实现路径，落在链路上的交互即相关。
  // 没有链路声明时才退回标题特征词兜底（scope_basis = "title"）。
  // out = 不在需求链路上：默认折叠、不计入门禁与概览，可一键「纳入范围」。
  scope?: "in" | "out" | "unknown";
  scope_reason?: string;
  scope_matched?: string[];
  /** 判据来源：chain = 需求链路 / title = 标题特征词兜底 */
  scope_basis?: "chain" | "title";
  /** 落在哪条链路、第几跳（无链路归属时缺省） */
  scope_chain?: { name: string; hop?: string; nodes?: string };
  /** 人工改判过（重新归并不覆盖） */
  scope_locked?: boolean;
  // 结论（唯一读模型）：state 三态 + 原因 + 动作
  verdict?: LedgerVerdict;
  state?: "confirmed" | "pending" | "problem";
}

// 需求链路（research 显式声明的业务流 `flow X = A → B → C`）：
// nodes = 节点并集，topo = 主变体拓扑（不拼凑变体），variants = 各系统的写法。
export interface LedgerScopeChain {
  name: string;
  nodes: string[];
  topo: string;
  variants?: string[];
  systems?: string[];
  sources?: string[];
  hops?: number;
}

// 系统对覆盖：多库场景下每个有向系统对的契约数与状态分布（零契约的对也列出，只提示不拦）
export interface LedgerCoverageRow {
  caller: string;
  callee: string;
  caller_id: string;
  callee_id: string;
  total: number;
  confirmed: number;
  pending: number;
  conflict: number;
}

// 疑似重复：同一交互被两侧用不同叫法记成两条（只提示，合并仍走人工「合并接口」）
export interface LedgerSuspect {
  a: string;
  b: string;
  a_iface: string;
  b_iface: string;
  shared: string[];
  reason: string;
}

/**
 * 契约说法的比对结论（规则来自 `config/contract_rules.yaml`）。
 *
 * `severity` 由后端一条公理派生（breaking = 请求会被拒 / 响应对方没写过），
 * 前端只渲染、不改判：`breaking` → 条目问题，`warn` → 提示，`unclassified` → 盲区。
 */
export interface LedgerContractFinding {
  rule_id?: string;
  dim: string;
  severity?: "breaking" | "warn" | "unclassified";
  message?: string;
  fix?: string;
  values: string[];
  /** 单侧缺失类规则里缺的那一侧 */
  side?: string;
  /** 字段子集类规则里少写的字段 */
  missing?: string[];
}

export interface LedgerLint {
  findings: {
    duplicate_key: { ids: string[]; key: string; verb: string; ifaces: string[] }[];
    orphan: string[];
    direction_conflict: { key: string; pair: string[]; ids: string[] }[];
    no_evidence: string[];
    unresolved_conflict: string[];
  };
  counts: Record<string, number>;
  duplicate_rate: { numerator: number; denominator: number; value: number | null; groups: number };
  rules: Record<string, string>;
}

/**
 * 代码反查出的「台账漏写」交互。
 *
 * 事实来自代码（`@FeignClient` 的映射方法 / 同名 topic 的生产者与消费者），
 * 而不是模型自述；对端必须能解析成**另一个绑定系统**才会出现在这里。
 * 只提示、不拦门禁：Feign 的服务名常是注册中心名（`order-service`），
 * 与仓库名（`t-order`）对不上时无法判定，宁可不报。
 */
export interface LedgerUnregisteredItem {
  kind: "rest" | "mq";
  role?: string;
  iface: string;
  topic?: string;
  file?: string;
  caller: string;
  caller_id: string;
  callee: string;
  callee_id: string;
  evidence: string;
  /** missing = 台账完全没记；reversed = 记了但方向相反 */
  status: "missing" | "reversed";
  reverse_entry?: string;
  /** 采纳 / 忽略的稳定键（后端按 kind + 双端系统 + 接口派生，文件改名不失效） */
  key?: string;
  /** 已做出的决定：adopted = 要补录；空 = 还没决定 */
  decision?: "adopted" | "ignored" | "";
  decision_at?: string;
}

export interface LedgerUnresolvedItem {
  caller: string;
  caller_id: string;
  peer_hint: string;
  iface: string;
  file?: string;
  reason: string;
}

export interface LedgerUnregistered {
  items: LedgerUnregisteredItem[];
  total: number;
  /** 超出展示上限的条数（不静默丢弃） */
  truncated: number;
  /** 本次真正扫过的库（有本地目录） */
  scanned: string[];
  /** 没有本地目录、无法反查的库 */
  skipped: string[];
  /** Feign 服务名落不到绑定系统的次数（一条交互一个） */
  unresolved_peer: number;
  /** 上面那些「落不到绑定」的明细：用户才能判断是真漏写还是服务名对不上 */
  unresolved_detail?: LedgerUnresolvedItem[];
  /** 被人「忽略」掉的条数（不再展示，但不能静默消失） */
  ignored?: number;
  decisions_total?: number;
  generated_at: string;
}


export interface InteractionLedger {
  enabled: boolean;
  /** 生效管道里实际消费台账的阶段数（ledger_mode != off）。全部 off / 全局关闭为 0。
   *  主看板「跨系统契约」入口据此隐藏；旧后端不返回该字段时前端按 enabled 兼容显示。 */
  active_stages?: number;
  stage: string;
  virtual: true;
  status: string;                   // draft / confirmed / pending
  revision: number;
  content: string;
  entries: LedgerEntry[];
  // 三态计数（与门禁同口径）：概览条不再自己数 status / confidence
  counts?: { confirmed: number; pending: number; problem: number };
  // 候选池：还不能算契约的线索（只有一侧命中 / 有库未 clone / 两侧都查不到）。
  // 不投影、不拦门禁、不能被确认；人工可「转正」或「忽略」，代码补齐后下次入账自动转正。
  candidates?: LedgerCandidate[];
  candidate_count?: number;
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
  // 代码核验的可信前提：非空说明有条绑定的本地检出与绑定分支不一致（或分支不存在 /
  // HEAD 游离）。这时「核到 / 没核到」都只算参考——面板顶部要挂横幅说明，不能让结论自己撒谎。
  // 相关性判据与折叠条数：主判据是需求链路（chains），terms 只在无链路时兜底
  scope?: {
    terms?: { name?: string; core?: string[]; usable?: boolean; basis?: "chain" | "title" };
    /** 需求链路（research 声明的业务流）：台账按它分组、按跳数归属 */
    chains?: LedgerScopeChain[];
    out?: number;
    in?: number;
    /** 人工改判过的条目数 */
    locked?: number;
  };
  binding_health?: {
    id: string; name: string; state: LocalRepoState;
    local_branch?: string; bound_branch?: string; note?: string;
  }[];
  // 多库专用：系统对覆盖矩阵（零契约的有向对也返回，用于提示「可能是漏调研」）
  coverage?: LedgerCoverageRow[];
  // 疑似重复条目对：同一交互两侧叫法不同导致没归并（提示人工合并）
  suspects?: LedgerSuspect[];
  // 台账自检（lint）：记重 / 悬挂 / 方向自相矛盾 / 无证据 / 未裁决争议。
  // 只提示不拦门禁；duplicate_rate 与效果度量同一分母来源。
  lint?: LedgerLint;
  // 定稿阶段（时序闸门）：provisional = 还有绑定系统没调研完，条目只有单侧依据、
  // 不允许自动闭环、下游阶段被拦（blocked_by=ledger_provisional）；
  // frozen = 全部系统调研完成，可做终局判定与人工确认。
  phase?: "provisional" | "frozen";
  phase_reason?: string;            // disabled / single_system 等「为什么恒为 frozen」
  pending_systems?: { id: string; name: string }[];   // 还没完成来源阶段调研的绑定系统
  bound_systems?: number;
  source_stage?: string;            // 台账来源阶段（默认 research）
  frozen_at?: string | null;
}

/** 台账候选条目（admission = single / unreadable / absent） */
export interface LedgerCandidate {
  id: string;                       // K-xxxxxxxx（内容指纹派生，稳定）
  iface: string;
  detail?: string;
  admission: "single" | "unreadable" | "absent";
  admission_label?: string;
  admission_reason?: string;
  file?: string;
  source?: string;
  source_id?: string;
  peer?: string;
  peer_id?: string;
  systems?: string[];
  evidence?: string[];
  first_seen_at?: string;
  updated_at?: string;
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
  // 评审范围前置条件状态机（后端 review_scope_snapshot 单一判据源）：
  // no_codebase 未绑定 / collect_failed 采集失败 / unconfirmed 待确认（含刚调参） /
  // stale 已失效需重新确认 / tuning_error 自定义参数重采失败 / confirmed 已确认锁定
  state?: "no_codebase" | "collect_failed" | "unconfirmed" | "stale" | "tuning_error" | "confirmed" | string;
  confirmed?: boolean;
  confirmed_at?: string | null;
  // 确认失效原因（绑定变更 / 需求名变更 / 交互契约修订）
  stale_reason?: string;
  // 用户刚调整过参数、尚未重新确认（回到待确认态）
  adjusted?: boolean;
  scope_error?: string | null;    // 自定义评审范围参数无法生效时的原因
  // 范围要素条目（供面板读取 scope_key / 建议值；不再渲染进待确认事项区）
  items?: ReviewScopeItem[];
}

/**
 * 评审范围事项：与阶段待确认事项同构（text / suggestion / impact / custom_hint），
 * 另带 `scope_key`（类别：branch / local_path / time_range / keywords）与已确认标记。
 * 它是**独立事实源**——不写在阶段产出文档里，所以既不能靠解析 `- [ ]` 得到，
 * 也不能靠刷新正文来更新确认状态。
 */
export interface ReviewScopeItem extends PendingItem {
  scope_key: string;
  confirmed?: boolean;
  confirmed_at?: string | null;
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
  /** 发现中的 file / line 未通过代码事实校验（路径不存在或行号越界），禁止自动修复 */
  unverified?: boolean;
  unverified_reason?: string;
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

/** 执行配置字段的默认值 / 模板值视图（template=null=未定制）。 */
export interface StageTemplateExecFieldView<T> {
  default: T;
  template: T | null;
  customized: boolean;
}

/** 阶段模板执行配置块：执行角色（单独）+ 执行器/模型 + 反思验收方案（新建需求时播种）。 */
export interface StageTemplateExecView {
  roles: StageTemplateExecFieldView<string[]>;
  execution_mode: StageTemplateExecFieldView<string>;
  shell_cli: StageTemplateExecFieldView<string>;
  provider: StageTemplateExecFieldView<string>;
  model: StageTemplateExecFieldView<string>;
  reviewer_execution_mode: StageTemplateExecFieldView<string>;
  reviewer_shell_cli: StageTemplateExecFieldView<string>;
  reviewer_provider: StageTemplateExecFieldView<string>;
  reviewer_model: StageTemplateExecFieldView<string>;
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
  /** 执行配置（角色 / 执行器 / 模型）；旧后端无此字段时为 undefined，UI 隐藏区块 */
  exec?: StageTemplateExecView;
  /** 子阶段角色绑定（仅 multi_doc；key=子阶段 role）：有值 → 角色绑定按子阶段维度渲染；
   *  null/undefined → 按阶段级 roles 绑定。 */
  phase_roles?: Record<string, StageTemplatePhaseRoleView> | null;
  customized: boolean;          // 任一内容字段相对默认有定制
}

/** 单个子阶段的角色绑定视图：default=子阶段声明角色，template=模板绑定的新角色。 */
export interface StageTemplatePhaseRoleView {
  label: string;
  role: string;               // 子阶段键（提示词存储键 / {phase.*} 锚点，不可改）
  default: string;
  template: string | null;
  customized: boolean;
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
  context_limit?: number | null;  // 上下文窗口（tokens）；null / 缺省 = 未配置
  max_tokens?: number | null;     // 单次输出上限（tokens，自研路径）
  max_output_tokens?: number | null;  // 输出上限（tokens，执行器后端 claude_cli 专用）
}

/** 内置角色（角色人格管理 + 自定义阶段关联下拉用）。人格由管理员维护。 */
export interface RoleInfo {
  name: string;             // 角色 id（不可改：提示词文件名 / 覆盖键 / 依赖图键）
  label?: string;           // 中文名（label 字段；缺失时后端回落为 name）
  has_persona: boolean;     // 是否有非空人格
  system_prompt: string;    // 人格全文（仅管理员界面展示/编辑）
  allowed_tools?: string[]; // 工具白名单（dev_engineer 等 shell 角色）
  used_by_stages: string[]; // 关联的阶段（内置阶段 / 模板覆盖 / 自定义阶段）
  builtin: boolean;         // 是否来自首启种子（agents.yaml）
  version: number;          // 人格版本号（单调递增，进 config_version 指纹）
  updated_at?: string | null;
  updated_by?: string | null;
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
  /** 该 CLI 是否接受命令行指定模型（dsh headless 为 false —— 前端不该给假下拉） */
  supports_model_selection?: boolean;
  /** 传模型用的开关（--model / -m），仅作展示与提示 */
  model_flag?: string;
  /** 清单探测方式：help / cli / none / proxy */
  models_probe?: string;
  /** 拿不到清单 / 该留空时的说明 */
  model_hint?: string;
  /** native 模式下未显式选模型时实际使用的模型（如 codebuddy 的 hy4flash-free） */
  default_model?: string;
  /**
   * 该 CLI 是否有自定义端点入口（能力，不代表在用）。
   * 有能力且有 gateway_enabled = 服从 forge 的 LiteLLM 代理与 providers.yaml 模型目录。
   */
  supports_gateway?: boolean;
  /** 是否走 forge 的 LiteLLM 代理：默认 true，仅显式 use_gateway:false 关闭 */
  gateway_enabled?: boolean;
  /** 网关注入用到的环境变量维度（base_url / api_key / model），仅作提示 */
  gateway_env_keys?: string[];
  /** 网关注入通道：env（codebuddy）/ config-args（trae）/ profile-patch（dsh） */
  gateway_inject?: string;
}

/**
 * 某个执行器的**内建模型**清单（`GET /api/executors/{id}/models`）。
 *
 * 与 providers 目录里的模型是两套命名空间：这里是 CLI 自己认识的 ID
 * （deepseek-v4-pro、custom-local:chat），那里是 LiteLLM 别名（chat、qwen3:14b）。
 * 填错一侧 CLI 会直接以「未知模型」拒绝。
 */
export interface ExecutorModels {
  executor: string;
  label: string;
  installed: boolean;
  executable: string;
  supports_model_selection: boolean;
  model_flag: string;
  /** native 且未选模型时实际使用的默认模型（codebuddy 为 hy4flash-free） */
  default_model?: string;
  models: { id: string; label: string; source: string }[];
  /** account（账号实际可用）/ help / cli（枚举成功）· proxy（走 LiteLLM，不在这里选）· none（无法枚举） */
  source: string;
  error: string;
  hint: string;
  /** native 执行器的本机登录态（auth_probe 探测；null=无法判定，不应据此告警） */
  auth?: {
    logged_in: boolean | null;
    probe?: string;
    /** 哨兵探测报错里带的账号可用模型 ID 清单（codebuddy 已登录时有） */
    account_models?: string[];
    guidance?: { command: string; hint: string; steps: string[]; text: string };
    error?: string;
  };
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
  context_limit?: number | null;  // 上下文窗口（tokens）；null / 缺省 = 未配置
  max_tokens?: number | null;     // 单次输出上限（tokens）
  max_output_tokens?: number | null;  // 执行器后端专用输出上限（可编辑，见执行器后端预算区块）
}

/** 上游网关手工探测结果（POST /api/providers/{name}/probe）。
 * reason 是稳定的机器码，hint 是可直接展示给用户的原因说明；后端不回显密钥。 */
export interface ProviderProbeResult {
  ok: boolean;
  reason: "ok" | "no_target" | "timeout" | "unreachable" | "no_db_connection"
        | "auth_error" | "model_not_found" | "upstream_error" | "http_error" | string;
  hint: string;
  status: number | null;
  latency_ms: number | null;
  target: string;   // 脱敏后的上游地址
  label: string;
}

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
  /**
   * 跨系统契约台账参与模式（生效值，后端按「需求覆盖 > 阶段定义 > 全局」解析）：
   * off=不涉及（不注入投影、不拦门禁）/ consume=只读对齐（注入但不拦）/ require=强制对齐。
   */
  ledger_mode?: LedgerMode;
  /** 本需求是否显式写过覆盖（true=编排里配过；false=跟随阶段定义 / 全局默认） */
  ledger_mode_declared?: boolean;
}

/**
 * 跨系统契约台账参与模式。不是所有阶段都需要契约台账：
 * 调研 / 规划 / 设计要对齐契约，构建 / 评审 / 测试多半只是按契约执行与复核。
 */
export type LedgerMode = "off" | "consume" | "require";

/** 流程编排面板顶部用的台账全局口径（全局关闭时阶段开关只读）。 */
export interface PipelineLedgerMeta {
  enabled: boolean;
  gate: boolean;
  source_stage: string;
  modes: LedgerMode[];
  labels: Record<LedgerMode, string>;
}

export interface PipelineConfig {
  stages: PipelineStageConfig[];
  disabled: string[];
  custom: string[];
  /** 台账全局口径；旧后端不返回时按「未启用」展示，不阻塞面板 */
  ledger?: PipelineLedgerMeta;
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
  /** 关联的内置角色（执行 agent 人设，管理员在角色管理里维护人格） */
  roles?: string[];
  /** 阶段级人格覆盖（doc 阶段有效）：优先于关联角色的人格 */
  persona_override?: string;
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
  /** 被别的执行占着需求锁、未启动的系统（message 由后端给出，前端不拼装） */
  locked: FanoutLockedSystem[];
  /** 本次参与扇出的系统总数 */
  total: number;
}

/** 扇出时因需求锁被占而未启动的系统。 */
export interface FanoutLockedSystem {
  codebase_id: string | null;
  name: string;
  /** 占用说明（后端 lock_message 唯一实现） */
  message?: string;
  holder?: RequirementLock | null;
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

export interface DocMeta {
  revision_no?: number | null;
  content_hash?: string | null;
  actor?: string | null;
  actor_label?: string | null;
  node?: string | null;
  node_label?: string | null;
  model?: string | null;
  run_id?: string | null;
  at?: string | null;
  requested_by?: string | null;
  /** 节点未绑定执行人时的如实说明（不拿发起人冒充执行人） */
  note?: string | null;
}

export interface RequirementLock {
  requirement_id: string;
  scope_key?: string;
  holder_task_id: string;
  holder_node?: string | null;
  holder_user?: string | null;
  holder_stage?: string | null;
  acquired_at?: string;
  expires_at?: string;
  status: string;
  /** 占用说明：后端 lock_message 生成，前端只显示不拼装（避免出现第二份措辞） */
  message?: string;
}

export interface RequirementLockDetail {
  code?: string;
  message?: string;
  holder?: RequirementLock;
}
