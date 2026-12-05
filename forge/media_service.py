"""公域媒体素材抓取：图片 / 动图检索、下载、落盘、清单注入。

## 为什么抓取在核心、策略在 skill

doc 类阶段（research / plan …）默认走 `execution_mode: self`，模型**没有任何工具**
（提示词里就写着「本阶段没有给你工具」）。所以 skill 里写「用 curl 抓图」是空头指令，
模型只会编出「已抓取」——这是 `role_service.persona_tool_issues` 防的那类事故。
因此分工是：

- **skill**（`config/skills/media-harvest/SKILL.md`）声明 `media_harvest` 规格：检索词模板、
  候选数量、尺寸门限、动图开关、引用写法。业务判断全在这里，改策略不用改代码。
- **核心**（本模块）只做机械动作：按规格检索 → 下载 → 校验 → 落盘 → 写元数据 → 拼清单。
  不做任何「这张图好不好」的判断。

模型拿到的是**已落库的真实素材清单**（id + 描述 + 尺寸 + 来源），只能从清单里挑，
因此正文里的 `forge-media:<id>` 必然可解析——从源头消灭「编个 placeholder_front.jpg」。

## 为什么先检索再下载，而不是让模型给 URL

模型给不出真实存在的图片地址（它没有网络，也不知道图床是否防盗链）。先检索再由核心抓取，
是唯一能保证「引用即存在」的顺序。

## 已知限制（如实记录，不假装已解决）

落盘目录是本机 `data/media/`。控制面 / 执行面分离部署时，阶段在节点上跑、图落在节点磁盘，
控制面的 `GET /api/media/<id>` 读不到（会走前端缺图兜底，不会报错）。单进程形态（当前默认）
没有这个问题。跨面同步需要额外的媒体上行通道，不在本次范围内。
"""

import asyncio
import hashlib
import html as _html
import json
import logging
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .url_snapshot import is_fetchable_url

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
MEDIA_ROOT = PROJECT_ROOT / "data" / "media"

SKILLS_DIR = PROJECT_ROOT / "config" / "skills"

# 承载抓取策略的 skill 名：阶段 `skills:` 里写了它才启用素材抓取
MEDIA_SKILL = "media-harvest"

# 引用前缀：正文用 `![描述](forge-media:<asset_id>)`，前端 DocImage 据此改写为
# `/api/media/<asset_id>`。选一个不会与 http/相对路径混淆的 scheme 形式。
REF_PREFIX = "forge-media:"

# 允许的图片 MIME（动图天然包含在 gif / webp 里）
ALLOWED_MIME = {
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/png": "png",
    "image/gif": "gif",
    "image/webp": "webp",
}

BING_IMAGE_ENDPOINT = "https://cn.bing.com/images/async"

DEFAULT_TIMEOUT = 10.0
DEFAULT_MAX_BYTES = 2 * 1024 * 1024     # 单图上限 2MB：网图足够，避免素材池失控
DEFAULT_MIN_BYTES = 12 * 1024           # 小于 12KB 基本是图标 / 占位 / 追踪像素
MAX_REDIRECTS = 3
HARVEST_CONCURRENCY = 3
# 整轮抓取的时间预算：阶段运行前同步等待，不能因为图床慢把用户卡在那里
HARVEST_BUDGET_SECONDS = 25.0

# 默认检索模板：skill 未声明 queries 时兜底（skill 声明了就以 skill 为准）
DEFAULT_QUERY_TEMPLATES = ("{seed}", "{seed} 细节")


# ---------------------------------------------------------------------------
# skill 规格解析
# ---------------------------------------------------------------------------
_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.DOTALL)


def parse_frontmatter(text: str) -> Dict[str, Any]:
    """取 SKILL.md 的 YAML front-matter。

    解析失败按「没有 front-matter」处理而不是抛异常：skill 是人工维护的 Markdown，
    一处缩进写错不该让整个阶段跑不起来（规格缺失时本阶段就只是不抓图）。
    """
    m = _FRONTMATTER_RE.match(text or "")
    if not m:
        return {}
    try:
        import yaml
        data = yaml.safe_load(m.group(1)) or {}
        return data if isinstance(data, dict) else {}
    except Exception as e:  # noqa: BLE001 —— 任何解析错误都降级为「无规格」
        logger.warning(f"SKILL.md front-matter 解析失败（按无规格处理）: {e}")
        return {}


def load_spec(skill_name: str = MEDIA_SKILL) -> Optional[dict]:
    """从 skill 读 `media_harvest` 规格；不存在 / 未启用时返回 None。"""
    path = SKILLS_DIR / skill_name / "SKILL.md"
    if not path.is_file():
        return None
    spec = parse_frontmatter(path.read_text(encoding="utf-8", errors="replace")).get("media_harvest")
    if not isinstance(spec, dict) or not spec.get("enabled"):
        return None
    return spec


def _int_in(spec: dict, key: str, default: int, lo: int, hi: int) -> int:
    """规格里的数值要有上下界：skill 写错一个数量级不该把抓取放大成几百次请求。"""
    try:
        v = int(spec.get(key, default))
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


def normalize_seed(spec: dict, title: str) -> str:
    """把需求标题压成检索词：剥掉 skill 声明的动词前缀（「设计一款」这类）。"""
    seed = (title or "").strip()
    for prefix in (spec.get("strip_prefixes") or []):
        p = str(prefix or "").strip()
        if p and seed.startswith(p):
            seed = seed[len(p):].strip()
    # 去掉标点尾巴，避免拼出「卫衣？ 正面」这种奇怪 query
    seed = seed.strip("：:，,。.、 ")
    return seed or (title or "").strip()


def build_queries(spec: dict, seed: str, limit: int = 6) -> List[str]:
    """按规格拼检索词。模板里 `{seed}` 替换为需求关键词。"""
    templates = spec.get("queries") or list(DEFAULT_QUERY_TEMPLATES)
    out: List[str] = []
    for t in templates:
        q = str(t or "").replace("{seed}", seed).strip()
        if q and q not in out:
            out.append(q)
        if len(out) >= limit:
            break
    return out


# ---------------------------------------------------------------------------
# 检索（必应图片，无需 API key）
# ---------------------------------------------------------------------------
_IMG_M_ATTR_RE = re.compile(r'm="(\{[^"]*?\})"')


def parse_bing_image_results(html_text: str) -> List[dict]:
    """从必应图片 async 片段里抽结果。

    每条结果是一个 HTML 属性 `m="{...json...}"`（内部引号被转义为 &quot;），
    解码后含 murl（原图）/ turl（必应缓存缩略图）/ t（标题）/ purl（来源页）。

    `murl` 常指向防盗链图床，失败时会退到 `turl`（必应自己的缓存域，稳定得多）。
    """
    out: List[dict] = []
    seen = set()
    for raw in _IMG_M_ATTR_RE.findall(html_text or ""):
        try:
            data = json.loads(_html.unescape(raw))
        except Exception:      # noqa: BLE001 —— 单条脏数据不影响其余结果
            continue
        if not isinstance(data, dict):
            continue
        murl = (data.get("murl") or "").strip()
        turl = (data.get("turl") or "").strip()
        if not (murl or turl):
            continue
        key = murl or turl
        if key in seen:
            continue
        seen.add(key)
        out.append({
            "source_url": murl or turl,
            "thumb_url": turl,
            "title": (data.get("t") or "").strip(),
            "page_url": (data.get("purl") or "").strip(),
        })
    return out


async def search_images(query: str, count: int = 4) -> List[dict]:
    """检索候选图。检索失败返回空列表——不抛，抓图是加分项，不该阻断阶段运行。"""
    import httpx
    try:
        async with httpx.AsyncClient(
            follow_redirects=True, timeout=DEFAULT_TIMEOUT,
            headers={
                "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                              "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36",
                "Accept-Language": "zh-CN,zh;q=0.9",
            },
        ) as client:
            resp = await client.get(
                BING_IMAGE_ENDPOINT,
                params={"q": query, "first": 0, "count": max(1, min(count * 3, 30))},
            )
            resp.raise_for_status()
            return parse_bing_image_results(resp.text)
    except Exception as e:     # noqa: BLE001
        logger.warning(f"图片检索失败（query={query!r}）: {type(e).__name__}: {e}")
        return []


# ---------------------------------------------------------------------------
# 图片头部解析：尺寸 + 是否动图（不引 Pillow，纯字节解析）
# ---------------------------------------------------------------------------
def image_info(data: bytes) -> Optional[dict]:
    """从字节流读 (width, height, animated)。格式不认识 / 头部残缺返回 None。

    只支持网图实际会出现的四种：JPEG / PNG / GIF / WebP。解析失败即视为不可用素材——
    宁可少一张图，也不把一张坏图塞进产出。
    """
    if len(data) < 16:
        return None
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        w = int.from_bytes(data[16:20], "big")
        h = int.from_bytes(data[20:24], "big")
        return {"width": w, "height": h, "animated": False} if w and h else None
    if data[:6] in (b"GIF87a", b"GIF89a"):
        w = int.from_bytes(data[6:8], "little")
        h = int.from_bytes(data[8:10], "little")
        # GIF 基本都当动图：单帧 GIF 在网图里极少，标成 animated 只会多一个角标
        return {"width": w, "height": h, "animated": True} if w and h else None
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return _webp_info(data)
    if data[:2] == b"\xff\xd8":
        return _jpeg_info(data)
    return None


def _webp_info(data: bytes) -> Optional[dict]:
    chunk = data[12:16]
    if chunk == b"VP8X" and len(data) >= 30:
        w = int.from_bytes(data[24:27], "little") + 1
        h = int.from_bytes(data[27:30], "little") + 1
        flags = data[20]
        return {"width": w, "height": h, "animated": bool(flags & 0x02)}
    if chunk == b"VP8 " and len(data) >= 30:
        w = int.from_bytes(data[26:28], "little") & 0x3FFF
        h = int.from_bytes(data[28:30], "little") & 0x3FFF
        return {"width": w, "height": h, "animated": False} if w and h else None
    if chunk == b"VP8L" and len(data) >= 25:
        bits = int.from_bytes(data[21:25], "little")
        w = (bits & 0x3FFF) + 1
        h = ((bits >> 14) & 0x3FFF) + 1
        return {"width": w, "height": h, "animated": False} if w and h else None
    return None


# JPEG 段标记：0xFFC0..0xFFCF 里除 C4(DHT) / C8 / CC(DAC) 外都是 SOF（帧头，含尺寸）
_JPEG_SOF = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
             0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}


def _jpeg_info(data: bytes) -> Optional[dict]:
    i, n = 2, len(data)
    while i + 9 < n:
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        seg_len = int.from_bytes(data[i + 2:i + 4], "big")
        if marker in _JPEG_SOF:
            h = int.from_bytes(data[i + 5:i + 7], "big")
            w = int.from_bytes(data[i + 7:i + 9], "big")
            return {"width": w, "height": h, "animated": False} if w and h else None
        if seg_len < 2:
            return None
        i += 2 + seg_len
    return None


# ---------------------------------------------------------------------------
# 下载
# ---------------------------------------------------------------------------
async def _fetch_image(url: str) -> Tuple[Optional[bytes], str, str]:
    """手动跟随有限次跳转地下载一张图。

    **不能交给我们 `follow_redirects=True` 了事**：SSRF 校验只作用于首跳 URL，
    一个公网地址 302 到 `http://127.0.0.1:8001/` 就绕过去了。这里每一跳都重新过
    `is_fetchable_url`，跳数超过上限直接放弃。

    返回 (bytes|None, content_type, error)。
    """
    import httpx
    current = url
    try:
        async with httpx.AsyncClient(
            follow_redirects=False, timeout=DEFAULT_TIMEOUT,
            headers={
                "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                              "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36",
                # 部分图床按 Referer 做防盗链，给一个通用来源比空 Referer 成功率高
                "Referer": "https://cn.bing.com/",
                "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
            },
        ) as client:
            for _ in range(MAX_REDIRECTS + 1):
                if not is_fetchable_url(current):
                    return None, "", "地址不可抓取（非 http/https 或指向内网）"
                resp = await client.get(current)
                if resp.is_redirect:
                    nxt = str(resp.headers.get("location") or "").strip()
                    if not nxt:
                        return None, "", "跳转缺少 Location"
                    current = str(httpx.URL(current).join(nxt))
                    continue
                resp.raise_for_status()
                ctype = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
                if ctype not in ALLOWED_MIME:
                    return None, ctype, f"非图片类型（{ctype or '空'}）"
                body = resp.content
                if len(body) > DEFAULT_MAX_BYTES:
                    return None, ctype, f"超过单图上限（{len(body)} > {DEFAULT_MAX_BYTES}）"
                return body, ctype, ""
            return None, "", f"跳转超过 {MAX_REDIRECTS} 次"
    except Exception as e:      # noqa: BLE001
        return None, "", f"{type(e).__name__}: {e}"[:200]


# ---------------------------------------------------------------------------
# 落盘 + 入库
# ---------------------------------------------------------------------------
def media_file_path(sha256: str, ext: str) -> Path:
    return MEDIA_ROOT / sha256[:2] / f"{sha256}.{ext}"


def write_media_file(data: bytes, sha256: str, ext: str) -> Path:
    """按内容寻址落盘（已存在则直接复用）。"""
    path = media_file_path(sha256, ext)
    if not path.is_file():
        path.parent.mkdir(parents=True, exist_ok=True)
        # 先写临时文件再改名：中途被杀不会留下「有文件但内容不全」的半个素材
        tmp = path.with_suffix(path.suffix + ".part")
        tmp.write_bytes(data)
        tmp.replace(path)
    return path


async def _ingest_one(db, requirement_id: str, stage_id: str, query: str,
                      candidate: dict, spec: dict) -> Optional[dict]:
    """抓一张候选图并入库。任何一步不达标就返回 None（静默跳过，由调用方统计）。"""
    min_bytes = _int_in(spec, "min_bytes", DEFAULT_MIN_BYTES, 0, DEFAULT_MAX_BYTES)
    min_w = _int_in(spec, "min_width", 0, 0, 10000)
    min_h = _int_in(spec, "min_height", 0, 0, 10000)
    allow_anim = bool(spec.get("allow_animated", True))

    for url in (candidate.get("source_url"), candidate.get("thumb_url")):
        if not url:
            continue
        body, ctype, err = await _fetch_image(url)
        if not body:
            logger.debug(f"素材抓取跳过（{url[:80]}）: {err}")
            continue
        if len(body) < min_bytes:
            logger.debug(f"素材跳过（过小 {len(body)}B）: {url[:80]}")
            continue
        info = image_info(body)
        if not info:
            logger.debug(f"素材跳过（头部无法解析）: {url[:80]}")
            continue
        if info["width"] < min_w or info["height"] < min_h:
            logger.debug(f"素材跳过（尺寸 {info['width']}x{info['height']} 低于门限）")
            continue
        if info["animated"] and not allow_anim:
            continue
        sha = hashlib.sha256(body).hexdigest()
        ext = ALLOWED_MIME.get(ctype, "jpg")
        path = write_media_file(body, sha, ext)
        rec = {
            "asset_id": sha[:16],
            "requirement_id": requirement_id,
            "stage_id": stage_id,
            "kind": "animated" if info["animated"] else "image",
            "mime": ctype,
            "width": info["width"],
            "height": info["height"],
            "bytes": len(body),
            "sha256": sha,
            "storage_path": str(path.relative_to(PROJECT_ROOT)),
            "title": candidate.get("title") or "",
            "source_url": url,
            "page_url": candidate.get("page_url") or "",
            "query": query,
            "created_at": datetime.now().isoformat(),
        }
        try:
            saved = await db.save_media(rec)
        except Exception as e:      # noqa: BLE001
            logger.warning(f"素材入库失败（{sha[:12]}）: {type(e).__name__}: {e}")
            return None
        return saved
    return None


async def harvest(db, requirement_id: str, stage_id: str, seed: str,
                  spec: dict) -> List[dict]:
    """按规格检索并抓取素材，返回素材池。

    素材按**需求**共享：池子已够数就不再抓（重跑 / 下游阶段复用同一批图，
    既省请求也让引用保持稳定）。
    """
    max_items = _int_in(spec, "max_items", 12, 1, 60)
    per_query = _int_in(spec, "per_query", 4, 1, 20)

    pool = await db.list_media(requirement_id, limit=max_items)
    if len(pool) >= max_items:
        return pool

    queries = build_queries(spec, seed)
    if not queries:
        return pool

    added: List[dict] = []
    deadline = asyncio.get_event_loop().time() + HARVEST_BUDGET_SECONDS
    sem = asyncio.Semaphore(HARVEST_CONCURRENCY)
    # 配额必须**预占**而不是「先检查再追加」：多个 query 并发时，各自看到的
    # `len(pool) + len(added)` 都是过期的，实测能冲过 max_items（12 抓到 14）。
    lock = asyncio.Lock()
    remaining = [max(0, max_items - len(pool))]

    async def take_slot() -> bool:
        async with lock:
            if remaining[0] <= 0:
                return False
            remaining[0] -= 1
            return True

    async def give_back_slot() -> None:
        async with lock:
            remaining[0] += 1

    async def run_query(q: str) -> None:
        if asyncio.get_event_loop().time() > deadline:
            return
        cands = await search_images(q, per_query)
        for c in cands:
            if asyncio.get_event_loop().time() > deadline:
                logger.info(f"素材抓取达时间预算（{HARVEST_BUDGET_SECONDS}s），保留已抓部分")
                return
            if not await take_slot():
                return
            ok = False
            async with sem:
                rec = await _ingest_one(db, requirement_id, stage_id, q, c, spec)
            if rec and not rec.get("_existing"):
                added.append(rec)
                ok = True
                logger.info(f"素材入库 {rec.get('asset_id')} "
                            f"{rec.get('width')}x{rec.get('height')} "
                            f"{rec.get('kind')} ← {q}")
            if not ok:
                # 没抓到 / 重复 / 入库失败：把配额还回去，后面还有机会补满
                await give_back_slot()

    await asyncio.gather(*(run_query(q) for q in queries))
    return pool + added


# ---------------------------------------------------------------------------
# 提示词注入块
# ---------------------------------------------------------------------------
# alt 里绝不能出现的字符：`]` 会提前闭合图片语法，`[` / `(` / `)` 会破坏链接结构，
# `|` 在表格里会被当列分隔。源标题是任意网页标题，必须一律清掉再拼。
_ALT_UNSAFE_RE = re.compile(r"[\[\]()（）|]")
_WS_RE = re.compile(r"\s+")

ALT_MAX_CHARS = 22


def alt_text(title: str, host: str) -> str:
    """把源标题压成合规的图注：清特殊字符 → 压空白 → 截断 → 追加来源。"""
    s = _ALT_UNSAFE_RE.sub(" ", title or "")
    s = _WS_RE.sub(" ", s).strip(" -—_·")
    if len(s) > ALT_MAX_CHARS:
        s = s[:ALT_MAX_CHARS].rstrip(" -—_·") + "…"
    if not s:
        s = "素材图"
    return f"{s}（来源：{host}）" if host else s


def render_assets_block(assets: List[dict], limit: int = 12) -> str:
    """把素材池拼成「可用素材清单」注入提示词。

    每条给出**可直接复制的引用片段**——包括 alt 里的来源标注。要求模型「原样复制」
    而不是「自己组织」：来源由注入文本决定（准确），模型只负责挑选用哪张。

    列表行与引用写法分开：列表行给完整源标题（模型据此判断这张图是什么），
    引用写法里的 alt 用清洗过的短标题（图注要短，且不能带破坏语法的字符）。
    """
    items = [a for a in (assets or []) if a.get("asset_id")][:limit]
    if not items:
        return ""
    lines = [
        "# 可用图片素材（系统已抓取并落库，只能引用这里列出的条目）",
        "",
        "下列素材已真实存在于本系统，`forge-media:<id>` 是唯一能显示出来的图片引用方式。",
        "需要配图时，**逐字复制**对应行的「引用写法」，不要改写 id、不要自己编造图片地址。",
        "没有合适素材就纯文字描述，禁止写 `![](xxx.jpg)` 或任何自拟路径。",
        "",
    ]
    for a in items:
        kind = "动图" if a.get("kind") == "animated" else "图片"
        host = _host_of(a.get("page_url") or a.get("source_url") or "")
        raw_title = _WS_RE.sub(" ", (a.get("title") or "")).strip()[:60] or "（无标题）"
        alt = alt_text(a.get("title") or "", host)
        lines.append(
            f"- `{REF_PREFIX}{a['asset_id']}` · {kind} · "
            f"{a.get('width')}x{a.get('height')} · 来源 {host or '未知'} · 原标题：{raw_title}\n"
            f"  引用写法：![{alt}]({REF_PREFIX}{a['asset_id']})"
        )
    return "\n".join(lines)


def _host_of(url: str) -> str:
    try:
        from urllib.parse import urlparse
        return (urlparse(url).hostname or "").replace("www.", "")
    except Exception:       # noqa: BLE001
        return ""


async def harvest_block(db, requirement_id: str, stage: dict, seed: str,
                        skill_name: str = MEDIA_SKILL) -> str:
    """阶段运行前的一站式入口：读 skill 规格 → 抓取 → 返回可注入的清单文本。

    任何异常都降级为「不注入素材」，绝不阻断阶段运行——抓图是增强项，不是前置条件。
    """
    try:
        spec = load_spec(skill_name)
        if not spec:
            return ""
        normalized = normalize_seed(spec, seed)
        if not normalized:
            return ""
        assets = await harvest(db, requirement_id, stage.get("id") or "",
                               normalized, spec)
        return render_assets_block(assets, limit=_int_in(spec, "max_items", 12, 1, 60))
    except Exception as e:      # noqa: BLE001
        logger.warning(f"素材准备失败（req={requirement_id}）: {type(e).__name__}: {e}")
        return ""


async def _effective_names(stage: dict, requirement_id: str, skills_resolver) -> List[str]:
    """本阶段生效的技能名：需求覆盖优先，取不到就退回阶段声明。

    这里是素材能力的**唯一开关**：阶段必须显式关联 `media-harvest`（内置阶段在
    `sdlc.yaml` 的 `skills:`，自定义阶段在阶段定义 / 需求覆盖的 `skills`）。
    刻意不按 `stage.kind` 推断——「这个阶段要不要图」是配置决策，不是代码猜得出来的：
    同为 doc 的调研与契约梳理，配图价值完全不同。用户要配图就在该阶段勾上这个技能。
    """
    names = list(stage.get("skills") or [])
    if callable(skills_resolver):
        try:
            resolved = await skills_resolver(stage, requirement_id)
            names = list(resolved or names)
        except Exception as e:      # noqa: BLE001 —— 取不到生效技能就退回阶段声明
            logger.debug(f"取生效技能失败，退回阶段声明（{stage.get('id')}）: {e}")
    return names


async def harvest_assets_for_stage(db, skills_resolver, stage: dict,
                                   requirement_id: str) -> List[dict]:
    """与 `assets_block_for_stage` 同一套判断，但**返回素材列表**（供快照下发）。

    为什么抓取必须发生在控制面：`GET /api/media/<id>` 先查 `media_assets` 再读文件，
    节点自抓的图既没有入库记录、前端也读不到（控制面 / 执行面分离时更甚）。
    因此控制面在构建快照时抓取并落库，节点只读快照里的清单。

    任何异常都返回空列表：抓图是增强项，不能阻断阶段运行。
    """
    if db is None:
        return []
    spec = load_spec(MEDIA_SKILL)
    if not spec:
        return []
    names = await _effective_names(stage, requirement_id, skills_resolver)
    if MEDIA_SKILL not in names:
        return []
    try:
        rec = await db.get_requirement(requirement_id) or {}
    except Exception as e:          # noqa: BLE001
        logger.warning(f"读取需求名失败，跳过素材抓取（req={requirement_id}）: {e}")
        return []
    seed = (rec.get("name") or "").strip()
    if not seed:
        return []
    try:
        assets = await harvest(db, requirement_id, stage.get("id") or "",
                               normalize_seed(spec, seed), spec)
    except Exception as e:          # noqa: BLE001
        logger.warning(f"素材抓取失败（req={requirement_id}）: {type(e).__name__}: {e}")
        return []
    # 不下发 storage_path：节点不需要，也不该知道控制面的目录结构。
    keys = ("asset_id", "kind", "mime", "width", "height", "bytes", "title",
            "source_url", "page_url", "query", "stage_id")
    return [{k: a.get(k) for k in keys} for a in assets if a.get("asset_id")]


async def assets_block_for_stage(db, skills_resolver, stage: dict, requirement_id: str) -> str:
    """判断「本阶段该不该抓」，该抓就抓。

    **放在这里而不是 runner 层**：`runners_render` / `runners_doc` 都是冻结的薄转发层
    （`tests/test_architecture.py::THIN_FORWARDERS` 用 AST 守着），任何判断逻辑写进去
    都会被架构测试打回。判断依据只有一条——阶段生效的 skills 里有没有 media-harvest。

    skills_resolver：编排器的 `_effective_skills`（含需求级覆盖）；不可用时退回阶段声明。
    """
    if db is None:
        return ""
    spec = load_spec(MEDIA_SKILL)
    if not spec:
        return ""
    names = await _effective_names(stage, requirement_id, skills_resolver)
    if MEDIA_SKILL not in names:
        return ""
    try:
        rec = await db.get_requirement(requirement_id) or {}
    except Exception as e:          # noqa: BLE001
        logger.warning(f"读取需求名失败，跳过素材抓取（req={requirement_id}）: {e}")
        return ""
    seed = (rec.get("name") or "").strip()
    if not seed:
        return ""
    return await harvest_block(db, requirement_id, stage, seed)
