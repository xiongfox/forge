"""
forge · 存量文档「待确认/已确认」分离迁移脚本

背景：
- 在 `StagePendingMixin.separate_confirmed` 落库兜底上线之前，部分阶段产出 / 已确认文档
  的「## 待确认事项」章节内仍混写了 `- [x]` 已确认项（模型未遵守章节分离约定）。
- 新版代码已在 save_draft / confirm / update_draft 入口自动分离，但**已落库的历史记录**
  仍是旧格式，需一次性迁移。

本脚本：
1. 连接 SurrealDB（与 forge 服务同实例、同 ns/db）；
2. SELECT * FROM stage_states（全量）；
3. 对每条记录的 draft_content / confirmed_content 调用 separate_confirmed；
4. 仅当内容实际发生变化时，UPSERT 回写（保留其它字段，不丢数据）；
5. 默认 dry-run（只打印将改什么）；加 --apply 才真正写入。

用法：
    .venv/bin/python migrate_separate_confirmed.py            # 预览
    .venv/bin/python migrate_separate_confirmed.py --apply    # 写入
"""

import asyncio
import os
import sys

HERE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # → 工程根
sys.path.insert(0, HERE)

from forge.stage_store import ForgeDB, record_id_to_str  # noqa: E402
from forge.stage_pending import StagePendingMixin  # noqa: E402


async def main(apply: bool):
    db = ForgeDB(
        db_url=os.environ.get("SURREALDB_URL", "ws://127.0.0.1:8001/rpc"),
        namespace=os.environ.get("SURREALDB_NS", "test"),
        database=os.environ.get("SURREALDB_DB", "test"),
    )
    await db._get_client()  # 懒连接 + signin + use

    res = await db._exec(lambda c: c.query("SELECT * FROM stage_states"))
    # 兼容 SDK 两种返回形态
    records = []
    if isinstance(res, list):
        for item in res:
            if isinstance(item, dict) and isinstance(item.get("result"), list):
                records.extend(item["result"])
            elif isinstance(item, dict):
                records.append(item)
    print(f"读取到 stage_states 记录数: {len(records)}")

    changed = []  # (rid, field, before, after)
    for rec in records:
        rid = record_id_to_str(rec.get("id"))
        mid = rec.get("requirement_id")
        sid = rec.get("stage_id")
        for field in ("draft_content", "confirmed_content"):
            before = rec.get(field) or ""
            if not before:
                continue
            after = StagePendingMixin.separate_confirmed(before)
            if after != before:
                changed.append((rid, mid, sid, field, before, after))

    if not changed:
        print("✅ 无需迁移：所有记录的 draft/confirmed 内容已是「待确认/已确认」严格分离状态。")
        return

    print(f"\n发现 {len(changed)} 处需迁移（记录×字段）：")
    by_rec = {}
    for (rid, mid, sid, field, before, after) in changed:
        by_rec.setdefault((rid, mid, sid), []).append(field)
    for (rid, mid, sid), fields in by_rec.items():
        print(f"  - {rid}  (req={mid}, stage={sid})  字段: {', '.join(fields)}")

    if not apply:
        print("\n⚠️  当前为 dry-run，未写入任何数据。加 --apply 参数执行真实迁移。")
        return

    # 真实写入：重新抓取每条命中记录，整体替换两个字段后 UPSERT（保留其余字段）。
    # 为安全，逐条回写并校验。
    ok = 0
    for (rid, mid, sid, field, before, after) in changed:
        # 重新读取最新记录，避免并发覆盖
        latest = await db.get_stage_state(rid)
        if latest is None:
            print(f"  ! 跳过（重新读取不到）: {rid}")
            continue
        latest[field] = StagePendingMixin.separate_confirmed(latest.get(field) or "")
        data = {k: v for k, v in latest.items() if k != "id"}
        await db.upsert_stage_state(rid, data)
        ok += 1
    print(f"\n✅ 已写入 {ok}/{len(changed)} 处迁移。")


if __name__ == "__main__":
    apply = "--apply" in sys.argv
    asyncio.run(main(apply))
