"""公域素材抓取的纯函数层测试。

网络部分（检索 / 下载）不在单测里打真网：真实抓取只在阶段运行时发生，且失败要能静默降级。
这里锁的是**解析与判定**——这些地方写错会静默产出坏素材（错尺寸、坏图、来源丢失），
而且很难在联调时看出来。
"""

import struct

import pytest

from forge import media_service as ms


# ---------------------------------------------------------------------------
# skill 规格
# ---------------------------------------------------------------------------
def test_load_spec_reads_real_skill():
    """仓库里的 media-harvest skill 必须可解析且启用——否则整个能力静默失效。"""
    spec = ms.load_spec()
    assert spec, "config/skills/media-harvest/SKILL.md 缺少 media_harvest 规格或未启用"
    assert spec.get("enabled") is True
    assert float(spec.get("max_items", 0)) > 0


def test_load_spec_missing_skill_returns_none():
    assert ms.load_spec("__no_such_skill__") is None


def test_parse_frontmatter_tolerates_broken_yaml():
    """skill 是人工维护的 Markdown：写坏 front-matter 只该降级，不该让阶段跑不起来。"""
    assert ms.parse_frontmatter("no frontmatter here") == {}
    assert ms.parse_frontmatter("---\nbad: [unclosed\n---\nbody") == {}


def test_normalize_seed_strips_verb_prefixes():
    spec = {"strip_prefixes": ["设计一款", "设计"]}
    assert ms.normalize_seed(spec, "设计一款秋冬卫衣") == "秋冬卫衣"
    # 前缀按声明顺序匹配，长前缀必须先生效（否则「设计一款」会被「设计」吃掉一半）
    assert ms.normalize_seed(spec, "设计一个支付链路") == "一个支付链路"
    assert ms.normalize_seed(spec, "  订单主流程  ") == "订单主流程"


def test_normalize_seed_keeps_title_when_all_stripped():
    # 全部剥空时要退回原标题，不能拿空串去检索（会搜出任意图）
    assert ms.normalize_seed({"strip_prefixes": ["设计"]}, "设计") == "设计"


def test_build_queries_dedupes_and_caps():
    spec = {"queries": ["{seed} 正面", "{seed} 正面", "{seed} 侧面"]}
    qs = ms.build_queries(spec, "卫衣")
    assert qs == ["卫衣 正面", "卫衣 侧面"]
    assert len(ms.build_queries({"queries": ["{seed}"] * 20}, "卫衣", limit=6)) == 1


# ---------------------------------------------------------------------------
# 检索结果解析
# ---------------------------------------------------------------------------
# 真实必应 async 片段的形状：m 属性里是 HTML 转义过的 JSON
_BING_SAMPLE = (
    '<a class="iusc" m="{&quot;cid&quot;:&quot;x&quot;,'
    '&quot;murl&quot;:&quot;https://pic4.zhimg.com/a_r.jpg&quot;,'
    '&quot;turl&quot;:&quot;https://tse1.mm.bing.net/a.jpg&quot;,'
    '&quot;t&quot;:&quot;卫衣版型&quot;,'
    '&quot;purl&quot;:&quot;https://www.zhihu.com/question/1&quot;}"></a>'
    '<a class="iusc" m="not-json"></a>'
    '<a class="iusc" m="{&quot;turl&quot;:&quot;https://tse1.mm.bing.net/b.jpg&quot;}"></a>'
)


def test_parse_bing_image_results_extracts_fields():
    rows = ms.parse_bing_image_results(_BING_SAMPLE)
    assert len(rows) == 2                 # 坏 JSON 那条被丢掉
    assert rows[0]["source_url"] == "https://pic4.zhimg.com/a_r.jpg"
    assert rows[0]["page_url"] == "https://www.zhihu.com/question/1"
    assert rows[0]["title"] == "卫衣版型"
    # 只有 turl 时也要收：murl 防盗链失败后靠它兜底
    assert rows[1]["source_url"].endswith("/b.jpg")


def test_parse_bing_image_results_dedupes_same_url():
    html = _BING_SAMPLE + _BING_SAMPLE
    assert len(ms.parse_bing_image_results(html)) == 2


# ---------------------------------------------------------------------------
# 图片头部解析（尺寸 + 动图判定）
# ---------------------------------------------------------------------------
def _png(w: int, h: int) -> bytes:
    return (b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR"
            + struct.pack(">II", w, h) + b"\x08\x02\x00\x00\x00" + b"\x00" * 8)


def _gif(w: int, h: int) -> bytes:
    return b"GIF89a" + struct.pack("<HH", w, h) + b"\x00" * 10


def _jpeg(w: int, h: int) -> bytes:
    # SOI + APP0（长度 16）+ SOF0（含尺寸）
    seg = b"\xff\xd8" + b"\xff\xe0" + struct.pack(">H", 16) + b"\x00" * 14
    return seg + b"\xff\xc0" + struct.pack(">H", 11) + b"\x08" + struct.pack(">HH", h, w) + b"\x01\x01\x11\x00"


def _webp_vp8x(w: int, h: int, animated: bool) -> bytes:
    flags = 0x02 if animated else 0x00
    return (b"RIFF" + struct.pack("<I", 30) + b"WEBP" + b"VP8X"
            + struct.pack("<I", 10) + bytes([flags, 0, 0, 0])
            + (w - 1).to_bytes(3, "little") + (h - 1).to_bytes(3, "little"))


@pytest.mark.parametrize("builder,expect", [
    (_png, (800, 600, False)),
    (_gif, (320, 240, True)),
    (_jpeg, (1200, 1600, False)),
])
def test_image_info_reads_dimensions(builder, expect):
    info = ms.image_info(builder(*expect[:2]))
    assert info == {"width": expect[0], "height": expect[1], "animated": expect[2]}


def test_image_info_detects_webp_animation():
    assert ms.image_info(_webp_vp8x(600, 800, True))["animated"] is True
    assert ms.image_info(_webp_vp8x(600, 800, False))["animated"] is False


def test_image_info_rejects_unknown_and_truncated():
    assert ms.image_info(b"not an image at all") is None
    assert ms.image_info(b"\x89PNG\r\n\x1a\n" + b"\x00" * 4) is None   # 头部残缺
    assert ms.image_info(b"") is None


def test_media_file_path_is_content_addressed():
    sha = "ab" * 32
    p = ms.media_file_path(sha, "jpg")
    assert p.name == f"{sha}.jpg"
    # 分两级：单目录放几万张图会让 ext4/APFS 的目录操作变慢
    assert p.parent.name == "ab"


# ---------------------------------------------------------------------------
# 注入块
# ---------------------------------------------------------------------------
def _asset(i: int, **kw) -> dict:
    base = {
        "asset_id": f"id{i:04d}", "kind": "image", "width": 1200, "height": 1600,
        "title": f"卫衣 {i}", "source_url": "https://pic4.zhimg.com/a.jpg",
        "page_url": "https://www.zhihu.com/question/1",
    }
    base.update(kw)
    return base


def test_render_assets_block_embeds_copyable_reference():
    block = ms.render_assets_block([_asset(1)])
    # 必须给出可直接复制的完整写法：模型照抄才可能写对 id
    assert "![卫衣 1（来源：zhihu.com）](forge-media:id0001)" in block
    assert "只能引用这里列出的条目" in block
    # 明确禁止自拟地址，否则模型又会写 placeholder_front.jpg
    assert "禁止写" in block
    # 完整源标题单独给出，供模型判断这张图是什么
    assert "原标题：卫衣 1" in block


def test_alt_text_never_breaks_markdown_syntax():
    """源标题是任意网页标题：`]` 会闭合图片语法，`|` 会拆表格列，都必须清掉。"""
    alt = ms.alt_text("男款| 质量好] (爆款)", "1688.com")
    assert "]" not in alt and "[" not in alt and "|" not in alt
    assert "（来源：1688.com）" in alt
    # 真出现这些字符的标题，拼出来的引用仍必须是完整可解析的图片语法
    block = ms.render_assets_block([_asset(1, title="男款| 质量好] 爆款)")])
    ref = [ln for ln in block.splitlines() if "引用写法：" in ln][0]
    assert ref.count("![") == 1 and ref.count("](") == 1


def test_alt_text_truncates_long_titles():
    alt = ms.alt_text("2022年双十一淘宝上有哪些好看的卫衣推荐？男款精选", "zhihu.com")
    assert len(alt) <= ms.ALT_MAX_CHARS + len("（来源：zhihu.com）") + 1


def test_alt_text_falls_back_when_title_empty():
    assert ms.alt_text("", "a.com").startswith("素材图")


def test_render_assets_block_marks_animated_and_caps():
    block = ms.render_assets_block([_asset(i) for i in range(20)], limit=3)
    assert block.count("引用写法：") == 3


def test_render_assets_block_empty_when_no_assets():
    assert ms.render_assets_block([]) == ""
    assert ms.render_assets_block([{"title": "无 id"}]) == ""


def test_host_of_strips_www():
    assert ms._host_of("https://www.zhihu.com/q/1") == "zhihu.com"
    assert ms._host_of("") == ""


# ---------------------------------------------------------------------------
# 抓取配额（并发下不能越界）
# ---------------------------------------------------------------------------
class _FakeDB:
    def __init__(self, pool=()):
        self.pool = list(pool)

    async def list_media(self, rid, limit=100):
        return self.pool[:limit]

    async def save_media(self, rec):
        return rec

    async def get_requirement(self, rid):
        return {"id": rid, "name": "秋冬卫衣"}


def test_harvest_never_exceeds_max_items_under_concurrency(monkeypatch):
    """多个 query 并发时，「先检查 len 再追加」会各看过期的计数——实测 12 抓成 14。

    配额必须预占。这里把并发窗口放大（ingest 里 await sleep(0)），锁坏掉就会超。
    """
    import asyncio

    spec = {
        "enabled": True, "queries": ["{seed} a", "{seed} b", "{seed} c", "{seed} d"],
        "per_query": 5, "max_items": 3, "min_bytes": 0, "allow_animated": True,
    }

    async def fake_search(q, count):
        return [{"source_url": f"{q}#{i}"} for i in range(5)]

    async def fake_ingest(db, rid, sid, q, cand, spec):
        await asyncio.sleep(0)          # 让四个 query 真正交错
        return {"asset_id": cand["source_url"], "requirement_id": rid,
                "width": 800, "height": 600, "kind": "image"}

    monkeypatch.setattr(ms, "search_images", fake_search)
    monkeypatch.setattr(ms, "_ingest_one", fake_ingest)

    out = asyncio.run(ms.harvest(_FakeDB(), "requirements:x", "s", "seed", spec))
    assert len(out) == 3, f"配额越界：期望 3，实际 {len(out)}"


def test_harvest_reuses_pool_without_refetching(monkeypatch):
    """素材按需求共享：池子已满就直接返回，不该再打检索。"""
    import asyncio

    calls = []

    async def fake_search(q, count):
        calls.append(q)
        return []

    monkeypatch.setattr(ms, "search_images", fake_search)
    pool = [{"asset_id": f"id{i}"} for i in range(4)]
    spec = {"enabled": True, "queries": ["{seed}"], "max_items": 4}
    out = asyncio.run(ms.harvest(_FakeDB(pool), "requirements:x", "s", "seed", spec))
    assert len(out) == 4
    assert calls == []


# ---------------------------------------------------------------------------
# 快照下发（控制面抓取 → 节点只读）
# ---------------------------------------------------------------------------
def test_harvest_assets_for_stage_skips_when_skill_not_declared(monkeypatch):
    """阶段没关联 media-harvest 就不抓——**关联关系是唯一开关**。

    2026-11-30 事故：需求里的自定义阶段 `skills: []`，素材清单静默关闭，模型只能画
    框图冒充版型图。当时的错解是在代码里按 `stage.kind` 兜底推断——那是绕过阶段配置。
    正确做法是给该阶段勾上 media-harvest（UI / 阶段定义都支持）；本测试守住「不猜」。
    """
    import asyncio

    grabbed = []

    async def fake_harvest(*a, **k):
        grabbed.append(1)
        return []

    monkeypatch.setattr(ms, "harvest", fake_harvest)
    out = asyncio.run(ms.harvest_assets_for_stage(
        _FakeDB(), None, {"id": "diaoyan", "kind": "doc", "skills": []},
        "requirements:x"))
    assert out == [] and grabbed == []


def test_harvest_assets_for_stage_runs_for_declared_skill(monkeypatch):
    """阶段声明了 media-harvest 就抓，与 kind 无关（kind 不参与判定）。"""
    import asyncio

    grabbed = []

    async def fake_harvest(*a, **k):
        grabbed.append(1)
        return []

    monkeypatch.setattr(ms, "harvest", fake_harvest)
    out = asyncio.run(ms.harvest_assets_for_stage(
        _FakeDB(), None, {"id": "diaoyan", "kind": "cli", "skills": ["media-harvest"]},
        "requirements:x"))
    assert out == [] and grabbed == [1]


def test_harvest_assets_for_stage_strips_control_plane_paths(monkeypatch):
    """下发给节点的素材不带 storage_path：节点不需要，也不该知道控制面目录结构。"""
    import asyncio

    async def fake_harvest(db, rid, sid, seed, spec):
        return [{"asset_id": "id1", "kind": "image", "width": 800, "height": 600,
                 "title": "卫衣正面", "source_url": "https://img.example/a.jpg",
                 "page_url": "https://example.com/p", "query": "秋冬卫衣 正面",
                 "stage_id": "research", "storage_path": "data/media/aa/x.jpg"}]

    monkeypatch.setattr(ms, "harvest", fake_harvest)
    out = asyncio.run(ms.harvest_assets_for_stage(
        _FakeDB(), None, {"id": "research", "skills": ["media-harvest"]},
        "requirements:x"))
    assert out and out[0]["asset_id"] == "id1"
    assert out[0]["source_url"] == "https://img.example/a.jpg"
    assert "storage_path" not in out[0]
