"""
forge · 评审采集 · 采集结果 Markdown 格式化

把 git 采集结果格式化为注入 review 阶段提示词的文本（{code_changes} 占位符内容）。
仅负责「采集」，评审规则（安全 / 健壮 / 性能 / 架构四维 + 需求一致性）全部落在
config/sdlc.yaml 的 review 阶段提示词中，核心代码不硬编码任何评审规则。
"""

from typing import Any, Dict, List

from .common import MAX_FILES_IN_PROMPT, MAX_TOTAL_DIFF_CHARS


def format_code_changes(collected: Dict[str, Any]) -> str:
    """把采集结果格式化为注入提示词的 Markdown 文本（{code_changes} 占位符内容）。"""
    if not collected.get("ok"):
        return f"（代码采集失败：{collected.get('message', '未知错误')}。评审无法进行，请先修正代码库绑定。）"
    c = collected
    lines = [
        "## 评审范围（按需求名称关键词从分支提交中匹配，git 采集的被评审对象）",
        f"- 仓库：{c['repo']}",
        f"- 分支：{c['branch']}",
        f"- 时间窗：{c.get('since') or '分支最早提交'} ~ {c.get('until') or '当前'}（分支最早提交 → 当前）",
    ]
    if c.get("scope_mode") == "name_keyword":
        lines.append(f"- 需求名称：{c.get('requirement_name') or '（未提供）'}")
        lines.append(f"- 匹配关键词：{', '.join(c.get('keywords') or []) or '（无，已纳入全部提交）'}")
        lines.append(
            f"- 提交总数（时间窗内）：{c.get('total_commits')}；"
            f"匹配纳入：{c.get('matched_commits')}；未匹配排除：{c.get('excluded_commits')}"
        )
        if c.get("excluded_commits"):
            lines.append("  （未匹配提交已排除，不参与本次评审；若排除过多，请检查需求名称关键词）")
    lines.append(
        f"- 纳入提交数：{c['commit_count']}（已忽略合并提交）"
    )
    lines.append(
        f"- 变更文件：{c['file_count']} 个（+{c['insertions']} / -{c['deletions']} 行，跨提交累计）"
    )
    if c.get("truncated"):
        lines.append("- ⚠️ diff 体积超限，已按「保留较新提交」截断；更早的变更未纳入本次评审，"
                     "评审结论需注意覆盖范围，必要时缩小范围后重跑。")
    files = c.get("files") or []
    lines += ["", "## 变更文件清单", ""]
    lines += [f"- {f}" for f in files[:MAX_FILES_IN_PROMPT]]
    if len(files) > MAX_FILES_IN_PROMPT:
        lines.append(f"- …（另有 {len(files) - MAX_FILES_IN_PROMPT} 个文件未列出）")
    lines += ["", "## 提交列表（旧 → 新，已按需求关键词筛选）", ""]
    for cm in c.get("commits") or []:
        lines.append(f"- `{cm['hash'][:8]}` {cm['date']} {cm['author']}：{cm['subject']}")
    lines += ["", "## 完整 diff（被评审对象，仅评审以下改动，不要评审未改动的既有代码）", ""]
    lines.append(c.get("diff") or "（无 diff 内容）")
    return "\n".join(lines)


def format_code_changes_multi(collecteds: List[Dict[str, Any]]) -> str:
    """多代码库（同一需求绑定多个仓库）合并格式化，全局 diff 体积仍受上限约束。"""
    ok = [c for c in collecteds if c.get("ok")]
    failed = [c for c in collecteds if not c.get("ok")]
    if not ok:
        msgs = "；".join(c.get("message", "未知") for c in failed)
        return f"（代码采集失败：{msgs}。评审无法进行，请先修正代码库绑定。）"

    parts: List[str] = []
    total_diff = 0
    truncated = any(c.get("truncated") for c in ok)
    for i, c in enumerate(ok, 1):
        header = [f"### 代码库 {i}：{c.get('requirement_name') or c['repo']}",
                  f"- 仓库：{c['repo']} @ {c['branch']}"]
        if c.get("scope_mode") == "name_keyword":
            header.append(f"- 时间窗：{c.get('since') or '最早提交'} ~ {c.get('until') or '当前'}；"
                          f"匹配关键词：{', '.join(c.get('keywords') or []) or '无'}")
            header.append(f"- 时间窗内 {c.get('total_commits')} 提交，纳入 {c.get('matched_commits')}，"
                          f"排除 {c.get('excluded_commits')}")
        lines = header + [
            f"- 纳入 {c['commit_count']} 提交、{c['file_count']} 文件（+{c['insertions']} / -{c['deletions']}）",
            "",
            "#### 变更文件清单",
        ]
        for f in (c.get("files") or [])[:MAX_FILES_IN_PROMPT]:
            lines.append(f"- {f}")
        lines += ["", "#### 提交列表（旧 → 新）"]
        for cm in c.get("commits") or []:
            lines.append(f"- `{cm['hash'][:8]}` {cm['date']} {cm['author']}：{cm['subject']}")
        lines += ["", "#### 完整 diff"]
        diff = c.get("diff") or "（无 diff 内容）"
        # 全局体积约束：每个库最多摊到 MAX_TOTAL_DIFF_CHARS 的份额，超则截断
        budget = MAX_TOTAL_DIFF_CHARS // max(len(ok), 1)
        if total_diff + len(diff) > MAX_TOTAL_DIFF_CHARS:
            keep = max(0, budget - total_diff)
            if keep < len(diff):
                diff = diff[:keep] + "\n…（多代码库合并，diff 体积超限已截断，覆盖范围以实际注入为准）"
                truncated = True
        total_diff += len(diff)
        lines.append(diff)
        parts.append("\n".join(lines))

    if failed:
        parts.append("\n> ⚠️ 部分代码库采集失败（已跳过）："
                     + "；".join(c.get("message", "未知") for c in failed))
    if truncated:
        parts.append("\n> ⚠️ 多代码库合并后 diff 体积超限，已截断，评审覆盖范围以实际注入为准。")
    return "\n\n".join(parts)
