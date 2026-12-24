"""forge · 阶段编排共享常量与工具。

被多个关注点模块（pending / repo / runners / prompts）共用的正则、目录黑名单、CLIS 白名单，
以及 token 累计 helper。抽到独立模块，避免 god class 拆分后各自重复定义。
"""

import re
import unicodedata
from difflib import SequenceMatcher
from typing import Dict, Any, List, Optional

# ---- 待确认 / 已确认章节判定（唯一判据入口：is_pending_heading / is_confirmed_heading）----
# 阶段产出若改动原有业务逻辑，须在文档中增加「## 待确认事项」章节（未确认项用 `- [ ]`），
# 已闭环 / AI 主动声明的确认结论一律放「## 已确认事项」，二者严格分离。
#
# 为什么不能按关键词子串匹配（2026-12-18 实测，同类误判已复发）：
#   1) design 产出有正文小节 `### 设计约束（来自已确认决策）`——「已确认决策」只是括注出处，
#      旧实现直接对原始标题 search，整节被当成已确认章节，其下 4 条普通 `- ` 设计约束被抽成
#      「模型自述已确认」的待确认项；用户点确认又因 confirm_pending_item 只认 `- [ ]` / `- [x]`
#      报「未找到待确认项」，门禁永远被这 4 条拦死。
#   2) research 历史产出有正文小节 `## 待确认风险`（有序风险列表，不是决策清单），旧实现同样
#      按子串命中，下游剥离时被改写成「已确认决策（用户已拍板）」。
#   3) 台账渲染的 `_CHECKLIST_SECTION_RE` 更宽（含「已确认决策」），把设计约束小节当清单章，
#      删除/清空台账时会误删其中的 `[C-x]` 列表项。
# 因此：判定前先经 heading_core 剥掉括注与编号，再按分隔符拆成多个名称**整名比对**
# 规范词表（覆盖 `待确认事项（重要）`、`六、待确认事项`、`待确认事项 / 已确认事项` 等变体）。
_PENDING_SECTION_NAMES = frozenset({
    "待确认", "待确认事项", "待确认清单", "待确认项", "待确认问题", "待确认决策",
})
_CONFIRMED_SECTION_NAMES = frozenset({
    "已确认", "已确认事项", "已确认清单", "已确认项", "已确认决策", "已确认结论", "确认结论",
})
# 合并写法 `## 7. 待确认事项 / 已确认事项` 按分隔符拆开，两侧分别判定
_SECTION_NAME_SPLIT_RE = re.compile(r"[/／、,，与和]")

# ---- 章节标题归一：判定章节性质前先剥掉括注与编号前缀 ----
# 为什么（2026-12-18 实测）：design 产出里有正文小节 `### 设计约束（来自已确认决策）`，
# 标题里的「已确认决策」只是括注出处，不是「已确认事项」章节。旧实现直接对原始标题
# search → 该小节整段被当成已确认章节，其下 4 条普通 `- ` 设计约束被抽成「模型自述已确认」
# 的待确认项；用户点确认又因 confirm_pending_item 只认 `- [ ]` / `- [x]` 报
# 「未找到待确认项」，且门禁永远被这 4 条无法确认的项拦住。
# 所以所有「是不是待确认 / 已确认章节」的判断都必须走 is_pending_heading /
# is_confirmed_heading，不要再直接 search 原始标题。
_HEADING_PAREN_RE = re.compile(r"[（(【\[][^（()）【】\[\]]*[)）】\]]")
_HEADING_NUMBER_RE = re.compile(
    r"^\s*(?:(?:[（(【\[]?[一二三四五六七八九十百]+[)）】\]]?\s*[、.．:：]\s*)"
    r"|(?:[0-9]+(?:\.[0-9]+)*(?:[、.．:：]|\s)\s*))+")


def heading_core(title: str) -> str:
    """标题主体：去掉括注（`设计约束（来自已确认决策）` → `设计约束`）与编号前缀
    （`六、待确认事项` → `待确认事项`、`9.1 补充说明` → `补充说明`）。"""
    t = _HEADING_PAREN_RE.sub("", title or "")
    t = _HEADING_NUMBER_RE.sub("", t)
    return re.sub(r"\s+", "", t)


def _heading_names(title: str) -> List[str]:
    """归一后的标题按分隔符拆成名称列表（`待确认事项/已确认事项` → 两项）。"""
    core = heading_core(title)
    if not core:
        return []
    return [p for p in _SECTION_NAME_SPLIT_RE.split(core) if p]


def is_pending_heading(title: str) -> bool:
    """该标题是否为「待确认事项」章节（唯一判据入口）。"""
    return any(p in _PENDING_SECTION_NAMES for p in _heading_names(title))


def is_confirmed_heading(title: str) -> bool:
    """该标题是否为「已确认事项」章节（唯一判据入口）。"""
    return any(p in _CONFIRMED_SECTION_NAMES for p in _heading_names(title))


def is_checklist_heading(title: str) -> bool:
    """该标题是否为确认类清单章节（待确认事项 ∪ 已确认事项 / 已确认决策）。"""
    return is_pending_heading(title) or is_confirmed_heading(title)

# 扫描仓库时跳过的目录（避免把构建产物 / 依赖 / 版本库塞进提示词）
_IGNORE_DIRS = frozenset({
    ".git", "node_modules", "dist", "build", "target", "vendor", "__pycache__",
    ".venv", "venv", ".idea", ".vscode", "out", "bin", "obj", ".svn",
    ".mypy_cache", ".pytest_cache", "coverage", ".gradle",
})

# 视为「源码」的扩展名（用于抽取关键源码片段注入给 LLM 判断「已实现」）
_SOURCE_EXTS = frozenset({
    ".py", ".ts", ".tsx", ".js", ".jsx", ".java", ".go", ".rs", ".c", ".cpp",
    ".h", ".hpp", ".cs", ".rb", ".php", ".kt", ".swift", ".scala", ".sql",
    ".sh", ".vue", ".gradle", ".tf", ".yaml", ".yml", ".json", ".xml",
})

# 分支名拆分出的「弱特征词」——过于通用、不适合作为特征包信号，跳过。
_BRANCH_STOP = frozenset({
    "master", "main", "dev", "develop", "feature", "bug", "fix", "bugfix",
    "test", "release", "hotfix", "branch", "yas", "trunk", "stage", "prod",
    "demo", "tmp", "wip", "v2", "v3",
})

# 特征包内「编排/流程关键」类名的加权词素：这些类决定数据流与流程图，
# 在预算紧张时应优先于 bo/req/res 等纯数据结构注入，确保调研流程图对齐真实代码。
_ORCH_KEYWORDS = (
    "job", "pull", "sync", "converter", "notice", "client", "sign",
    "token", "config", "service", "transform", "controller", "handler",
)

_PENDING_SECTION_RE = re.compile(r"^\s*(#{1,6})\s+(.*)$")
_PENDING_UNCHECKED_RE = re.compile(r"^\s*[-*]\s*\[\s\]\s+(.+?)\s*$")
_PENDING_CHECKED_RE = re.compile(r"^\s*[-*]\s*\[[xX]\]\s+(.+?)\s*$")
# 已勾选项（已确认 / 已闭环）：重新确认时按此匹配，避免「未找到待确认项」
_PENDING_TODO_RE = re.compile(r"^\s*[-*]?\s*待确认[：:]\s*(.+?)\s*$")
# 无勾选框的普通列表主项（仅「已确认事项」章节内、且顶格无缩进时才算已确认结论；
# 缩进子行不在此列，见 extract_confirmed_items / confirm_pending_item）
_PENDING_PLAIN_RE = re.compile(r"^[-*]\s+(?!\[)(.+?)\s*$")
# 待确认项的「建议 / 影响 / 需输入 / 确认」子行（紧跟 - [ ] 项之后，缩进或同级均可）
_PENDING_SUGGEST_RE = re.compile(r"^\s*[-*]\s*建议[：:]\s*(.+?)\s*$")
_PENDING_IMPACT_RE = re.compile(r"^\s*[-*]\s*影响[：:]\s*(.+?)\s*$")
# 需输入：模型无法替用户决策、必须依赖用户提供的资料（标准字典 / 字段映射 / 环境账号等）时标记
_PENDING_INPUT_RE = re.compile(r"^\s*[-*]\s*需输入[：:]\s*(.+?)\s*$")
# 确认：用户在「需输入」类事项中实际填入的内容（确认后由后端追加为子行）
_PENDING_CONFIRM_RE = re.compile(r"^\s*[-*]\s*确认[：:]\s*(.+?)\s*$")
# 决策意见：待确认项被确认后，在「已确认事项」里承载**最终采纳的结论**（唯一展示行）。
# 值 = 用户确认时填写的意见；未填写则沿用该项「建议」原文（用户直接采纳建议）。
# 已确认条目不再展示「建议」——旧文档里残留的 `- 建议：` / `- 确认：` 由
# StagePendingMixin._to_confirmed_block 归一为这一行。
_PENDING_DECISION_RE = re.compile(r"^\s*[-*]\s*决策意见[：:]\s*(.+?)\s*$")

# ---- 「需输入」子行的虚值（否定式）判定 ----
# 括注是说明，不是「要输入的内容」；先剥掉再判否定词（`无（按现状实现）` → `无`）。
_INPUT_PLACEHOLDER_RE = re.compile(r"[(（\[【][^()（）\[\]【】]*[)）\]】]")
# 否定词后面常跟补充说明（`无，按现状实现`），只取首段判定。
_INPUT_SEGMENT_SPLIT_RE = re.compile(r"[，,。；;、/|]+")
# 明确否定的**前缀**（这几个词不会有「无需提供 X」的反向语义，可安全前缀匹配）。
_INPUT_NEGATION_HEADS = ("无需", "无须", "不需", "不用", "不必")
# 明确否定的**整词**（`无字段映射表` 这类「缺 X」不算否定，故只做整词相等匹配）。
_INPUT_NEGATION_WORDS = {
    "无", "没有", "暂无", "空", "无内容", "无特殊要求", "无特殊", "不涉及", "不适用",
    "none", "n/a", "na", "nothing", "-", "—",
}


def input_required(hint: Any) -> bool:
    """判断 `- 需输入：<hint>` 子行是否真的**要求用户提供资料**（前端据此决定输入框必填）。

    模型常写「需输入：无（按现状实现）」「需输入：无需额外资料」这类**否定式**说明，
    语义是「不需要用户再提供任何东西」。早期实现「有内容即必填」会让这类事项的确认按钮
    永久置灰（前端 required 直接依赖本判定），造成阶段门禁死锁——用户既确认不掉这一项，
    也过不了「待确认事项未完成」的拦截。

    判定顺序：剥括注 → 取首段 → 首段是否定词（整词或否定前缀）即视为**不必填**。
    空 hint / 只剩括注同样返回 False（没有可输入的内容）。
    """
    if hint is None:
        return False
    s = unicodedata.normalize("NFKC", str(hint)).strip()
    s = _INPUT_PLACEHOLDER_RE.sub("", s).strip()
    # 整串先判一次（`n/a` 这类含分隔符的写法不能被下面的首段切分拆坏）
    if s.strip(" .,:;!?").lower() in _INPUT_NEGATION_WORDS:
        return False
    head = _INPUT_SEGMENT_SPLIT_RE.split(s, 1)[0].strip().strip(" .,:;!?").strip()
    if not head:
        return False
    if head.lower() in _INPUT_NEGATION_WORDS:
        return False
    if head.startswith(_INPUT_NEGATION_HEADS):
        return False
    return True


# ---- 待确认章节里的「否定式占位项」判据 ----
# 模型常把「本次没有待拍板的事」写成 `- [ ] 无` / `- [ ] 暂无待确认事项`；它不是决策点，
# 用户点「确认此项」确认不出任何结论，却会长期挂在看板并堵住阶段门禁（实测截图：
# 「仍待确认（1 项）— 无」）。与 `is_scope_only_item` 的分工：那里判「整条只是范围声明」，
# 这里判「整条只是否定式占位」，两条独立规则，都在 derive 判据里过滤。
# 复用 `input_required` 的否定词口径：无 / 暂无 / 没有 / N/A / 无需…（含括注剥离）一律不算。
# 额外覆盖「无待确认事项 / 没有需要确认的问题」这类整句——它们不是「需输入」子行，
# input_required 会因头词不在否定词表而误判为实质内容。
_PENDING_PLACEHOLDER_RE = re.compile(
    r"^(?:本次|本轮|此次|目前|当前)?\s*"
    r"(?:无任何|无|没有|暂无|无需|无须|不需|不用|不必)\s*"
    r"(?:其他|其它|新增|任何|额外)?\s*"
    r"(?:(?:待|需|需要)\s*(?:用户\s*)?"
    r"(?:确认|补充|拍板|决策|提供|提供资料|输入)"
    r"(?:的)?(?:事项|项|问题|内容|点)?"
    r"|(?:确认|补充|拍板|决策)(?:事项|项|问题|内容|点)?"
    r"|资料|输入|提供资料)\s*$"
)


def is_placeholder_pending_item(text: Any) -> bool:
    """整条是否只是「无 / 暂无待确认事项」这类否定式占位（不含任何决策诉求）。"""
    s = unicodedata.normalize("NFKC", str(text or "")).strip()
    if not s:
        return True
    # 与 input_required 同一预处理顺序：先剥括注（`无（按现状实现）` → `无`），
    # 再取首段（`无。按现状实现` → `无`），最后剥标点 / 引号。
    s = _INPUT_PLACEHOLDER_RE.sub("", s).strip()
    if not s:
        return True
    seg = s.strip(" .,:;!?。！？；：、\"'`“”‘’")
    if seg.lower() in _INPUT_NEGATION_WORDS:   # 整串先判（`N/A` 含 `/`，不能先按分隔符切）
        return True
    if _PENDING_PLACEHOLDER_RE.match(seg):
        return True
    # 必须先确认**整条确实以否定词开头**，不能直接复用 `input_required(s)`：
    # 它按 `/` 等分隔符取首段，`/pageData 的 HTTP 方法与类级 @RequestMapping 路径前缀…`
    # 这类以路径开头的真实决策句首段为空 → 被误判「无需输入」→ 整条当占位项静默过滤，
    # 用户看不到也确认不了、门禁直接放行（2026-12-18 实测 design 阶段）。
    head = _INPUT_SEGMENT_SPLIT_RE.split(s, 1)[0].strip().strip(" .,:;!?。！？；：、\"'`“”‘’")
    if not head:
        return False
    head_np = re.sub(r"^(?:本次|本轮|此次|目前|当前)\s*", "", head)
    for h in (head, head_np):
        if h and (h.lower() in _INPUT_NEGATION_WORDS
                  or h.startswith(_INPUT_NEGATION_HEADS)):
            return True
    return False


# ============ 待确认 / 已确认条目的鲁棒匹配 ============
# reconcile（已确认项回填对齐）与 confirm（单条确认定位）都以「条目文案」为键做匹配。
# 早期实现用 text.strip() 字面精确比对，模型对同一事项的措辞微调（全半角标点、空白、
# 个别字词增删）就会导致「已确认项重复回填」「未找到待确认项」。这里统一走两层匹配：
#   1) 规范化（NFKC 全半角折叠 + CJK 标点统一 + 去所有空白 + 小写）后精确相等；
#   2) 兜底：difflib 相似度 ≥ _DECISION_SIM_THRESHOLD 的最佳命中。
_NFKC_RESIDUAL_PUNCT_TRANS = str.maketrans({
    "，": ",", "。": ".", "：": ":", "；": ";", "、": ",",
    "！": "!", "？": "?", "“": '"', "”": '"', "‘": "'", "’": "'",
    # 中日韩直角引号统一成 ASCII 双引号：模型复述同一术语时「」/“”/"" 混用很常见，
    # 不归一会让「同一句话」在二元组/相似度层面被当成不同文案（实测差 0.19 覆盖率）。
    "「": '"', "」": '"', "『": '"', "』": '"',
    "—": "-", "－": "-", "～": "~", "｜": "|", "　": " ",
})

# 相似度兜底阈值：0.85 意味着只吞「几乎同一句话」的措辞漂移，过松会把两条相近
# 但不同的决策误判为同一条（错勾 / 漏回填都比重复确认危害大），宁紧勿松。
_DECISION_SIM_THRESHOLD = 0.85


def normalize_decision_text(s: Any) -> str:
    """把待确认/已确认条目文案规范化为可比对形态：
    NFKC（全角字母数字/括号/冒号 → 半角）→ 残留 CJK 标点统一 → 去掉全部空白 → 小写。"""
    if not s:
        return ""
    s = unicodedata.normalize("NFKC", str(s))
    s = s.translate(_NFKC_RESIDUAL_PUNCT_TRANS)
    s = re.sub(r"\s+", "", s).lower()
    return s


def _loose_decision_text(s: str) -> str:
    """二次宽松规范化：在 normalize_decision_text 基础上去掉全部括注（模型复述同一
    决策时常追加「（全角括号）」「(如xxx)」式注释），只在括注剥离层使用，不替代主键。"""
    if not s:
        return ""
    return re.sub(r"[(（][^()（）]*[)）]", "", s)


def match_decision_text(target: Any, candidates: Any) -> Optional[Any]:
    """在 candidates 中找出与 target 指同一事项的条目，返回命中的**原始候选值**。

    匹配分层（逐层放宽）：
      1) 规范化后精确相等；
      2) 剥掉括注的宽松规范化后精确相等（候选/target 附加「（…）」注释不影响判定）；
      3) 相似度兜底：主形态与宽松形态分别计算 difflib 相似度，取最大值，
         ≥ _DECISION_SIM_THRESHOLD 的最佳候选命中。
    无命中返回 None。candidates 为空 / target 为空时直接返回 None；
    candidates 误传单个字符串时按单元素列表处理（防御）。
    """
    if not target:
        return None
    if isinstance(candidates, str):
        candidates = [candidates]
    cand_list = [c for c in candidates if c]
    if not cand_list:
        return None
    nt = normalize_decision_text(target)
    if not nt:
        return None
    nt_loose = _loose_decision_text(nt)
    norm = [(c, normalize_decision_text(c)) for c in cand_list]
    for c, nc in norm:
        if nc and nc == nt:
            return c
    if nt_loose:
        for c, nc in norm:
            if nc and _loose_decision_text(nc) == nt_loose:
                return c
    best, best_ratio = None, 0.0
    for c, nc in norm:
        if not nc:
            continue
        r = max(SequenceMatcher(None, nt, nc).ratio(),
                SequenceMatcher(None, nt_loose, _loose_decision_text(nc)).ratio()
                if nt_loose else 0.0)
        if r > best_ratio:
            best, best_ratio = c, r
    return best if best_ratio >= _DECISION_SIM_THRESHOLD else None


def decision_text_matches(a: Any, b: Any) -> bool:
    """判断两条事项文案是否指同一事项（match_decision_text 的布尔封装）。"""
    return a is not None and b is not None and match_decision_text(a, [b]) is not None


# ============ 「换问法重复提问」判定 ============
# 场景：某事项上一轮已被用户拍板（进了「已确认事项」），重跑后模型把它**换个问法**又列成
# `- [ ]`，并且把用户已确认的结论原样抄进「建议」，请用户再拍一次。此时问句措辞与原文差异
# 可能很大（实测 87 字 vs 22 字，char-level 相似度仅 0.275，match_decision_text 认不出），
# 但**它复述的决策就是上一轮的答案**——这项没有任何新信息，属于重复提问。
#
# 判据分两档（问句相似度是主信号）：
#
# 【强档】问句几乎是把已确认那条**换个措辞重写**（二元组覆盖 ≥70%）→ 直接判重复，
#   不需要决策回声。实测真实案例：已确认 87 字 vs 重跑 44 字，覆盖 0.784，而模型这次
#   的「建议」根本没抄决策（决策回声 False）——只认双信号的旧判据因此漏判，用户看到
#   「已确认过的又被问一遍」。强档要求较短一方 ≥20 字：两个短句共享前缀（「退款接口是否
#   需要重试」vs「退款接口是否需要对接冶商」覆盖 0.78）没有区分度，必须退回中档。
# 【中档】覆盖 50%~70% + 决策回声（本轮的「建议 / 影响 / 正文」里该决策意见的字符有 ≥85%
#   按顺序出现，且决策规范化后 ≥12 字——短决策常被当前提引用）→ 判重复。
#
# 反例（必须不触发）：以已确认决策为前提、追加新问题的条目——
#   「退款是否也要通知发票系统 / 建议：退款走独立逆向流程…，但需确认冲红时机」
#   与已确认那条覆盖 0.462 < 0.5，两档都不满足。
_ECHO_MIN_DECISION_CHARS = 12
_ECHO_DECISION_COVERAGE = 0.85
_ECHO_QUESTION_OVERLAP = 0.5
_ECHO_QUESTION_STRONG = 0.7
_ECHO_STRONG_MIN_CHARS = 20
# 极高覆盖档：二元组覆盖 ≥0.85 时，即便较短一方不足 20 字也判为「同一事项换措辞重述」。
# 强档的 20 字门槛是为了挡掉「共享前缀的不同问题」（实测覆盖 0.78 的反例），但覆盖到
# 0.85+ 的短句已是同一句话的词序重排（如「接口超时时间取哪个值, 扣款相关的」vs
# 「扣款接口超时时间取哪个值」覆盖 0.909），不再是不同问题。此档不依赖决策回声——
# 短决策（如「改成 3s」）够不着中档的 12 字门槛，但问句重复本身已是充分信号。
# 反例上界：以已确认决策为前提追加新问题的条目覆盖 ≤0.47，远低于 0.85，不会误摘。
_ECHO_QUESTION_VERY_HIGH = 0.85


def content_projection(s: Any) -> str:
    """纯内容投影：归一化后剔除全部标点与符号，只留字词。

    比较中文短句时标点不是内容，一侧带引号一侧不带就会白白拉低相似度（实测差 0.15~0.2），
    把「同一句话」误判成两件事。
    """
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]", "", normalize_decision_text(s))


def bigram_coverage(a: Any, b: Any) -> float:
    """较短一方被较长一方覆盖的二元组比例（0~1）：衡量两条中文短句是否在讲同一件事。

    比 char-level 相似度宽容得多（同一件事换问法时相似度会掉到 0.2~0.4，但二元组覆盖
    仍有 0.5 以上），也不会像「子串包含」那样要求一字不差。
    """
    sa, sb = content_projection(a), content_projection(b)
    if len(sa) < 2 or len(sb) < 2:
        return 0.0
    short, long_ = (sa, sb) if len(sa) <= len(sb) else (sb, sa)
    short_bi = {short[i:i + 2] for i in range(len(short) - 1)}
    long_bi = {long_[i:i + 2] for i in range(len(long_) - 1)}
    if not short_bi:
        return 0.0
    return len(short_bi & long_bi) / len(short_bi)


def same_question_strong(a: Any, b: Any) -> bool:
    """强同题：两条问句的内容主体几乎一致（二元组覆盖 ≥70%），且都不是「短句」。

    短句档不可信——两个 10 字左右的问句共享同一前缀（同一业务对象、不同追问）覆盖率
    就能到 0.78，那是**新问题**而非重复；故要求较短一方 ≥20 字才允许走强档。
    """
    sa, sb = content_projection(a), content_projection(b)
    if min(len(sa), len(sb)) < _ECHO_STRONG_MIN_CHARS:
        return False
    return bigram_coverage(sa, sb) >= _ECHO_QUESTION_STRONG


def decision_echoed_in(decision: Any, text: Any,
                       min_chars: int = _ECHO_MIN_DECISION_CHARS,
                       threshold: float = _ECHO_DECISION_COVERAGE) -> bool:
    """`decision` 是否被 `text` **原样复述**（按顺序匹配的字符覆盖率 ≥ threshold）。

    太短的决策（< min_chars）不做判定：它们常被当成前提自然引用
    （「沿用代码现状 5s」出现在另一个新问题里），不足以证明是重复提问。
    """
    d = normalize_decision_text(decision)
    t = normalize_decision_text(text)
    if len(d) < min_chars or not t:
        return False
    if d in t:
        return True
    matched = sum(b.size for b in SequenceMatcher(None, d, t).get_matching_blocks())
    return (matched / len(d)) >= threshold


# 执行器 CLI 白名单：**由执行器注册表派生**（claude / codebuddy / trae / dsh）。
# 单一事实源在 forge/cli_executors.py——新增执行器只登记一个描述符，
# 命令拼装、环境注入、事件解析、API 白名单、前端下拉全部自动跟随。
from .cli_executors import (  # noqa: E402  （放在常量区末尾，避免与上方定义交错）
    SHELL_CLI_IDS,
)

SHELL_CLIS = SHELL_CLI_IDS

# token 消耗累计：LLM 流式调用结束时上报 {type:"usage"} 事件，按阶段累加后持久化。
def _acc_usage(acc: Dict[str, Any], ev: dict) -> None:
    acc["prompt_tokens"] += int(ev.get("prompt_tokens") or 0)
    acc["completion_tokens"] += int(ev.get("completion_tokens") or 0)
    acc["total_tokens"] += int(ev.get("total_tokens") or 0)
    # cost_usd 浮点累计：CLI 路径经 Claude Code 的 total_cost_usd 上报，自研路径不报则保持 0。
    if "cost_usd" in acc:
        acc["cost_usd"] = float(acc.get("cost_usd") or 0) + float(ev.get("cost_usd") or 0)
    # A2: prompt cache 读 / 写 token 累计，供计算缓存命中率（CLI 路径经 Claude Code 上报）。
    if "cache_read_tokens" in acc:
        acc["cache_read_tokens"] = int(acc.get("cache_read_tokens") or 0) + int(ev.get("cache_read_tokens") or 0)
        acc["cache_creation_tokens"] = int(acc.get("cache_creation_tokens") or 0) + int(ev.get("cache_creation_tokens") or 0)
