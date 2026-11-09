"""诊断：某阶段（默认 plan）提示词 / 验收标准的实际生效来源。

forge 运行时提示词三级优先级（与运行时完全一致）：
  需求级覆盖(requirement_stage_overrides) > 全局自定义覆盖(stage_prompts 表)
  > sdlc.yaml 默认

现象：改了 config/sdlc.yaml 里的 plan 提示词 / 验收标准，重跑阶段却「没生效」——
最常见原因是 DB 里残留了 plan 的覆盖记录，把 sdlc.yaml 默认完全盖掉了。
本脚本用于发现并（可选）清理这类覆盖。

用法（在宿主机、用项目 venv 运行；确保 SurrealDB 在 127.0.0.1:8001 可达）：
  ./.venv/bin/python forge/diag_plan_override.py                 # 仅查看（不改动）
  ./.venv/bin/python forge/diag_plan_override.py --stage plan     # 指定阶段（默认 plan）
  ./.venv/bin/python forge/diag_plan_override.py --clear          # 清除该阶段的 DB 覆盖
  ./.venv/bin/python forge/diag_plan_override.py --clear --yes    # 免交互直接清除

连接参数读取顺序（与 ForgeDB 一致）：
  SURREALDB_URL（默认 ws://127.0.0.1:8001/rpc）/ SURREAL_USER（默认 root）/ SURREAL_PASS（默认 root）
  namespace / database 固定为 test / test。
"""
from __future__ import annotations

import asyncio
import os
import sys

try:
    from surrealdb import AsyncSurreal, RecordID
except ImportError:
    sys.stderr.write(
        "缺少依赖 surrealdb，请用项目 venv 运行：./.venv/bin/python forge/diag_plan_override.py\n"
    )
    sys.exit(2)


def parse_records(res):
    """兼容 surrealdb SDK 两种返回形态：扁平列表 / 旧式 [{result: [...]}]。"""
    records = []
    if isinstance(res, list):
        for item in res:
            if isinstance(item, dict) and isinstance(item.get("result"), list):
                records.extend(item["result"])
            elif isinstance(item, dict):
                records.append(item)
    return records


def record_id_to_str(v):
    if v is None:
        return ""
    if isinstance(v, str):
        return v
    tb = getattr(v, "table_name", None) or getattr(v, "tb", None)
    rid = getattr(v, "id", None)
    if tb is not None and rid is not None:
        return f"{tb}:{rid}"
    return str(v)


def rid_obj(rid: str) -> RecordID:
    table, _, ident = rid.partition(":")
    return RecordID(table, ident)


async def main(stage: str, clear: bool, yes: bool) -> int:
    db_url = os.environ.get("SURREALDB_URL", "ws://127.0.0.1:8001/rpc")
    user = os.environ.get("SURREAL_USER", "root")
    password = os.environ.get("SURREAL_PASS", "root")
    ns, db = "test", "test"

    print(f"连接 SurrealDB：{db_url}  ns/db={ns}/{db}  user={user}")
    client = AsyncSurreal(db_url)
    try:
        await client.connect()
        await client.signin({"username": user, "password": password})
        await client.use(ns, db)
    except Exception as e:  # noqa: BLE001
        sys.stderr.write(
            f"\n❌ 无法连接 SurrealDB：{e}\n"
            f"   请确认已在宿主机启动 SurrealDB（start.sh 会拉起 127.0.0.1:8001），\n"
            f"   且本脚本用宿主机 venv 运行（不要在隔离沙箱里跑）。\n"
        )
        return 3

    key = "main"  # doc 类阶段主提示词键

    # 1) 全局自定义覆盖（stage_prompts 表）
    res = await client.query(
        "SELECT * FROM stage_prompts WHERE stage_id = $sid AND key = $k",
        {"sid": stage, "k": key},
    )
    global_rec = parse_records(res)
    global_prompt = None
    if global_rec:
        global_prompt = global_rec[0].get("prompt")

    # 2) 需求级覆盖（requirement_stage_overrides 表，按 stage 列举）
    res = await client.query(
        "SELECT * FROM requirement_stage_overrides WHERE stage_id = $sid",
        {"sid": stage},
    )
    req_overrides = parse_records(res)

    # ---- 报告生效来源 ----
    print("\n================ 生效来源诊断 ================")
    print(f"目标阶段：{stage}（提示词键={key}）\n")

    if global_prompt:
        print("· 全局自定义覆盖(stage_prompts 表)：存在")
        snippet = (global_prompt or "").strip().replace("\n", " ")
        print(f"    {snippet[:120]}{'…' if len(snippet) > 120 else ''}")
    else:
        print("· 全局自定义覆盖(stage_prompts 表)：无")

    if req_overrides:
        print(f"\n· 需求级覆盖(requirement_stage_overrides)：{len(req_overrides)} 条")
        for r in req_overrides:
            rid = record_id_to_str(r.get("id"))
            req_id = r.get("requirement_id", "?")
            has_prompt = bool(isinstance(r.get("prompts"), dict) and r["prompts"].get(key))
            has_acc = r.get("acceptance") is not None
            flags = []
            if has_prompt:
                flags.append("提示词")
            if has_acc:
                flags.append("验收标准")
            if r.get("provider"):
                flags.append("供应商/模型")
            if r.get("skills") is not None:
                flags.append("技能")
            print(f"    - 需求 {req_id}  (记录 {rid})  覆盖项：{', '.join(flags) or '无'}")
    else:
        print("\n· 需求级覆盖(requirement_stage_overrides)：无")

    print("\n---- 结论 ----")
    if req_overrides or global_prompt:
        print(f"⚠️  存在 DB 级覆盖，sdlc.yaml 对「{stage}」阶段的默认提示词/验收标准【不会生效】。")
        print("    生效来源优先级：需求级覆盖 > 全局自定义覆盖 > sdlc.yaml 默认。")
        print("    要让自己改的 sdlc.yaml 生效，请清掉下面的覆盖（见 --clear），并重启后端加载新 yaml。")
    else:
        print(f"✅  无 DB 级覆盖，「{stage}」阶段的提示词/验收标准完全由 sdlc.yaml 默认提供。")
        print("    若重跑仍「没生效」，请确认：后端已重启（sdlc.yaml 启动时一次性加载）；")
        print("    以及前端看到的违规内容其实来自上游 research 文档（规划只能引用，无法改写上游）。")

    # ---- 清理 ----
    if clear:
        if not (req_overrides or global_prompt):
            print("\n无需清理：没有该阶段的 DB 覆盖记录。")
            await client.close()
            return 0
        if not yes:
            ans = input(
                f"\n⚠️  即将删除「{stage}」阶段在 stage_prompts 与 requirement_stage_overrides 中的"
                f"全部覆盖记录（共 {len(req_overrides) + (1 if global_prompt else 0)} 条）。\n"
                "输入 YES 确认："
            )
            if ans.strip() != "YES":
                print("已取消，未做任何改动。")
                await client.close()
                return 0
        # 删除全局自定义覆盖
        if global_prompt:
            await client.query(
                "DELETE FROM stage_prompts WHERE stage_id = $sid AND key = $k",
                {"sid": stage, "k": key},
            )
            print(f"✅ 已删除全局自定义覆盖 stage_prompts:{stage}_{key}")
        # 删除需求级覆盖
        for r in req_overrides:
            req_id = r.get("requirement_id")
            if not req_id:
                continue
            await client.query(
                "DELETE FROM requirement_stage_overrides WHERE requirement_id = $mid AND stage_id = $sid",
                {"mid": req_id, "sid": stage},
            )
        print(f"✅ 已删除 {len(req_overrides)} 条需求级覆盖（requirement_stage_overrides, stage={stage}）")
        print("\n下一步：重启后端（start.sh）以重新加载 sdlc.yaml，然后重跑该阶段。")

    await client.close()
    return 0


if __name__ == "__main__":
    stage = "plan"
    clear = False
    yes = False
    for a in sys.argv[1:]:
        if a == "--clear":
            clear = True
        elif a == "--yes":
            yes = True
        elif a.startswith("--stage="):
            stage = a.split("=", 1)[1]
        elif a in ("-h", "--help"):
            print(__doc__)
            sys.exit(0)
        else:
            sys.stderr.write(f"未知参数：{a}\n")
            sys.exit(1)
    sys.exit(asyncio.run(main(stage, clear, yes)))
