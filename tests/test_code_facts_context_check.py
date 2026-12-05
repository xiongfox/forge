"""构建前核对设计《上下文文件引用清单》（P2-c）——只提示，不新增 409 门。

设计写下这些路径时它们多半是真的；**失效发生在之后**：另一系统的构建合入、重构挪目录、
人工改名。等到执行器开工才发现「按设计加载的那份文件根本不存在」，轻则模型自己 grep 半天，
重则它按设计里的路径新建一个同名文件——把既有实现盖掉。

所以核在 build 运行前（此刻的磁盘就是执行器要面对的状态），且**不拦**：清单少一个文件不等于
这次改造做不下去，做成硬门禁只会让用户为一个提示反复点确认。
"""

import asyncio

import pytest

from forge.facts.common import extract_context_files
from forge.facts.service import CodeFactsService
from conftest import CB_ORDER, CB_PAY

ORDER = "order-core/src/main/java/com/x/order/service/OrderService.java"
AUDIT = "order-core/src/main/java/com/x/order/audit/AuditLogHandler.java"
GHOST = "order-core/src/main/java/com/x/order/risk/RiskGateService.java"
PAY_FILE = "pay-core/src/main/java/com/x/pay/controller/RefundController.java"

_BODY = ("package com.x.order;\n\npublic class {cls} {{\n"
         "    public String {meth}(String no) {{ return no; }}\n}}\n")


class _State:
    def __init__(self, docs=None):
        self.docs = dict(docs or {})

    async def get_state(self, rid, sid, cb=None):
        return self.docs.get((sid, cb), {})

    async def _persist(self, rid, sid, st, cb=None):
        self.docs[(sid, cb)] = st


class _Cfg(dict):
    def __init__(self, *a, enabled=True, mode="consume", **kw):
        super().__init__(*a, **kw)
        self._enabled = enabled
        self._mode = mode

    def facts_enabled(self):
        return self._enabled

    def facts_int(self, key, default, minimum=0):
        return int(self.get(key, default))

    def facts_policy_value(self, key, default=None):
        return self.get(key, default)

    def facts_mode(self, stage_id, stage=None):
        return self._mode

    def facts_granularity(self, stage_id, stage=None):
        return "symbol"

    def facts_source_stages(self):
        return ["research"]


def _write(root, rel):
    fp = root / rel
    fp.parent.mkdir(parents=True, exist_ok=True)
    fp.write_text(_BODY.format(cls=fp.stem, meth="handle"), encoding="utf-8")
    return fp


def _doc(lines):
    return ("# 技术方案\n\n## 模块改动点\n- 扩展 OrderService\n\n"
            "## 上下文文件引用清单\n" + "".join(f"- {x}\n" for x in lines)
            + "\n## 前端原型\n略\n")


def _svc(tmp_path, doc, bindings=None, cfg=None, research=""):
    order_root = tmp_path / "order-svc"
    (order_root / "order-core").mkdir(parents=True, exist_ok=True)
    _write(order_root, ORDER)
    _write(order_root, AUDIT)
    binds = bindings or [
        {"id": CB_ORDER, "name": "订单系统", "short_name": "订单",
         "local_path": str(order_root), "git_url": "g", "branch": "main"}]
    state = _State({("research", CB_ORDER): {"draft_content": research}} if research else {})
    # 空的 _Cfg 是 falsy dict：`cfg or _Cfg()` 会把 mode="off" 这类关掉的重置成默认
    svc = CodeFactsService(state=state, config=_Cfg() if cfg is None else cfg,
                           bindings=lambda rid: binds, ledger_entries=lambda rid: [])
    return order_root, state, svc


# ---------------------------------------------------------------------------
# ① 章节抽取
# ---------------------------------------------------------------------------

def test_only_the_context_section_is_read(tmp_path):
    doc = _doc([ORDER]) + f"\n## 其它\n- 参考 {GHOST}\n"
    assert extract_context_files(doc) == [ORDER], extract_context_files(doc)


def test_absolute_relative_and_bare_filename_all_count():
    doc = _doc(["/Users/me/repos/order-svc/" + ORDER, AUDIT, "RefundController.java"])
    got = extract_context_files(doc)
    assert got == ["/Users/me/repos/order-svc/" + ORDER, AUDIT,
                   "RefundController.java"], got


def test_numbered_list_and_code_marks_are_stripped():
    doc = ("## 上下文文件引用清单\n\n"
           f"1. `{ORDER}`\n2. `{AUDIT}`\n3. 待补：需要人工确认\n")
    assert extract_context_files(doc) == [ORDER, AUDIT], extract_context_files(doc)


def test_absolute_path_with_spaces_is_kept_whole():
    """仓库目录名带空格是常态：路径被空格截断会把真文件全判成失效。"""
    p = "/Users/me/My Repos/order-svc/" + ORDER
    assert extract_context_files(_doc([p])) == [p], extract_context_files(_doc([p]))


def test_two_spaced_paths_on_one_line_do_not_merge():
    """一行两条带空格的路径，不能粘成一条假路径（那会凭空多出一条「不存在」）。"""
    a = "/Users/me/My Repos/order-svc/" + ORDER
    b = "/Users/me/My Repos/order-svc/" + AUDIT
    assert extract_context_files(_doc([f"{a} {b}"])) == [a], \
        extract_context_files(_doc([f"{a} {b}"]))


def test_trailing_words_after_spaced_path_are_dropped():
    p = "/Users/me/My Repos/order-svc/" + ORDER
    got = extract_context_files(_doc([f"{p} 用于校验下单"]))
    assert got == [p], got


def test_member_reference_is_not_a_file(tmp_path):
    """`OrderService.create` 是成员引用，不是加载目标：混进来会把正常写法判成失效。"""
    doc = "## 上下文文件引用清单\n\n- OrderService.create 入口\n"
    assert extract_context_files(doc) == [], extract_context_files(doc)


# ---------------------------------------------------------------------------
# ② 核对结论
# ---------------------------------------------------------------------------

def test_missing_file_reported_existing_one_not(tmp_path):
    order_root, state, svc = _svc(tmp_path, _doc([ORDER, GHOST]))
    res = asyncio.run(svc.build_context_check("req", design_text=_doc([ORDER, GHOST])))
    assert res["checked"] is True and res["skipped"] == "", res
    assert res["hit"] == 1 and res["total"] == 2, res
    assert [g["path"] for g in res["gone"]] == [GHOST], res["gone"]
    assert res["gone"][0]["reason"] == "路径在绑定的代码库中不存在", res["gone"]


def test_absolute_path_maps_back_to_the_binding_repo(tmp_path):
    """提示词要的就是绝对路径：不能因为前缀是本地目录就一律判失效。"""
    order_root, state, svc = _svc(tmp_path, "")
    res = asyncio.run(svc.build_context_check(
        "req", design_text=_doc([str(order_root / ORDER)])))
    assert res["gone"] == [], res
    assert res["hit"] == 1, res


def test_bare_filename_resolves_only_when_unique(tmp_path):
    order_root, state, svc = _svc(tmp_path, "")
    ok = asyncio.run(svc.build_context_check("req", design_text=_doc(["OrderService.java"])))
    assert ok["gone"] == [], ok
    dup_root = tmp_path / "other"
    _write(dup_root, "order-core/src/main/java/com/x/order/service/OrderService.java")
    (dup_root / "misc").mkdir(parents=True, exist_ok=True)
    _write(dup_root / "misc", "x/OrderService.java")
    binds2 = [{"id": CB_ORDER, "name": "订单", "local_path": str(dup_root),
               "git_url": "g", "branch": "main"}]
    _, _, svc2 = _svc(tmp_path, "", bindings=binds2)
    amb = asyncio.run(svc2.build_context_check("req", design_text=_doc(["OrderService.java"])))
    assert [g["path"] for g in amb["gone"]] == ["OrderService.java"], amb
    assert "无法唯一定位" in amb["gone"][0]["reason"], amb["gone"]


def test_other_system_files_are_skipped_in_single_system_build(tmp_path):
    pay_root = tmp_path / "pay-svc"
    _write(pay_root, PAY_FILE)
    order_root, state, svc = _svc(tmp_path, "", bindings=[
        {"id": CB_ORDER, "name": "订单系统", "local_path": str(tmp_path / "order-svc"),
         "git_url": "g1", "branch": "main"},
        {"id": CB_PAY, "name": "支付系统", "local_path": str(pay_root),
         "git_url": "g2", "branch": "main"}])
    res = asyncio.run(svc.build_context_check(
        "req", design_text=_doc([str(pay_root / PAY_FILE)]), codebase_id=CB_ORDER))
    assert res["total"] == 0 and res["gone"] == [], res


def test_unlisted_but_existing_file_is_counted_not_flagged(tmp_path):
    """文件在仓库里、只是没进事实清单：提示「按清单外文件处理」，不算失效。"""
    order_root, state, svc = _svc(tmp_path, "", research=f"- 证据：{ORDER}:3(OrderService)\n")
    asyncio.run(svc.derive("req"))
    res = asyncio.run(svc.build_context_check("req", design_text=_doc([ORDER, AUDIT])))
    assert res["hit"] == 2 and res["listed"] == 1 and res["unlisted"] == 1, res
    assert res["gone"] == [] and res["text"] == "", res["text"]


def test_nothing_to_say_yields_no_block(tmp_path):
    order_root, state, svc = _svc(tmp_path, _doc([ORDER]))
    res = asyncio.run(svc.build_context_check("req", design_text=_doc([ORDER])))
    assert res["gone"] == [] and res["text"] == "", res


def test_notice_words_the_action(tmp_path):
    order_root, state, svc = _svc(tmp_path, "")
    res = asyncio.run(svc.build_context_check("req", design_text=_doc([GHOST])))
    txt = res["text"]
    assert "不阻断本次构建" in txt, txt
    assert GHOST in txt, txt
    assert "不要**因为设计里写了它" in txt, txt   # 最危险的失败模式要点名


def test_disabled_or_unreadable_means_no_verdict(tmp_path):
    order_root, state, svc = _svc(tmp_path, "", cfg=_Cfg(mode="off"))
    res = asyncio.run(svc.build_context_check("req", design_text=_doc([GHOST])))
    assert res["checked"] is False and res["skipped"] == "disabled", res

    _, _, svc2 = _svc(tmp_path, "")
    empty = asyncio.run(svc2.build_context_check("req", design_text="# 设计\n没有那一章\n"))
    assert empty["skipped"] == "no_context_section", empty

    _, _, svc3 = _svc(tmp_path, "", bindings=[
        {"id": CB_ORDER, "name": "订单", "local_path": "", "git_url": "g", "branch": "main"}])
    norepo = asyncio.run(svc3.build_context_check("req", design_text=_doc([GHOST])))
    assert norepo["checked"] is False and norepo["skipped"] == "no_bindings", norepo


def test_missing_files_capped_in_the_block(tmp_path):
    order_root, state, svc = _svc(tmp_path, "")
    ghosts = [f"order-core/src/main/java/com/x/order/g/G{i}.java" for i in range(12)]
    res = asyncio.run(svc.build_context_check("req", design_text=_doc(ghosts),
                                             max_listed=5))
    assert len(res["gone"]) == 12, res
    assert res["text"].count("- `") == 5, res["text"]
    assert "另有 7 条" in res["text"], res["text"]


# ---------------------------------------------------------------------------
# ③ 接线：占位符必须真的在模板里
# ---------------------------------------------------------------------------

def test_build_template_carries_the_placeholder():
    from pathlib import Path
    tpl = (Path(__file__).resolve().parents[1] / "config" / "stage_content"
           / "build.prompt.md").read_text(encoding="utf-8")
    assert "{context_file_check}" in tpl, tpl

    from forge.prompts_service import SYSTEM_PLACEHOLDERS
    assert "context_file_check" in SYSTEM_PLACEHOLDERS, \
        "缺登记 → 自定义提示词丢该占位符时不会被补回，核对静默失效"


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
