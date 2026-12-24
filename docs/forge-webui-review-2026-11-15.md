# forge webui 视觉 / 交互 / 前端代码 Review

> 日期：2026-11-15 · 范围：`forge/webui`（React 18 + TS + Vite 5 + Tailwind v4，113 个源文件 / 24643 行）
> 方式：UI 设计全栈专家团三阶段串行 review（视觉 → 体验 → 前端工程），只读静态审查 + 6 张界面截图 + 只读解析既有 `dist/` 产物。
> **本次未修改任何源码、未运行构建 / 测试、未写入任何产物文件。** 所有行号基于当前工作区源码。

---

## 0. 一页结论

亮色桌面、鼠标、请求全成功的理想路径下，这套三栏看板是**克制、专业、可用**的；状态表达（色点 + 文字）、SSE 生命周期、乐观更新回滚这几处工程底子明显高于常见内部工具水平。

但设计系统宣言与实现严重脱节，且**只要落到暗色、键盘、失败/超时、窄屏或多代码库，主链路就会断**。三线共记录 48 条问题（视觉 15 / 体验 16 / 工程 17），其中 P0 记录 11 条，去重后是 **8 个独立根因**：

| # | 独立根因 | 后果 | 交叉 ID |
|---|---|---|---|
| 1 | SSE 订阅续看永远 `cursor=0` 重放且正文无去重 | 流式正文 / 思考翻倍 | FE-01 · UX-06 · B-4 |
| 2 | 切需求无请求序号 + 与切系统 effect 重复拉同一批数据、catch 不回滚 | A 需求的 `stages/content` 配 B 需求的 `selectedId`，用户可能在错误内容上点「确认」 | FE-02 · UX-03 |
| 3 | 文档导入后父级重建 `requirement` 对象触发弹窗全量重置 | 撤销入口每次消失、未保存编辑被吞、空需求首次导入不可逆 | FE-03 · UX-04 |
| 4 | 确认门按钮 disabled 不读 `reflection_stale`/`stale`，却有三条警告要求先重跑 | UI 说必须做 A，点下去被 409 拦，系统又提供「填理由放行」的 B | FE-04 · UX-02 |
| 5 | 三个弹窗编辑器在 API 成功前先清空本地 state | 豁免理由 / 裁决正文 / 合并目标等长文本失败即永久丢失 | FE-05 · UX-07 |
| 6 | Modal 无焦点陷阱 + 焦点归还，Input 焦点环只有 20% 不透明度 | 键盘与读屏用户走不通「运行 → 逐项确认 → 确认」主链路 | UX-01 · UX-14 · V-06 |
| 7 | 文档内 Mermaid 模块级单例 + `theme:"default"` + effect deps 仅 `[chart]` | 切暗色后整块图不可读（编排面板图已接通，别一刀切） | V-01 · UX-15 · FE-13 |
| 8 | 兼容桥只映射 4 色系 × 7 档，74 行桥外色阶在暗色保留亮色值 | `bg-amber-50`(暗→#422006) + `text-amber-900`(#78350f) 实测 **1.61:1** | V-02 · FE-12 |

**必须马上修的真 bug**：#1 ~ #6（数据正确性、不可逆数据丢失、主链路不可用）。
**规范 / 可维护性债**（可排期，不阻塞发布）：巨石组件拆分、`api.ts` 按域拆、`any` / 类型断言、`window.confirm` / Loader2 统一、ErrorBoundary 细分、测试类型检查。

---

## 1. 交叉复核裁决（本轮最有价值的部分）

三阶段串行中转后，工程线对前序推断做了逐条验证。**下列证伪项请勿据此排期修不存在的问题**：

| 前序断言 | 裁决 | 依据 |
|---|---|---|
| App.tsx:209-237 切系统无请求序号、旧响应覆盖新响应 | **证伪** | :211 `let cancelled=false`、:236 cleanup、:216/:224/:230/:233 每步均有 `if (cancelled) return`。真正根因是 `useStages.ts:87-126` 的 `loadRequirement` 无序号，且 :107 `setCurrentCodebaseId` 会触发 App effect **再拉一遍**同批数据，两个写者同时 `setStages`/`setContent` |
| `handleRun` 双击无重入保护 | **证伪** | useStageRun.ts:143 调 `followStage`，:229 `followingRef` 同步登记后才 await，同阶段双击被挡住 |
| 轮询 `stop=true` 后仍 `setSystemRuns` | **证伪** | useStageRun.ts:358 `if (stop) return` 在 :361 之前。真正泄漏是 :366-367 cleanup 后仍写 App 级 `stages/content` |
| 截图里顶部流程条折成两行 | **源码已修复** | App.tsx:664-669 注释 + SystemCapsuleBar.tsx:161 `w-full min-w-0 overflow-x-auto`。截图是 2026-11-09 构建，与当前源码有版本差；但三套胶囊规格（:125/:179/:259）与「更多 ▾」无键盘支持仍在 |
| 前端 `deriveRequirementExec` 按最慢系统口径，与后端不一致 | **前端部分证伪，根因在后端** | stageState.ts:186-194 是纯展示函数，只消费 `RequirementSummary` 的 4 个计数；api.ts:754-772 的类型根本没有逐系统 confirmed 明细，前端无法重算。应改后端 summary 的「任一系统确认即确认」聚合语义，前端只需改掉误导性注释 |
| V-14「dark:prose-invert 可能被压过」 | **成立，症状更窄** | built CSS 铁证：`@layer utilities` 范围 8550→57797，`prose-invert` ≈56813 在层内，`.prose-forge` **61257 在层外**；未分层声明胜过全部分层声明 → 反色变量确实失效。但 index.css:310-312 的未分层兜底已保证正文/标题/链接白字，残留只在 blockquote / hr / 表格边框 / 列表 marker / kbd |
| V-01 Mermaid 单例 | **成立，且发现新副作用** | PipelineFlowchart.tsx:17-30 有**第二份独立单例**；mermaid 11 `render()` 内部 `reset()+addDirective()` 改写全局 config（mermaid.core.mjs:1074-1078），多图并存 / StrictMode 双挂载时主题互相覆盖；编排图能接通是靠 stageView.ts:342 的 `%%{init}%%` 单图指令，不是全局 initialize |
| V-02 兼容桥是否真生效 | **成立，桥确实生效，但有两个 v4 坑** | built CSS：`.bg-amber-50{background-color:var(--warn-soft)}`、`.text-red-700{color:var(--bad-text)}`。坑①未映射档位走默认静态 oklch，实测对比度 **1.61:1**（语义 `--warn-text` 为 13.57:1）；坑② v4 按源码扫描按需生成类，且 `/透明度` 变体在 `@supports color-mix()` 独立规则里，补桥须连 `/60` 一起验 |
| 数字口径修正 | — | 色阶 146 行/21 文件 → **144 行/20 文件**；桥外 76 行/18 文件 → **74 行/17 文件**，其中 15 处 slate 是 index.css:78 有意排除的代码块用色，**真正需修约 59 行**。生产 `dark:` 变体 4 → **2 处**（MarkdownView.tsx:175、ReflectionPanel.tsx:281）。`window.confirm` 11 → **14 处 / 9 文件** |

---

## 2. P1 问题（按改动面归并）

| 主题 | 问题 | 关键定位 | 建议 |
|---|---|---|---|
| 焦点环自相矛盾 | 注释批评 `/50` 太淡并把 `--ring` 提到实色 `#2563eb`，基础组件却用 `outline-none focus:ring-2 focus:ring-brand/20`，且 `focus:` 非 `focus-visible:`；base 兜底被 `:not([class*="focus:"])` 排除 | ui.tsx:204/216/290；index.css:12/133-134/249-252 | 改 `focus-visible:ring-2 focus-visible:ring-ring`（100%），或去掉 outline-none 吃 base 的 2px outline |
| 基础组件状态缺口 | Button 无 `loading`、Input 无 disabled/invalid、无通用 EmptyState、Toast 无关闭/退场/暂停、`err` 用 `role="status"` 而非 `role="alert"`；触控目标 24~36px 但注释称「接近 44px」 | ui.tsx:39-57/199-222/512-538；Sidebar.tsx:359/378/391 | 组件层一次性补齐；`err` 改 `assertive`；透明 padding 扩热区到 44px |
| 设计系统注释成愿望清单 | 字重实际 400/500/600/700 四档（`font-bold` ≥60 处）；字号 11 个非阶梯值、10/10.5px ≥18 处；13 行硬编码 hex（SystemCapsuleBar.tsx:71-95 的 8 色头像板 + PipelineFlowchart.tsx 的 `#7c3aed`）；圆角实测五档且 `--radius`/`--shadow-card` 几乎无人消费 | index.css:7-15 宣言；StageCard.tsx:444-491；StageStepper.tsx:66/88；ui.tsx:63/92/139/186/251 | 定字号阶梯 11/12/13/14/16/20 + `--fs-*`；字重收敛 400/500/600；hex 换 CSS 变量；加两条静态检查（白名单外色阶、非阶梯 `text-[x.x px]`） |
| 危险操作确认机制分裂 | 14 处 `window.confirm`（含裸 Markdown `**不会**`）+ 自研 Modal + destructive 按钮 + 完全无确认；「重置需求」先自研 Modal 再原生 confirm 双重确认，「驳回」「裁决/合并」「并行停止全部」却零确认；且 `canReset={!!selectedId}` 与 `resetTargetId` 不匹配，空态点卡片按钮 disabled | useRequirementActions.ts:169-176；ResetRequirementDialog.tsx:43-55；App.tsx:875-881；useStageActions.ts:234-242 | 统一 `ConfirmDialog`（目标名 + 后果 + 不可撤销 + 固定按钮位）；改 `canReset={!!resetTargetId}` |
| 错误反馈不可行动 | 门禁引导、SSE 断流、超时、切系统失败都只存活 3 秒 Toast；App.tsx:234 静默 `catch`；`errDetail` 只认字符串 `detail`，FastAPI dict detail 退化成 `GET /api/... -> 409` | ui.tsx:512-538；useStages.ts:145-150；useStageRun.ts:156/261/287；api.ts:563-571/578-591 | 改常驻 Callout + 「重试 / 去处理」；`errDetail` 支持 dict/array；401 抛 `UnauthorizedError` 并短路 |
| 弹窗与快捷键栈 | ⌘K 挂 window 且不判断是否有 Modal，可叠在任意弹窗上；每个 Modal 各自挂 window Escape，一次 Esc 关掉两层；`RequirementEditDialog` 全局劫持 ⌘F；命令面板 Esc 只绑 input | App.tsx:170-179；ui.tsx:240-245；CommandPalette.tsx:60/86；RequirementEditDialog.tsx:164-174 | 建全局「顶层浮层」上下文，只有栈顶响应 Esc 与全局快捷键 |
| 键盘等价缺失 | 右步骤条 `<li onClick>` 无 role/tabIndex/onKeyDown；侧栏 `role="menu"` 无方向键；拖拽排序无键盘替代；系统条「更多」/用户菜单无 Esc、无 `aria-expanded` | StageStepper.tsx:133-138/190-199；Sidebar.tsx:364-389；AppHeader.tsx:137-187 | 抽统一 `Menu`（roving tabindex + ↑↓ + Esc + 外点关闭）；步骤条改 `<button>`；补「上移/下移」 |
| 响应式零断点 | 主体固定 `w-[300px]` + `w-[212px]` + `flex-1`，1280/1024/768 下主区仅 768/512/256px；真实断点只出现在首页/模板管理/骨架屏；骨架右栏 `w-[280px] hidden lg:block` 与真实 `w-[212px]` 连宽度都不一样 → 加载完双重跳变 | App.tsx:618/639/670-755/830-843；AppSkeleton.tsx:71/104；Sidebar.tsx:172；StageStepper.tsx:55 | 定 1280/1024/768 三档，≤1024 右栏改抽屉、≤768 单栏；骨架与真实布局对齐 |
| 首屏性能 | `dist/index.html:7-14` 全量 modulepreload **4,885,974 B raw ≈ 1.30 MB gzip**；mermaid 3.20 MB/859 KB gzip + vendor-doc 420 KB/125 KB gzip 静态 import 零懒加载；`chunkSizeWarningLimit:3500` 把告警阈值调高掩盖了 3.2MB 单块；vite.config.ts:28-30 注释称 index ~200kB，实际 370kB | dist/assets 实测；vite.config.ts:31；Mermaid.tsx:2、docConvert.ts:4-6、MarkdownView.tsx:8 | `React.lazy` / 动态 `import()` 把图表与文档转换移出首屏；阈值恢复到 600；目标首屏 gzip ≤ 400 KB |
| 流式渲染性能 | `MarkdownView` 每次渲染新建 `remarkPlugins`/`mdComponents`，react-markdown v9 的 effect deps 含 `remarkPlugins` → SSE 每个 chunk 触发整篇 Markdown O(chunks × doc) 重解析；`segmentPending` 无 memo；全库 `React.memo`/`lazy` 为 0 | MarkdownView.tsx:46-131/143/228-238；node_modules/react-markdown/lib/index.js:202-220 | 模块级常量 + `useMemo([content])` + `React.memo`；定时器 ref + cleanup |
| 每 chunk 多发一次请求 | `gateGuide` 未 useCallback → `buildRunHandlers` → `followStage` 身份每渲染变化 → App 探测 effect 每 chunk 重跑 `api.getStageRunStatus` | useStages.ts:145；useStageRun.ts:200/271；App.tsx:545-567 | `gateGuide` 改 useCallback；effect 用 ref 存最新函数 + 2.5s 节流 |
| 浏览器兼容 / 版本漂移 | `pdfjs-dist` 依赖 `Promise.withResolvers`，全项目零 polyfill → Safari <17.4 / Chrome <119 上传 PDF 直接抛错；package.json 声明 `^4.4.168`，lock 实际装 **4.10.38**，无 browserslist | docConvert.ts:5/85；node_modules/pdfjs-dist/build/pdf.mjs 10+ 处 `withResolvers()` | main.tsx 加 6 行 polyfill 或改引 legacy build；锁精确版本 + 声明 browserslist + 冒烟用例 |
| 表单可访问名 / 密度 | `<label>` 无 `htmlFor`、错误块无 `role="alert"`、纯图标按钮只有 `title`；卡片底部 7~9 按钮 + 4 下拉挤两行，绿色确认 + 两条黄条内绿色 CTA 形成三强焦点；04-ledger 弹窗无 footer、正文被底边截断；阅读器在 Modal 滚动里再套 `max-h-[70vh] overflow-y-auto` 双层滚动 | CreateRequirementDialog.tsx:149-197；ReflectionExemptionDialog.tsx:91-98；StageCard.tsx:949-1091；InteractionLedgerDialog.tsx:34-58；FullscreenReaderDialog.tsx:50 | 补 `id`/`htmlFor`/`aria-label`；主按钮固定左起、二级收「更多」；长弹窗强制 footer；去掉内层滚动 |
| 命名与可发现性 | 同一实体「系统：」/「当前系统」/「关联代码库」三套名字；系统条「管理」入口已移除，代码库维护只能绕侧栏或 ⌘K；「用户管理」只在头像下拉且 ⌘K 命令集没有；「专注模式」纯图标 | SystemCapsuleBar.tsx:22-24/119/175-188/287-288；App.tsx:431-535/470/745-754；AppHeader.tsx:137-187 | 统一术语「系统（代码库）」；保留管理直达；⌘K 补齐用户管理 / 台账 / 重置需求 |

---

## 3. P2 / 规范债（择要）

- **状态色唯一破口**：stageView.ts:263 浅色 pending 描边 `#cbd5e1`，`--pending-line` 是 `#64748b`（暗色 15 个值全部对齐，浅色 14/15）——统一并补一条逐值断言测试。
- **兼容桥色阶塌陷**：7 档压成 4 个值，暗色 `--ok`(#22c55e) 比 `--ok-text`(#dcfce7) 深，深浅语义反转（index.css:79-106）。
- **文字降权退化**：`--fg-2`(#5f6368) 与 `--fg-3`(#6b7280) ΔL≈0.02 肉眼难分；`--muted-foreground` 与 `--fg-3` 明暗两套完全同值；ui.tsx:466-467 在 soft 底色上 11px fg-3 实测约 4.0:1。
- **动效分叉**：stageState.ts:96 与 StageStepper.tsx:12 各一份 `shadow-[0_0_0_3px_rgba(59,130,246,0.18)]`，与 breathe 的 `var(--info-line)` 冲突；`prefers-reduced-motion` 把动画压到 .01ms 后，这份固定浅蓝环才真正显示，暗色下与语义色不一致。
- **筛选口径**：侧栏第 5 个「待处理」在隐藏滚动条的横向容器里被裁掉；筛选五分法与卡片徽标四分法（「异常」）不对齐；台账表 sticky 操作列横向滚动时遮挡契约要点。
- **架构**：App.tsx 1036 行编排 8 个 hook、向 StageCard 透传约 35 个 props；`selectedId`/`viewingStage`/`currentCodebaseId`/`stages`/`content` 五套真相源跨 4 个 hook 互写；api.ts 1699 行约 70 方法横跨 8 域；InteractionLedgerPanel.tsx:312 / :685 长列表无窗口化；全库 24 个 catch 体为空或仅注释。
- **测试工程化**：tsconfig.json:24 排除所有 `*.test.*`，vitest 走 esbuild → 测试代码从不类型检查；vitest.config.ts:17 `css:false` → 暗色 / prose / 对比度零测试可能。
- **ErrorBoundary**：仅根级一处，只捕渲染异常；按钮色用 `--primary` 而非全站 `--brand`，暗色下翻转，且只给「重新加载页面」一条路。

---

## 4. 模块级文件 / 组件拆解（按改动面定位）

| 改动面 | 涉及文件 | 关联问题 |
|---|---|---|
| **基础组件层** | `components/ui.tsx`（Button / Input / Textarea / Modal / Toast / StatusBadge / Spinner） | 焦点环、focus trap、loading、disabled、EmptyState、Toast 退场、触控热区、危险操作确认 |
| **主题层** | `src/index.css`（:root/.dark / @theme inline / 兼容桥 / .prose-forge / keyframes）、`lib/stageView.ts`（STYLE_LIGHT/DARK、%%{init}%%）、`hooks/useIsDark.ts` | 暗色不可读、色阶迁移、prose 分层、pending 描边、breathe、字号/字重阶梯 |
| **文档渲染层** | `components/MarkdownView.tsx`、`components/Mermaid.tsx`、`components/PipelineFlowchart.tsx`、`lib/docConvert.ts` | Mermaid 单例与主题、remarkPlugins 常量化、懒加载、pdfjs polyfill、代码块三套 slate |
| **状态与数据层（P0 主战场）** | `App.tsx`、`hooks/useStages.ts`、`hooks/useStageRun.ts`、`hooks/useStageActions.ts`、`hooks/useRequirementActions.ts`、`lib/sse.ts`、`lib/api.ts`、`lib/requestTimeout.ts` | 竞态与回滚、SSE cursor/去重、重入锁、errDetail、401、前后端进度口径 |
| **阶段主区** | `components/StageCard.tsx`（1177 行） | `deriveConfirmBlockers`、操作条密度、三条警告合并、编辑器先清后提交 |
| **需求编辑** | `components/RequirementEditDialog.tsx`、`CreateRequirementDialog.tsx`、`RequirementDocUploader.tsx` | `[requirement?.id]` / key 化、空串可撤销、importInfo 生命周期、⌘F 劫持、表单可访问名 |
| **侧栏 / 步骤条 / 台账** | `components/Sidebar.tsx`、`StageStepper.tsx`、`SystemCapsuleBar.tsx`、`InteractionLedgerPanel.tsx`、`dialogs/InteractionLedgerDialog.tsx` | 键盘等价、命名统一、筛选口径、桥外色阶重灾区（台账 33 行、ReflectionPanel 21 行）、弹窗 footer |
| **构建与配置层** | `vite.config.ts`、`package.json`、`tsconfig.json`、`vitest.config.ts`、`src/main.tsx` | modulepreload、chunkSizeWarningLimit、browserslist / polyfill、测试类型检查、mermaid.initialize 收敛点 |

---

## 5. 行动清单（建议按 5 个 PR 收口，跨三线去重）

| 优先级 | PR | 具体动作 | 验收要点 |
|---|---|---|---|
| **P0 · 1** | SSE 续看去重 | 上层按 `followKey` 缓存 `connectStageRun` 返回的最终 cursor 并透传（或 SSE 事件带 `seq`，`onChunk`/`onThought` 按 seq 幂等） | 补 409 / 切系统续看 / 断线重连三条回归用例，各断言正文长度；现有 `sse.test.ts` 409 用例只断言「不报错/cursor=0」，`useStageRun.test.ts` 的「翻倍」用例测的是另一条路径，均未覆盖真实缺陷 |
| **P0 · 2** | 切需求 / 切系统收拢为单一加载链路 | `loadRequirement` 加 `reqSeqRef` + AbortController，每个 await 后校验 seq；去掉与 App effect 的重复请求；catch 回滚 `selectedId`/`viewingStage` 并清空 `stages`/`content`/`reviewScope`；:234 改分域上报 | **必须同步修改 `useStages.test.ts` 那条断言「先切 selectedId 再加载」——它把缺陷固化成了期望** |
| **P0 · 3** | 需求编辑弹窗 + 所有「先清后提交」编辑器 | effect deps 改 `[requirement?.id]` 或 `<Form key={requirement.id} />`；`prevContent` 判空改 `prevContent !== ""`；`importInfo` 提到父级/ref；`useStageActions.ts:210`、`InteractionLedgerPanel.tsx:607-614/:660` 改 `await` 成功后才清 state，失败把错误显示在编辑器内 | 空需求首次导入可撤销；导入后其它未提交字段不丢；裁决/豁免失败后长文本仍在 |
| **P0 · 4** | 暗色一致性一次收口 | ① 删两处 Mermaid 模块级单例，`Mermaid.tsx` 用 `useIsDark()` 在 chart 前注入 `%%{init:{"theme":...}}%%`（照抄 stageView.ts:342）并把 dark 加入 deps，`mermaid.initialize` 收敛 main.tsx 一处且不再设 theme；② `index.css:305-317` 整段移入 `@layer components`；③ 桥外约 59 行迁移到 `bg-warn-soft`/`text-warn-text`/`border-bad-line` 等语义类（若补桥须穷举色系×档位并连 `/60` 变体验）；④ 删两份固定蓝环并入 breathe 0%/100% 帧 | 切 `.dark` 后逐页截图：文档内 mermaid 图、台账 amber 提示块、prose 正文/代码块/表格边框；加暗色对比度回归脚本（注意 vitest `css:false`，需另想办法） |
| **P1 · 5** | 主链路可用性 + 性能收尾 | `Modal` focus trap + 焦点归还 + backdrop inert；`Input` 改 `focus-visible:ring-ring`；表单补可访问名；统一 `ConfirmDialog` 替换 14 处 `window.confirm`；`StageCard` 补 `deriveConfirmBlockers` 派生（注意 `reflection_stalled` 后端无对应 409，应给「重新反思 / 带责豁免」双显式路径，不能一律禁用）；Mermaid/docConvert 动态 import；`remarkPlugins`/`mdComponents` 常量化；`gateGuide` useCallback；恢复 chunkSizeWarningLimit；补 `Promise.withResolvers` polyfill | 键盘独立走通「运行 → 逐项确认 → 确认」；首屏 gzip ≤ 400 KB；流式期间不再每 chunk 重解析整篇文档 / 多发 status 请求 |

> **不要混进这批改动**：巨石拆分、`api.ts` 按域拆、`any`/类型断言清理、ErrorBoundary 细分、测试类型检查——均为可维护性债，独立排期。

---

## 6. 明确做得好的地方（保留，勿在重构中破坏）

1. **状态表达唯一事实源 + 双通道**：`stageState.ts:107-173` 把 8 态按固定优先级收敛，侧栏 / 卡片 / 步骤条 / 顶栏共用；`ui.tsx:128-160` StatusBadge 恒为「色点 + 文字」，StatusDot 带 `role="img"` + `aria-label` + `title`（WCAG 1.4.1）。
2. **待确认项乐观更新**：`useStageActions.ts:265-367` 先迁 UI 再发请求，失败按**本阶段快照**回滚（不冲掉其它阶段并发编辑），并再做一次权威同步纠正「后端已落库但响应丢失」。
3. **SSE 生命周期治理**：`followingRef`/`connectionsRef` 区分启动 POST 与订阅续看互斥键、切需求/卸载 `abortAllConnections`、`clientId` 让服务端替换旧订阅、`MAX_STALE_RECONNECTS` 有界退避、`forgeTimeoutMs:0` 豁免 60s 超时（`useStageRun.ts:82-113/205-271`、`sse.ts:238-293`、`requestTimeout.ts:32-68`）。
4. **`push` 引用稳定的地基链条**：`ui.tsx:515-519`、`useProviders.ts:49`、`useRequirements.ts:42` 均 `useCallback([])`，让 App 初始化 effect 不无限重建；全库 30 处 useCallback / 24 处 useMemo 说明稳定性被有意识维护，漏网的只有 `gateGuide` 一处。
5. **pdfjs worker 接线与按需加载**：`docConvert.ts:6-8` 的 `?url` + `GlobalWorkerOptions.workerSrc` 正确，1.38 MB worker **不在** modulepreload 列表，只在首次上传 PDF 时加载；`vite.config.ts:36-72` 的 manualChunks 域划分缓存粒度合理（可惜被全量 modulepreload 抵消）。
6. **编排面板暗色范式**：`stageView.ts:320-343` 的 `%%{init}%%` 单图主题注入是全项目唯一绕开 mermaid 全局 config 的正确做法，配 `:378/:406` 两套调色板与 `useIsDark.ts:15-21` 的 MutationObserver；修文档图应照抄它。
7. **动效与无障碍的系统性思考**：`index.css:240-253` 特意把全局 `:focus-visible` 放进 `@layer base` 并为裸输入补精确兜底；`:269-277` reduced-motion 覆盖 4 项；5 个关键帧零死代码，`AppSkeleton.tsx:51` 的 `.18s .12s both` 延迟取舍很克制。
8. **空态与防丢失守卫**：`Sidebar.tsx:231-257` 区分「无需求」与「被筛选清空」；`useStages.ts:88-94` 未保存编辑守卫排在所有状态写入之前；`CreateRequirementDialog.tsx:80-103` 原子创建失败保留弹窗内容可重试；`PipelineCustomizeDialog.tsx:558-593` 给拖拽连线配了键盘等价面板。

---

## 7. 证据边界

- 截图为 **2026-11-09 构建**，与当前源码有版本差；已在第 1 节列出经源码复核的修正项，构建阶段专属态无法从截图核对，相关结论均改由源码给出。
- 三线均为只读审查：未改任何文件、未跑 `tsc -b` / `npm run build` / `vitest run`（其中 `mermaid-render` / `MarkdownView.pending` 全量用例按项目惯例不跑），未做实机浏览器验证。V-14 与 V-02 的 CSS 结论来自只读解析既有 `dist/assets/*.css`，**建议改动前先实机复核一次**。
- 所有行号基于当前工作区源码；`dist/` 数据为既有产物实测值，非本次构建。
