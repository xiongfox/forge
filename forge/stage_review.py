"""forge · review 阶段专属逻辑（评审范围采集/确认门 + 静态发现抽取 + 单条范围受限修复）。

以 Mixin 形式提供，由 StageOrchestrator 多重继承组合；依赖的共享实例属性
（self.state / self.forge_db / self.llm）由主类 __init__ 设置，工作区/CLI 走 StageRunnersMixin。
"""

import json
import logging
import re
import subprocess
from datetime import datetime
from pathlib import Path
from typing import List, Dict, Any, Optional, Tuple, AsyncIterator

from .code_review import (
    collect_review_changes,
    build_review_scope_items,
    review_scope_signature,
    REVIEW_STAGE_ID,
)
from .stage_constants import decision_text_matches

logger = logging.getLogger(__name__)


class StageReviewMixin:
    """review 阶段：评审范围、静态发现、单条修复。"""

    # ============ 评审范围（review 阶段：4 个待确认事项） ============
    async def collect_review_scope(self, requirement_id: str,
                                   with_diff: bool = False,
                                   codebase_id: str = None) -> List[tuple]:
        """读需求绑定的代码库 → 逐库采集评审范围。返回 [(binding, collected), ...]。

        无可用绑定时返回 []；单个库采集失败时该库 collected.ok=False（由调用方决定
        是报错还是展示）。binding 携带 name / local_path，collected 追加 repo_name。

        codebase_id：前端选中单一「系统」时传入，仅采集该代码库（控制评审扫描范围）；
        为 None 时遍历全部绑定（兼容旧行为与「全部」汇总视图）。
        """
        binds = await self.forge_db.list_codebase_bindings(requirement_id)
        if codebase_id:
            binds = [b for b in binds if b.get("id") == codebase_id]
        valid = [b for b in binds
                 if (b.get("local_path") or "").strip()
                 and Path(b["local_path"]).expanduser().is_dir()]
        if not valid:
            return []
        requirement = await self.forge_db.get_requirement(requirement_id)
        req_name = requirement.get("name") if isinstance(requirement, dict) else None
        pairs = []
        for b in valid:
            collected = collect_review_changes(b["local_path"], b.get("branch"),
                                               requirement_name=req_name, with_diff=with_diff)
            collected["repo_name"] = b.get("name")
            pairs.append((b, collected))
        return pairs

    async def review_scope_stage_items(self, requirement_id: str,
                                        codebase_id: str = None) -> List[Dict[str, Any]]:
        """review 阶段的「评审范围待确认事项」列表（含各事项确认状态）。

        无可用代码库绑定 / 全部采集失败时返回 []（此时由运行门禁报采集失败）。
        签名与已确认状态不一致（绑定被改 / 需求名变化）→ 自动重置为全部未确认。

        codebase_id：仅针对选中的单一「系统」生成评审范围事项（与运行时的扫描范围一致）。
        """
        pairs = await self.collect_review_scope(requirement_id, with_diff=False,
                                                codebase_id=codebase_id)
        collecteds = [c for _, c in pairs if c.get("ok")]
        if not collecteds:
            return []
        items, _ = await self.resolve_review_scope_items(requirement_id, collecteds,
                                                         codebase_id=codebase_id)
        return items

    async def resolve_review_scope_items(self, requirement_id: str,
                                         collecteds: List[Dict[str, Any]],
                                         codebase_id: str = None) -> Tuple[list, dict]:
        """解析**某系统**的评审范围待确认事项 + 逐项确认状态（签名不一致时自动重置）。

        返回 (items, state)：items 每项带 confirmed / confirmation / confirmed_at；
        state 为持久化的确认状态（signature + items + confirmed_at）。
        """
        items = build_review_scope_items(collecteds)
        sig = review_scope_signature(collecteds)
        # 跨系统交互契约台账签名：台账里与本系统相关的条目若被修订（版本变化）/ 新增 /
        # 争议，说明本系统的「被评审对象边界」已经变了——已确认的评审范围必须重新确认，
        # 否则用户拿着旧范围确认去评审按新契约改过的代码。
        try:
            ledger_sig = await self.ledger_review_signature(requirement_id, codebase_id)
        except Exception as e:
            logger.warning(f"计算交互契约签名失败（按无台账处理）: {e}")
            ledger_sig = ""
        st = await self.forge_db.get_review_scope_state(requirement_id, codebase_id) or {}
        if st.get("signature") != sig or (st.get("ledger_sig") or "") != (ledger_sig or ""):
            # 范围已变（换分支 / 换路径 / 改需求名 / 时间窗漂移 / 交互契约修订）→ 旧确认全部作废
            st = {"signature": sig, "ledger_sig": ledger_sig, "items": {}, "confirmed_at": None}
            await self.forge_db.save_review_scope_state(requirement_id, st, codebase_id)
        confirmed_map = st.get("items") or {}
        keys = set()
        for it in items:
            keys.add(it["scope_key"])
            rec = confirmed_map.get(it["scope_key"]) or {}
            it["confirmed"] = bool(rec.get("confirmed_at"))
            it["confirmation"] = rec.get("confirmation") or ""
            it["confirmed_at"] = rec.get("confirmed_at")
        all_confirmed = bool(keys) and all(
            (confirmed_map.get(k) or {}).get("confirmed_at") for k in keys)
        st["all_confirmed"] = all_confirmed
        return items, st

    def _apply_confirmed_scope_overrides(self, collecteds: List[Dict[str, Any]],
                                         scope_state: Dict[str, Any]) -> List[Dict[str, Any]]:
        """用用户在「确认事项」中填入的自定义值覆盖自动解析值，重新采集被评审对象。

        仅当用户确认时填了自定义值（提交记录匹配关键字 / 代码时间范围）才覆盖；
        留空则沿用自动建议值。idx 与 scope_key 的 `<库序号>` 一致（collecteds 已是
        ok 过滤后的有序列表），故按位置映射。覆盖后重新跑 git 采集，使实际评审
        使用的是用户确认的值，而非需求名称自动抽取的建议值。

        返回与 collecteds 同构的新列表（仅被覆盖项替换为重新采集结果）。
        """
        confirmed_map = scope_state.get("items") or {}
        out: List[Dict[str, Any]] = []
        for idx, c in enumerate(collecteds):
            kw_rec = confirmed_map.get(f"{idx}:keywords") or {}
            tr_rec = confirmed_map.get(f"{idx}:time_range") or {}
            kw_val = (kw_rec.get("confirmation") or "").strip()
            tr_val = (tr_rec.get("confirmation") or "").strip()
            kwargs: Dict[str, Any] = {}
            if kw_val:
                # 支持「、」/ 英文逗号 / 空白多分隔符
                kws = [k.strip() for k in re.split(r"[、,\s]+", kw_val) if k.strip()]
                kwargs["keywords_override"] = kws
            if tr_val:
                m = re.match(r"(\d{4}-\d{2}-\d{2})\s*~\s*(\d{4}-\d{2}-\d{2})", tr_val)
                if m:
                    kwargs["since_override"] = m.group(1)
                    kwargs["until_override"] = m.group(2)
            if kwargs:
                re_c = collect_review_changes(
                    c["repo"], c["branch"],
                    requirement_name=c.get("requirement_name"),
                    with_diff=True, **kwargs)
                if re_c.get("ok"):
                    out.append(re_c)
                    continue
            out.append(c)
        return out

    # ---- 评审发现抽取 + 逐条范围受限修复 ----
    async def extract_static_findings(self, review_content: str) -> List[Dict[str, Any]]:
        """从评审报告中**只**抽取「静态审查」子阶段产出的问题清单（四维：安全 / 健壮性 /
        性能 / 架构），结构化为发现列表；不抽取业务逻辑审查的阻塞项。

        返回每条发现：{id(序号), severity, category, file, line, description, impact,
        suggestion}；静态审查结论为「已核查未见异常 / 无问题」时返回 []。
        id 为抽取时的 1-based 序号，作为本版本（content_hash）内的稳定引用键。
        """
        prompt = (
            "你是一名代码评审发现提取器。下面是一份软件评审报告（含「静态审查」与「业务逻辑审查」"
            "两个子阶段）。请**仅**提取「静态审查」子阶段里「静态审查问题清单（汇总）」中的条目"
            "（维度限定：安全 / 健壮性 / 性能 / 架构），**不要**提取「业务逻辑审查」子阶段的阻塞项。\n\n"
            "对每条发现问题，输出一个 JSON 对象，字段必须严格为：\n"
            "  - severity: 严重度，取值之一：阻塞 / 严重 / 一般 / 建议\n"
            "  - category: 维度，取值之一：安全 / 健壮性 / 性能 / 架构\n"
            "  - file: 涉及的真实文件路径（若报告中未指明则填空串 \"\"）\n"
            "  - line: 行号或方法名（若未指明则填空串 \"\"）\n"
            "  - description: 问题描述（精炼）\n"
            "  - impact: 影响\n"
            "  - suggestion: 修改建议（可执行）\n\n"
            "**输出要求**：只输出一个 JSON 数组（不要任何额外文字、不要 markdown 代码块围栏），"
            "例如 [{\"severity\":\"一般\",\"category\":\"健壮性\",...}, ...]。"
            "若静态审查问题清单为空或明确标注「已核查未见异常 / 无问题」，输出空数组 []。\n\n"
            "==== 评审报告开始 ====\n"
            f"{review_content}\n"
            "==== 评审报告结束 ===="
        )
        raw = ""
        try:
            async for ev in self.llm.run_agent_stream(
                "static_reviewer", prompt, provider="lan_gateway",
                system_prompt_override=(
                    "你是结构化 JSON 提取器。严格只输出 JSON 数组，不要任何解释或代码块围栏。"
                ),
            ):
                if isinstance(ev, dict) and ev.get("type") == "content":
                    raw += ev.get("text", "")
                elif isinstance(ev, str):
                    raw += ev
        except Exception as e:  # 抽取失败不致命：返回空，前端提示稍后重试
            logger.error(f"抽取静态审查发现失败: {e}", exc_info=True)
            return []
        return self._parse_findings_json(raw)

    @staticmethod
    def _parse_findings_json(raw: str) -> List[Dict[str, Any]]:
        """从模型原始输出中解析 JSON 数组（容忍代码块围栏 / 前后冗余文字）。"""
        if not raw:
            return []
        s = raw.strip()
        # 去掉可能的 ```json ... ``` 围栏
        if s.startswith("```"):
            s = re.sub(r"^```[a-zA-Z]*\s*", "", s)
            s = re.sub(r"\s*```$", "", s)
        # 截取第一个 [ 到最后一个 ] 之间的内容
        a, b = s.find("["), s.rfind("]")
        if a == -1 or b == -1 or b < a:
            return []
        s = s[a:b + 1]
        try:
            arr = json.loads(s)
        except json.JSONDecodeError:
            return []
        if not isinstance(arr, list):
            return []
        out: List[Dict[str, Any]] = []
        for i, item in enumerate(arr, start=1):
            if not isinstance(item, dict):
                continue
            out.append({
                "id": str(i),
                "severity": str(item.get("severity", "")).strip(),
                "category": str(item.get("category", "")).strip(),
                "file": str(item.get("file", "") or "").strip(),
                "line": str(item.get("line", "") or "").strip(),
                "description": str(item.get("description", "") or "").strip(),
                "impact": str(item.get("impact", "") or "").strip(),
                "suggestion": str(item.get("suggestion", "") or "").strip(),
                "fix_status": "pending",
                "fix_diff": "",
                "fix_error": "",
                "fix_at": "",
            })
        return out

    def _finding_fix_prompt(self, finding: Dict[str, Any], ws_file: str,
                           link_mapping: Dict[str, str]) -> str:
        """构造**严格范围受限**的修复提示：只修这一条发现、只动它涉及的文件。"""
        mapping_lines = "\n".join(f"- `./{name}/` → 真实路径 `{real}`"
                                 for name, real in link_mapping.items())
        return (
            "你是一名资深的代码修复工程师。下面给你**单独一条**代码评审发现，请你**只修复这一条发现**。\n\n"
            "# 严格范围约束（最高优先级，务必遵守）\n"
            f"- 只能修改该发现涉及的真实文件：工作区下的 `{ws_file}`（统一工作区用符号链接映射真实代码库，"
            "修改会直接写回真实路径）。\n"
            "- **严禁**修改其它任何文件；**严禁**超出该发现范围的代码改动"
            "（不要顺手重构 / 优化 / 格式化 / 重命名 / 调整无关逻辑）。\n"
            "- 若修复该发现确需改动其它文件才能成立，请**立即停止修改**，在回复中说明原因与建议，"
            "不要擅自扩大范围。\n"
            "- 只在确有必要时做最小必要改动；不要为了「看起来整洁」而改动无关代码。\n\n"
            "# 该评审发现\n"
            f"- 类别：{finding.get('category', '')}\n"
            f"- 严重度：{finding.get('severity', '')}\n"
            f"- 文件（真实路径）：{finding.get('file', '') or '（报告未指明）'}\n"
            f"- 行号 / 方法：{finding.get('line', '') or '（未指明）'}\n"
            f"- 问题描述：{finding.get('description', '')}\n"
            f"- 影响：{finding.get('impact', '')}\n"
            f"- 修改建议：{finding.get('suggestion', '')}\n\n"
            "# 代码库目录结构（统一工作区）\n"
            f"{mapping_lines}\n\n"
            "请直接动手修复（Edit 工具编辑文件，必要时 Read / Grep 辅助定位）。修复完成后，"
            "用一段简短说明：改了什么、是否严格限定在该文件 / 该发现范围内。"
            "所有修改通过符号链接直接写回真实代码库；不要执行 git commit / push。"
        )

    @staticmethod
    def _capture_scope_diff(link_mapping: Dict[str, str], finding_file: str) -> Dict[str, Any]:
        """修复后捕获实际 diff，校验范围：仅统计 finding 涉及文件的改动，并列出来改文件。

        返回 {diff, changed_files, extra_files, scope_ok}：scope_ok=False 表示出现了
        超出该发现文件的改动（范围外泄露），前端 / 调用方据此警示。
        """
        changed_files: List[str] = []
        extra_files: List[str] = []
        diff_parts: List[str] = []
        scope_ok = True
        target = (finding_file or "").strip()
        for real in link_mapping.values():
            if not Path(real).is_dir():
                continue
            try:
                # 列出本次工作树相对 HEAD 的所有改动文件（含未跟踪），用于范围校验
                name_res = subprocess.run(
                    ["git", "-C", real, "diff", "--name-only", "HEAD"],
                    capture_output=True, text=True, timeout=60)
                # 未跟踪但被改动的新文件也可能存在：补充 status 中的 ?? 项
                status_res = subprocess.run(
                    ["git", "-C", real, "status", "--porcelain"],
                    capture_output=True, text=True, timeout=60)
            except Exception as e:
                logger.warning(f"捕获 diff 失败（{real}）: {e}")
                continue
            names = [n.strip() for n in name_res.stdout.splitlines() if n.strip()]
            for line in status_res.stdout.splitlines():
                code = line[:2]
                fpath = line[3:].strip()
                if code == "??" and fpath and fpath not in names:
                    names.append(fpath)
            if not names:
                continue
            for n in names:
                full = str(Path(real) / n)
                changed_files.append(full)
                # 范围判定：该改动文件是否就等于发现涉及的文件（前缀匹配，容忍相对/绝对路径差异）
                if target and (full == target or full.endswith("/" + target.lstrip("/")) or target.endswith("/" + n)):
                    try:
                        d = subprocess.run(
                            ["git", "-C", real, "diff", "HEAD", "--", n],
                            capture_output=True, text=True, timeout=120)
                        diff_parts.append(f"# 文件：{full}\n{d.stdout or '(新增文件，无 diff 文本)'}")
                    except Exception:
                        diff_parts.append(f"# 文件：{full}\n(捕获 diff 失败)")
                else:
                    extra_files.append(full)
                    scope_ok = False
        return {
            "diff": "\n\n".join(diff_parts),
            "changed_files": changed_files,
            "extra_files": extra_files,
            "scope_ok": scope_ok,
        }

    async def run_finding_fix(self, requirement_id: str,
                             finding: Dict[str, Any]) -> AsyncIterator[Dict[str, Any]]:
            """逐条采纳修复：对单条评审发现，在统一工作区中**严格范围受限**地用 Claude Code 修改代码。

            仅改该发现涉及的真实文件，禁止超出范围；修复后捕获实际 diff 并落库修复状态。
            产出为结构化事件 dict：{type:'content'|'tool'|'error'|'diff'|'done', ...}。
            """
            binds = await self.state.forge_db.list_codebase_bindings(requirement_id)
            valid = [cb for cb in binds
                     if cb.get("local_path") and Path(cb["local_path"]).expanduser().exists()]
            if not valid:
                msg = "未绑定可用的代码库，无法修复。请先在「代码库」中绑定本需求的 git 仓库（含本地路径）。"
                yield {"type": "error", "error": msg, "text": msg}
                return
            cli_provider = self.llm.get_provider("claude_litellm")
            if not cli_provider or cli_provider.get("type") != "claude_cli":
                msg = ("未配置 `claude_cli` 类型供应商（config/providers.yaml 的 claude_litellm）。"
                       "评审发现采纳修复依赖 Claude Code CLI 直连模型，请先配置该供应商。")
                yield {"type": "error", "error": msg, "text": msg}
                return

            finding_file = finding.get("file") or ""
            ctx_doc = (
                "# 代码修复任务上下文\n"
                f"本次只修复一条代码评审发现，涉及文件：{finding_file or '（报告未指明，需你先定位）'}。\n"
                "严格遵守「只改该发现涉及的真实文件、不扩大范围」的约束。\n"
            )
            workspace_path, link_mapping = self._build_unified_workspace(requirement_id, valid, ctx_doc)
            # 把 finding 涉及真实路径映射到工作区相对路径（供 Claude Code 精确定位）
            ws_file = finding_file
            for name, real in link_mapping.items():
                if finding_file and finding_file.startswith(real):
                    # 把真实前缀替换为 ./<slug>
                    rel = finding_file[len(real):].lstrip("/")
                    ws_file = f"./{name}/{rel}" if rel else f"./{name}"
                    break
            self._inject_build_skills(workspace_path, [])
            prompt = self._finding_fix_prompt(finding, ws_file, link_mapping)
            allowed_tools = ["Edit", "Read", "Grep", "Glob", "Write", "Bash"]
            fix_at = datetime.now().isoformat()
            try:
                # 采纳修复复用构建阶段的执行器流式通道（早期版本引用过一个
                # 从未定义的方法，会直接抛异常被下方 except 吞成失败）。
                # edit_files=True 允许 CLI 在工作区内改码；stage="review" 让「停止」
                # 端点能登记并取消对应子进程。
                async for chunk in self._run_shell_stream(
                        "claude", workspace_path, prompt, allowed_tools, cli_provider,
                        cli_provider.get("default_model"), edit_files=True,
                        requirement_id=requirement_id, stage="review"):
                    if isinstance(chunk, str):
                        yield {"type": "content", "text": chunk}
                    elif isinstance(chunk, dict):
                        # 工具调用事件透传为 tool 类型，便于前端展示进度
                        if chunk.get("type") == "content":
                            yield {"type": "content", "text": chunk.get("text", "")}
                        else:
                            yield {"type": "tool", "text": chunk.get("text", "")}
                # 修复完成：捕获实际 diff 并校验范围
                scope = self._capture_scope_diff(link_mapping, finding_file)
                yield {"type": "diff", "diff": scope.get("diff", ""),
                       "changed_files": scope.get("changed_files", []),
                       "extra_files": scope.get("extra_files", []),
                       "scope_ok": scope.get("scope_ok", True)}
                # 落库修复状态
                await self.state.forge_db.patch_review_finding(
                    requirement_id, str(finding.get("id")),
                    {"fix_status": "fixed", "fix_diff": scope.get("diff", ""),
                     "fix_error": "", "fix_at": fix_at,
                     "fix_scope_ok": scope.get("scope_ok", True),
                     "fix_extra_files": scope.get("extra_files", [])})
                yield {"type": "done", "fix_status": "fixed",
                       "scope_ok": scope.get("scope_ok", True),
                       "extra_files": scope.get("extra_files", [])}
            except Exception as e:
                logger.error(f"采纳修复失败（需求 {requirement_id}）: {e}", exc_info=True)
                await self.state.forge_db.patch_review_finding(
                    requirement_id, str(finding.get("id")),
                    {"fix_status": "failed", "fix_error": str(e), "fix_at": fix_at})
                # 错误事件同时带 error 与 text：前端主判定用 error，text 用于日志展示；
                # 与 review.py 顶层异常下发的 {"error": ...} 保持同一形态。
                yield {"type": "error", "error": str(e),
                       "text": f"采纳修复失败：{e}"}
            finally:
                self._cleanup_workspace(workspace_path)
                yield {"type": "cleanup", "text": "🧹 临时工作区已清理"}

    async def confirm_review_scope_item(self, requirement_id: str, scope_key: str,
                                        item_text: str,
                                        confirmation_input: Optional[str] = None,
                                        codebase_id: str = None) -> Dict[str, Any]:
        """确认 / 重新确认单个「评审范围待确认事项」（支持用户自定义输入）。

        与其它阶段的 confirm_pending_item 同构：建议值可直接采纳（留空），
        「需输入」类事项（时间范围 / 关键字）可填自定义值并留痕。

        codebase_id：确认记录落在对应系统名下（各库分支 / 路径 / 关键字各自确认）。
        """
        pairs = await self.collect_review_scope(requirement_id, with_diff=False,
                                                codebase_id=codebase_id)
        collecteds = [c for _, c in pairs if c.get("ok")]
        if not collecteds:
            raise ValueError("尚未绑定可用的代码库，无法确认评审范围")
        items, st = await self.resolve_review_scope_items(requirement_id, collecteds,
                                                          codebase_id=codebase_id)
        target = next((it for it in items if it["scope_key"] == scope_key), None)
        if target is None or not decision_text_matches(target["text"], item_text):
            raise ValueError(f"未找到评审范围待确认项：{item_text}")
        now = datetime.now().isoformat()
        rec = (st.get("items") or {}).get(scope_key) or {}
        rec["confirmed_at"] = rec.get("confirmed_at") or now   # 重新确认幂等保持
        if confirmation_input is not None and confirmation_input.strip():
            rec["confirmation"] = confirmation_input.strip()
        st.setdefault("items", {})[scope_key] = rec
        keys = {it["scope_key"] for it in items}
        st["confirmed_at"] = (st.get("confirmed_at") or now) if all(
            (st["items"].get(k) or {}).get("confirmed_at") for k in keys) else None
        st["all_confirmed"] = bool(st.get("confirmed_at"))
        await self.forge_db.save_review_scope_state(requirement_id, st, codebase_id)
        return {"stage": REVIEW_STAGE_ID, "item": item_text, "scope_key": scope_key,
                "reconfirmed": bool(target.get("confirmed")),
                "confirmation_input": confirmation_input,
                "codebase_id": codebase_id or "",
                "all_confirmed": bool(st.get("confirmed_at"))}
