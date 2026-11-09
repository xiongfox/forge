"""URL 引用快照（服务端预取 + 快照缓存）回归测试。

覆盖三层：
1. SSRF 防护矩阵：scheme 白名单 + 环回/私网/链路本地 IP 黑名单（服务器上有
   持密钥的 LiteLLM/SurrealDB，不得被引用 URL 打穿内网）；
2. 抓取与抽取：HTML→文本、体量钳制、失败留痕；
3. 注入与落库：prompt 注入快照正文（钳 2000）、失败标注、ForgeDB 快照写回。
"""

import httpx
import pytest

from forge import url_snapshot as us
from forge.stage_references import build_requirement_references_block


# ---------------------------------------------------------------------------
# 1. SSRF 防护矩阵
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("url", [
    "http://127.0.0.1:8001/sql",          # 环回（SurrealDB 端口）
    "http://localhost:4000/health",        # localhost（LiteLLM 端口）
    "http://[::1]/x",                      # IPv6 环回
    "http://10.1.2.3/x",                   # 私网 A 类
    "http://172.20.0.5/x",                 # 私网 B 类
    "http://192.168.1.1/x",            # 私网 C 类（RFC1918 示例）
    "http://169.254.169.254/latest/meta-data",  # 云厂商 metadata（链路本地）
    "file:///etc/passwd",                  # 非 http scheme
    "ftp://example.com/x",
    "https://user:pass@internal.host.local/x" if False else "http://api.internal/x",  # .internal
])
def test_ssrf_blocked(url):
    assert us.is_fetchable_url(url) is False, url


@pytest.mark.parametrize("url", [
    "https://93.184.216.34/doc",           # 字面公网 IP（不触发 DNS，测试离线可跑）
    "https://8.8.8.8/x",
])
def test_ssrf_allows_public(url):
    assert us.is_fetchable_url(url) is True, url


def test_ssrf_unresolvable_host_is_not_fetchable():
    # 解析失败的域名视为不可抓（保守），fetch_snapshot 会留痕 failed
    assert us.is_fetchable_url("https://no-such-host.invalid/x") is False


# ---------------------------------------------------------------------------
# 2. 抓取与抽取
# ---------------------------------------------------------------------------

def test_html_to_text_strips_noise():
    html = """<html><head><style>.x{color:red}</style></head>
    <body><script>alert(1)</script><!-- comment -->
    <p>你好 世界</p><div>第二段</div><ul><li>条目A</li></ul></body></html>"""
    text = us.html_to_text(html)
    assert "alert" not in text and "color:red" not in text and "comment" not in text
    assert "你好 世界" in text
    assert "第二段" in text and "条目A" in text


def _patch_client(monkeypatch, handler):
    """把 url_snapshot 内部创建的 httpx.AsyncClient 换成带 MockTransport 的。"""

    class _Patched(httpx.AsyncClient):
        def __init__(self, **kw):
            kw["transport"] = httpx.MockTransport(handler)
            super().__init__(**kw)

    monkeypatch.setattr(httpx, "AsyncClient", _Patched)


async def test_fetch_snapshot_ok_html(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html><body><p>扣款接口：POST /api/deduct</p></body></html>",
                              headers={"content-type": "text/html; charset=utf-8"})

    _patch_client(monkeypatch, handler)
    snap = await us.fetch_snapshot("https://93.184.216.34/api-doc")
    assert snap["status"] == "ok"
    assert "POST /api/deduct" in snap["content"]
    assert snap["content_type"] == "text/html"
    assert snap["fetched_at"] and snap["original_chars"] > 0


async def test_fetch_snapshot_size_clamp(monkeypatch):
    big = "<p>" + "x" * (us.MAX_SNAPSHOT_CHARS + 5000) + "</p>"

    def handler(request):
        return httpx.Response(200, text=f"<html><body>{big}</body></html>",
                              headers={"content-type": "text/html"})

    _patch_client(monkeypatch, handler)
    snap = await us.fetch_snapshot("https://93.184.216.34/big")
    assert snap["status"] == "ok"
    assert len(snap["content"]) <= us.MAX_SNAPSHOT_CHARS + 10
    assert snap["content"].endswith("…（截断）")


async def test_fetch_snapshot_network_failure(monkeypatch):
    def handler(request):
        raise httpx.ConnectError("connection refused")

    _patch_client(monkeypatch, handler)
    snap = await us.fetch_snapshot("https://93.184.216.34/x")
    assert snap["status"] == "failed"
    assert "ConnectError" in snap["error"]
    assert snap["content"] == "" and snap["fetched_at"]


async def test_fetch_snapshot_ssrf_blocked_no_network():
    """SSRF 命中：不发起任何请求，直接 failed 留痕。"""
    snap = await us.fetch_snapshot("http://127.0.0.1:8001/sql")
    assert snap["status"] == "failed"
    assert "内网" in snap["error"] or "不可抓取" in snap["error"]


def test_refs_needing_snapshot_matrix():
    refs = [
        {"id": "a", "kind": "url", "url": "https://93.184.216.34/a"},                       # 缺 → 需预取
        {"id": "b", "kind": "url", "url": "https://93.184.216.34/b",
         "snapshot": {"status": "ok", "content": "已缓存"}},                                  # 有 → 跳过
        {"id": "c", "kind": "url", "url": "https://93.184.216.34/c",
         "snapshot": {"status": "failed", "error": "超时"}},                                  # 失败留痕 → 不自动重试
        {"id": "d", "kind": "file", "path": "/x.md"},                                        # 非 url → 跳过
    ]
    need = [r["id"] for r in us.refs_needing_snapshot(refs)]
    assert need == ["a"]


# ---------------------------------------------------------------------------
# 3. 注入与落库
# ---------------------------------------------------------------------------

def _url_ref(snapshot=None):
    r = {"id": "ref_u", "name": "微信支付文档", "kind": "url", "url": "https://pay.example.com/wiki"}
    if snapshot is not None:
        r["snapshot"] = snapshot
    return r


def test_injection_with_snapshot_includes_content_clamped():
    snap = {"status": "ok", "content": "y" * 5000, "fetched_at": "2026-10-31T18:00:00",
            "original_chars": 5000}
    block = build_requirement_references_block({"references": [_url_ref(snap)]})
    assert "y" * 2000 in block
    assert "y" * 2001 not in block
    assert "服务端快照 2026-10-31" in block
    assert "原文约 5000 字符" in block
    assert "https://pay.example.com/wiki" in block


def test_injection_failed_snapshot_notes_error():
    snap = {"status": "failed", "error": "ConnectError: refused", "content": ""}
    block = build_requirement_references_block({"references": [_url_ref(snap)]})
    assert "快照获取失败" in block and "ConnectError" in block
    assert "（服务端尚未抓取快照）" not in block


def test_injection_without_snapshot_hints_pending():
    block = build_requirement_references_block({"references": [_url_ref()]})
    assert "（服务端尚未抓取快照）" in block
    assert "https://pay.example.com/wiki" in block


async def test_update_reference_snapshot_persists():
    """快照写回：按 ref_id 替换 snapshot 字段并 MERGE 落库。"""
    from forge.stage_store import ForgeDB
    db = ForgeDB.__new__(ForgeDB)
    refs = [_url_ref(), {"id": "ref_f", "kind": "file", "path": "/a.md"}]

    async def fake_get(rid):
        return {"id": rid, "references": refs}
    db.get_requirement = fake_get
    captured = {}

    async def fake_q(query, params=None):
        captured["data"] = (params or {}).get("data")
        return []
    db._q = fake_q

    snap = {"status": "ok", "content": "正文", "fetched_at": "2026-10-31T18:00:00"}
    await db.update_reference_snapshot("requirements:x", "ref_u", snap)
    assert captured["data"]["references"][0]["snapshot"] == snap
    assert "snapshot" not in captured["data"]["references"][1]


async def test_update_reference_snapshot_missing_ref_silent():
    """ref 已被删除（竞态）：静默不写，后台任务不炸。"""
    from forge.stage_store import ForgeDB
    db = ForgeDB.__new__(ForgeDB)
    refs = [{"id": "ref_f", "kind": "file", "path": "/a.md"}]

    async def fake_get(rid):
        return {"id": rid, "references": refs}
    db.get_requirement = fake_get
    called = {"n": 0}

    async def fake_q(query, params=None):
        called["n"] += 1
        return []
    db._q = fake_q

    await db.update_reference_snapshot("requirements:x", "ref_gone", {"status": "ok"})
    assert called["n"] == 0, "未命中引用时不应触发 UPDATE"


async def test_prefetch_missing_snapshots_e2e(monkeypatch):
    """预取编排：只抓缺快照的 url 引用，逐条持久化，返回成功数。"""
    def handler(request):
        return httpx.Response(200, text="<p>页面内容</p>", headers={"content-type": "text/html"})

    _patch_client(monkeypatch, handler)
    persisted = []

    async def persist(rid, ref_id, snap):
        persisted.append((ref_id, snap["status"]))

    refs = [
        {"id": "ref_u", "name": "待抓取", "kind": "url", "url": "https://93.184.216.34/a"},  # 需抓取（字面 IP，免 DNS）
        {"id": "ref_b", "kind": "file", "path": "/x.md"},                                    # 非 url → 跳过
        {"id": "ref_c", "kind": "url", "url": "https://93.184.216.34/c",
         "snapshot": {"status": "ok", "content": "已有"}},                                    # 已有快照 → 跳过
    ]
    ok = await us.prefetch_missing_snapshots("requirements:x", refs, persist)
    assert ok == 1
    assert persisted == [("ref_u", "ok")]
