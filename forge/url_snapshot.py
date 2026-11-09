"""URL 引用快照：服务端预取 + 快照缓存。

背景：url 类型引用此前只把 URL 字符串注入 prompt——LLM 无网络抓取能力，
「参考资料」块对链接形同虚设（审计 P2）。本模块把链接改为**服务端预取**：
后台任务抓取网页正文，把快照（snapshot）缓存进引用条目随需求落库，
各阶段 prompt 注入快照正文而非裸 URL。

设计要点：
- **预取时机**：需求更新端点发现「无有效快照」的 url 引用时，后台 asyncio 任务
  抓取（不阻塞响应）；另提供手动刷新端点（POST .../references/{ref_id}/refresh）。
- **快照缓存**：存引用条目自身（`r["snapshot"]`），随 references 一起 MERGE 落库，
  与「文档/附件直接存库」的既有口径一致；失败也留痕（status=failed + error），
  前端可见、可重试，不会反复静默重抓。
- **SSRF 防护**：服务器上有持密钥的 LiteLLM（4000）/ SurrealDB（8001），
  必须拦截指向内网 / 环回 / 链路本地的地址：scheme 白名单 http/https +
  解析后 IP 黑名单（环回 / 私网 / 链路本地 / 保留段）。DNS rebinding 不在
  防护范围（抓取发生在解析之后，本工具为内部系统、访问者已过鉴权）。
- **体量控制**：下载上限 512KB、抽取正文上限 20000 字符落库、prompt 注入
  再钳制 2000 字符（见 stage_references），三层递减。
- 抓取走 httpx 默认 trust_env（HTTP_PROXY 生效）：外网地址经企业代理可达，
  与 LLM 网关「外网仍走代理」的既有约定一致。
"""

import asyncio
import ipaddress
import logging
import re
import socket
from datetime import datetime
from typing import Any, Dict, List
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

FETCH_TIMEOUT = 8.0            # 单次抓取超时（秒）
MAX_DOWNLOAD_BYTES = 512 * 1024
MAX_SNAPSHOT_CHARS = 20000     # 落库快照上限（字符）
INJECT_CLAMP = 2000            # prompt 注入钳制（字符，stage_references 侧也引用此值）

# scheme 白名单：只允许 http/https（拦截 file:/ftp:/gopher: 等）
_ALLOWED_SCHEMES = ("http", "https")

# SSRF 黑名单网段：环回 / 私网 / 链路本地 / 保留 / 未指定
_BLOCKED_NETS = [
    ipaddress.ip_network(n) for n in (
        "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
        "169.254.0.0/16", "0.0.0.0/8", "100.64.0.0/10", "224.0.0.0/4",
        "240.0.0.0/4", "::1/128", "fc00::/7", "fe80::/10",
    )
]

# html → text 抽取（零第三方依赖：按噪音标签整块删除 + 全标签剥离 + 实体反转义）
_NOISE_BLOCK_RE = re.compile(
    r"<(script|style|noscript|svg|head)\b[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")
_BLOCK_END_RE = re.compile(r"</(p|div|li|tr|h[1-6]|section|article|blockquote|pre)>", re.IGNORECASE)
_BLANK_LINES_RE = re.compile(r"\n{3,}")


def is_fetchable_url(url: str) -> bool:
    """SSRF 判定：scheme 白名单 + host（含解析后 IP）黑名单。"""
    try:
        p = urlparse((url or "").strip())
        if p.scheme not in _ALLOWED_SCHEMES or not p.hostname:
            return False
        host = p.hostname.strip().rstrip(".").lower()
        if host in ("localhost",) or host.endswith(".localhost") or host.endswith(".internal"):
            return False
        # 字面 IP 直接判定；域名解析后逐 IP 判定（解析失败视为不可抓）
        try:
            ips = [ipaddress.ip_address(host)]
        except ValueError:
            infos = socket.getaddrinfo(host, None)
            ips = [ipaddress.ip_address(i[4][0]) for i in infos]
        for ip in ips:
            for net in _BLOCKED_NETS:
                if ip in net:
                    return False
        return True
    except Exception:
        return False


def html_to_text(html: str) -> str:
    """轻量 HTML → 纯文本：去 script/style/head、剥标签、反转义、压空行。"""
    s = _NOISE_BLOCK_RE.sub(" ", html or "")
    s = _COMMENT_RE.sub(" ", s)
    s = _BLOCK_END_RE.sub("\n", s)          # 块级标签收尾换行，保段落结构
    s = _TAG_RE.sub(" ", s)
    import html as _html
    s = _html.unescape(s)
    s = re.sub(r"[ \t\r\f]+", " ", s)
    s = _BLANK_LINES_RE.sub("\n\n", s)
    return s.strip()


async def fetch_snapshot(url: str) -> Dict[str, Any]:
    """抓取 url 并抽取正文，返回快照 dict（直接存引用条目 r["snapshot"]）。

    返回形如：{status: "ok"|"failed", content, fetched_at, error,
               content_type, original_chars, url}
    任何异常都转成 status=failed 留痕，不向上抛（预取在后台任务中运行）。
    """
    snap: Dict[str, Any] = {
        "status": "failed", "content": "", "fetched_at": datetime.now().isoformat(),
        "error": "", "content_type": "", "original_chars": 0, "url": url,
    }
    if not is_fetchable_url(url):
        snap["error"] = "地址不可抓取（非 http/https 或指向内网/环回地址）"
        return snap
    import httpx
    try:
        async with httpx.AsyncClient(
            follow_redirects=True, timeout=FETCH_TIMEOUT, headers={
                "User-Agent": "forge-reference-snapshot/1.0",
                "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.5",
            },
        ) as client:
            async with client.stream("GET", url) as resp:
                resp.raise_for_status()
                ctype = (resp.headers.get("content-type") or "").split(";")[0].strip()
                snap["content_type"] = ctype
                chunks, total = [], 0
                async for chunk in resp.aiter_bytes():
                    total += len(chunk)
                    if total > MAX_DOWNLOAD_BYTES:
                        break            # 超限截停，用已有内容
                    chunks.append(chunk)
        raw = b"".join(chunks)
        if "html" in ctype:
            text = html_to_text(raw.decode("utf-8", errors="replace"))
        else:
            text = raw.decode("utf-8", errors="replace")
        snap["original_chars"] = len(text)
        snap["content"] = text[:MAX_SNAPSHOT_CHARS]
        if snap["original_chars"] > MAX_SNAPSHOT_CHARS:
            snap["content"] += "…（截断）"
        snap["status"] = "ok" if snap["content"].strip() else "failed"
        if snap["status"] == "failed":
            snap["error"] = "响应无可提取文本"
    except Exception as e:
        snap["error"] = f"{type(e).__name__}: {e}"[:300]
    return snap


def refs_needing_snapshot(references: List[dict]) -> List[dict]:
    """挑出「尚无有效快照」的 url 引用（预取 / 重试对象）。失败留痕的不自动重抓，
    由用户手动刷新（避免死循环打一个永远失败的地址）。"""
    out = []
    for r in (references or []):
        if (r or {}).get("kind") != "url":
            continue
        snap = r.get("snapshot") or {}
        if snap.get("status") != "ok" or not (snap.get("content") or "").strip():
            if snap.get("status") != "failed":   # 失败留痕的不自动重试
                out.append(r)
    return out


async def prefetch_missing_snapshots(requirement_id: str, references: List[dict],
                                     persist) -> int:
    """并发预取全部缺快照的 url 引用并逐条持久化（后台任务入口）。

    persist: 协程回调 (requirement_id, ref_id, snapshot) -> None（落库）。
    返回成功抓取的条数（仅日志用）。
    """
    targets = refs_needing_snapshot(references)
    if not targets:
        return 0
    snaps = await asyncio.gather(*(fetch_snapshot(r.get("url") or "") for r in targets))
    ok = 0
    for r, snap in zip(targets, snaps):
        try:
            await persist(requirement_id, r.get("id"), snap)
            if snap.get("status") == "ok":
                ok += 1
        except Exception as e:
            logger.warning(f"快照落库失败（req={requirement_id}, ref={r.get('id')}）: {e}")
    logger.info(f"URL 引用快照预取完成（req={requirement_id}）：{ok}/{len(targets)} 成功")
    return ok
