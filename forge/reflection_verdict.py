"""反思判定解析：结论有效性、豁免叠加、JSON 抢救与归一化、来源分类。

由 stage_reflection.py 机械拆分而来；方法体零改写。
"""

import json
import re
import difflib
from datetime import datetime

from typing import Dict, Any, List, Optional

from .stage_sections import validate_required_sections

def reflection_has_judgment(data: Dict[str, Any]) -> bool:
    """这份反思是否**真的判过**至少一条验收标准 —— 全系统唯一判据。

    「有结论」不等于「判过」：模型可能给 overall=unknown 且 items=[]（执行器只回叙述、
    把外层包装字段当结论），也可能给 overall=fail 却没有任何条目依据。两者都不能当作
    一次有效的重新判定——否则会把旧结论覆盖成空，还顺手清掉「反思过期」标记，用户看到
    「已重新反思」但卡片毫无变化（2026-11-21 现场）。

    判据只看条目数（`checked` 随 items 派生），不掺 overall——条目为空时结论没有依据，
    放行与拦截都失去意义。
    """
    try:
        checked = int((data or {}).get("checked") or 0)
    except (TypeError, ValueError):
        checked = 0
    if checked <= 0:
        checked = len((data or {}).get("items") or [])
    return checked > 0


# 裁判通道层面的失败特征（CLI 警告 / 网关连不上 / 上游 5xx）。与「模型没按格式答」
# 是两类问题：前者要人去看代理与上游，后者只需重跑或换通道。
_CHANNEL_FAILURE_MARKERS = (
    "[claude-code:", "Connection error", "InternalServerError", "APIConnectionError",
    "unrecognized_model", "No connected db", "no_db_connection",
)


def reflection_channel_failed(data: Dict[str, Any]) -> bool:
    """本轮零判定是否由**通道不可用**造成（而非产出内容）。"""
    raw = ((data or {}).get("narrative") or (data or {}).get("summary") or "")
    return any(mark in raw for mark in _CHANNEL_FAILURE_MARKERS)


# 全量重判后「确定性事实类未达标项」的保护（通用 re-reflect 专用）。
#
# 局部重验（revalidate_unmet_reflection）只把上一轮 unmet 项交给评审员，且对
# objective / section_contract 不许翻案；而通用 re-reflect 是**全量重判**且
# verifications=None——不注入构建 / 测试客观证据，LLM 只看正文就可能把
# 「构建必须通过」翻成达标，用「模型改口」推翻客观事实。这里补齐同一纪律。
_PRESERVE_SOURCES = ("objective", "section_contract")
# 新判定里出现这些 source 说明命中了更强的确定性通过信号（章节校验强制置 met /
# 绑定数豁免），比旧结论硬，保留新判定、不翻回。
_FRESH_DETERMINISTIC_PASS = ("section_pass", "single_system_exempt")


def preserve_objective_unmet(old_items: List[Dict[str, Any]],
                             fresh: Dict[str, Any],
                             all_sections_pass: Optional[bool] = None) -> Dict[str, Any]:
    """全量重判（verifications=None）后，保护「确定性事实类」未达标项不被文字重判翻案。

    保护规则（与局部重验 ``revalidate_unmet_reflection`` 对齐）：
    - 上一轮 source=objective（构建/测试失败）：本轮永远没有客观证据 → 一律不翻案；
    - 上一轮 source=section_contract（缺章）：``all_sections_pass=True``（必备章节
      确定性校验当前全部通过）时允许翻案——现实已经变了；False / 未知（校验异常）
      时不翻案，保守方向交人工。

    例外：新判定命中确定性通过信号（source ∈ _FRESH_DETERMINISTIC_PASS）时保留
    新判定。匹配口径与局部重验一致：去空白归一化精确命中，未命中取唯一近邻
    （相似度 ≥0.82，歧义不合并）。无改动时原样返回；有改动返回浅拷贝并重算
    unmet / overall，置 ``objective_preserved=True`` 留痕。
    """
    items = [dict(i) for i in ((fresh or {}).get("items") or []) if isinstance(i, dict)]
    protected = [it for it in (old_items or [])
                 if isinstance(it, dict) and not it.get("met")
                 and (it.get("source") in _PRESERVE_SOURCES)]
    if not items or not protected:
        return fresh
    def _norm(s) -> str:
        return re.sub(r"\s+", "", str(s or "")).lower()
    by_crit: Dict[str, Dict[str, Any]] = {}
    for it in items:
        by_crit.setdefault(_norm(it.get("criterion")), it)
    used = set()
    changed = False
    for old in protected:
        key = _norm(old.get("criterion"))
        hit = by_crit.get(key)
        if hit is None:
            near = [(difflib.SequenceMatcher(None, key, k).ratio(), k)
                    for k in by_crit if k not in used]
            near = [x for x in near if x[0] >= 0.82]
            if len(near) == 1:
                hit = by_crit[near[0][1]]
        if hit is None:
            continue
        used.add(_norm(hit.get("criterion")))
        if not hit.get("met"):
            continue
        if hit.get("source") in _FRESH_DETERMINISTIC_PASS:
            continue
        if old.get("source") == "section_contract" and all_sections_pass is True:
            continue  # 章节确定性校验当前全通过：现实已变，允许翻案
        hit["met"] = False
        prev = (hit.get("comment") or "").strip()
        hit["comment"] = (prev + " " if prev else "") + \
            ("（上一轮由客观验证判为未达标，本轮重判未注入构建/测试证据，不因文字重判翻案；"
             if old.get("source") == "objective" else
             "（上一轮由章节校验判为缺章，本轮重判未注入章节校验结果，不因文字重判翻案；")
        hit["comment"] += "如已修复请重跑本阶段刷新客观证据）"
        hit["source"] = old.get("source") or "objective"
        changed = True
    if changed:
        fresh = dict(fresh or {})
        unmet = [i for i in items if not i.get("met")]
        fresh["items"] = items
        fresh["unmet"] = len(unmet)
        fresh["overall"] = "pass" if not unmet else (
            "partial" if any(i.get("met") for i in items) else "fail")
        fresh["objective_preserved"] = True
    return fresh


def reflection_empty_hint(data: Dict[str, Any]) -> str:
    """零判定时的可操作说明（首句自足，后续附通道原文摘录）。

    文案按「首句即结论 + 怎么做」写：前端提示条只有一行位置，整段会被截断，
    把最关键的动作放在第一句才不会变成「报了个错但没说怎么办」。
    """
    raw = ((data or {}).get("narrative") or (data or {}).get("summary") or "").strip()
    channel_down = reflection_channel_failed(data)
    excerpt = ("通道原文摘录：" + raw[:600]) if raw else "通道未返回任何文本。"
    if channel_down:
        return (
            "验收裁判通道调用失败，本轮没有产生任何判定（**不是产出内容的问题**）："
            "请检查 LiteLLM 代理（默认 127.0.0.1:4000）与上游网关是否可达，"
            "或把验收方案临时改为自研通道后重试。已保留上一轮结论、不清除「反思已过期」标记。\n"
            + excerpt
        )
    return (
        "本轮反思没有判定任何一条验收标准（模型未按 JSON 返回 items）："
        "建议改用自研验收通道或大上下文模型后重试；"
        "若已人工核对过产出，可在确认对话框填写理由走「带责豁免」。"
        "已保留上一轮结论、不清除「反思已过期」标记。\n"
        + excerpt
    )

# 独立评审纪律（strict_evidence 开启时追加到 system prompt）。
#
# 生产级清单红线：禁止「生成者自评」。即便裁判模型与生成模型相同，也必须切断
# 「作者自述 → 直接放行」的捷径——否则反思会退化为对产出文字的复述，失去验收价值。
# 具体做法：把「作者自我评价」明确排除在证据之外，要求 met=true 必须有可定位依据；
# 唯一豁免是【人工逐项确认的结论】——用户逐条点过确认的才算，作者自己在产出里写的

class ReflectionVerdictMixin:
    def _apply_single_system_exemption(self, data: Dict[str, Any],
                                      acceptance: List[str],
                                      codebase_count: int) -> Dict[str, Any]:
        """单系统豁免：绑定 <2 个系统时，把涉及「跨代码库数据交互 / 跨系统契约专章」且被误判
        未满足的验收项强制置为 met=true（视为 N/A），避免把仅多系统才适用的强制项误判为缺失。

        与 `check_research_interaction_format` 门禁的单库豁免保持一致：单系统不存在跨系统契约，
        该类验收项前提不成立。仅确定性地修正 LLM 误判，不触碰真正缺失的实质项。
        """
        if codebase_count is None or codebase_count < 0 or codebase_count >= 2:
            return data
        items = data.get("items") or []
        if not items:
            return data
        hints = ("跨代码库数据交互", "跨系统交互", "跨系统契约专章", "跨系统数据交互",
                 "多代码库", "对端系统", "跨系统契约")
        # 仅当 acceptance 里确实存在「多系统条件类」验收项时才启用豁免，避免误伤其它阶段
        # （如 design/build 里「与台账已确认契约一致」这类虽含「台账」但不含上述关键词的项）。
        if not any(any(h in a for h in hints) for a in (acceptance or [])):
            return data
        changed = False
        for it in items:
            if it.get("met"):
                continue
            crit = it.get("criterion") or ""
            if any(h in crit for h in hints):
                it["met"] = True
                prev = (it.get("comment") or "").strip()
                it["comment"] = (prev + " " if prev else "") + \
                    "（不适用：仅绑定单系统，无跨系统交互，本条验收前提不成立，自动判为满足）"
                it["source"] = "single_system_exempt"
                changed = True
        if changed:
            unmet = [i for i in items if not i.get("met")]
            data["unmet"] = len(unmet)
            data["checked"] = len(items)
            data["overall"] = "pass" if not unmet else ("partial" if any(
                i.get("met") for i in items) else "fail")
        return data

    def _apply_section_pass_exemption(self, stage: Dict[str, Any], full: str,
                                     data: Dict[str, Any]) -> Dict[str, Any]:
        """必备章节确定性校验已通过时，纠正 LLM 的「缺章」误判（与单系统豁免对称）。

        为什么需要：`_build_reflection_prompt` 已把章节通过状态注入提示词，但模型仍可能
        无视注入、凭印象判「整章缺失」，导致实际存在的章节被反复打回且无法自愈（缺章自愈
        只处理真正 kind=missing 的项）。单系统豁免走的是同一条纪律——确定性结果优先于
        LLM 主观判定——本方法补齐另一半。

        判据唯一源：`validate_required_sections`（与确认门禁 `gate_service` 同源），
        只纠正 met，不新增语义。命中靠章节 `match` 正则而非子串包含，避免「业务语言纪律」
        这类长文本被「现状分析」「mermaid」等词误伤。`source` 记 `section_pass` 留痕，
        与 `single_system_exempt` 同属「确定性纠正」而非 LLM 判定。
        """
        sections = (stage or {}).get("required_sections") or []
        items = data.get("items") or []
        if not sections or not items or not full:
            return data
        try:
            ok_ids = {r["id"] for r in validate_required_sections(stage, full) if r.get("ok")}
        except Exception:
            return data  # 校验异常一律不改判定，与 stage_sections 的降级纪律一致
        if not ok_ids:
            return data
        changed = False
        for it in items:
            if it.get("met"):
                continue
            crit = str(it.get("criterion") or "")
            for sec in sections:
                if sec.get("id") not in ok_ids:
                    continue
                match = sec.get("match")
                if not match:
                    continue
                try:
                    if not re.search(match, crit, re.IGNORECASE):
                        continue
                except re.error:
                    continue  # 正则非法时不动判定，交由人工
                it["met"] = True
                prev = (it.get("comment") or "").strip()
                it["comment"] = (prev + " " if prev else "") + \
                    "（该章节确定性校验已通过，本条自动判为满足）"
                it["source"] = "section_pass"
                changed = True
                break
        if changed:
            unmet = [i for i in items if not i.get("met")]
            data["unmet"] = len(unmet)
            data["checked"] = len(items)
            data["overall"] = "pass" if not unmet else (
                "partial" if any(i.get("met") for i in items) else "fail")
        return data

    # --------------------------------------------------------------- JSON 容错解析
    # 复读探针：模型（尤其是本地小模型）在 comment 里卡进循环时，会把同一句话
    # 翻来覆去重写几十遍直到 max_tokens 截断。以句末标点为界切块，同一个 30 字以上
    # 的句子出现第 2 次就说明卡循环了——正常评审意见不会把长句原样重写两遍。
    _REPEAT_MIN_BLOCK = 30
    _REPEAT_LIMIT = 2

    @classmethod
    def _collapse_repeats(cls, text: str) -> str:
        """折叠模型复读：同一长句重复出现时只保留首次，其后截断并标注。

        为什么按句子而不按滑窗：复读是「整句反复重写」，而滑窗片段在第二次出现时的
        偏移与第一次不同，按片段下标截断会把正文一起砍掉（实测截成空串）。
        """
        if not text or len(text) < cls._REPEAT_MIN_BLOCK * cls._REPEAT_LIMIT:
            return text
        parts = [p for p in re.split(r"(?<=[。；！？;!?])", text) if p]
        if len(parts) < cls._REPEAT_LIMIT:
            return text
        seen: Dict[str, int] = {}
        kept: List[str] = []
        for p in parts:
            key = p.strip()
            if len(key) >= cls._REPEAT_MIN_BLOCK:
                n = seen.get(key, 0) + 1
                seen[key] = n
                if n >= cls._REPEAT_LIMIT:
                    kept.append(f"…（模型在此处陷入重复，已截断；原文 {len(text)} 字）")
                    break
            kept.append(p)
        return "".join(kept)

    @classmethod
    def _salvage_partial_reflection(cls, raw: str) -> Optional[Dict[str, Any]]:
        """从**被截断（未闭合）**的反思 JSON 里抢救已完整的部分。

        为什么需要：模型复读到 max_tokens 截断时，JSON 根本不会闭合，
        `_extract_json_object` 只能返回 None，于是整个反思退化成「解析失败 / 未知」——
        而 `overall`、`summary` 和前面几条完整的 item 其实早就写完了，全部白扔。
        实测一条 fail 结论因此变成「未知」，用户看到的是系统故障而不是评审意见。

        只做字段级宽容提取，不做语法修补：criterion / met / comment 各取第一个匹配；
        最后一条被截断的 item 也保留（comment 取到段落末尾）。
        """
        if not raw:
            return None

        def _unescape(s: str) -> str:
            try:
                return json.loads('"' + s + '"')
            except Exception:
                return s.replace('\\"', '"').replace("\\n", "\n")

        overall = ""
        m = re.search(r'"overall"\s*:\s*"(pass|partial|fail|unknown)"', raw or "", re.I)
        if m:
            overall = m.group(1).lower()
        summary = ""
        m = re.search(r'"summary"\s*:\s*"((?:[^"\\]|\\.)*)"', raw or "")
        if m:
            summary = _unescape(m.group(1))
        items: List[Dict[str, Any]] = []
        # 以 `{"criterion"` 为切分点：不要求闭合，最后一段可能就是被截断的那条
        for part in re.split(r'\{\s*"criterion"\s*:\s*"', raw or "")[1:]:
            m = re.match(r'((?:[^"\\]|\\.)*)"', part)
            crit = _unescape(m.group(1) if m else part.split('"')[0]).strip()
            if not crit:
                continue
            met = False
            mm = re.search(r'"met"\s*:\s*(true|false|"true"|"false")', part, re.I)
            if mm:
                met = mm.group(1).strip('"').lower() == "true"
            cm = re.search(r'"comment"\s*:\s*"((?:[^"\\]|\\.)*)"', part)
            if cm:
                comment = _unescape(cm.group(1))
            else:
                # 被截断的 comment：没有闭合引号，取到该段末尾
                cm2 = re.search(r'"comment"\s*:\s*"?(.*)$', part, re.S)
                comment = (cm2.group(1) if cm2 else "").rstrip(' "}],').strip()
            items.append({"criterion": crit, "met": met,
                          "comment": cls._collapse_repeats(comment)})
        if not overall and not items:
            return None
        return {"overall": overall, "summary": summary, "items": items,
                "suggestions": [], "_salvaged": True}

    @staticmethod
    def _extract_json_object(raw: str):
        """从模型输出中抽取首个 JSON 对象：容忍 ```json 围栏、前后说明文字、嵌套花括号、
        字符串内含花括号、尾随逗号与尾随文字。"""
        if not raw:
            return None
        s = raw.strip()
        if s.startswith("```"):
            # 去掉代码围栏（可能带 json / JSON 语言标识）
            s = s.strip("`").strip()
            for pref in ("json", "JSON"):
                if s.lower().startswith(pref):
                    s = s[len(pref):].strip()
                    break
        start = s.find("{")
        if start == -1:
            return None
        # 从首个 { 起按括号配平找到闭合的 }，避免 rfind('}') 在嵌套 / 字符串内含花括号时误截
        depth = 0
        in_str = False
        esc = False
        end = -1
        for idx in range(start, len(s)):
            ch = s[idx]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end = idx
                    break
        if end == -1:
            return None
        frag = s[start:end + 1]
        try:
            return json.loads(frag)
        except Exception:
            # 容忍尾随逗号等轻微语法问题后重试一次
            try:
                return json.loads(re.sub(r",\s*([}\]])", r"\1", frag))
            except Exception:
                return None

    @staticmethod
    def _coerce_met(raw) -> bool:
        """把 met 统一归为布尔：模型有时返回字符串 "true"/"false"，bool("false") 会误判为 True。"""
        if isinstance(raw, bool):
            return raw
        if isinstance(raw, str):
            return raw.strip().lower() in ("true", "1", "yes", "y")
        return bool(raw)

    def _normalize_reflection(self, raw: str, provider: str = None, model: str = None) -> Dict[str, Any]:
        """把模型原始输出规整为结构化反思；解析失败回落为 narrative（overall=unknown）。"""
        model_tag = f"{provider}/{model}" if provider else (model or "")
        base = {"generated_at": datetime.now().isoformat(), "model": model_tag}
        data = self._extract_json_object(raw)
        salvaged = False
        if not isinstance(data, dict):
            # 二次机会：输出被截断（复读到 max_tokens 上限）时 JSON 不闭合，
            # 但 overall / summary / 前面几条 item 已经写完——不能整份丢掉。
            data = self._salvage_partial_reflection(raw)
            salvaged = isinstance(data, dict)
        if not isinstance(data, dict):
            return {
                **base,
                "overall": "unknown",
                "summary": "反思结果解析失败（模型未返回有效 JSON），保留原始反思文本备查。",
                "items": [],
                "suggestions": [],
                "narrative": self._collapse_repeats((raw or "").strip())[:4000],
                "checked": 0,
                "unmet": 0,
            }
        items = []
        for it in (data.get("items") or []):
            if not isinstance(it, dict):
                continue
            crit = str(it.get("criterion") or "").strip()
            if not crit:
                continue
            raw_source = str(it.get("source") or "").strip().lower()
            if raw_source in ("llm", "section_contract", "interaction_gate", "objective", "met"):
                src = raw_source
            else:
                src = None  # 交由 _classify_reflection_sources 确定性兜底
            items.append({
                "criterion": crit,
                "met": self._coerce_met(it.get("met")),
                # 复读折叠：模型卡进循环时 comment 会重复几十遍，界面上全是同一句话
                "comment": self._collapse_repeats(str(it.get("comment") or "").strip()),
                "source": src,
            })
        overall = str(data.get("overall") or "").strip().lower()
        if overall not in ("pass", "partial", "fail"):
            # 模型未给合法 overall 时，依 items 推断整体结论
            if items and all(i["met"] for i in items):
                overall = "pass"
            elif items and any(i["met"] for i in items):
                overall = "partial"
            elif items:
                overall = "fail"
            else:
                overall = "unknown"
        suggestions = [self._collapse_repeats(str(s).strip())
                       for s in (data.get("suggestions") or []) if str(s).strip()]
        summary = self._collapse_repeats(str(data.get("summary") or "").strip())
        if salvaged:
            # 让「为什么只有 N 条」可见：不是漏判，是模型输出在中途被截断
            note = (f"（模型输出在评审过程中被截断，已从残缺 JSON 抢救 {len(items)} 条判定；"
                    f"结论与已完成的条目有效，剩余条目需重跑本次反思补全）")
            summary = (summary + note) if summary else note
        result = {
            **base,
            "overall": overall,
            "summary": summary,
            "items": items,
            "suggestions": suggestions,
            "checked": len(items),
            "unmet": sum(1 for i in items if not i["met"]),
        }
        if not items:
            # 零判定：模型返回了合法 JSON，却没有一条带 criterion 的判定。这既不是
            # 「全部通过」，也不是「解析失败」——常见于执行器只回了叙述 / 把外层包装
            # 字段当成结论。必须把原始输出留下来，否则库里只有 overall=unknown /
            # checked=0，用户看到「反思成功」却什么都没有，排查时也无从下手。
            result["narrative"] = self._collapse_repeats((raw or "").strip())[:4000]
            if not summary:
                result["summary"] = ("反思未产生任何条目判定（模型输出中没有 criterion 字段），"
                                     "原始输出已保留备查。")
        return result

    # ----------------------------------------------------- 确定性 source 归类（F7 依据）
    @staticmethod
    def _section_heading_tokens(match: str) -> List[str]:
        """从章节 ``match`` 正则里抽出「标题词」候选（按 ``|`` 切分的字面分支）。

        为什么不用 guidance 前缀做子串匹配：旧实现取 ``guid[:20]`` 与判定词做子串
        包含，散文前缀（如「报告必须给出清晰的现状分」）里的通用词会把无关验收项
        误标成 section_contract——而 section_contract 是 F7 认定的「格式类」，
        误标会让实质质量问题绕过「禁止自动修复」的闸门。match 的分支（如
        ``现状分析|as-is``）才是章节标题本身，语义强得多。
        """
        out: List[str] = []
        for branch in re.split(r"\|", str(match or "")):
            t = re.sub(r"[\^$\(\)\[\]\{\}\?\s]", "", branch).lower()
            if len(t) >= 2:
                out.append(t)
        return out

    def _classify_reflection_sources(self, stage: dict, full: str,
                                    acceptance: List[str],
                                    verifications: List[Dict[str, Any]],
                                    data: Dict[str, Any]) -> Dict[str, Any]:
        """给反思 items 打 source 标签（确定性兜底），覆盖 LLM 漏填/错填。

        source ∈ {met, section_contract, interaction_gate, objective, llm}：
        - met==True → "met"（不影响自动修复判定）；
        - 未达标项若被「确定性检查」覆盖 → section_contract / interaction_gate / objective；
        - 其余 → "llm"（需人工/模型实质判断，禁止自动修复）。

        这是 F7「仅格式类自动修复」的唯一权威依据——必须确定性、零 LLM 参与。
        标签决定能不能自动重跑，因此**宁可漏归（多交人工）不可宽归（误自动修复）**：
        interaction_gate 只认「跨系统」级明确标记（跨代码库 / 跨系统 / 多代码库 /
        对端系统），刻意不收裸词「交互 / 契约 / 对接」——design 阶段「前端原型已与
        后端接口契约对齐」这类单系统实质标准曾因裸词「契约」被归成格式类。
        """
        # 收集确定性「格式类」信号
        section_texts = []
        if stage.get("required_sections"):
            try:
                failed = [r for r in validate_required_sections(stage, full) if not r["ok"]]
                for r in failed:
                    section_texts.append((r["id"], r.get("guidance", ""), r.get("match", "")))
            except Exception:
                pass
        # 客观验证（构建/测试）未通过的标签集合：未达标项若命中即 objective
        obj_labels = set()
        for v in (verifications or []):
            if not v.get("passed"):
                obj_labels.add(str(v.get("label") or "").strip())

        items = []
        for it in (data.get("items") or []):
            crit = it.get("criterion", "")
            met = it.get("met")
            if met:
                it = dict(it)
                it["source"] = "met"
                items.append(it)
                continue
            src = it.get("source")
            # 1) section_contract：未达标项的判定词命中某失败章节的 id / 标题词
            if src != "llm" and section_texts:
                blob = (crit + " " + (it.get("comment", ""))).lower()
                for sid, _guid, match in section_texts:
                    tokens = self._section_heading_tokens(match)
                    if sid.lower() in blob or any(t in blob for t in tokens):
                        it = dict(it); it["source"] = "section_contract"; items.append(it); break
                else:
                    pass
                if it.get("source") == "section_contract":
                    continue
            # 2) objective：未达标项命中某未通过的客观验证标签
            if obj_labels:
                if any(lbl and lbl.lower() in (crit + " " + it.get("comment", "")).lower()
                       for lbl in obj_labels):
                    it = dict(it); it["source"] = "objective"; items.append(it); continue
            # 3) interaction_gate：判定词带「跨系统」级明确标记（见方法 docstring 的收窄理由）
            kw = ("跨代码库", "跨系统", "多代码库", "对端系统")
            if any(k in crit for k in kw):
                it = dict(it); it["source"] = "interaction_gate"; items.append(it); continue
            # 4) 兜底：llm
            it = dict(it); it["source"] = "llm"; items.append(it)
        data = dict(data)
        data["items"] = items
        return data

    # ----------------------------------------------------------- F1 修复反馈块
