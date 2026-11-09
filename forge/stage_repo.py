"""forge · 仓库扫描纯函数（research 可行性判定专用）。

以 Mixin 形式提供，由 StageOrchestrator 多重继承组合。全部为静态方法，仅依赖模块级常量
（_IGNORE_DIRS / _SOURCE_EXTS / _ORCH_KEYWORDS）与标准库，不触碰共享实例属性。
"""

import os
import re
from pathlib import Path
from typing import List, Tuple

from .stage_constants import _IGNORE_DIRS, _SOURCE_EXTS, _ORCH_KEYWORDS


class StageRepoMixin:
    """仓库目录扫描、特征包定向收集、源码片段抽取。"""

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
    def _walk_feature(path: Path, tokens) -> Tuple[List[str], List[tuple]]:
        """按特征词（如 jpy/）定向收集仓库中真实存在的文件；返回 (feature_files, feature_classes)。
        feature_classes 为 (相对路径, 角色, 后缀) 元组，仅收录「编排关键类」（调度/服务/客户端/
        转换器/签名/配置/通知），用于「已存在实现」摘要，避免长 prompt 中 thinking 模型把已实现
        代码误判为待新建或臆造别名。"""
        feature_files: List[str] = []
        feature_classes: List[tuple] = []
        if not tokens:
            return feature_files, feature_classes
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
                    rl = rel.lower()
                    if any(tok and tok in rl for tok in tokens) and rel not in seen:
                        seen.add(rel)
                        feature_files.append(rel)
                        ext = Path(rel).suffix.lower()
                        role = StageRepoMixin._class_role(Path(rel).stem)
                        if role:
                            feature_classes.append((rel, role, ext))
                    if len(feature_files) >= 300:
                        break
                if len(feature_files) >= 300:
                    break
        except Exception:
            pass
        return feature_files, feature_classes

    @staticmethod
    def _repo_summary(path: Path, tokens=None, max_tree: int = 300, readme_chars: int = 1200,
                      source_chars: int = 40000, per_file_chars: int = 3000) -> str:
        """提取仓库现状素材：递归文件清单 + README 摘要 + 与需求相关的关键源码片段。

        全部有界，避免撑爆提示词；源码按「需求关键词命中数」排序，优先注入最相关的文件，
        使调研阶段能真正对照代码判定「已实现」/ 现状冲突。
        """
        tokens = tokens or []
        # 提前做特征包定向收集（用于「已存在实现」摘要 + 强制注入），避免深目录被 tree 上限截断、
        # 导致「已实现」代码整包漏检（调研据此判定现状/冲突才会准确）。
        feature_files, feature_classes = StageRepoMixin._walk_feature(path, tokens)

        parts = ["  仓库现状（目录结构 + 关键源码）:"]

        # 0) 已存在的实现摘要（强制，前置）：把真实存在的编排类摆在最前，
        #    防止长 prompt 中 thinking 模型把「已实现」代码误判为「待新建 / 臆造别名」。
        if feature_classes:
            parts.append("")
            parts.append("  ## 已存在的实现（强制，请勿当作「待新增」或臆造别名）")
            parts.append("  经检索，以下类已真实存在于绑定代码库中（均属「已实现」范围，本报告不得改写为待新增）：")
            for rel, role, ext in feature_classes:
                parts.append(f"    - {Path(rel).stem}{ext}（{rel}）：{role}")
            parts.append("  ⚠️ 以上类已存在。本报告（可行性结论 / 流程图 / 对照表 / 代码定位）必须直接使用这些")
            parts.append("     真实类名与真实调度入口（如 JpyForwardPullJob、JpyRefundPullJob、JpyOrderSyncService），")
            parts.append("     不得改写为「待新增 / 需新建」，也不得臆造别名（典型错误：把已存在的 JpyForwardPullJob")
            parts.append("     改写成 JpyOrderPullJob）。判定可行性时必须先将其归为「已实现」。")

        # 1) 递归文件清单（全量文件库存，跳过依赖 / 构建产物目录）
        tree: List[str] = []
        try:
            for root, dirs, files in os.walk(path):
                dirs[:] = sorted(
                    d for d in dirs if d not in _IGNORE_DIRS and not d.startswith(".")
                )
                for f in sorted(files):
                    if f.startswith("."):
                        continue
                    rel = os.path.relpath(os.path.join(root, f), path)
                    tree.append(rel)
                    if len(tree) >= max_tree:
                        break
                if len(tree) >= max_tree:
                    break
        except Exception:
            tree = ["（目录读取失败）"]
        for rel in tree:
            parts.append(f"    {rel}")
        if len(tree) >= max_tree:
            parts.append(f"    …（文件过多，仅列出前 {max_tree} 项）")

        # 1.5) 特征包清单：把命中特征词（如 jpy/）的文件列出，并强制纳入下方源码注入。
        for rel in feature_files:
            parts.append(f"    [特征包] {rel}")

        # 2) README 摘要
        for readme in ("README.md", "readme.md", "README.rst", "README"):
            rp = path / readme
            if rp.is_file():
                try:
                    head = rp.read_text(encoding="utf-8", errors="replace")[:readme_chars]
                    parts.append(f"  README 摘要（{readme} 前 {readme_chars} 字符）:")
                    parts.append("    " + head.replace("\n", "\n    "))
                except Exception:
                    pass
                break

        # 3) 关键源码片段（按「路径命中特征词」强加权 + 内容关键词命中数排序，预算内注入）
        _src_set: set = set()
        src_files: List[str] = []
        for rel in list(tree) + feature_files:
            if rel in _src_set:
                continue
            if Path(path / rel).suffix.lower() in _SOURCE_EXTS:
                _src_set.add(rel)
                src_files.append(rel)
        scored = []
        for rel in src_files:
            fp = path / rel
            try:
                head = fp.read_text(encoding="utf-8", errors="replace")[:per_file_chars]
            except Exception:
                continue
            score = 0
            blob = (rel + "\n" + head).lower()
            for tok in tokens:
                if tok and tok in blob:
                    score += 1
            # 路径命中（特征包，如 jpy/）强加权：确保「已实现」代码优先注入，
            # 不被通用词命中的大文件挤占预算。
            rel_low = rel.lower()
            path_hit = sum(1 for tok in tokens if tok and tok in rel_low)
            # 特征包内编排类加权：决定流程图的类优先于数据结构注入
            centrality = sum(1 for kw in _ORCH_KEYWORDS if kw in rel_low)
            scored.append((path_hit, centrality, score, rel, head))
        # 优先：路径命中特征词 > 编排关键度 > 内容命中数 > 路径（保证确定性）
        scored.sort(key=lambda x: (-x[0], -x[1], -x[2], x[3]))

        used = 0
        snaps: List[str] = []
        for path_hit, _centrality, score, rel, head in scored:
            # 路径命中特征包的文件无论预算是否用尽都强制注入（先排在前）；
            # 仅当预算用尽且本文件既无路径命中也无内容命中时，停止注入。
            if used >= source_chars and path_hit == 0 and score <= 0:
                break
            chunk = head[:per_file_chars]
            snaps.append(f"  --- 关键源码: {rel} ---")
            for line in chunk.splitlines():
                snaps.append(f"    {line}")
            used += len(chunk)
            if used >= source_chars:
                break
        if snaps:
            parts.append("  关键源码片段（按与需求的关联度抽取，供核对「已实现」/ 现状冲突）:")
            parts.extend(snaps)
        else:
            parts.append("  （未抽取到源码片段；若代码库为空或仅含非源码文件，请检查本地路径。）")
        return "\n".join(parts)
