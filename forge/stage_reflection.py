"""
forge · 运行后验收反思（Stage Reflection Mixin）

每个阶段运行产出草稿后、保存之前，依据本阶段「验收标准」对产出发起一次**独立的
评审 LLM 调用**（reviewer 视角），逐条判定验收标准是否满足，给出依据 / 缺失点 /
改进建议与整体结论（pass / partial / fail）。

产出两份：
  - 控制台：把结构化结论渲染为简洁 Markdown，随运行流实时展示——用户在「运行结束
    之前」即可看到「产出是否满足验收标准」的逐条判定（不计入草稿正文 full，full
    始终是纯净的阶段产出文档）；
  - 持久化：结构化结论随草稿写入阶段状态 `reflection` 字段，供看板 StageCard 常驻展示。

设计要点：
  - 反思是「检查」而非「门禁」：不影响草稿保存、不阻塞运行；即便反思 LLM 调用失败，
    也只降级为一条 notice，阶段产出照常保存（杜绝因评审调用故障丢失阶段产出）。
  - 复用 run_agent_stream（OpenAI 兼容 /chat/completions），对自研（self）与执行器
    （shell，claude_cli 经 LiteLLM）两种模式通用——反思直接用阶段自身解析出的
    provider / model 即可，无需额外配置。
  - 严格 JSON 输出 + 容错解析：模型偶尔包裹 ```json 围栏或夹带说明文字时，抽取首个
    JSON 对象；解析失败回落为 narrative（overall=unknown）并保留原文，绝不抛异常。
"""

import json
import re
import difflib
import logging
import shutil
import tempfile
from datetime import datetime

from .cli_executors import get_executor, uses_gateway
from typing import Dict, Any, List, Optional, AsyncIterator

from .stage_constants import _PENDING_HEADING_RE, _CONFIRMED_HEADING_RE
from .stage_config import HUMAN_CONFIRMED_ITEMS_KEY, LEDGER_STAGE_ID
from .stage_sections import validate_required_sections
from .pending_text import split_confirmed_by_source

logger = logging.getLogger(__name__)

# 反思评审员的 system prompt：用 system_prompt_override 注入，避免依赖 agents.yaml
# 是否注册了对应角色（缺省时 _system_prompt 返回空串，也能正常工作）。
_REFLECTION_SYSTEM = (
    "你是一名严谨的软件产研验收评审员，擅长依据明确的验收标准，对一份阶段产出做"
    "客观、逐条的反思检查。你的判断只依据给定的验收标准、阶段产出本身，以及"
    "**用户在阶段卡片上逐条确认过的结论**——后者是既定事实，可作为判定对应验收标准"
    "已满足的**正向证据**，若验收标准已被某条确认结论覆盖，应判 met=true 并引用该"
    "确认项；产出作者自己写下的「已确认事项」只是**自述**，不是事实，必须回正文核对。"
    "你的判断不臆测缺失内容，也不因表述漂亮而放宽判定。你严格按要求的 JSON"
    "结构输出，不附加多余文字。"
    "若存在【客观验证结果】，那是系统实际执行命令得到的**事实证据**，必须作为判定依据："
    "例如构建/编译未通过时，「本地构建/编译通过」这一验收标准必须判定为 met=false；"
    "自动化测试未通过时，「已执行自动化测试」「通过率达标」等验收标准必须判定为 met=false，"
    "并在反思中明确点出其违反，不得因文字描述漂亮而放宽。"
)

# 整体结论 → 中文标签（供控制台 Markdown 与看板徽章共用口径）
_OVERALL_LABEL = {
    "pass": "通过",
    "partial": "部分满足",
    "fail": "未满足",
    "unknown": "未知",
}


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
# `- [x]` 同样属自述，不享受该豁免（否则作者一行自声明即可让自己的验收项通过）。
_STRICT_EVIDENCE_DISCIPLINE = (
    "\n\n# 独立评审纪律（本次强制，违反即视为评审无效）\n"
    "- 你与产出作者**不共享上下文**：正文里的**自我评价**（如「已完成」「已覆盖」"
    "「符合要求」「已实现」「已支持」）**不构成证据**，不得据此判定 met=true；\n"
    "- 每条 met=true 必须在 comment 中给出产出里**可定位**的具体依据"
    "（章节标题 / 表格行 / 清单条目 / 代码或命令输出）；无法定位到具体内容时，"
    "必须判 met=false，并在 comment 中注明「无法定位依据」；\n"
    "- 唯一豁免：依据来自【人工逐项确认的结论】时，可直接引用该确认项（那是用户逐条"
    "拍板的既定事实），无需重复定位其正文；【模型自声明的已确认事项】**不享受**该豁免，"
    "它必须按上面的规则在正文里定位依据；\n"
    "- 不得因产出篇幅长、措辞专业、结构完整而放宽实质判定；判定只看「标准是否真被满足」。"
)


def _reflection_system_prompt(strict_evidence: bool = True) -> str:
    """组装反思评审员的 system prompt（严格证据纪律可按配置关闭）。"""
    return _REFLECTION_SYSTEM + (_STRICT_EVIDENCE_DISCIPLINE if strict_evidence else "")


def _extract_sections(full: str, heading_re, max_chars: Optional[int] = 1800) -> str:
    """从阶段产出中抽取所有匹配 `heading_re` 的章节区块（标题行 + 其下内容，直到下一个
    Markdown 标题为止），供反思评审员聚焦文档**自声明的事实**。

    multi_doc 阶段（如设计阶段）的多个子阶段都会产出同类章节（例如 system_architect
    的后端决策、frontend_prototype 的前端结论），因此这里**抽取全部**区块而非仅首个，
    否则会漏掉某些子阶段的声明。
    """
    if not full:
        return ""
    lines = full.splitlines()
    blocks: list = []
    cur = None
    cur_level = 0  # 当前区块起始标题的 # 级数
    for ln in lines:
        hm = re.match(r"^(#{1,6})\s+(.*)$", ln)
        if hm:
            level = len(hm.group(1))
            title = hm.group(2)
            if heading_re.search(title):
                # 命中目标章节标题：结束上一区块，开启新区块
                if cur is not None:
                    blocks.append("\n".join(cur).strip())
                cur = [ln]
                cur_level = level
                continue
            # 非目标标题：仅当级数 <= 区块起始级数时才结束当前区块
            # （更深一级的子标题如「### 9.1」属于本区块，须保留其内容）
            if cur is not None and level <= cur_level:
                blocks.append("\n".join(cur).strip())
                cur = None
                cur_level = 0
            if cur is not None:
                cur.append(ln)
            continue
        if cur is not None:
            cur.append(ln)
    if cur is not None:
        blocks.append("\n".join(cur).strip())
    blocks = [b for b in blocks if b]
    if not blocks:
        return ""
    text = "\n\n".join(blocks).strip()
    if max_chars and len(text) > max_chars:
        text = text[:max_chars] + "\n…(已截断)"
    return text


def _extract_pending_section(full: str, max_chars: int = 1800) -> str:
    """抽取全部「待确认事项」区块（仅仍待用户拍板的开放决策点），供反思评审员了解
    本阶段**仍待确认**的事项。已闭环结论请走 `_extract_confirmed_section`。"""
    return _extract_sections(full, _PENDING_HEADING_RE, max_chars)


def _extract_confirmed_section(full: str, max_chars: Optional[int] = 1800) -> str:
    """抽取全部「已确认事项」区块原文（**含模型自声明**）。

    只负责取文本，不判来源：`_build_reflection_prompt` 会再把结果交给
    `pending_text.split_confirmed_by_source`，按「人工逐项确认 / 模型自声明」分栏。
    直接把整章当正向证据是本模块 2026-11-30 修掉的漏洞（作者补一行 `- [x]` 即可自证）。
    """
    return _extract_sections(full, _CONFIRMED_HEADING_RE, max_chars)


class StageReflectionMixin:
    """运行后验收反思：产出草稿后、保存前，依据验收标准对产出发起一次评审 LLM 调用。"""

    async def _reflect_on_acceptance(
        self,
        stage: dict,
        requirement_id: str,
        full: str,
        acceptance: List[str],
        provider: str = None,
        model: str = None,
        verifications: List[Dict[str, Any]] = None,
    ) -> AsyncIterator[dict]:
        """依据本阶段验收标准对 `full` 产出发起一次反思检查。

        生成器 yield 的字典由 run_stage 消费：
          - {"type": "content", "text": <markdown>}  → 渲染为控制台正文流实时展示（不计入草稿 full）；
          - {"type": "notice",  "text": ...}         → 过程提示（跳过 / 失败降级）；
          - {"type": "usage",   ...}                 → 供 run_stage 累计 token 消耗；
          - {"type": "reflection_result", "data": {}} → 本轮结构化结论（终态事件，不展示）。
        结论**随事件流返回**而非存实例属性：编排器是进程级单例，同一阶段的多系统可并行
        运行（run_manager 按 (需求, 阶段, 系统) 分会话），实例属性会被并发运行互相覆盖，
        导致 B 系统把 A 系统的反思结论写成自己的。消费方各自从终态事件取本轮结论。
        任何异常都在内部消化并降级为 notice，绝不向上抛（避免拖垮阶段运行）。
        """
        if not acceptance:
            yield {"type": "notice", "text": "\n⚠️ 本阶段未配置验收标准，跳过运行后反思。\n"}
            return

        try:
            yield {"type": "notice", "text": "\n🔍 正在依据本阶段验收标准进行产出反思…\n"}
            # 计算逻辑抽到 _run_reflection_llm：运行流与「决策确认后局部重验」共用同一份
            # 反思判定（归一化 / 确定性归类 / 单系统豁免），避免两处规则漂移。
            events: List[dict] = []
            data = await self._run_reflection_llm(
                stage, requirement_id, full, acceptance,
                provider=provider, model=model, verifications=verifications,
                events=events)
        except Exception as e:
            logger.warning(f"验收反思调用失败（非致命，不影响草稿保存）: {e}", exc_info=True)
            yield {"type": "notice", "text": f"\n⚠️ 验收反思执行失败（不影响产出保存）：{e}\n"}
            return
        # 结论**先于其它事件**发出：调用方即便在收到后续 notice / 正文后提前结束消费，
        # 也已拿到本轮结论（等价于重构前「计算完即设置实例属性」的时序保证）。
        yield {"type": "reflection_result", "data": data}
        # 独立性告警：配置要求独立裁判、实际仍与生成模型同源时，让用户当场看到
        # （否则「不达标」结论的可信度会被误读为终审判决）。
        rv = data.get("reviewer") or {}
        if rv.get("mode") == "self_review" and self._require_independent_reviewer():
            events.append({"type": "notice", "text":
                           "\n⚠️ 本阶段反思为「同模型自评」（裁判与生成共用 "
                           f"`{rv.get('provider')}/{rv.get('model')}`），结论可能存在自评偏差；"
                           "建议在 config/sdlc.yaml 的 `reflection_reviewer` 中配置独立裁判模型。\n"})
        for ev in events:
            yield ev
        md = self._render_reflection_md(data)
        if md:
            yield {"type": "content", "text": md}

    def _require_independent_reviewer(self) -> bool:
        """配置是否强制要求「反思裁判与生成模型不同源」（缺省否）。"""
        try:
            return bool(self.reflection_reviewer().get("require_independent"))
        except Exception:
            return False

    async def _resolve_reflection_reviewer(
        self,
        stage: dict,
        requirement_id: str = None,
        provider: str = None,
        model: str = None,
    ):
        """解析「验收反思裁判」实际使用的后端，并标注是否与生成侧同源。

        完整解析逻辑在 `StagePromptsMixin._effective_reviewer`（四层优先级：需求级
        `reviewer_*` 覆盖 > 阶段 `acceptance_llm` > 全局 `policies.reflection_reviewer`
        > 跟随执行方案）。本方法保留三元组签名供既有调用点使用，执行器信息随 `meta`
        一并返回（`meta["execution_mode"]` / `meta["shell_cli"]`）。

        返回 `(provider, model, meta)`；meta 会随反思结论落库，供前端展示裁判身份与
        可信度提示（`mode`：independent=独立裁判 / self_review=同模型自评）。
        """
        _mode, _cli, rv_provider, rv_model, meta = await self._effective_reviewer(
            stage, requirement_id, param_provider=provider, param_model=model)
        return rv_provider, rv_model, meta

    async def _run_reviewer_shell(
        self,
        prompt: str,
        provider_name: str,
        model: str,
        stage: dict,
        events: List[dict] = None,
        shell_cli: str = None,
    ) -> AsyncIterator[str]:
        """验收方案选择「执行器（shell）」时，用外部 CLI 做一次单轮反思判定。

        与阶段执行复用同一套 CLI 启动链路（`_run_shell_stream`：预算预检 / 代理注入 /
        超时看门狗），差别只在**不授予任何工具、不改动任何文件、不登记取消表**：
          - 反思是「读已有产出 + 判定」，不需要工具；授予工具反而让 14B 模型把时间耗在
            翻文件上（且本地窗口不足）；
          - 不登记 `_EXEC_PROCS`：反思紧跟在阶段执行之后，若沿用同一 (需求, 阶段, 系统)
            键会覆盖真正的阶段执行子进程项，让「停止」误杀 / 误清。
        仅 yield 正文字符串（dict 事件由本方法内部转投 events）。
        """
        # 验收方案可能选的是 native 执行器（codebuddy / trae / dsh）：
        # 这类 CLI 自带账号与模型配置，不需要也不应该解析 claude_cli 代理后端。
        ex = get_executor(shell_cli)
        if uses_gateway(ex):
            _cli_provider_name, cli_provider = self._resolve_cli_backend(provider_name)
        else:
            cli_provider = {}
        # 反思的产出只是一段结构化 JSON（通常 <1k tokens），没必要按阶段的输出上限预留。
        # 执行器路径的预算预检里「输出预留」是硬扣项：沿用阶段配置的 6000 会让 32k 窗口
        # 只剩约 4.7k 给提示词，而反思提示词要装下整份阶段产出 → 稍长就触顶、被迫降级。
        # 这里按反思体量单独压到 2000，把窗口让给输入。
        try:
            cli_provider = dict(cli_provider)
            cli_provider["max_output_tokens"] = min(
                int(cli_provider.get("max_output_tokens") or 2000), 2000)
        except Exception:
            pass
        scratch = tempfile.mkdtemp(prefix="forge_review_")
        try:
            async for chunk in self._run_shell_stream(
                    ex.id, scratch, prompt, [], cli_provider,
                    model or None, edit_files=False,
                    requirement_id=None, stage=None, codebase_id=None):
                if isinstance(chunk, dict):
                    if events is not None and chunk.get("type") in ("notice", "banner"):
                        events.append(chunk)
                    continue
                yield chunk
        finally:
            try:
                shutil.rmtree(scratch)
            except Exception:
                pass

    def _resolve_cli_backend(self, provider_name: str):
        """把「验收方案里的供应商名」解析成可用的 claude_cli 后端（返回 (name, dict)）。

        执行器语义上必须落到 `type: claude_cli` 的后端；用户在验收方案里选的往往仍是
        自研供应商（只为借它的模型别名清单），此时忽略它并回退到第一个 claude_cli 后端，
        与 `_run_shell_stage` 的处理口径一致。
        """
        try:
            p = self.llm.get_provider(provider_name) if provider_name else None
        except Exception:
            p = None
        if p and p.get("type") == "claude_cli":
            return provider_name, p
        for item in (self.llm.list_providers() or {}).get("providers", []):
            if item.get("type") == "claude_cli":
                return item["name"], self.llm.get_provider(item["name"])
        raise RuntimeError(
            "验收方案选择了「执行器」，但 config/providers.yaml 中没有任何 "
            "`type: claude_cli` 的供应商后端。请新增一个（经 LiteLLM 代理）"
            "或把验收方案的执行器改回「自研」。"
        )

    async def _collect_self_stream(self, prompt: str, sys_prompt: str,
                                   provider: str, model: str,
                                   events: List[dict] = None) -> str:
        """走自研通道（/chat/completions）收一次反思正文。

        三处共用：常规自研判定、执行器起不来后的降级、执行器零判定后的降级。
        单点实现，避免三份循环各自演化出不同的事件处理口径（曾出现 error 事件
        一处转 notice、一处直塞，前端表现不一致）。thought 事件忽略——反思的
        思考过程无需展示，也不得混进 raw。
        """
        raw = ""
        async for ev in self.llm.run_agent_stream(
                "quality_reviewer", prompt,
                provider=provider, model=model,
                system_prompt_override=sys_prompt, temperature=0):
            et = ev.get("type", "content")
            if et == "content":
                raw += ev.get("text", "")
            elif et == "usage":
                if events is not None:
                    events.append(ev)
            elif et == "error":
                # 反思调用层面的网关 / 体量预检错误：降级提示，不影响产出保存
                if events is not None:
                    events.append({"type": "notice",
                                   "text": f"\n⚠️ 反思调用返回错误（不影响产出保存）：{ev.get('text', '')}\n"})
        return raw

    async def _run_reflection_llm(
        self,
        stage: dict,
        requirement_id: str,
        full: str,
        acceptance: List[str],
        provider: str = None,
        model: str = None,
        verifications: List[Dict[str, Any]] = None,
        focus_criteria: List[str] = None,
        decision_note: str = "",
        events: List[dict] = None,
    ) -> Dict[str, Any]:
        """执行一次反思 LLM 调用并返回结构化结论。

        刻意**不写** `self._last_reflection`：运行流与后台重验可能并发，实例属性会串扰。
        调用方自行决定结果去向（运行流存实例属性供落库；重验直接合并回旧结论）。

        `focus_criteria` 非空时为「局部重验」：只让评审员判定这些上一轮未达标的标准；
        `decision_note` 注入用户刚闭环的决策，作为改判的事实依据。
        `events` 收集 usage / error 转成的 notice，由调用方自行 emit。
        """
        # 绑定系统数：用于「单系统豁免」——只绑 1 个系统时，「跨代码库数据交互 / 跨系统契约
        # 专章」类验收项前提不成立，不应判为缺失。DB 不可用时回 -1（未知，不做豁免避免误判）。
        cb_count = await self._count_bound_codebases(requirement_id)
        # 人工逐项确认记录：跨系统取并集（同一需求同一阶段，各系统各自确认；文案层面的
        # 归属已足够——误把 A 系统确认的条目当 B 系统的正向证据，代价远小于「作者自证」）。
        human_items = await self._human_confirmed_items(requirement_id, stage.get("id"))
        # 裁判后端：默认沿用阶段自身（行为不变）；配置独立裁判则切换，并记录同源标记。
        rv_provider, rv_model, reviewer_meta = await self._resolve_reflection_reviewer(
            stage, requirement_id, provider, model)
        prompt = self._build_reflection_prompt(
            stage, full, acceptance, verifications, codebase_count=cb_count,
            focus_criteria=focus_criteria, decision_note=decision_note,
            human_items=human_items)
        strict = True
        try:
            strict = self.reflection_strict_evidence()
        except Exception:
            strict = True
        raw = ""
        sys_prompt = _reflection_system_prompt(strict)
        # qwen3 系思考型模型：反思是「逐条对照验收标准打分」的结构化判定，思考输出
        # （数千 tokens）让单次调用长达 5-10 分钟、直接顶破代理超时（实测 600s × 5 连败）。
        # /no_think 是 qwen3 官方软开关，放 system 即关闭思考；其它模型当普通文本，
        # 语义无影响，故仅 qwen3 系追加。详见 providers.yaml ollama.timeout 注释。
        if "qwen3" in (rv_model or "").lower():
            sys_prompt += "\n/no_think"
        rv_exec_mode = (reviewer_meta.get("execution_mode") or "self")
        if rv_exec_mode == "shell":
            # 验收方案选了执行器：用外部 CLI 做一次单轮判定。CLI 没有独立 system 通道，
            # 严格证据纪律必须并入正文前置，否则「作者自述不算证据」的约束会整体丢失。
            if events is not None:
                events.append({"type": "notice", "text":
                               f"\n🧑‍⚖️ 验收方案走执行器（{reviewer_meta.get('shell_cli') or 'claude'}）"
                               f" · 模型 `{rv_model or '后端默认'}`"
                               f"（来源：{reviewer_meta.get('source_label')}）\n"})
            try:
                async for chunk in self._run_reviewer_shell(
                        f"{sys_prompt}\n\n---\n\n{prompt}", rv_provider, rv_model, stage, events,
                        shell_cli=reviewer_meta.get("shell_cli")):
                    raw += chunk
            except Exception as e:
                # 执行器起不来（CLI 未安装 / 预算超限 / 代理不可达）时不放弃验收：
                # 降级为「自研 + 执行方案同一模型」重跑一次，并如实记录降级原因与真实裁判。
                logger.warning(f"验收执行器失败，降级为自研同模型：{e}", exc_info=True)
                if events is not None:
                    events.append({"type": "notice", "text":
                                   f"\n⚠️ 验收执行器启动失败（{e}），已降级为自研同模型重试；"
                                   "结论仍有效，但裁判执行方式与配置不一致。\n"})
                gen = reviewer_meta.get("generator") or {}
                reviewer_meta["requested"] = {
                    "execution_mode": "shell", "provider": rv_provider, "model": rv_model}
                reviewer_meta["degraded_to"] = "self"
                rv_provider = gen.get("provider") or rv_provider
                rv_model = gen.get("model") or rv_model
                reviewer_meta["provider"] = rv_provider
                reviewer_meta["model"] = rv_model
                reviewer_meta["execution_mode"] = "self"
                reviewer_meta["shell_cli"] = None
                raw = await self._collect_self_stream(
                    prompt, sys_prompt, rv_provider, rv_model, events)
        else:
            raw = await self._collect_self_stream(
                prompt, sys_prompt, rv_provider, rv_model, events)
        data = self._normalize_reflection(raw, rv_provider, rv_model)
        # 判据用 reviewer_meta 里**当前生效**的执行方式而不是上面的局部变量：异常降级后
        # meta 已改成 self，若还按 shell 判，自研重判又零判定时会再降级一次（白跑两轮）。
        if (not reflection_has_judgment(data)
                and (reviewer_meta.get("execution_mode") or "") == "shell"
                and not reflection_channel_failed(data)):
            # 执行器通道交回了正文、却没有一条判定（只回叙述 / 把外层包装字段当结论）。
            # 这与「执行器起不来」同性质：不是「判过且通过」，而是「没判」。不降级的话
            # 用户点「重新反思」永远是空转（2026-11-21 现场）。降级为自研同模型再判一次，
            # 并把降级事实写进 reviewer，避免把降级结论当成配置里的独立裁判结论。
            # 通道本身断了（CLI 警告 / 网关 5xx）时不降级：换条通道也是断的，只会白等一轮。
            logger.warning(
                "验收执行器未产生条目判定，降级为自研同模型重判（req=%s stage=%s）：%s",
                requirement_id, stage.get("id"), (data.get("narrative") or "")[:600])
            if events is not None:
                events.append({"type": "notice", "text":
                               f"\n⚠️ 验收执行器（{reviewer_meta.get('shell_cli') or 'claude'}）"
                               "没有返回可解析的逐条判定，已降级为自研同模型重判一次。\n"})
            gen = reviewer_meta.get("generator") or {}
            reviewer_meta["requested"] = {
                "execution_mode": "shell", "provider": rv_provider, "model": rv_model}
            reviewer_meta["degraded_to"] = "self"
            rv_provider = gen.get("provider") or rv_provider
            rv_model = gen.get("model") or rv_model
            reviewer_meta["provider"] = rv_provider
            reviewer_meta["model"] = rv_model
            reviewer_meta["execution_mode"] = "self"
            reviewer_meta["shell_cli"] = None
            raw = await self._collect_self_stream(
                prompt, sys_prompt, rv_provider, rv_model, events)
            data = self._normalize_reflection(raw, rv_provider, rv_model)
        if not reflection_has_judgment(data):
            # 零判定要在两处留痕：日志给排障，notice 给当事人。否则库里只留
            # overall=unknown / checked=0，谁都看不出「模型到底回了什么」。
            logger.warning(
                "验收反思未产生任何条目判定（req=%s stage=%s model=%s/%s）：%s",
                requirement_id, stage.get("id"), rv_provider, rv_model,
                (data.get("narrative") or "")[:800])
            if events is not None:
                events.append({"type": "notice", "text":
                               ("\n❌ 验收裁判通道调用失败，本轮没有产生任何判定（不是产出问题）："
                                "请检查 LiteLLM 代理与上游网关是否可达。\n")
                               if reflection_channel_failed(data) else
                               ("\n⚠️ 本轮反思没有判定任何一条验收标准（模型未按 JSON 返回 "
                                "items），结论记为「未知」；请重跑，或把验收侧改为自研通道。\n")})
        # 确定性 source 归类：LLM 回填不可靠时，用章节契约 / 交互格式门禁 / 客观验证的
        # 确定性结果给每条未达标项打 source（section_contract/interaction_gate/objective），
        # 其余归 llm。这是 F7 自动修复能否触发的唯一判定依据，必须确定性、不靠 LLM 运气。
        data = self._classify_reflection_sources(stage, full, acceptance, verifications, data)
        # 单系统豁免：绑定 <2 个系统时，把「跨代码库数据交互 / 跨系统契约专章」类验收项
        # 被误判未满足的项强制置为 met=true（N/A）。
        data = self._apply_single_system_exemption(data, acceptance, cb_count)
        # 章节已通过的项不得再判未满足：与单系统豁免同一纪律（确定性结果优先），纠正
        # 模型无视注入、凭印象报「缺章」的误判，避免已存在章节被反复打回且无法自愈。
        data = self._apply_section_pass_exemption(stage, full, data)
        # 裁判身份随结论落库：前端据此提示「独立裁判 / 同模型自评」，用户可判断结论可信度。
        data["reviewer"] = reviewer_meta
        return data

    # ------------------------------------------------------------------ 提示词
    def _build_reflection_prompt(
        self,
        stage: dict,
        full: str,
        acceptance: List[str],
        verifications: List[Dict[str, Any]] = None,
        codebase_count: int = -1,
        focus_criteria: List[str] = None,
        decision_note: str = "",
        human_items: Optional[List[str]] = None,
    ) -> str:
        stage_name = stage.get("name") or stage.get("id")
        # 局部重验（决策确认后）：只把上一轮「未达标」的标准交给评审员重新判定，
        # 已通过的标准不重判、不受本轮影响；常规运行则判定全部验收标准。
        focus = [str(c).strip() for c in (focus_criteria or []) if str(c).strip()]
        criteria = focus or acceptance
        crit = "\n".join(f"{i + 1}. {c}" for i, c in enumerate(criteria))
        local_block = ""
        if focus:
            local_block = (
                "# 本轮是【局部重验】（只重判上一轮未通过的部分）\n"
                f"本轮**仅**对下列 {len(focus)} 条上一轮验收未通过的验收标准重新判定；"
                "其余标准上一轮已判为满足，本轮**不输出、也不得改判**。\n\n"
            )
        decision_block = ""
        if decision_note:
            decision_block = (
                "# 用户刚闭环的决策（本轮重验新增的事实依据）\n"
                + decision_note.strip() + "\n\n"
                "上一轮判定发生时该决策尚未闭环。请基于这一新事实重新审视每条未达标项："
                "**仅当**该决策确实使对应验收标准得到满足（结论已明确 / 原缺失内容已闭环）时"
                "才改判 met=true，并在 comment 中明确引用该决策；若决策与该标准无关、或仍不足以"
                "使其满足，必须维持 met=false 并说明原因。**严禁**因为用户点了确认就一律放宽判定。\n\n"
            )
        # 章节契约（确定性结构校验）：本阶段声明了 required_sections 时，先把结构项结果算出来，
        # 作为证据注入反思——让 LLM 不再消耗判断力在「有没有这章」上，只对实质内容质量做判定，
        # 模糊度与判定漂移双降（结构项不再随反思波动）。
        section_block = ""
        sections = validate_required_sections(stage, full) if stage.get("required_sections") else []
        if sections:
            slines = []
            for s in sections:
                mark = "✅" if s["ok"] else "❌"
                if s["ok"]:
                    slines.append(f"- {mark} 章节契约[{s['id']}]")
                else:
                    slines.append(f"- {mark} 章节契约[{s['id']}]（缺失：{s['guidance']}）")
            section_block = (
                "# 章节结构项（已由系统确定性校验，请勿重复判定其存在性）\n"
                + "\n".join(slines) + "\n"
                "你只需评审各项的**实质内容质量**（结论对不对、对照全不全、影响评估深不深），"
                "对结构缺失项无需重复判定其存在性——这是由章节契约门禁负责的结构检查，"
                "若结构项缺失，对应验收标准应直接判 met=false 并引用门禁给出的 guidance。\n\n"
            )
        # 已确认事项按**来源**分栏（2026-11-30）：只有人工逐项确认过的条目算正向证据。
        # 模型自己在产出里写的 `- [x]` 只是自我声明——若一并当既定事实，作者补一行
        # 「- [x] 已完成代码分析」就能把硬性验收项判成 met=true（自己给自己判卷）。
        confirmed_text, self_declared_text = split_confirmed_by_source(
            _extract_confirmed_section(full, max_chars=None), human_items or [])
        pending_text = _extract_pending_section(full)
        confirmed_block = (
            "# 本阶段【人工逐项确认的结论】（用户在阶段卡片上**逐条点过确认**的决策，属于"
            "既定事实，可作为判定对应验收标准已满足的**正向证据**——若某条验收标准已被这些"
            "确认结论覆盖，应判 met=true 并引用对应确认项作为依据）\n"
            + (confirmed_text + "\n\n" if confirmed_text
               else "（无：本阶段没有任何「人工逐项确认」记录）\n\n")
        )
        self_declared_block = (
            "# 本阶段【模型自声明的已确认事项】（产出作者自己写在「已确认事项」里的 `- [x]`，"
            "**未经人工逐项确认，不是外部事实**）\n"
            + (self_declared_text + "\n\n" if self_declared_text else "（无）\n\n")
            + "对这一段的要求：**不得仅凭这些自声明把验收标准判为 met=true**。必须回到"
            "【阶段产出】正文核对声明所指的内容是否真实存在、是否足以满足该条标准；"
            "正文里找不到对应内容、或只有结论式断言而无事实支撑时判 met=false，并在 comment "
            "中指出「仅自声明、正文无对应依据」。\n\n"
        )
        pending_block = (
            "# 本阶段【待确认事项】（从产出抽取的「待确认事项」区块；这些是**仍需决策**的"
            "开放点，评审时仅作上下文参考，不影响「已确认范围」的验收判定）\n"
            + (pending_text + "\n\n" if pending_text else "")
        )
        verifications_text = ""
        if verifications:
            vlines = []
            for v in verifications:
                res = "通过 ✅" if v.get("passed") else "未通过 ❌"
                vlines.append(f"- [{v.get('label')}]：{res}")
                if v.get("command"):
                    vlines.append(f"  执行命令：`{v['command']}`")
                if v.get("detail"):
                    vlines.append(f"  输出摘要：\n```\n{v['detail']}\n```")
            verifications_text = (
                "\n# 客观验证结果（由系统实际执行命令得到，属于事实证据，**不可质疑**；"
                "请据此如实判定对应验收项——例如构建/编译未通过时，「本地构建/编译通过」"
                "这一验收标准**必须**判定为 met=false；自动化测试未通过时，「已执行自动化测试」"
                "「通过率达标」等验收标准**必须**判定为 met=false，并在对应验收项的 comment 中"
                "明确点出违反了该标准；不要仅依据文字描述就放宽判定。\n"
                + "\n".join(vlines) + "\n"
            )
        # 单系统豁免规则：绑定 <2 个系统时，「跨代码库数据交互 / 跨系统契约专章」类验收项
        # 前提不成立（不存在系统间交互），明确告知评审员判为 N/A（满足），避免机械地按
        # 「强制项」三字把仅多系统才适用的要求误判为缺失。
        if codebase_count == 1:
            single_block = (
                "\n# 重要·单系统场景豁免规则\n"
                "当前需求**仅绑定了 1 个代码库系统（单系统）**。\n"
                "- 任何以「当绑定多个代码库时」开头、或明确要求「跨代码库数据交互」专章 / "
                "「跨系统交互契约台账」的验收标准，**其前提（存在多个系统之间的交互）不成立**，"
                "在单系统场景下该条**不适用（N/A）**。\n"
                "- 你必须将这些验收标准**判定为 met=true**（视为已满足 / 范围不适用），并在 comment "
                "中注明「不适用（单系统，无跨系统交互）」；**严禁**把它们判为 met=false 或标注为"
                "「缺失强制项 / 违反强制项」。\n"
                "- 单系统只要求聚焦本仓库内跨模块 / 跨服务的调用关系（若产出已覆盖即可判满足）。\n\n"
            )
        elif codebase_count >= 2:
            single_block = (
                "\n# 多系统场景提示\n"
                f"当前需求绑定了 {codebase_count} 个代码库系统（多系统），涉及「跨代码库数据交互」"
                "专章 / 跨系统契约的验收标准**正常适用**，须严格判定其是否满足。\n\n"
            )
        else:
            single_block = ""
        return (
            local_block + decision_block
            + f"你是「{stage_name}」阶段的验收评审员。请严格依据下列【验收标准】，并**综合结合**"
            f"本阶段产出的【人工逐项确认的结论】【模型自声明的已确认事项】与【待确认事项】，"
            f"对【阶段产出】进行反思检查，"
            f"逐条判定验收标准是否满足。\n\n"
            f"【验收标准】（共 {len(criteria)} 条）\n{crit}\n\n"
            f"【阶段产出】\n<OUTPUT>\n{full}\n</OUTPUT>\n\n"
            f"{section_block}"
            f"{confirmed_block}"
            f"{self_declared_block}"
            f"{pending_block}"
            f"{verifications_text}"
            f"{single_block}"
            "评审要求：\n"
            "- 对每条验收标准给出 met（true=满足 / false=未满足）与 comment"
            "（满足的依据，或未满足的缺失点 / 反例，尽量具体）；\n"
            "- **comment 必须简练**：单条控制在 100 字以内，只说「结论 + 一处可定位依据」。"
            "不得整段复述产出原文，不得把同一句话换几个连接词反复重写——"
            "一旦出现重复表述，评审结果会被判为无效并丢弃；\n"
            "- **「业务语言纪律」判定特别说明**（下面四条须逐条对照，违反任一档都会误判）：\n"
            "  ① 例外一「代码库现状分析」：允许点名**概念层**的技术栈与框架（如 Java / Spring / "
            "XXL-JOB）以及高层模块 / 服务 / 页面概念（如「支付服务」「订单模块」「收银台页面」）；"
            "但该章节里若出现具体代码标识符（`YeshangCardPayService` / `CompletableFuture` / "
            "`payment.attach` / `optType=11` / `DES` / `MD5` 等），仍属违规，应判 met=false。\n"
            "  ② 例外二「澄清留痕区」（待确认事项 / 已确认事项 / 确认结论）：这三块是决策留痕"
            "而非方案正文，允许「业务表述 + 括号内技术锚点」的写法（如「美团提货券（券类型码 57）」"
            "「优惠金额计算（字段 salePrice）」），**不得据此判违规**；只有整条纯标识符罗列、"
            "完全没有业务表述时才判违规。方案正文（其余各章节）出现同类锚点不适用本例外。\n"
            "  ③ **业务名词不是实现标识符**：「美团提货券」「售后回调」「拆单支付」「扫码核销」"
            "这类券种 / 单据 / 业务动作名称本身就是业务语言，把它们判为违规是典型误判，"
            "**严禁**写入违规清单。\n"
            "  ④ 判 met=false 时，违规证据必须逐条写成「章节号 + 原文片段」，且该片段必须能在"
            "【阶段产出】中逐字找到；只概括「多处违规」而给不出可定位片段的，视为无效判定。\n"
            "- **综合结合「人工逐项确认的结论」做判定**：上面的【人工逐项确认的结论】是用户"
            "逐条点过的决策，若某条验收标准已被这些确认结论覆盖 / 满足（例如已确认「需求不涉及"
            "到前端变动」，则与该前端相关验收项视为已闭环），应判 met=true 并**在 comment 中"
            "引用对应确认项作为依据**，不得因未再单独产出被确认掉的内容而判为未满足；\n"
            "- 范围排除的判定：若「人工逐项确认的结论」里**已明确排除某范围**，与被排除范围"
            "直接相关的验收标准判 met=true（范围已明确、已闭环）；若该排除**只出现在模型自声明"
            "里**，你仍可据此判 met=true，但必须在 comment 中写出正文中支撑该结论的依据"
            "（如代码分析报告显示前端无改动）；正文里找不出依据时判 met=false；\n"
            "- 待确认事项仅作上下文参考，不因为其存在而判验收未满足（除非该待确认项本身就对应"
            "一条未被人工确认结论覆盖、且确属缺失的验收标准）；\n"
            "- 全部满足 → overall=pass；部分满足 → overall=partial；"
            "缺失主体 / 明显不满足 → overall=fail；\n"
            "- summary 用一句话概括整体结论；suggestions 给出最关键的改进建议（无则空数组）。\n\n"
            "只输出一个 JSON 对象，不要输出任何其它文字或 Markdown 代码围栏，结构如下：\n"
            '{"overall":"pass|partial|fail","summary":"...",'
            '"items":[{"criterion":"...","met":true,"comment":"...",'
            '"source":"llm|section_contract|interaction_gate|objective"}],"suggestions":["..."]}\n'
            "其中 items[].source 表示该验收标准属于哪一类判定：\n"
            "- 若它有「确定性检查」可覆盖（必备章节缺失 = section_contract；跨代码库交互专章/"
            "契约缺漏 = interaction_gate；构建/测试客观验证未通过 = objective）→ 填对应值；\n"
            "- 否则（需你做实质质量判断）= llm。后端会据确定性结果兜底归类，你填的值仅作参考。\n"
        )

    # ----------------------------------------------------- 单系统豁免（多系统验收项在单库时不适用）
    async def _count_bound_codebases(self, requirement_id: str) -> int:
        """需求绑定的代码库系统数量（含无本地路径的）；DB 不可用时返回 -1（未知，不做豁免）。"""
        try:
            binds = await self.state.forge_db.list_codebase_bindings(requirement_id)
            return len(binds or [])
        except Exception:
            return -1

    async def _human_confirmed_items(self, requirement_id: str,
                                     stage_id: str) -> List[str]:
        """该阶段被**人工逐项确认**过的条目文案（跨系统取并集）。

        唯一写入点是 `confirm_pending_item`（见 `stage_config.HUMAN_CONFIRMED_ITEMS_KEY`）。
        读不到（DB 不可用 / 老数据没有该字段）时返回空列表 = 所有自声明都按「未经确认」
        处理，这是安全方向：宁可让评审员多核一次正文，也不能让作者的自述冒充事实。
        """
        sid = str(stage_id or "")
        if not sid:
            return []
        out: List[str] = []
        try:
            states = await self.state.list_states(requirement_id)
        except Exception:
            return []
        for key, rec in (states or {}).items():
            key_sid = str(key[0]) if isinstance(key, tuple) and key else str(key)
            if key_sid != sid or not isinstance(rec, dict):
                continue
            for t in (rec.get(HUMAN_CONFIRMED_ITEMS_KEY) or []):
                if str(t or "").strip():
                    out.append(str(t))
        return out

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
            # 1) section_contract：未达标项的判定词命中某失败章节的 guidance/match/id
            if src != "llm" and section_texts:
                blob = (crit + " " + (it.get("comment", ""))).lower()
                for sid, guid, match in section_texts:
                    if sid.lower() in blob or match.lower() in blob or guid.lower()[:20] in blob:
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
            # 3) interaction_gate：验收标准文本命中跨代码库交互专章类关键词
            kw = ("交互", "契约", "跨代码库", "跨系统", "数据交互", "专章", "接口清单", "对接")
            if any(k in crit for k in kw):
                it = dict(it); it["source"] = "interaction_gate"; items.append(it); continue
            # 4) 兜底：llm
            it = dict(it); it["source"] = "llm"; items.append(it)
        data = dict(data)
        data["items"] = items
        return data

    # ----------------------------------------------------------- F1 修复反馈块
    def _build_fix_feedback_block(self, reflection: Dict[str, Any], prev_draft: str,
                                 max_prev: int = 8000) -> str:
        """构造「修复性重跑」提示词块：列出上一轮未达标项 + 上一轮产出（PREVIOUS_OUTPUT）。

        设计原则（对照方案修正 3 的经济性）：上一轮产出整体以 <PREVIOUS_OUTPUT> 包裹注入，
        让模型在既有稿上**修订**而非空白重写；超长产出截断到 max_prev 控制 token 成本。
        prev_draft 无内容（首次运行）时退化为空串（不注入反馈）。
        """
        if not reflection:
            return ""
        unmet = [it for it in (reflection.get("items") or []) if not it.get("met")]
        if not unmet:
            return ""
        lines = [
            "# 上一轮验收反思未达标项（本次为修复性迭代）",
            "请在上一轮产出基础上**修订**：逐条闭环以下未达标项，**不得删除已达标章节与其它既有内容**；"
            "每条未达标项必须在修订稿中有可见的对应补齐 / 修正内容。",
        ]
        for i, it in enumerate(unmet, 1):
            comment = f" —— {it.get('comment', '')}" if it.get("comment") else ""
            lines.append(f"{i}. ❌ {it.get('criterion', '')}{comment}")
        lines.append("")
        prev = (prev_draft or "").strip()
        if prev:
            if len(prev) > max_prev:
                prev = prev[:max_prev] + "\n…(已截断)"
            lines.append("# 上一轮阶段产出（请在其基础上修订，保留已达标内容）")
            lines.append("<PREVIOUS_OUTPUT>")
            lines.append(prev)
            lines.append("</PREVIOUS_OUTPUT>")
        return "\n".join(lines)

    # ------------------------------------------- 决策确认后：未达标项局部重验（F8）
    async def revalidate_unmet_reflection(
        self,
        requirement_id: str,
        stage_id: str,
        codebase_id: str = None,
        item_text: str = "",
        decision: str = "",
    ) -> Dict[str, Any]:
        """用户确认 / 重新确认某条（待确认 / 已确认）事项后，重验反思中**验收不通过**的部分。

        背景：运行期的反思结论是在该决策尚未闭环时算出的。用户拍板后，文档里的
        「已确认结论」变了，但 `reflection` 仍是旧结论 → `reflection_unmet` 确认门会
        拿旧的未达标项继续拦截，形成「决策已确认、阶段却仍无法确认」的死结。

        做法：只把上一轮 `met=false` 的标准交给评审员重判（已通过项一律不动），
        并把「刚闭环的决策」作为新增事实注入。结果合并回原 reflection 后经
        `state.update_reflection` 落库（顺带清过期标记、刷新收敛轨迹最后一条），
        确认门下次检查即可读到新结论。

        安全阀：
        - 确定性来源的未达标项（objective 构建/测试失败、section_contract 缺章）
          不因一次决策确认被 LLM 翻成通过——这些事实无法靠勾选清单改变；
        - 任何异常都在内部消化并返回 reason，绝不向上抛、绝不影响确认本身。
        """
        res: Dict[str, Any] = {
            "revalidated": False, "reason": "", "stage": stage_id,
            "codebase_id": codebase_id or "",
        }
        # 台账是需求级虚拟阶段，不参与管道、没有验收标准与反思
        if stage_id == LEDGER_STAGE_ID:
            res["reason"] = "virtual_stage"
            return res
        try:
            try:
                stage_def = self.get_stage(stage_id)
            except Exception:
                res["reason"] = "unknown_stage"
                return res
            st = await self.state.get_state(requirement_id, stage_id, codebase_id) or {}
            old = st.get("reflection") or {}
            items = [dict(i) for i in (old.get("items") or [])]
            unmet_idx = [i for i, it in enumerate(items) if not it.get("met")]
            if not items or not unmet_idx:
                res["reason"] = "no_unmet"
                return res
            # 必须读确认动作写回后的最新产出（已确认事项章节里已含刚闭环的决策）
            content = st.get("draft_content") or st.get("confirmed_content") or ""
            if not content:
                res["reason"] = "no_content"
                return res
            acceptance = await self._effective_acceptance(stage_def, requirement_id) or []
            if not acceptance:
                res["reason"] = "no_acceptance"
                return res
            try:
                provider, model = await self._effective_llm(stage_def, requirement_id)
            except Exception:
                provider, model = None, None
            focus = [str(items[i].get("criterion") or "").strip() for i in unmet_idx]
            focus = [c for c in focus if c]
            if not focus:
                res["reason"] = "empty_criteria"
                return res
            note = (
                f"- 事项：{(item_text or '').strip()[:300]}\n"
                f"- 决策意见：{(decision or '').strip()[:300] or '（沿用建议 / 未填写自定义意见）'}\n"
                "- 该事项现已从「待确认事项」迁入「已确认事项」（或原已确认事项被重新确认），"
                "属于本文档既定的已闭环结论。\n"
            )
            fresh = await self._run_reflection_llm(
                stage_def, requirement_id, content, acceptance,
                provider=provider, model=model, verifications=None,
                focus_criteria=focus, decision_note=note)
            fresh_items = [i for i in (fresh.get("items") or []) if isinstance(i, dict)]
            if not fresh_items:
                res["reason"] = "empty_result"
                return res

            def _norm(s) -> str:
                return re.sub(r"\s+", "", str(s or "")).lower()

            by_crit: Dict[str, Dict[str, Any]] = {}
            for fi in fresh_items:
                by_crit.setdefault(_norm(fi.get("criterion")), fi)
            used = set()
            now = datetime.now().isoformat()
            turned = 0
            for i in unmet_idx:
                it = items[i]
                key = _norm(it.get("criterion"))
                hit = by_crit.get(key)
                # 模型复述标准文本时可能轻微改写 → 唯一近邻兜底（歧义不合并）
                if hit is None:
                    near = [(difflib.SequenceMatcher(None, key, k).ratio(), k)
                            for k in by_crit if k not in used]
                    near = [x for x in near if x[0] >= 0.82]
                    if len(near) == 1:
                        hit = by_crit[near[0][1]]
                if hit is None:
                    continue
                used.add(_norm(hit.get("criterion")))
                new_met = bool(hit.get("met"))
                # 确定性事实类未达标（构建/测试失败、章节缺失）不靠一次决策确认翻案
                if new_met and it.get("source") in ("objective", "section_contract"):
                    continue
                if new_met:
                    turned += 1
                it["met"] = new_met
                it["comment"] = str(hit.get("comment") or it.get("comment") or "")
                it["source"] = "met" if new_met else (
                    hit.get("source") or it.get("source") or "llm")
                it["revalidated_at"] = now
            unmet = [i for i in items if not i.get("met")]
            merged = dict(old)
            merged.update({
                "items": items,
                "checked": len(items),
                "unmet": len(unmet),
                "overall": "pass" if not unmet else (
                    "partial" if any(i.get("met") for i in items) else "fail"),
                "revalidated_at": now,
                "revalidation_trigger": (item_text or "").strip()[:200],
                "revalidated_criteria": focus,
                "model": fresh.get("model") or old.get("model", ""),
                "generated_at": fresh.get("generated_at") or old.get("generated_at", ""),
            })
            if fresh.get("summary"):
                merged["summary"] = "（决策确认后局部重验）" + str(fresh["summary"])
            if fresh.get("suggestions"):
                merged["suggestions"] = fresh["suggestions"]
            await self.state.update_reflection(requirement_id, stage_id, merged,
                                               codebase_id=codebase_id)
            res.update({
                "revalidated": True,
                "before_unmet": len(unmet_idx),
                "after_unmet": len(unmet),
                "turned_met": turned,
                "overall": merged["overall"],
            })
            logger.info(
                f"决策确认后反思局部重验：{stage_id} {len(unmet_idx)} 项 → "
                f"{turned} 项转为满足，剩余 {len(unmet)} 项（req={requirement_id}）")
            return res
        except Exception as e:
            logger.warning(f"决策确认后反思局部重验失败（不影响确认结果）: {e}", exc_info=True)
            res["reason"] = "error"
            res["error"] = str(e)[:300]
            return res

    # --------------------------------------------------------------- 控制台 Markdown
    def _render_reflection_md(self, data: Dict[str, Any]) -> str:
        """把结构化反思渲染为控制台展示用的简洁 Markdown。"""
        if not data:
            return ""
        label = _OVERALL_LABEL.get(data.get("overall"), str(data.get("overall") or "未知"))
        lines = [f"\n## 🔍 验收反思（{label}）\n"]
        if data.get("summary"):
            lines.append(f"{data['summary']}\n")
        for it in data.get("items") or []:
            mark = "✅" if it.get("met") else "❌"
            comment = f" —— {it['comment']}" if it.get("comment") else ""
            lines.append(f"- {mark} {it.get('criterion')}{comment}")
        if data.get("narrative"):
            lines.append(f"\n{data['narrative']}\n")
        if data.get("suggestions"):
            lines.append("\n**💡 改进建议：**\n" + "\n".join(f"- {s}" for s in data["suggestions"]))
        # 裁判身份：让用户知道这份结论是「独立裁判」还是「同模型自评」，据此判断可信度。
        rv = data.get("reviewer") or {}
        if rv.get("provider") or rv.get("model"):
            tag = "独立裁判" if rv.get("independent") else "同模型自评"
            lines.append(f"\n> 验收裁判：`{rv.get('provider') or '?'}/{rv.get('model') or '?'}`"
                         f"（{tag}）")
        return "\n".join(lines) + "\n"
