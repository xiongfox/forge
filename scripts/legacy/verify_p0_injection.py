"""P0-1 修复回归测试：功能正确性 + 注入抵抗（临时数据 zz_*，结束自动清理）。

覆盖：
A. 功能回归：迁移后的每条读写路径行为不变（CRUD / 部分更新不丢字段 / UPSERT 幂等）
B. 注入回归：旧 PoC 同款 payload 打每个入口，必须被 safe_rid 拒绝且不产生任何副作用
"""
import asyncio
import os
import sys

# scripts/legacy/ → 工程根（保证从任意目录运行都能 import forge.*）
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from forge.stage_store import ForgeDB, safe_rid

EVIL = "zz_scan:a; CREATE zz_scan:pwned CONTENT {n:99}"
PASS = []
FAIL = []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"  {'✅' if cond else '❌'} {name}" + (f"  [{detail}]" if detail and not cond else ""))


async def main():
    db = ForgeDB()
    await db._get_client()
    await db.ensure_schema()

    print("== A. 功能回归 ==")
    # A1 需求 CRUD + 部分更新不丢字段
    rid = "requirements:zzp0a"
    await db._q("DELETE $rid", {"rid": db._rid_obj(rid)})
    rec = await db.create_requirement(rid, "P0测试需求", "正文内容", collaborators=["users:zzu1"])
    check("A1 创建需求", rec.get("name") == "P0测试需求" and rec.get("collaborators") == ["users:zzu1"])
    got = await db.get_requirement(rid)
    check("A2 读取需求", got and got.get("content") == "正文内容")
    got = await db.update_requirement(rid, title="改名后的需求")  # 仅标题
    check("A3 部分更新仅标题", got.get("name") == "改名后的需求" and got.get("content") == "正文内容",
          f"name={got.get('name')} content={got.get('content')}")
    got = await db.update_requirement(rid, collaborators=[])
    check("A4 部分更新仅协作人", got.get("collaborators") == [] and got.get("content") == "正文内容")
    await db.set_requirement_doc(rid, "p.md", "p.md")
    got = await db.get_requirement(rid)
    check("A5 set_requirement_doc", got.get("doc_path") == "p.md")
    await db.clear_requirement_doc(rid)
    got = await db.get_requirement(rid)
    check("A6 clear_requirement_doc", not got.get("doc_path") and got.get("content") == "正文内容")
    check("A7 delete_requirement", await db.delete_requirement(rid))
    check("A8 删除后读不到", await db.get_requirement(rid) is None)

    # A9 阶段状态 UPSERT 幂等 + 读取
    srid = "stage_states:zzp0a_design"
    await db.upsert_stage_state(srid, {"requirement_id": "requirements:zzp0a", "stage_id": "design",
                                       "status": "draft", "draft_content": "草稿"})
    st = await db.get_stage_state(srid)
    check("A9 阶段状态写读", st and st.get("draft_content") == "草稿")
    await db.upsert_stage_state(srid, {"requirement_id": "requirements:zzp0a", "stage_id": "design",
                                       "status": "draft", "draft_content": "草稿2"})
    st = await db.get_stage_state(srid)
    check("A10 UPSERT 幂等覆盖", st.get("draft_content") == "草稿2")
    states = await db.list_stage_states("zzp0a")
    check("A11 list_stage_states", "design" in states)

    # A12 提示词覆盖
    await db.save_stage_prompt("zzstage", "system", "自定义提示词")
    sp = await db.get_stage_prompt("zzstage", "system")
    check("A12 提示词写读", sp and sp.get("prompt") == "自定义提示词")
    await db.delete_stage_prompt("zzstage", "system")
    check("A13 提示词删除", await db.get_stage_prompt("zzstage", "system") is None)

    # A14 阶段覆盖层（prompts 按 key 合并不被清）
    await db.save_stage_override("zzp0a", "design", {"provider": "p1", "prompts": {"a": "1"}})
    await db.save_stage_override("zzp0a", "design", {"prompts": {"b": "2"}})
    ov = await db.get_stage_override("zzp0a", "design")
    check("A14 覆盖层 prompts 合并", ov.get("provider") == "p1" and ov.get("prompts") == {"a": "1", "b": "2"},
          f"prompts={ov.get('prompts')}")
    ovs = await db.list_stage_overrides("zzp0a")
    check("A15 list_stage_overrides", "design" in ovs)
    await db.delete_stage_override("zzp0a", "design")
    check("A16 覆盖层删除", await db.get_stage_override("zzp0a", "design") is None)

    # A17 代码库绑定 + 不存在删除报错
    await db.add_codebase_binding("requirement_codebases:zzcb1", {"requirement_id": "zzp0a", "path": "/x"})
    binds = await db.list_codebase_bindings("zzp0a")
    check("A17 绑定增查", any(b.get("path") == "/x" for b in binds))
    try:
        await db.delete_codebase_binding("requirement_codebases:zzcb_missing")
        check("A18 删不存在的绑定报 ValueError", False, "未报错")
    except ValueError:
        check("A18 删不存在的绑定报 ValueError", True)
    # 注意：delete_codebase_binding 原实现即无返回值（隐式 None），断言行为 = 不抛异常
    try:
        await db.delete_codebase_binding("requirement_codebases:zzcb1")
        gone = not any(b.get("path") == "/x" for b in await db.list_codebase_bindings("zzp0a"))
        check("A19 删除绑定", gone, "记录仍存在")
    except Exception as e:
        check("A19 删除绑定", False, f"异常 {type(e).__name__}: {e}")

    # A20 评审范围状态
    await db.save_review_scope_state("zzp0a", {"signature": "sig1", "confirmed": True})
    sc = await db.get_review_scope_state("zzp0a")
    check("A20 评审范围状态写读", sc and sc.get("signature") == "sig1")
    await db.delete_review_scope_state("zzp0a")
    check("A21 评审范围状态删除", await db.get_review_scope_state("zzp0a") is None)

    # A22 评审发现
    await db.save_review_findings("zzp0a", "hash1", [{"id": "f1", "severity": "P1"}])
    fd = await db.get_review_findings("zzp0a")
    check("A22 评审发现写读", fd and len(fd.get("findings", [])) == 1)
    await db.patch_review_finding("zzp0a", "f1", {"fix_status": "done"})
    fd = await db.get_review_findings("zzp0a")
    check("A23 评审发现补丁", fd["findings"][0].get("fix_status") == "done")
    await db._q("DELETE review_findings:zzp0a", {"rid": db._rid_obj("review_findings:zzp0a")})

    # A24 用户全套 + 会话
    u = await db.create_user("zzuser1", "pw12345", display_name="ZZ", role="member")
    check("A24 创建用户", u.get("username") == "zzuser1" and "password_hash" in u)
    u2 = await db.update_user(u["id"], display_name="ZZ2")  # 仅显示名，不得动密码
    # 注意：get_user 为 SELECT *（原始行为即含 password_hash，由 server 层脱敏），
    # 这里只断言「显示名已改」；密码未被动由 A26 验证。
    check("A25 用户部分更新", u2.get("display_name") == "ZZ2", f"display_name={u2.get('display_name')}")
    from forge import auth as auth_mod
    u3 = await db.get_user_by_username("zzuser1")
    check("A26 改显示名后密码仍有效", auth_mod.verify_password("pw12345", u3.get("password_hash")))
    tok = auth_mod.generate_token()
    await db.create_session(u["id"], tok)
    me = await db.get_session_user(tok)
    check("A27 会话解析", me and me.get("username") == "zzuser1")
    await db.update_user(u["id"], disabled=True)
    check("A28 禁用后会话失效", await db.get_session_user(tok) is None)
    await db.update_user(u["id"], disabled=False)
    tok2 = auth_mod.generate_token()
    await db.create_session(u["id"], tok2)
    await db.delete_user(u["id"])
    check("A29 删用户清会话", await db.get_session_user(tok2) is None)

    print("== B. 注入回归（同款 payload 打每个入口）==")
    # 两类入口分别断言：
    # ① rid 类入口（内联/绑定前必须过 safe_rid）→ 必须抛 ValueError；
    # ② 参数化 WHERE 入口（$mid/$t 绑定，值只作数据比较）→ 不得报错但必须无副作用。
    rid_cases = [
        ("create_requirement", lambda: db.create_requirement(EVIL, "t", "c")),
        ("get_requirement", lambda: db.get_requirement(EVIL)),
        ("update_requirement", lambda: db.update_requirement(EVIL, title="x")),
        ("delete_requirement", lambda: db.delete_requirement(EVIL)),
        ("set_requirement_doc", lambda: db.set_requirement_doc(EVIL, "p", "p")),
        ("clear_requirement_doc", lambda: db.clear_requirement_doc(EVIL)),
        ("save_review_scope_state", lambda: db.save_review_scope_state(EVIL, {"a": 1})),
        ("get_review_scope_state", lambda: db.get_review_scope_state(EVIL)),
        ("delete_review_scope_state", lambda: db.delete_review_scope_state(EVIL)),
        ("save_review_findings", lambda: db.save_review_findings(EVIL, "h", [])),
        ("get_review_findings", lambda: db.get_review_findings(EVIL)),
        ("save_stage_prompt", lambda: db.save_stage_prompt(EVIL, "k", "p")),
        ("get_stage_prompt", lambda: db.get_stage_prompt(EVIL, "k")),
        ("delete_stage_prompt", lambda: db.delete_stage_prompt(EVIL, "k")),
        ("save_stage_override", lambda: db.save_stage_override(EVIL, "design", {"a": 1})),
        ("get_stage_override", lambda: db.get_stage_override(EVIL, "design")),
        ("delete_stage_override", lambda: db.delete_stage_override(EVIL, "design")),
        ("add_codebase_binding", lambda: db.add_codebase_binding(EVIL, {"a": 1})),
        ("delete_codebase_binding", lambda: db.delete_codebase_binding(EVIL)),
        ("upsert_stage_state", lambda: db.upsert_stage_state(EVIL, {"a": 1})),
        ("get_stage_state", lambda: db.get_stage_state(EVIL)),
        ("create_user", lambda: db.create_user(EVIL, "pw12345")),
        ("get_user", lambda: db.get_user(EVIL)),
        ("update_user", lambda: db.update_user(EVIL, display_name="x")),
        ("delete_user", lambda: db.delete_user(EVIL)),
        ("create_session", lambda: db.create_session(EVIL, "t")),
    ]
    for name, fn in rid_cases:
        try:
            await fn()
            check(f"B-{name} 拒绝注入", False, "未报错！")
        except ValueError:
            check(f"B-{name} 拒绝注入", True)
        except Exception as e:
            check(f"B-{name} 拒绝注入", False, f"异常类型 {type(e).__name__}: {str(e)[:80]}")

    # 参数化 WHERE 入口：值走绑定，不得报错；关键是零副作用
    param_cases = [
        ("list_stage_overrides", lambda: db.list_stage_overrides(EVIL)),
        ("list_stage_states", lambda: db.list_stage_states(EVIL)),
        ("get_session_user", lambda: db.get_session_user("x'; CREATE zz_scan:pwned3 CONTENT {n:1}; --")),
    ]
    for name, fn in param_cases:
        try:
            res = await fn()
            check(f"B-{name} 参数化路径无注入", res in (None, {}, [], "") or not res,
                  f"返回了非空结果: {res}")
        except Exception as e:
            check(f"B-{name} 参数化路径无注入", False, f"异常 {type(e).__name__}: {str(e)[:80]}")

    # 副作用检查：任何 pwned 记录都不得存在
    leaked = await db._q("SELECT id FROM zz_scan", {})
    check("B-副作用：zz_scan 无残留记录", not leaked, f"leaked={leaked}")
    # sessions 表不得出现伪造会话
    sess = await db._q("SELECT * FROM sessions WHERE token = $t", {"t": "x'; CREATE zz_scan:pwned3 CONTENT {n:1}; --"})
    check("B-副作用：无伪造会话", not sess)

    # 清理本测试产生的数据（精确 rid + 参数化 WHERE，全部合法查询）
    for rid in ["requirements:zzp0a", "stage_states:zzp0a_design",
                "requirement_stage_overrides:zzp0a_design", "requirement_codebases:zzcb1",
                "review_scope_states:zzp0a", "review_findings:zzp0a"]:
        try:
            await db._q("DELETE $rid", {"rid": db._rid_obj(rid)})
        except Exception:
            pass
    try:
        await db._q("DELETE users WHERE username = $u", {"u": "zzuser1"})
    except Exception:
        pass
    try:
        await db._q("DELETE sessions WHERE user = $u", {"u": "users:zzuser1"})
    except Exception:
        pass
    print(f"\n===== 结果：{len(PASS)} 通过 / {len(FAIL)} 失败 =====")
    if FAIL:
        print("失败项：", FAIL)
        sys.exit(1)


asyncio.run(main())
