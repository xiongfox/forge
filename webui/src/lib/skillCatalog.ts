/**
 * 技能功能说明 · 给人看的一句话摘要
 *
 * 事实源：config/skills/<name>/SKILL.md 的 frontmatter description。那段英文是写给
 * 执行器判断「什么时候触发该技能」的，动辄数百字符，直接铺在候选列表里反而读不懂；
 * 这里按每个 SKILL.md 归纳成一句中文，供 SkillPicker 在候选项 / 已选项上展示。
 *
 * 边界（刻意不假装成运行时数据源）：
 * - **运行时候选清单以后端为准**：forge/api/overrides.py 的 `_valid_skill_names()` 会扫描
 *   config/skills，过滤无 SKILL.md / 无 name / hidden 的目录；本表只提供说明文字，
 *   不参与有效性判定，也不扩充需求级（有校验）的候选清单。标了 hidden 的技能仍保留摘要
 *   （历史需求可能引用过，需要看得懂），但 `SKILL_NAMES` 会同步排除，避免前端给出后端不认的候选。
 * - 模板层接口只做内容 diff、没有全量技能清单，因此那里把本表的目录名并入候选建议，
 *   并在 UI 如实写明「模板层不校验技能名」。
 * - 部署环境新增 / 改名的技能不会有摘要，UI 会显示「暂无内置说明」并仍允许按目录名使用。
 *
 * 维护约定：新增技能目录时顺手补一条；摘要写「它能帮你做什么」，不写触发条件。
 */

export type SkillGroup = "调研" | "规划" | "实现" | "评审" | "工具" | "环境";

export interface SkillInfo {
  /** 一句话功能说明（中文，≤ 30 字为宜） */
  summary: string;
  /** 按用途归类，供候选列表标注与中文检索 */
  group: SkillGroup;
  /** 与 SKILL.md frontmatter 的 hidden 对齐：后端不把它算作有效候选 */
  hidden?: boolean;
}

export const SKILL_CATALOG: Record<string, SkillInfo> = {
  // ---- 调研：动手前建立上下文 ----
  "prime-codebase": { summary: "通读结构、文档与关键文件，建立代码库整体理解", group: "调研" },
  "prime-backend": { summary: "只读后端：API 路由、服务、数据模型与存储层", group: "调研" },
  "prime-frontend": { summary: "只读前端：组件、路由、状态管理与样式体系", group: "调研" },
  "piv-investigate-issue": { summary: "并行探查 GitHub issue，5 Whys 定位根因并产出可评审 RCA", group: "调研" },

  // ---- 规划：把意图拆成可执行的方案 ----
  "plan-architecture": { summary: "交互式探讨实现路径，定架构、技术栈与高层方案", group: "规划" },
  "plan-create-prd": { summary: "问题优先的 PRD 生成：先挖问题与可证伪假设，再成文", group: "规划" },
  "plan-create-stories": { summary: "把 PRD 拆成工程师可直接开工的 Jira / GitHub 工单", group: "规划" },
  "piv-plan-implementation": { summary: "深挖代码库 + 澄清访谈 + 外部调研，产出分步实现计划", group: "规划" },
  "piv-slice-epic": { summary: "把 epic 拆成 PIV 粒度工单，建依赖图并同步到追踪系统", group: "规划" },

  // ---- 实现：按计划落地与提交 ----
  "piv-implement": { summary: "按实现计划逐任务落地，每一步都跑验证", group: "实现" },
  "piv-implement-issue": { summary: "依据 RCA 修复 issue：校验计划、建分支、补回归测试", group: "实现" },
  "piv-fix-review-findings": { summary: "分诊评审意见，逐条修复并补测试，其余记录延期", group: "实现" },
  "piv-commit": { summary: "把未提交改动整理成一条原子化、带规范前缀的 commit", group: "实现" },
  "piv-create-pr": { summary: "推送功能分支并创建待评审的 Pull Request", group: "实现" },
  "piv-run-full-loop": { summary: "串联准备→规划→实现→提交，自主跑完一个完整特性", group: "实现" },

  // ---- 评审：验证、复盘与纠偏 ----
  "piv-review-changes": { summary: "技术评审最近改动：缺陷、安全与规范，输出报告", group: "评审" },
  "piv-review-pr": { summary: "完整 PR 评审：跑项目验证、独立复审 diff、分类问题", group: "评审" },
  "piv-validate": { summary: "跑全栈验证（测试 / 类型 / lint）并汇总健康度", group: "评审" },
  "rules-check-drift": { summary: "检查 CLAUDE.md / AGENTS.md 是否还与代码库一致", group: "评审" },
  "system-evolution-review": { summary: "元级复盘实现与计划的偏离，给 AI 层改进建议", group: "评审" },
  "system-execution-report": { summary: "特性完成后生成结构化实现报告：做了什么、偏离、难点", group: "评审" },
  "ablate-ai-layer": { summary: "用对照实验检验仓库里的 AI 规则是否还值得保留", group: "评审" },
  "opportunity-scan": { summary: "复盘一次协作记录，找出最该沉淀为规则 / 技能的点", group: "评审" },
  "second-brain-audit": { summary: "审计笔记 / 记忆里已过时的「事实」，并修掉最严重一条", group: "评审" },
  "second-brain-fix": { summary: "按批次处理审计发现，纠正过时事实并迁移记录结构", group: "评审" },

  // ---- 工具：检索、自动化、工程搭建 ----
  "ast-grep": { summary: "用 AST 结构化规则检索与分析代码，编写结构搜索规则", group: "工具" },
  // hidden: true 的目录后端 `_valid_skill_names()` 会排除；保留摘要只为读懂历史引用
  "agent-browser": { summary: "让 agent 操作浏览器：导航、填表、点击、抓取页面", group: "工具", hidden: true },
  "drive-screen": { summary: "直接控制桌面：窗口、输入、点击、滚动与截图", group: "工具" },
  "hooks-create": { summary: "用自然语言描述诉求，生成可用的 Claude Code hook", group: "工具" },
  "skills-create": { summary: "按规范新建技能，或把臃肿技能拆成 SKILL.md + references/", group: "工具" },
  "rules-create-global": { summary: "为项目建立精简规范的根 CLAUDE.md 与 .claude/ 起步结构", group: "工具" },
  "worktree-create": { summary: "为并行开发创建多个 git worktree：独立分支、装依赖、健康检查", group: "工具" },
  "worktree-merge": { summary: "经安全集成分支合并多个 worktree 分支，每步验证", group: "工具" },
  "build-dark-factory": { summary: "按 PRD 搭一套「issue 进、验证过的代码出」的无人值守流程", group: "工具" },
  "build-signal-engine": { summary: "从零搭建个人信息雷达，每日聚合 changelog / 社区等信号源", group: "工具" },

  // ---- 环境 ----
  "setup-ai-tutor": { summary: "本地拉起 AI Tutor：环境变量、依赖、数据库迁移与开发服务", group: "环境" },
};

/** 内置目录名（排序后，已排除 hidden）。模板层没有后端全量清单时用它作为候选建议。 */
export const SKILL_NAMES: string[] = Object.keys(SKILL_CATALOG)
  .filter((name) => !SKILL_CATALOG[name].hidden)
  .sort();

/** 查不到时返回 null：调用方据此显示「暂无内置说明」，不编造功能。 */
export function describeSkill(name: string): SkillInfo | null {
  return SKILL_CATALOG[name] ?? null;
}

/** 候选是否命中查询：目录名 / 中文功能说明 / 分类都可作为检索词。 */
export function skillMatches(name: string, query: string): boolean {
  if (!query) return true;
  const q = query.toLowerCase();
  const info = SKILL_CATALOG[name];
  return name.toLowerCase().includes(q)
    || (info?.summary.toLowerCase().includes(q) ?? false)
    || (info?.group.includes(query) ?? false);
}

/** 只有形如「目录名」的输入才允许自由添加，避免把中文功能词当成技能名提交。 */
export const SKILL_NAME_RE = /^[a-z0-9][a-z0-9._-]*$/i;
