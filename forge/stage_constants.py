"""forge · 阶段编排共享常量与工具。

被多个关注点模块（pending / repo / runners / prompts）共用的正则、目录黑名单、CLIS 白名单，
以及 token 累计 helper。抽到独立模块，避免 god class 拆分后各自重复定义。
"""

import re
import unicodedata
from difflib import SequenceMatcher
from typing import Dict, Any, Optional

# 待确认事项检测：阶段产出若改动原有业务逻辑，须在文档中增加「## 待确认事项」章节，
# 未确认项用未勾选清单 `- [ ] 描述` 列出；下游阶段运行前会扫描上游产出并据此拦截。
# 该章节**只放仍需用户拍板的决策**（`- [ ]`），已闭环 / AI 主动声明的确认结论一律放
# 「## 已确认事项」，二者标题严格分离，避免 AI 把已确认内容误读为「仍待确认」。
_PENDING_HEADING_RE = re.compile(r"待确认事项|待确认清单|待确认项|待确认", re.IGNORECASE)

# 已确认事项检测：阶段产出中已闭环或 AI 主动声明的确认结论（如「需求不涉及到前端变动」）
# 应放在独立的「## 已确认事项」章节。与 _PENDING_HEADING_RE 互斥（首字「已」vs「待」），
# 不存在「待确认事项」被本正则误命中、或「已确认事项」被待确认正则误命中的情况。
_CONFIRMED_HEADING_RE = re.compile(
    r"已确认事项|确认结论|已确认清单|已确认项|已确认", re.IGNORECASE)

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

# ============ 待确认 / 已确认条目的鲁棒匹配 ============
# reconcile（已确认项回填对齐）与 confirm（单条确认定位）都以「条目文案」为键做匹配。
# 早期实现用 text.strip() 字面精确比对，模型对同一事项的措辞微调（全半角标点、空白、
# 个别字词增删）就会导致「已确认项重复回填」「未找到待确认项」。这里统一走两层匹配：
#   1) 规范化（NFKC 全半角折叠 + CJK 标点统一 + 去所有空白 + 小写）后精确相等；
#   2) 兜底：difflib 相似度 ≥ _DECISION_SIM_THRESHOLD 的最佳命中。
_NFKC_RESIDUAL_PUNCT_TRANS = str.maketrans({
    "，": ",", "。": ".", "：": ":", "；": ";", "、": ",",
    "！": "!", "？": "?", "“": '"', "”": '"', "‘": "'", "’": "'",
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

# 执行器 CLI 白名单：**由执行器注册表派生**（claude / workbuddy / qoder / trae / dsh）。
# 单一事实源在 forge/cli_executors.py——新增执行器只登记一个描述符，
# 命令拼装、环境注入、事件解析、API 白名单、前端下拉全部自动跟随。
from .cli_executors import (  # noqa: E402  （放在常量区末尾，避免与上方定义交错）
    DEFAULT_SHELL_CLI,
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
