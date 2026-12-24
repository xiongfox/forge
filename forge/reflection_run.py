"""反思执行与落库：评审员解析、执行器流式调用、结论落库、局部重验。

由 stage_reflection.py 机械拆分而来；方法体零改写。
"""

import re
import difflib
import logging
import shutil
import tempfile
from datetime import datetime

from .cli_executors import get_executor, uses_gateway
from typing import Dict, Any, List, AsyncIterator

from .stage_config import HUMAN_CONFIRMED_ITEMS_KEY, LEDGER_STAGE_ID
from .reflection_prompts import (
    _reflection_system_prompt,
)
from .reflection_verdict import (
    reflection_channel_failed,
    reflection_has_judgment,
)

logger = logging.getLogger(__name__)

class ReflectionRunMixin:
    async def _reflect_on_acceptance(
        self,
        stage: dict,
        requirement_id: str,
        full: str,
        acceptance: List[str],
        provider: str = None,
        model: str = None,
        verifications: List[Dict[str, Any]] = None,
        change_evidence: List[Dict[str, Any]] = None,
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
                change_evidence=change_evidence, events=events)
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
        change_evidence: List[Dict[str, Any]] = None,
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
            human_items=human_items, change_evidence=change_evidence)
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
                change_evidence=self._change_evidence_from_changes(
                    st.get("changed_files")),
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
