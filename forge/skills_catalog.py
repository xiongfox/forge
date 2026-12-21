"""技能目录的静态元数据：这份技能是否需要「本机可执行环境」。

## 为什么单列一个模块

判定要在两处用：

1. **注入侧**（`render_service.stage_skills_context`）：无工具路径不注入执行类技能；
2. **不变量测试**（`tests/test_builtin_assets_guards.py`）：阶段声明不得在这条链上出错。

放在任何一侧都会让另一侧复制一份判定逻辑——改一处漏一处（红线 4「单一判据源」），
而且两份判定会慢慢漂移，测试绿着而生产行为已经变了。

## 判定口径：只看结构化信号，不扫正文关键词

- 技能目录自带 `scripts/`：技能自带可执行产物（如 `drive-screen/scripts/screenctl.py`），
  方法论要靠「跑脚本」才能兑现；
- `SKILL.md` frontmatter 声明了 `allowed-tools`：技能自己声明了要用的命令行白名单
  （如 `agent-browser` 的 `Bash(agent-browser:*)`）。

两者都是**技能自己的结构化声明**，不是我们对正文的猜测。纯文字方法论（`ast-grep`、
`plan-architecture` 这类「教怎么想」的技能）不命中——它们不依赖本机环境，注入给无工具
阶段也不会让模型误以为拿到了工具。

⚠️ 不要把这里改成「扫正文有没有 shell 命令」：措辞一改判定就失效，且会误伤
「示例里出现 `git diff` 字样」的方法论（红线 16 记过同类教训）。
"""

import re
from pathlib import Path
from typing import Optional

# `forge/skills_catalog.py` → 项目根
SKILLS_DIR = Path(__file__).resolve().parent.parent / "config" / "skills"

# frontmatter 只在前若干字符里找：避免正文里的示例把 `allowed-tools:` 字样带进来
_FRONTMATTER_HEAD_CHARS = 1500
_ALLOWED_TOOLS_RE = re.compile(r"^allowed-tools:\s*\S", re.M)


def requires_local_execution(name: str, root: Optional[Path] = None) -> bool:
    """该技能是否依赖本机可执行环境（自带脚本 / 声明了工具白名单）。"""
    skill_dir = (root or SKILLS_DIR) / name
    if (skill_dir / "scripts").is_dir():
        return True
    doc = skill_dir / "SKILL.md"
    if not doc.is_file():
        return False
    head = doc.read_text(encoding="utf-8", errors="replace")[:_FRONTMATTER_HEAD_CHARS]
    return bool(_ALLOWED_TOOLS_RE.search(head))


def split_by_execution_need(names, root: Optional[Path] = None):
    """把技能名分成 `(可用, 需要本机执行)` 两组，保持声明顺序。"""
    usable, need_exec = [], []
    for name in names or []:
        (need_exec if requires_local_execution(name, root) else usable).append(name)
    return usable, need_exec
