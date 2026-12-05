#!/usr/bin/env python3
"""把 `config/agents.yaml`（种子）里的人格同步进 `roles` 表（事实源）。

## 为什么需要这个脚本

角色人格的**事实源是 `roles` 表**，`agents.yaml` 只是「首启种子 + 导出产物」。
所以「改了 agents.yaml 就以为线上生效」是错的：`seed_if_empty()` 只在空表时播种，
已经启动过的环境照旧读库里的旧人格。人格里修掉工具幻觉、去掉重复模板这类改动，
必须显式同步一次才会生效。

## 它不会做什么

- 不覆盖**人工编辑过**的人格（`updated_by` 不是 `seed:` 前缀）：这类只报 `skip_custom`，
  列出来交给人决定；确需覆盖时显式加 `--overwrite-custom`。
- 不改 `builtin` 标记、不删库里有而文件里没有的角色（那可能是管理员新建的）。

## 用法

    ./.venv/bin/python scripts/sync_builtin_roles.py            # 只看差异（默认 dry-run）
    ./.venv/bin/python scripts/sync_builtin_roles.py --apply    # 真的写库
    ./.venv/bin/python scripts/sync_builtin_roles.py --apply --overwrite-custom

写库后无需重启：服务端下次 `sync_roles()`（管理端保存人格 / 下次启动）即读到新人格。
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from forge import role_service          # noqa: E402
from forge.store import ForgeDB          # noqa: E402

_ACTION_LABEL = {
    "create": "新增",
    "update": "覆盖（种子所有）",
    "skip_same": "一致",
    "skip_custom": "跳过（已被人工编辑）",
}


def _print_rows(rows) -> None:
    width = max([len(r["role"]) for r in rows] + [4])
    print(f"{'角色'.ljust(width)}  {'动作':<18} 版本")
    print("-" * (width + 26))
    for r in rows:
        extra = f"  (updated_by={r.get('updated_by')})" if r.get("updated_by") else ""
        print(f"{r['role'].ljust(width)}  {_ACTION_LABEL.get(r['action'], r['action']):<18} "
              f"v{r['version']}{extra}")


async def _main(apply: bool, overwrite_custom: bool) -> int:
    db = ForgeDB()
    try:
        rows = await role_service.diff_seed(db)
    except Exception as e:
        print(f"连不上角色库（{type(e).__name__}: {e}）。\n"
              "请确认 SurrealDB 已启动（bash start.sh，默认 ws://127.0.0.1:8001/rpc），"
              "或先用 SURREALDB_URL / SURREAL_USER / SURREAL_PASS 指定目标库。", file=sys.stderr)
        return 2
    if not rows:
        print("agents.yaml 里没有可同步的角色定义。")
        return 1
    _print_rows(rows)
    todo = [r for r in rows if r["action"] in ("create", "update")
            or (r["action"] == "skip_custom" and overwrite_custom)]
    if not apply:
        print(f"\n[dry-run] 待写入 {len(todo)} 个角色；加 --apply 才会写库。")
        return 0
    if not todo:
        print("\n没有需要写入的角色。")
        return 0
    out = await role_service.apply_seed(db, overwrite_custom=overwrite_custom)
    print(f"\n已写入 {len(out['written'])} 个角色：{'、'.join(out['written'])}")
    skipped = [r["role"] for r in out["rows"] if r["action"] == "skip_custom"]
    if skipped:
        print("仍被跳过（人工编辑过，未覆盖）：" + "、".join(skipped)
              + "\n  如确需用文件覆盖，请加 --overwrite-custom，或到「角色管理」里手工改。")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="把 agents.yaml 的人格同步进 roles 表")
    ap.add_argument("--apply", action="store_true", help="真的写库（默认只打印差异）")
    ap.add_argument("--overwrite-custom", action="store_true",
                    help="连被人工编辑过的角色也覆盖（默认跳过）")
    args = ap.parse_args()
    raise SystemExit(asyncio.run(_main(args.apply, args.overwrite_custom)))
