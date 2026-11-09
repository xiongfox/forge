"""
forge · 评审采集 · 需求名称关键词抽取

从需求名称抽取用于匹配 commit message 的中文模糊关键词；算法与停用词内聚于此，
不污染主采集流程（collect / scope / format）。
"""

import re
from typing import List, Set

from .common import MAX_KEYWORDS

# 需求名称关键词提取时剔除的停用词（中英文常见填充词，避免噪声匹配）
_STOPWORDS = {
    # 中文填充
    "的", "了", "和", "与", "及", "或", "为", "对", "在", "中", "上", "下", "个", "该", "此",
    "需求", "功能", "特性", "模块", "系统", "项目", "实现", "新增", "增加", "支持", "优化",
    "修复", "修改", "调整", "完善", "处理", "进行", "相关", "部分", "整体", "一些", "我们",
    "用户", "页面", "接口", "数据", "代码", "逻辑", "方案", "版本", "一期", "二期", "本次",
    "需要", "可以", "能够", "一种", "一个", "这个", "那个",
    # 英文填充（小写）
    "the", "a", "an", "and", "or", "of", "to", "for", "in", "on", "at", "by", "with",
    "from", "is", "are", "be", "it", "this", "that", "we", "you", "they", "feature",
    "feat", "fix", "bug", "add", "update", "support", "implement", "optimize", "refactor",
}


def extract_requirement_keywords(name: str) -> List[str]:
    """从需求名称抽取用于匹配 commit message 的关键词（中文模糊匹配）。

    策略：归一化（去标点、转小写）→ 按空白切词；英文/数字词整词保留；
    纯中文词：2 字整词保留，≥3 字按「二元组（bigram）」滑动切分
    （捕捉「订单」「管理」「模块」等子词，中文无空格分隔时也能匹配）。
    最后剔除停用词、去重、截断。整体短语不再作为单一关键词（中文长串整句匹配无意义）。
    """
    if not name:
        return []
    # 归一化：保留字母/数字/中文，其余（标点、空白）统一为空格
    norm = re.sub(r"[^\w\u4e00-\u9fff]+", " ", name.lower(), flags=re.UNICODE)
    norm = re.sub(r"\s+", " ", norm).strip()
    keywords: List[str] = []
    for raw in norm.split():
        # 含拉丁字母/数字的混合词（如 order、api、v2）：整词保留（≥2 字符）
        if re.search(r"[a-z0-9]", raw):
            if len(raw) >= 2 and raw not in _STOPWORDS:
                keywords.append(raw)
            continue
        # 纯中文词
        if len(raw) == 2:
            if raw not in _STOPWORDS:
                keywords.append(raw)
        elif len(raw) >= 3:
            # 二元组滑动切分：订单管理模块 → 订单 / 单管 / 管理 / 理模 / 模块
            for i in range(len(raw) - 1):
                bg = raw[i:i + 2]
                if bg in _STOPWORDS:
                    continue
                keywords.append(bg)
        # 单字中文丢弃（过短，噪声大）
    # 去重保序 + 截断
    seen: Set[str] = set()
    out: List[str] = []
    for k in keywords:
        if k in seen:
            continue
        seen.add(k)
        out.append(k)
        if len(out) >= MAX_KEYWORDS:
            break
    return out


def commit_matches(subject: str, keywords: List[str]) -> bool:
    """commit message 是否命中任一需求关键词（中文模糊匹配）。"""
    if not keywords:
        return True
    s = (subject or "").lower()
    return any(k.lower() in s for k in keywords if len(k) >= 2)
