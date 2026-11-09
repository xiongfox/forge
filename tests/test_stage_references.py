"""需求级引用渲染与孤儿回收回归测试。

背景（P0 引用失配）：前端 RequirementReference 的 file 类型只存 `path` 字段，
旧渲染器（stage_references.build_requirement_references_block）读的却是
`text` / `file_name`——upload 机制下线后遗留的幽灵字段，全代码库无写入方。
导致 file 引用注入 prompt 时渲染成「【文件】xxx（）」：路径丢失、内容为空，
模型既读不到文件也无法按需取用（「参考资料」块形同虚设）。

背景（P1 孤儿引用）：引用列表删除走 CitationList 时会同步还原正文标记（正向
一致）；但用户直接编辑正文删掉 [文字](ref:<id>) 标记时列表不收敛，孤儿条目
持续注入每阶段 prompt（噪音 + token）。

本文件锁死：
1. file 引用注入必须带 path（执行器路径可真实读取）；
2. 旧 text 字段兼容保留且钳制长度（防大文本撑爆每阶段 prompt）；
3. purge_orphan_references 以正文标记为唯一事实源回收孤儿；
4. ForgeDB.update_requirement 改动正文时自动回收孤儿引用。
"""

import pytest

from forge.stage_references import (
    build_requirement_references_block,
    purge_orphan_references,
)


# ---------------------------------------------------------------------------
# P0：file 引用路径注入
# ---------------------------------------------------------------------------

def test_file_reference_injects_path():
    """file 引用必须把前端真实字段 path 注入 prompt（旧实现渲染成空括号）。"""
    rec = {"references": [{
        "id": "ref_1", "name": "支付接口文档", "kind": "file",
        "path": "/Users/x/docs/pay-api.md", "description": "扣款接口约定",
    }]}
    block = build_requirement_references_block(rec)
    assert "/Users/x/docs/pay-api.md" in block
    assert "支付接口文档" in block
    assert "扣款接口约定" in block
    assert "（）" not in block, "不应再出现空括号（幽灵字段渲染的痕迹）"


def test_file_reference_without_path_no_empty_parens():
    """无路径的历史数据：至少保住展示名，不再渲染成「【文件】x（）」。"""
    rec = {"references": [{"id": "ref_1", "name": "旧引用", "kind": "file"}]}
    block = build_requirement_references_block(rec)
    assert "旧引用" in block
    assert "（）" not in block


def test_url_reference_unchanged():
    """url 引为维持原语义：注入完整链接 + 说明。"""
    rec = {"references": [{
        "id": "ref_2", "name": "微信支付", "kind": "url",
        "url": "https://pay.weixin.qq.com", "description": "官方文档",
    }]}
    block = build_requirement_references_block(rec)
    assert "【链接】微信支付：https://pay.weixin.qq.com" in block
    assert "官方文档" in block


def test_legacy_text_field_clamped():
    """旧 text 字段（幽灵字段兼容）：有则保留并钳制到 500 字符，防大文本注入每阶段 prompt。"""
    rec = {"references": [{
        "id": "ref_3", "name": "大文本", "kind": "file",
        "path": "/tmp/a.md", "text": "x" * 2000,
    }]}
    block = build_requirement_references_block(rec)
    assert "x" * 500 in block
    assert "x" * 501 not in block
    assert "…（截断）" in block


def test_empty_or_missing_refs_return_empty_string():
    assert build_requirement_references_block(None) == ""
    assert build_requirement_references_block({}) == ""
    assert build_requirement_references_block({"references": []}) == ""


# ---------------------------------------------------------------------------
# P1：孤儿引用回收
# ---------------------------------------------------------------------------

REFS = [
    {"id": "ref_keep", "name": "保留", "kind": "file", "path": "/a.md"},
    {"id": "ref_orphan", "name": "孤儿", "kind": "url", "url": "https://x.com"},
]

CONTENT_MARKED = "正文 [扣款约定](ref:ref_keep) 其余内容。"


def test_purge_keeps_marked_drops_orphan():
    kept = purge_orphan_references(CONTENT_MARKED, REFS)
    assert [r["id"] for r in kept] == ["ref_keep"]


def test_purge_preserves_order():
    """保留条目的相对顺序不变（前端列表展示稳定）。"""
    content = "先 [b](ref:ref_orphan) 后 [a](ref:ref_keep)"
    kept = purge_orphan_references(content, REFS)
    assert [r["id"] for r in kept] == ["ref_keep", "ref_orphan"]


def test_purge_empty_content_drops_all():
    assert purge_orphan_references("", REFS) == []
    assert purge_orphan_references(None, REFS) == []


def test_purge_all_marked_keeps_all():
    content = "[a](ref:ref_keep) [b](ref:ref_orphan)"
    assert len(purge_orphan_references(content, REFS)) == 2


# ---------------------------------------------------------------------------
# P1 集成：ForgeDB.update_requirement 改动正文时自动回收孤儿
# ---------------------------------------------------------------------------

class _FakeForgeDB:
    """ForgeDB 的最小替身：只覆盖 update_requirement 依赖的三个方法，捕获 MERGE 数据。"""

    def __init__(self, existing):
        self.existing = existing      # get_requirement 返回值
        self.merged = None            # 捕获的 MERGE payload

    async def get_requirement(self, rid):
        return self.existing

    def _rid_obj(self, rid):
        return rid

    async def _q(self, query, params=None):
        self.merged = (params or {}).get("data")
        return []


async def _make_db(existing):
    from forge.stage_store import ForgeDB
    db = ForgeDB.__new__(ForgeDB)
    # 只替换行为依赖的方法，保留真实 update_requirement 逻辑
    #（_rid_obj 是类上的 staticmethod，__new__ 实例可直接解析，无需重绑）
    db.get_requirement = _FakeForgeDB(existing).get_requirement.__get__(db)
    captured = {}

    async def fake_q(query, params=None):
        captured["data"] = (params or {}).get("data")
        return []
    db._q = fake_q
    db._captured = captured
    return db


async def test_update_content_only_purges_orphans():
    """只更新正文（markers 已被手动删光）→ 孤儿引用被回收、有标记的保留。"""
    db = await _make_db({"id": "requirements:x", "references": REFS})
    await db.update_requirement("requirements:x", content="正文已无任何标记")
    data = db._captured["data"]
    assert data["content"] == "正文已无任何标记"
    assert data["references"] == [], "正文无标记时全部引用应被回收"


async def test_update_content_and_references_together():
    """编辑弹窗同传 content + references：以新正文标记回收，剩余原样写入。"""
    db = await _make_db({"id": "requirements:x"})
    await db.update_requirement(
        "requirements:x",
        content=CONTENT_MARKED,
        references=REFS,
    )
    data = db._captured["data"]
    assert [r["id"] for r in data["references"]] == ["ref_keep"]


async def test_update_no_orphans_does_not_rewrite_references():
    """无孤儿时不额外写 references 字段（references 未传入时保持既有值，避免无谓覆盖）。"""
    db = await _make_db({"id": "requirements:x",
                         "references": [REFS[0]]})  # 仅含已标记条目，无孤儿
    await db.update_requirement("requirements:x", content=CONTENT_MARKED)
    data = db._captured["data"]
    assert "references" not in data, "引用未变化时不应触发 references 覆写"
    assert data["content"] == CONTENT_MARKED


async def test_update_references_alone_skips_purge():
    """只传 references（正文未变）：保持原语义直接覆盖，不做标记校验。"""
    db = await _make_db({"id": "requirements:x", "references": []})
    await db.update_requirement("requirements:x", references=REFS)
    data = db._captured["data"]
    assert data["references"] == REFS
    assert "content" not in data
