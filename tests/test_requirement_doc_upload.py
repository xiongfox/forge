"""「上传文档创建需求」回归测试（一步式 /from-doc + /doc 校验层）。

覆盖：
- 校验层：大小上限 / 二进制扩展名 / 空内容 / NUL / 非法 UTF-8；
- 一步式创建：创建主记录 + 落盘 + 协作人补齐 + 标题兜底；
- 原子性：落盘失败必须回滚主记录，绝不留「需求已建、文档没落盘」的半截状态；
- 既有 /doc 端点同样走校验层；
- 正文变更时同步重写已有 Markdown 文件；
- 路由注册：静态 POST 路径不能被 /{requirement_id} 遮蔽。
"""
import io
import json

import pytest
from fastapi import HTTPException
from starlette.datastructures import UploadFile
from starlette.requests import Request

import forge.api.requirements as req_mod


def _upload(name: str, data: bytes) -> UploadFile:
    return UploadFile(filename=name, file=io.BytesIO(data))


def _request(user_id="users:tester") -> Request:
    r = Request({
        "type": "http", "method": "POST", "path": "/", "scheme": "http",
        "headers": [], "query_string": b"", "server": ("test", 80),
        "client": ("test", 123),
    })
    r.state.user = {"id": user_id}
    return r


class FakeDB:
    """够用的内存替身：需求实体 + 文档路径 + 空的阶段模板表。"""

    def __init__(self):
        self.records = {}
        self.deleted = []

    async def create_requirement(self, rid, title, content, collaborators=None, clarification=None,
                                 owner=None, priority=None, due=None, status=None):
        rec = {
            "id": rid, "name": title, "content": content,
            "collaborators": list(collaborators or []),
            "doc_path": None, "doc_name": None,
            "owner": owner, "priority": priority, "due": due, "status": status or "open",
        }
        if clarification is not None:
            rec["clarification"] = clarification
        self.records[rid] = rec
        return dict(rec)

    async def get_requirement(self, rid):
        rec = self.records.get(rid)
        return dict(rec) if rec else None

    async def delete_requirement(self, rid):
        self.deleted.append(rid)
        self.records.pop(rid, None)
        return True

    async def list_requirements(self):
        return [dict(r) for r in self.records.values()]

    async def set_requirement_doc(self, rid, doc_path, doc_name):
        if rid in self.records:
            self.records[rid]["doc_path"] = doc_path
            self.records[rid]["doc_name"] = doc_name

    async def list_stage_templates(self):
        return []

    async def update_requirement(self, rid, **kwargs):
        rec = self.records.setdefault(rid, {"id": rid})
        for k, v in kwargs.items():
            if v is not None:
                rec[k] = v
        return dict(rec)


@pytest.fixture
def env(monkeypatch, tmp_path):
    fake = FakeDB()
    monkeypatch.setattr(req_mod, "db", fake)
    # 落盘目录指向临时目录，避免测试污染工程根 requirements/
    monkeypatch.setattr(req_mod, "REQUIREMENTS_DIR", tmp_path)
    return fake, tmp_path


# ---------------------------------------------------------------------------
# 1. 校验层
# ---------------------------------------------------------------------------
async def test_read_markdown_ok():
    text = "# 标题\n\n需求正文"
    assert await req_mod._read_requirement_markdown(
        _upload("requirement.md", text.encode("utf-8"))) == text


@pytest.mark.parametrize("name", ["PRD.pdf", "a.docx", "x.png", "x.xlsx"])
async def test_read_markdown_rejects_raw_binary(name):
    """原始 docx/pdf 必须先在浏览器侧转换，后端不接收二进制。"""
    with pytest.raises(HTTPException) as e:
        await req_mod._read_requirement_markdown(_upload(name, b"binary"))
    assert e.value.status_code == 400
    assert "不接收原始二进制文档" in e.value.detail


async def test_read_markdown_rejects_empty():
    with pytest.raises(HTTPException) as e:
        await req_mod._read_requirement_markdown(_upload("a.md", b"   \n"))
    assert "内容为空" in e.value.detail


async def test_read_markdown_rejects_nul_and_bad_utf8():
    with pytest.raises(HTTPException) as e:
        await req_mod._read_requirement_markdown(_upload("a.md", b"# ok\x00bad"))
    assert "二进制内容" in e.value.detail
    with pytest.raises(HTTPException) as e2:
        await req_mod._read_requirement_markdown(_upload("a.md", b"\xff\xfe"))
    assert "不是有效的 UTF-8" in e2.value.detail


async def test_read_markdown_enforces_size(monkeypatch):
    monkeypatch.setattr(req_mod, "MAX_REQ_DOC_BYTES", 8)
    with pytest.raises(HTTPException) as e:
        await req_mod._read_requirement_markdown(_upload("a.md", b"1234567890"))
    assert e.value.status_code == 400
    assert "上限" in e.value.detail


# ---------------------------------------------------------------------------
# 2. 一步式创建
# ---------------------------------------------------------------------------
async def test_from_doc_creates_record_and_doc_atomically(env):
    db, tmp = env
    md = "# PRD\n\n需求正文"
    res = await req_mod.create_requirement_from_doc(
        _request(), _upload("requirement.md", md.encode("utf-8")),
        title="订单导出优化",
        collaborators=json.dumps(["users:alice"]),
        source_name="PRD.docx",
    )
    assert res["success"] is True
    rid = res["requirement"]["id"]
    assert res["requirement"]["doc_name"] == "订单导出优化.md"
    assert (tmp / "订单导出优化.md").read_text(encoding="utf-8") == md
    assert db.records[rid]["content"] == md
    assert db.records[rid]["doc_path"] == "订单导出优化.md"
    # 创建者自动加入协作人（漏加会导致创建后需求从自己列表「消失」）
    assert set(db.records[rid]["collaborators"]) == {"users:alice", "users:tester"}


async def test_from_doc_title_falls_back_to_source_name(env):
    db, _ = env
    res = await req_mod.create_requirement_from_doc(
        _request(), _upload("requirement.md", "正文".encode("utf-8")),
        title="", collaborators="[]", source_name="需求说明书.docx",
    )
    assert res["requirement"]["name"] == "需求说明书"


async def test_from_doc_rejects_bad_collaborators(env):
    db, _ = env
    with pytest.raises(HTTPException) as e:
        await req_mod.create_requirement_from_doc(
            _request(), _upload("requirement.md", "正文".encode("utf-8")),
            title="T", collaborators="not-json", source_name="a.md",
        )
    assert e.value.status_code == 400
    assert "协作人员格式非法" in e.value.detail
    assert db.records == {}  # 校验在创建之前，不得留半截记录


async def test_from_doc_rolls_back_when_doc_write_fails(env, monkeypatch):
    db, _ = env

    async def boom(rid, md):
        raise OSError("disk full")

    monkeypatch.setattr(req_mod, "write_requirement_doc", boom)
    with pytest.raises(HTTPException) as e:
        await req_mod.create_requirement_from_doc(
            _request(), _upload("requirement.md", "正文".encode("utf-8")),
            title="T", collaborators="[]", source_name="a.md",
        )
    assert e.value.status_code == 500
    assert "已回滚创建" in e.value.detail
    assert db.records == {}
    assert len(db.deleted) == 1


# ---------------------------------------------------------------------------
# 3. 既有 /doc 端点与正文同步
# ---------------------------------------------------------------------------
async def test_upload_doc_endpoint_uses_same_validation(env, monkeypatch):
    async def allow(request, rid):
        return None

    monkeypatch.setattr(req_mod, "_require_requirement_access", allow)
    with pytest.raises(HTTPException) as e:
        await req_mod.upload_requirement_doc(
            "requirements:abc", _request(), _upload("PRD.pdf", b"%PDF-1.4"))
    assert e.value.status_code == 400


async def test_update_content_syncs_existing_doc_file(env, monkeypatch):
    db, tmp = env
    rid = "requirements:fixed"
    db.records[rid] = {
        "id": rid, "name": "支付改造", "content": "old",
        "collaborators": [], "doc_path": "支付改造.md", "doc_name": "支付改造.md",
    }
    (tmp / "支付改造.md").write_text("old", encoding="utf-8")

    async def allow(request, r):
        return None

    class Orch:
        async def mark_all_stages_stale(self, *a, **k):
            return 0

    monkeypatch.setattr(req_mod, "_require_requirement_access", allow)
    monkeypatch.setattr(req_mod, "orchestrator", Orch())
    monkeypatch.setattr(req_mod, "_spawn_snapshot_prefetch", lambda *a, **k: None)

    await req_mod.update_requirement(
        rid, req_mod.UpdateRequirementReq(content="new body"), _request())
    assert (tmp / "支付改造.md").read_text(encoding="utf-8") == "new body"


def test_from_doc_route_registered():
    from forge.server import app
    paths = app.openapi()["paths"]
    assert "post" in paths.get("/api/requirements/from-doc", {})
    assert "get" in paths.get("/api/requirements/{requirement_id}", {})
