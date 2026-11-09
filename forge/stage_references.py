"""阶段 prompt 引用块构造（从 StageOrchestrator 抽出的纯函数，P1-D 拆分第一步）。

墨衡视角：StageOrchestrator 是 2780 行的 god class，按「纯函数 / 阶段子模块」逐步拆分。
本模块只负责把「需求级文件引用」与「阶段间文档引用」渲染为 prompt 章节，
不访问 DB、不依赖实例状态，便于单测与复用，是安全可验证的拆分起点。

经济性（C/E/T）：
- E 缓存：调用方（_append_references）对每个阶段只取一次需求记录下传（见 P0-C），
  本模块纯函数可被任意阶段共享，无需重复 IO。
- C 成本：外部接口 / 三方平台地址 / 参考文件统一在「参考资料」章节按需取用，
  避免散落重复，减少冗余 token。
"""

from typing import Dict, Any, List
import re

# 单条引用注入 prompt 的长度钳制：防止大文件 / 长描述把每个阶段的 prompt 撑爆
# （「参考资料」块对所有阶段共享注入，钳制在源头做一次即可）。
_REF_TEXT_CLAMP = 500
_REF_DESC_CLAMP = 200
# url 快照注入钳制：快照正文比 legacy text 更有信息量，给更大额度
# （与 url_snapshot.MAX_SNAPSHOT_CHARS 落库上限形成「落库 20000 / 注入 2000」递减）
_REF_SNAPSHOT_CLAMP = 2000


def _clamp(s: str, n: int) -> str:
    s = (s or "").strip()
    return s if len(s) <= n else s[:n] + "…（截断）"


def build_requirement_references_block(rec: Dict[str, Any]) -> str:
    """需求级文件引用（外部接口 / 三方平台地址 / 参考文件）→「参考资料」章节。

    所有阶段共享同一份引用，模型按本阶段需要自行取用（需求点 1：在各阶段按需使用）。
    rec 为已取到的需求记录（可为 None，此时返回空串）。

    P0 修复（引用失配）：前端 RequirementReference 的 file 类型只存 `path` 字段
    （webui/src/lib/api.ts），旧渲染器读的 `text` / `file_name` 是 upload 机制下线后
    遗留的幽灵字段——全代码库无写入方，导致 file 引用注入时渲染成「【文件】xxx（）」，
    路径丢失、内容为空，模型无法按需取用。现以 `path` 为唯一事实源显式注入；
    兼容保留旧 text 字段（若有则钳制后附注），保证历史数据不炸。
    """
    refs = (rec or {}).get("references") or []
    if not refs:
        return ""
    lines = ["# 参考资料（按需取用，必要时在产出中显式引用其结论 / 字段 / 接口约定）"]
    for r in refs:
        name = r.get("name") or "未命名参考"
        kind = r.get("kind")
        desc = _clamp(r.get("description") or "", _REF_DESC_CLAMP)
        if kind == "url":
            url = r.get("url") or ""
            # 快照缓存（服务端预取）：有 ok 快照时注入正文而非裸 URL——
            # LLM 无网络抓取能力，裸 URL 对模型只是无法取用的字符串（审计 P2）。
            snap = r.get("snapshot") or {}
            if snap.get("status") == "ok" and (snap.get("content") or "").strip():
                fetched = (snap.get("fetched_at") or "")[:10]
                orig = snap.get("original_chars")
                line = (f"- 【链接】{name}：{url}"
                        f"（服务端快照 {fetched}，原文约 {orig} 字符）")
                if desc:
                    line += f" —— {desc}"
                line += f"：\n{_clamp(snap['content'], _REF_SNAPSHOT_CLAMP)}"
            else:
                line = f"- 【链接】{name}：{url}"
                if snap.get("status") == "failed":
                    line += f"（快照获取失败：{(snap.get('error') or '')[:120]}）"
                elif not snap:
                    line += "（服务端尚未抓取快照）"
                if desc:
                    line += f" —— {desc}"
            lines.append(line)
        else:
            text = (r.get("text") or "").strip()
            if kind == "file":
                path = (r.get("path") or "").strip()
                if path:
                    # 路径显式注入：执行器路径（claude_cli）可真实读取该文件
                    head = f"- 【文件】{name}：{path}（本地文件路径，可按需读取）"
                else:
                    # 无路径的历史数据：至少保住展示名，不再渲染成空括号
                    fname = r.get("file_name") or ""
                    head = f"- 【文件】{name}（{fname}）" if fname else f"- 【文件】{name}"
            else:
                head = f"- 【文本】{name}"
            if desc:
                head += f" —— {desc}"
            if text:
                head += f"：\n{_clamp(text, _REF_TEXT_CLAMP)}"
            lines.append(head)
    return "\n\n".join(lines)


# 正文内嵌引用标记：[文字](ref:<id>)。id 由前端 makeRefId 生成（字母数字下划线）。
_REF_MARK_RE = re.compile(r"\(ref:([A-Za-z0-9_.\-]+)\)")


def purge_orphan_references(content: str, refs: List[dict]) -> List[dict]:
    """以正文中的 (ref:<id>) 标记为唯一事实源，剔除「列表里有、正文已无标记」的孤儿引用。

    P1（反向一致性守护）：引用列表删除走 CitationList 时会同步 stripCitation 还原正文
    （正向一致）；但用户直接编辑正文删掉标记时列表不会自动收敛，孤儿条目会持续注入
    每阶段 prompt（噪音 + token）。凡更新正文时调用本函数即可回收孤儿。
    保守策略：裸出现的 (ref:id)（非 Markdown 链接形态）也算标记，宁可保留不误删。
    """
    marks = set(_REF_MARK_RE.findall(content or ""))
    return [r for r in (refs or []) if (r or {}).get("id") in marks]


def build_doc_references_block(requirement_id: str, rec: Dict[str, Any], stage: Dict[str, Any]) -> str:
    """显式声明「本阶段引用的文档」（需求点 2）：调研阶段引用需求文档，
    其余阶段引用全部上游（input_doc_types）已确认产出。

    rec 为已取到的需求记录（可为 None，回落到 requirement_id 作为需求名）。
    """
    req_name = (rec or {}).get("name") or requirement_id
    lines: List[str] = [
        "# 本阶段引用的文档",
        f"- 需求文档：《{req_name}》（作为本阶段的总依据，见下方「需求」章节）",
    ]
    ups = stage.get("input_doc_types") or []
    if ups:
        lines.append("- 上游阶段产出（已确认，作为本阶段输入，见下方对应章节）：")
        for up in ups:
            lines.append(f"  - {up}")
    return "\n".join(lines)
