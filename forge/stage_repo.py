"""forge · 仓库扫描纯函数（research 可行性判定专用）。

以 Mixin 形式提供，由 StageOrchestrator 多重继承组合。全部为静态方法，仅依赖模块级常量
（_IGNORE_DIRS / _SOURCE_EXTS / _ORCH_KEYWORDS）与标准库，不触碰共享实例属性。
"""

import os
import re
from pathlib import Path
from typing import List, Optional, Tuple

from .stage_constants import _IGNORE_DIRS, _SOURCE_EXTS, _ORCH_KEYWORDS
from .ledger.outline import compact, file_outline, wants_methods

# ============ 代码库注入预算（窗口感知）============
# 事故背景（2026-11-15）：本模块曾把 source_chars=40000 的源码 + 300 条文件路径 + README
# 摘要硬编码注入，与模型窗口**没有任何联动**。research 阶段渲染后提示词实测 129,087 字符
# （自研路径预检口径 ≈44,339 tokens），远超本地 qwen3:14b 的 32768 窗口 → Ollama 静默截断，
# 任务描述（位于消息末尾）整段丢失 → 模型只看到 tools/system，于是反问用户「你想让我做什么」，
# 该反问又被当作 result 正文落库成草稿。注入量必须随 provider.context_limit 缩放。
#
# 预算口径：
#   avail_tokens = context_limit - 输出预留 - 执行器固有开销
#   仓库段落字符 ≈ (avail_tokens - FIXED_PROMPT_TOKENS) * REPO_CONTEXT_SHARE * CHARS_PER_TOKEN
#
# FIXED_PROMPT_TOKENS 是「非仓库」固定注入（阶段模板 + 技能 + 需求 + 台账 + 输出规范）的
# 实测 token 量。由 2026-11-15 那次真实渲染反推：总 129,087 字符 ≈ 44,339 tokens，其中
# 仓库素材 ≈105,000 字符（几乎全 ASCII，0.25 token/字符 ≈ 26,300 tokens），
# 其余 23,960 字符（模板 8,969 + 技能 12,272 + 需求/台账/规范等）≈ 18,000 tokens
# —— 中文模板与技能文档几乎 1 token/字，比按字符数估算密得多，不要低估这一项。
FIXED_PROMPT_TOKENS = 18_000


def _evidence_rank(rel: str) -> int:
    """可引用清单的排序权重（越小越先占预算）。

    为什么按命名分档而不是按内容排序：预算只够覆盖几十个文件，必须保证**会被写进
    交互表「证据」的那些文件**先占位。实测反例：按命名一刀切时，`jy-ass-common` 下
    几十个内部 Facade + DTO 把预算吃光，真正跨系统调用的 `IAssTaskRpcService.java`
    （在 `jy-ass-client` 模块）连行号都排不进去。

    分档依据是「跨系统契约相关度」：
      0 跨系统调用点 / MQ：rpc、feign、client、producer、consumer、listener
      1 REST 提供方：controller
      2 常量 / 枚举（topic、状态码这类会被直接引用）
      3 传输对象：dto / req / resp / message / event / vo / bo
      4 同系统内部 Facade（内部调用，通常不进交互表）
      5 Service 实现
      6 其它
    """
    low = (rel or "").lower()
    name = low.rsplit("/", 1)[-1]
    # 框架自带的监听器 / 客户端不是业务契约，别占 0 档
    if any(k in name for k in ("log4j", "contextlistener", "servlet", "spring")):
        return 6
    # 传输对象先判：`AfterSaleCloudRpcDto` 名字里带 rpc，但它是 DTO 不是调用点——
    # 先判 rpc 会让几十个 `*RpcDto` 把 0 档占满，真正的 `IAssTaskRpcService` 反而进不来。
    if any(k in name for k in ("dto", "req", "resp", "request", "response",
                               "message", "event", "vo", "bo", "param", "query")):
        return 3
    if any(k in name for k in ("rpc", "feign", "client", "producer", "consumer", "listener")):
        return 0
    if "controller" in name:
        return 1
    if "constant" in low or "/enum" in low or name.endswith(("constants.java", "enum.java")):
        return 2
    if "facade" in name:
        return 4
    if "service" in name:
        return 5
    return 6
# 仓库段落占「扣除固定注入后剩余预算」的比例：留 45% 余量吸收估算误差与阶段差异
# （code_changes、上游文档等注入量随阶段变化），宁可少注入也不要再撞窗口。
REPO_CONTEXT_SHARE = 0.55
# 仓库素材以路径 / 代码为主（ASCII 密集），但含中文注释，取 3.5 字符/token 折中。
CHARS_PER_TOKEN = 3.5
# 下限：极端小窗口（如执行器 + 32k）下也要保留一点目录结构，让预检之外仍有素材；
# 上限：云模型窗口再大也无需注入更多——收益递减，且纯浪费 token 与费用。
REPO_CONTEXT_MIN_CHARS = 4_000
REPO_CONTEXT_MAX_CHARS = 60_000

# 类型 / 方法声明行（Java 风格）：用于「命中行摘录」时补齐能力清单。
# 方法签名几乎不含中文业务词，只按关键词匹配会整片漏掉（→ 模型误判「方法未实现」）。
_SIG_RE = re.compile(
    r"^\s*(?:public|protected|private)\s+[\w<>\[\],\.\s]+?\s+\w+\s*\("
    r"|^\s*(?:public|protected|private)?\s*(?:abstract\s+|final\s+)*"
    r"(?:class|interface|enum)\s+\w+"
)


class StageRepoMixin:
    """仓库目录扫描、特征包定向收集、源码片段抽取。"""

    @staticmethod
    def _repo_context_budget(context_limit=None, output_tokens: int = 0,
                             fixed_overhead_tokens: int = 0) -> Optional[int]:
        """按模型窗口反算「仓库现状」段落的字符预算。

        返回 None 表示**不限制**——未配置 context_limit 的供应商（云厂商窗口足够大）
        沿用历史默认注入量，避免无谓缩小上下文而降低调研质量。

        output_tokens：该路径的生成上限（自研路径 = max_tokens，执行器 = max_output_tokens）。
        fixed_overhead_tokens：执行器（Claude Code CLI）的固有开销（tools schema 等）；
        自研路径为 0。
        """
        try:
            ctx = int(context_limit or 0)
        except (TypeError, ValueError):
            return None
        if ctx <= 0:
            return None
        avail = ctx - int(output_tokens or 0) - int(fixed_overhead_tokens or 0)
        # 窗口已被输出预留 + 固有开销吃光：给下限让上层预算预检去报错说明，
        # 而不是在这里静默注入 0 字符（那会让模型完全失去代码事实依据）。
        if avail <= FIXED_PROMPT_TOKENS:
            return REPO_CONTEXT_MIN_CHARS
        chars = int((avail - FIXED_PROMPT_TOKENS) * REPO_CONTEXT_SHARE * CHARS_PER_TOKEN)
        return max(REPO_CONTEXT_MIN_CHARS, min(chars, REPO_CONTEXT_MAX_CHARS))

    @staticmethod
    def _requirement_tokens(text: str) -> List[str]:
        """从需求文本抽取用于源码相关性匹配的词素：英文标识符（>=3 字母）+ 中文二元组。"""
        if not text:
            return []
        toks: set = set()
        for m in re.findall(r"[A-Za-z_][A-Za-z0-9_]{2,}", text):
            toks.add(m.lower())
        for seg in re.findall(r"[一-鿿]+", text):
            # 中文按二元组匹配（弱但够用），跳过单字
            for i in range(len(seg) - 1):
                toks.add(seg[i:i + 2])
        return list(toks)

    @staticmethod
    def _class_role(name: str) -> str:
        """根据类名推断其在业务流程中的角色（用于「已存在实现」摘要，强调编排/调度入口）。"""
        n = name.lower()
        if re.search(r"(pulljob|job|scheduler|scheduledtask|task)$", n) or "scheduler" in n:
            return "调度任务（定时入口）"
        if "token" in n and ("manager" in n or n.endswith("token")):
            return "Token 刷新（@Scheduled）"
        if ("sync" in n and ("service" in n or n.endswith("sync"))) or n.endswith("syncservice"):
            return "编排服务（拉取→分类→转换→落库）"
        if "converter" in n:
            return "数据转换器"
        if "client" in n:
            return "外部接口客户端"
        if "sign" in n or "util" in n or "tool" in n:
            return "签名 / 工具类"
        if "config" in n:
            return "配置类"
        if "notice" in n or "handler" in n:
            return "通知 / 回调处理服务"
        if "service" in n or "manager" in n:
            return "业务服务"
        return ""

    @staticmethod
    def _walk_feature(path: Path, tokens, limit: int = 300,
                      sources_limit: int = 4000) -> Tuple[List[str], List[tuple], List[str]]:
        """遍历仓库，返回 (feature_files, feature_classes, all_sources)。

        - feature_files：路径命中特征词（如 yeshang/jpy）的文件，用于特征包清单。
        - feature_classes：其中的「编排关键类」，用于「已存在实现」摘要（防模型把已实现
          代码判成待新建或臆造别名）。
        - all_sources：**全仓源码相对路径**（不读内容，只收路径）。

        ``all_sources`` 是 2026-11-15 补充的关键返回项：源码候选集此前只从**截断后的
        目录树**（前 max_tree 条）取，小窗口下 max_tree 降到 40，`PaymentType.java`
        这类不在前 40 条路径里、又不含特征词的**关键定义文件永远进不了候选集** ——
        模型看不到枚举定义，于是臆造出 `MEISHANG_CARD(20)` 这种真实代码里早已存在的
        重复枚举（实际是 `YESHANG_CARD(56)`）。源码候选必须与目录树解耦。

        注意：``limit`` **只限 feature_files 条数**，不中断遍历——早期实现到 limit 就
        break，导致关键类收集不全、all_sources 严重缺失。
        """
        feature_files: List[str] = []
        feature_classes: List[tuple] = []
        all_sources: List[str] = []
        limit = max(1, int(limit or 300))
        sources_limit = max(1, int(sources_limit or 4000))
        classes_limit = 80
        seen = set()
        try:
            for root, dirs, files in os.walk(path):
                dirs[:] = sorted(
                    d for d in dirs if d not in _IGNORE_DIRS and not d.startswith(".")
                )
                for f in sorted(files):
                    if f.startswith("."):
                        continue
                    rel = os.path.relpath(os.path.join(root, f), path)
                    ext = Path(rel).suffix.lower()
                    if ext in _SOURCE_EXTS and len(all_sources) < sources_limit:
                        all_sources.append(rel)
                    if not tokens or rel in seen:
                        continue
                    rl = rel.lower()
                    if not any(tok and tok in rl for tok in tokens):
                        continue
                    seen.add(rel)
                    if len(feature_files) < limit:
                        feature_files.append(rel)
                    # 关键类不受 limit 约束：它决定「已实现」判定的正确性，
                    # 漏一个就可能让模型把已存在的类当成待新建。
                    role = StageRepoMixin._class_role(Path(rel).stem)
                    if role and len(feature_classes) < classes_limit:
                        feature_classes.append((rel, role, ext))
        except Exception:
            pass
        return feature_files, feature_classes, all_sources

    @staticmethod
    def _keyword_excerpt(fp: Path, tokens, max_chars: int,
                        max_file_bytes: int = 300_000) -> str:
        """读取全文，只保留命中需求关键词的行，返回摘录。

        为什么需要它：按「文件头部 N 字符」截取对 Java 大文件是致命的——
        ``PaymentType.java`` 的枚举常量在文件中部（第 200+ 行），只读头部永远看不到
        ``YESHANG_CARD(56,"冶商购物卡")`` 这一行，模型于是臆造出 ``MEISHANG_CARD(20)``
        这种真实代码里并不存在、且会与现有定义冲突的值。

        超预算时**分段抽样**而不是截断前 N 字符：简单截断只会覆盖文件开头，
        ``YeshangCardPayService.java`` 的 ``synRefund``（第 597 行）就被切掉，
        模型于是报告「退款逻辑缺失（方法未实现）」，而实际两个退款方法都在。
        """
        toks = [t.lower() for t in (tokens or []) if t]
        if not toks:
            return ""
        try:
            text = fp.read_text(encoding="utf-8", errors="replace")[:max_file_bytes]
        except Exception:
            return ""
        lines = text.splitlines()

        # 行号随摘录一起输出（L<真实行号>: <源码>）：模型必须写「证据：<相对路径>:<行号>」，
        # 只能用它在上下文里**亲眼看到的行号**——摘录若只有裸代码、不带行号，模型只能猜，
        # 猜出来的行号必然臆造。跳行处仍用「…」占位（不占行号）。
        def _emit(i: int) -> str:
            return f"L{i + 1}: {lines[i]}"

        def _finish(out: List[str]) -> str:
            """行号让每行变长，超预算时删中间整行（保首尾：类声明 / 收尾方法常在两端）。"""
            joined = "\n".join(out)
            if len(joined) <= max_chars:
                return joined
            keep = list(out)
            while len("\n".join(keep)) > max_chars and len(keep) > 2:
                del keep[len(keep) // 2]
            return "\n".join(keep)[:max_chars]

        core: List[int] = []
        for i, line in enumerate(lines):
            low = line.lower()
            if any(t in low for t in toks):
                core.append(i)
            elif _SIG_RE.match(line):
                # 类型 / 方法声明行也是「代码事实」：`public OrderRefundResult synRefund(...)`
                # 这行不含任何中文关键词，单靠关键词匹配永远选不到，模型于是报告
                # 「退款逻辑缺失（方法未实现）」——而方法就在第 597 行。签名行信息密度最高，
                # 它直接给出「这个类有哪些能力」。
                core.append(i)
        if not core:
            return ""
        core_text = "\n".join(lines[i] for i in core)
        if len(core_text) <= max_chars:
            # 预算够：带上 ±2 行上下文，读起来更像代码
            keep = set()
            for i in core:
                for j in range(max(0, i - 2), min(len(lines), i + 3)):
                    keep.add(j)
            out: List[str] = []
            prev = -2
            for i in sorted(keep):
                if i != prev + 1:
                    out.append("…")
                out.append(_emit(i))
                prev = i
            return _finish(out)
        # 预算不够：对命中行做**分段抽样**，保证文件首尾都有代表。
        # 签名行与关键词行分开抽样并各占配额：签名行是能力清单（退款/查询/关闭都在这里），
        # 一次性混排会被关键词行挤掉，模型就又看不到 refund 方法了。
        sig_idx = [i for i in core if _SIG_RE.match(lines[i])]
        sig_set = set(sig_idx)
        kw_idx = [i for i in core if i not in sig_set]

        def _sample(idx: List[int], budget: int) -> List[int]:
            if not idx or budget <= 0:
                return []
            txt = "\n".join(lines[i] for i in idx)
            if len(txt) <= budget:
                return list(idx)
            avg = max(40, len(txt) // len(idx))
            n = max(2, budget // avg)
            step = max(1, len(idx) // n)
            picked = idx[::step]
            # 末尾必留：退款 / 收尾逻辑常在文件最末
            if idx[-1] not in picked:
                picked = picked + [idx[-1]]
            return picked

        picked_idx = sorted(set(_sample(sig_idx, int(max_chars * 0.6)))
                            | set(_sample(kw_idx, int(max_chars * 0.4))))
        out: List[str] = []
        prev = -2
        for i in picked_idx:
            if i != prev + 1:
                out.append("…")
            out.append(_emit(i))
            prev = i
        return _finish(out)

    @staticmethod
    def _repo_summary(path: Path, tokens=None, max_tree: int = None, readme_chars: int = None,
                      source_chars: int = None, per_file_chars: int = None,
                      budget_chars: int = None, feature_tokens=None,
                      line_index: bool = True) -> str:
        """提取仓库现状素材：递归文件清单 + README 摘要 + 与需求相关的关键源码片段。

        全部有界，避免撑爆提示词；源码按「需求关键词命中数」排序，优先注入最相关的文件，
        使调研阶段能真正对照代码判定「已实现」/ 现状冲突。

        budget_chars：该段落可用的**总字符预算**（由 ``_repo_context_budget`` 按模型窗口
        反算，None = 不限制）。给定时 max_tree / readme_chars / source_chars /
        per_file_chars 一律按预算比例推导（显式传入的值优先），且拼接过程增量累计、
        触顶即停——这是防止「小窗口被静默截断」的核心约束。
        ⚠️ 不要把这四项再写成与窗口无关的硬编码常量（那正是 2026-11-15 事故的成因）。

        feature_tokens：**强特征词**（分支名 / 仓库名派生的高辨识度词，如 yeshang），
        只用于圈定「特征包」与「已存在实现」摘要。缺省回落到 tokens。
        必须与 tokens 分开：tokens 含需求正文里几十个泛词（pay / service / 订单 …），
        拿它去匹配路径会把 `ApiWikiService`、`apiclient_cert.p12` 这类无关类也算成
        「与本需求相关且已实现」，摘要直接失去意义。源码内容打分仍用 tokens（宽召回没错）。

        line_index=False：跳过 1.8) 的「可引用文件 + 声明行号索引」两段。
        调用方已注入 `{code_facts}`（代码事实清单，同样给路径 + 行号 + 符号，且逐条核验过）
        时必须关掉，否则同一份「可抄的行号」在提示词里出现两遍：① 双份语义（一处说
        「从这段选」一处说「只能从这里抄」）会让模型挑宽松的那个；② 白吃仓库段 18% 预算。
        路径「仅证明存在」那段也一并省掉——事实清单的 ② 层就是它。
        """
        budget = int(budget_chars) if budget_chars else 0
        tokens = tokens or []
        big = budget >= 20000
        if budget:
            # 结构分配（小窗口刻意向源码倾斜）：
            #   目录树  大窗口 30% / 小窗口 15%  —— 每行只说明「存在这个文件名」，信息密度最低
            #   特征包  大窗口 35% / 小窗口 22%  —— 只列文件名，用于圈定范围
            #   关键类  最多 25%（见下方 classes_cap）
            #   源码    余下全部
            tree_ratio = 0.30 if big else 0.15
            feature_ratio = 0.35 if big else 0.22
            max_tree = int(max_tree or max(30, min(budget // 200, 300)))
            readme_chars = int(readme_chars or max(400, min(budget // 20, 1200)))
            source_chars = int(source_chars or budget * (0.55 if big else 0.70))
            per_file_chars = int(per_file_chars or max(1200, min(budget // 12, 3000)))
            feature_limit = max(40, min(max_tree // 2, 300))
            classes_cap = max(8, min(budget // 320, 40))
        else:
            tree_ratio = 0.35
            feature_ratio = 0.50
            max_tree = int(max_tree or 300)
            readme_chars = int(readme_chars or 1200)
            source_chars = int(source_chars or 40000)
            per_file_chars = int(per_file_chars or 3000)
            feature_limit = 300
            classes_cap = 80

        # 特征包定向收集 + 全仓源码路径（源码候选集必须与截断后的目录树解耦，
        # 否则小窗口下 max_tree 只剩几十条时，PaymentType.java 这类关键定义文件
        # 根本进不了候选集 → 模型看不到枚举 → 臆造重复枚举值）。
        # 注意用 feat_toks（强特征词）而不是 tokens：泛词会让特征包命中半个仓库。
        feat_toks = feature_tokens if feature_tokens else tokens
        feature_files, feature_classes, all_sources = StageRepoMixin._walk_feature(
            path, feat_toks, limit=feature_limit)

        parts: List[str] = []
        used = 0

        def _add(text: str) -> None:
            nonlocal used
            parts.append(text)
            used += len(text) + 1

        def _full() -> bool:
            return bool(budget) and used >= budget

        _add("  仓库现状（目录结构 + 关键源码）:")

        # 0) 已存在的实现摘要（强制，前置）：把真实存在的编排类摆在最前，
        #    防止长 prompt 中 thinking 模型把「已实现」代码误判为「待新建 / 臆造别名」。
        #    预算极小（每类一行）且直接决定可行性结论正确性，不受 tree/源码配额约束；
        #    但条目数要限量，否则 80 个类 × 每行 90 字符会把小预算直接吃光。
        if feature_classes:
            # 编排关键度高的排前面（PullJob / SyncService / Client 优先于通用 Service）
            feature_classes.sort(key=lambda it: (
                -sum(1 for kw in _ORCH_KEYWORDS if kw in it[0].lower()), it[0]))
            shown = feature_classes[:classes_cap]
            _add("")
            _add("  ## 已存在的实现（强制，请勿当作「待新增」或臆造别名）")
            _add("  经检索，以下类已真实存在于绑定代码库中（均属「已实现」范围，本报告不得改写为待新增）：")
            for rel, role, ext in shown:
                _add(f"    - {Path(rel).stem}{ext}（{rel}）：{role}")
            if len(feature_classes) > len(shown):
                _add(f"    …（另有 {len(feature_classes) - len(shown)} 个同类类未列出）")
            _add("  ⚠️ 以上类已存在。本报告（可行性结论 / 流程图 / 对照表 / 代码定位）必须直接使用这些")
            _add("     真实类名与真实调度入口（如 JpyForwardPullJob、JpyRefundPullJob、JpyOrderSyncService），")
            _add("     不得改写为「待新增 / 需新建」，也不得臆造别名（典型错误：把已存在的 JpyForwardPullJob")
            _add("     改写成 JpyOrderPullJob）。判定可行性时必须先将其归为「已实现」。")

        # 1) 递归文件清单（全量文件库存，跳过依赖 / 构建产物目录）
        #    目录树受 tree_ratio 字符配额约束：深层路径每条约 60~90 字符，长路径仓库会
        #    以条数看似不多、字符却暴涨的方式吃掉源码预算。小窗口下比例降到 15%
        #    （目录树只说明「存在这个文件名」，判定代码事实靠源码）。
        tree_cap = int(budget * tree_ratio) if budget else 0
        tree: List[str] = []
        tree_used = 0
        try:
            # 按顶层目录分组后**轮转取样**：直接取 os.walk 前 N 个文件时，字母序靠前的
            # 目录（如 docs/）会把配额吃光，小预算下模型只能看到"这个仓库有 docs"，
            # 完全看不到 t_payment_api / t_payment_enum 这些真正要改的模块。
            by_top: dict = {}
            for root, dirs, files in os.walk(path):
                dirs[:] = sorted(
                    d for d in dirs if d not in _IGNORE_DIRS and not d.startswith(".")
                )
                for f in sorted(files):
                    if f.startswith("."):
                        continue
                    rel = os.path.relpath(os.path.join(root, f), path)
                    top = rel.split(os.sep, 1)[0] if os.sep in rel else "."
                    by_top.setdefault(top, []).append(rel)
            tops = sorted(by_top)
            while tops:
                progressed = False
                for top in list(tops):
                    bucket = by_top.get(top) or []
                    if not bucket:
                        tops.remove(top)
                        continue
                    rel = bucket.pop(0)
                    tree.append(rel)
                    tree_used += len(rel) + 5      # 缩进 4 + 换行
                    progressed = True
                    if len(tree) >= max_tree or (tree_cap and tree_used >= tree_cap):
                        break
                if len(tree) >= max_tree or (tree_cap and tree_used >= tree_cap):
                    break
                if not progressed:
                    break
        except Exception:
            tree = ["（目录读取失败）"]
        for rel in tree:
            _add(f"    {rel}")
        if tree_cap and tree_used >= tree_cap:
            _add("    …（目录清单已达上下文预算上限，其余文件未列出；"
                 "如需完整清单请换用大上下文模型）")
        elif len(tree) >= max_tree:
            _add(f"    …（文件过多，仅列出前 {max_tree} 项）")

        # 1.5) 特征包清单：把命中特征词（如 jpy/）的文件列出，并强制纳入下方源码注入。
        #     受 feature_ratio 约束，给源码留出空间（源码才是「已实现」判定的依据）。
        feature_cap = int(budget * feature_ratio) if budget else 0
        for rel in feature_files:
            if feature_cap and used >= feature_cap:
                _add("    …（特征包清单已达上下文预算上限，其余未列出）")
                break
            _add(f"    [特征包] {rel}")

        # 1.8) 可引用源码清单 + **声明行号索引**：让模型写「证据：<相对路径>:<行号>」时有
        #      真实路径**和真实行号**可对照，从源头减少臆造（2026-11-19：模型编造
        #      jy-oms-service/...PayResultNotifyDto.java 这类不存在的路径，research 门禁只能事后拦）。
        #      2026-12-02 用户要求「运行环节凡是涉及代码引用，都要把行号算出来」：只给路径不够——
        #      行号过去只能抄「关键源码片段」，而片段受预算限制只覆盖少数文件，引用到片段之外的
        #      文件就必然缺行号、被门禁打回，重跑还是同一个错。这里给文件附上它自己的
        #      「类 / 方法 / 常量 → 声明行」，模型边写边抄，一次就能写对。
        #
        #      两段式（很重要）：带 `←` 的那段是「可引用」——路径 + 行号都在，能直接写证据；
        #      不带 `←` 的那段只是「这些文件确实存在」，**不可引用为证据**（没有行号可用）。
        #      这样「凡是写证据的引用都带行号」才有保证，而不是靠模型自觉。
        if all_sources and not _full() and line_index:
            # 行号索引比纯路径占空间，切片比例从 0.12 提到 0.18；纯路径段压到 0.05
            lino_cap = int(budget * 0.18) if budget else 0
            path_cap = int(budget * 0.05) if budget else 0
            lino_no_budget_max = 120      # 无预算（云模型）时带行号的条数上限
            path_no_budget_max = 160      # 无预算时纯路径条数上限
            lino_lines: List[str] = []
            path_lines: List[str] = []
            lino_used = path_used = 0
            lino_n = path_n = 0
            # 契约型文件优先占预算：接口 / Controller / Client / MQ 才是会被写进交互表
            # 「证据」的文件；DTO 次之；纯实现类 / 工具类最后，被截掉也不可惜。
            for rel in sorted(all_sources, key=lambda r: (_evidence_rank(r), r)):
                entry = f"    {rel}"
                cmp_s = ""
                # 可引用段预算已满就别再读文件算大纲：剩下的必然进「仅证明存在」段，
                # 那里不需要行号，白读几十个文件只会拖慢运行前的准备。
                lino_room_left = (lino_used < lino_cap) if budget else (lino_n < lino_no_budget_max)
                if lino_room_left:
                    try:
                        _ol = file_outline(path / rel)
                        cmp_s = compact(_ol) if wants_methods(rel) else compact(_ol, max_methods=0)
                    except Exception:
                        cmp_s = ""
                if cmp_s:
                    full = f"{entry}  ← {cmp_s}"
                    cost = len(full) + 1
                    room = (lino_used + cost <= lino_cap) if budget else (lino_n < lino_no_budget_max)
                    if room:
                        lino_lines.append(full)
                        lino_used += cost
                        lino_n += 1
                        continue
                cost = len(entry) + 1
                if budget:
                    if path_used + cost > path_cap:
                        path_lines.append("    …（其余路径略，请用 grep 在仓库中核对）")
                        break
                elif path_n >= path_no_budget_max:
                    path_lines.append(f"    …（仅列前 {path_no_budget_max} 条，其余请用 grep 核对）")
                    break
                path_lines.append(entry)
                path_used += cost
                path_n += 1
            if lino_lines:
                _add("  可引用文件 + 声明行号索引【写证据只能用这一段】（`←` 后是该文件里类 / 方法 / "
                     "常量的**真实声明行号**，写「证据：<相对路径>:<行号>(符号)」时路径从这里选、"
                     "行号从 `←` 后抄，与关键源码的 `L<n>:` 等价；系统会核①文件真实②行号不越界"
                     "③该行确有该符号，缺行号或编行号判臆造；符号括号里：接口写方法名，"
                     "DTO / 实体写类名；对端系统代码未注入，对端侧请标「待对端调研确认」）:")
                for line in lino_lines:
                    _add(line)
            if path_lines:
                _add("  其余源码路径（只证明文件存在，**没有行号、不可引用为证据**；"
                     "要引用它就先用 grep 取到行号，取不到就只写接口类名并标「方法签名待代码核对」）:")
                for line in path_lines:
                    _add(line)

        # 2) README 摘要（预算吃紧时跳过——目录树与源码对判定优先级更高）
        if not _full():
            for readme in ("README.md", "readme.md", "README.rst", "README"):
                rp = path / readme
                if rp.is_file():
                    try:
                        head = rp.read_text(encoding="utf-8", errors="replace")[:readme_chars]
                        # 缩进后每行实际多 5 字符（4 空格 + 换行），readme_chars 的「字符」
                        # 不能直接当占用——按实际写入量裁剪，否则 README 一项就能冲破预算。
                        room = (budget - used) if budget else None
                        keep: List[str] = []
                        acc = 0
                        for line in head.splitlines():
                            cost = len(line) + 5
                            if room is not None and acc + cost > room:
                                break
                            keep.append(line)
                            acc += cost
                        if keep:
                            _add(f"  README 摘要（{readme} 前 {readme_chars} 字符）:")
                            _add("    " + "\n    ".join(keep))
                    except Exception:
                        pass
                    break

        # 3) 关键源码片段（按「路径命中特征词」强加权 + 内容关键词命中数排序，预算内注入）
        #
        # ⚠️ 候选集来自 all_sources（全仓源码路径），**不能**只从 tree + feature_files 取：
        #    tree 在小预算下会被截到几十条，`PaymentType.java`（枚举定义）既不在前 N 条路径、
        #    路径里也不含需求特征词，于是永远进不了候选集 → 模型看不到 `YESHANG_CARD(56)`
        #    这条已存在的定义 → 臆造出 `MEISHANG_CARD(20)` 并作为「待确认建议」推给用户。
        cand: List[str] = []
        _seen_src: set = set()
        for rel in list(all_sources) + feature_files + list(tree):
            if rel in _seen_src:
                continue
            if Path(path / rel).suffix.lower() in _SOURCE_EXTS:
                _seen_src.add(rel)
                cand.append(rel)
        scored = []
        for rel in cand:
            fp = path / rel
            try:
                # 打分必须看**全文**：枚举 / 路由表 / 常量定义都在文件中后部，
                # 只拿头部 1,200 字符打分会让 `PaymentType.java`（YESHANG_CARD 定义在第 200+ 行）
                # 得分接近 0、排到几十名开外，于是被预算挡在门外。
                # 649 个源文件全量读取在本机 <1s，这个代价换来的是判定正确性。
                full = fp.read_text(encoding="utf-8", errors="replace")[:300_000]
            except Exception:
                continue
            head = full[:per_file_chars]
            blob = (rel + "\n" + full).lower()
            score = 0
            for tok in tokens:
                if tok and tok in blob:
                    score += 1
            rel_low = rel.lower()
            path_hit = sum(1 for tok in feat_toks if tok and tok in rel_low)
            # 强特征词（yeshang 等）命中强加权 ×5：否则 "支付" 这类泛词会把
            # PayAsyncUtil 之类通用工具顶到最前，真正定义本需求的枚举反而排不上。
            score += 5 * sum(1 for tok in feat_toks if tok and tok in blob)
            # 特征包内编排类加权：决定流程图的类优先于数据结构注入
            centrality = sum(1 for kw in _ORCH_KEYWORDS if kw in rel_low)
            scored.append((path_hit, centrality, score, rel, head, full))
        # 优先：路径命中特征词 > 编排关键度 > 内容命中数 > 路径（保证确定性）
        scored.sort(key=lambda x: (-x[0], -x[1], -x[2], x[3]))

        # 源码段可用字符 = min(source_chars, 总预算剩余)；剩余为负说明前面的清单已吃满预算。
        src_budget = max(0, min(source_chars, budget - used)) if budget else source_chars
        src_used = 0
        snaps: List[str] = []
        # 前若干个「高相关」文件改用「命中关键词行摘录」而非文件头：
        # 枚举 / 常量 / 路由表这类定义通常在文件中部，只读头部等于没读到。
        deep_n = 10 if not budget else (8 if big else 3)
        for idx, (path_hit, _centrality, score, rel, head, _full) in enumerate(scored):
            # 预算用完即止（路径命中的特征包也只在预算内优先，不再无上限强制注入）
            if src_budget and src_used >= src_budget:
                break
            chunk = head[:per_file_chars]
            if idx < deep_n and (path_hit or score):
                excerpt = StageRepoMixin._keyword_excerpt(
                    path / rel, tokens, per_file_chars)
                if excerpt:
                    chunk = excerpt
                    title = f"  --- 关键源码（命中行摘录）: {rel} ---"
                else:
                    title = f"  --- 关键源码: {rel} ---"
            else:
                title = f"  --- 关键源码: {rel} ---"
            acc = len(title) + 1
            if src_budget and src_used + acc >= src_budget:
                break
            block: List[str] = [title]
            # 逐行按「缩进 4 + 换行」的真实成本累计：只按 chunk 字符数计会低估约 12%
            # （平均行长 40 → 每行 +5），多注入的文件量足以把预算再顶破一次。
            # 行号统一注入：命中摘录已带 L<n>:，文件头路径没有，按真实行号补上。
            # 模型只有看到行号才能写出可核实的「证据：路径:行号」。
            _LINO_RE = re.compile(r"^L\d+:")
            for lineno, line in enumerate(chunk.splitlines(), 1):
                if line.strip() == "…":
                    pass                       # 跳行标记，不占行号
                elif not _LINO_RE.match(line):  # 摘录已带 L<n>: 的不重复编号
                    line = f"L{lineno}: {line}"
                cost = len(line) + 5
                if src_budget and src_used + acc + cost > src_budget:
                    break
                block.append(f"    {line}")
                acc += cost
            if len(block) <= 1:
                break
            snaps.extend(block)
            src_used += acc
        if snaps:
            _add("  关键源码片段（按与需求的关联度抽取，供核对「已实现」/ 现状冲突）:")
            for s in snaps:
                _add(s)
        else:
            _add("  （未抽取到源码片段；若代码库为空或仅含非源码文件，请检查本地路径。）")
        return "\n".join(parts)
