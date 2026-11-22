import { useEffect, useState } from "react";
import { AlertTriangle, Check, ChevronDown, ChevronUp, X } from "lucide-react";
import { api, type Requirement } from "../lib/api";
import { Button } from "./ui";

// intake 澄清轮面板：需求正文信息量不足（标题型需求）时，在跑管道前补齐关键事实。
// 澄清结果独立存 clarification 字段（不写回 content），由后端注入各阶段 prompt。
//
// 三个状态：
// - pending：有未答题，展开内联表单（≤5 题，逐题作答）；
// - answered：全部答完，收成一行「已澄清 N 项」的回执，可展开查看/修改；
// - skipped：用户显式跳过，收成一行灰色回执，可展开重新作答。
export function ClarificationPanel({
  requirement,
  onSaved,
}: {
  requirement: Requirement;
  onSaved: (updated: Requirement) => void;
}) {
  const clar = requirement.clarification;
  // 本地作答草稿：key → 文本，初始化自已答内容
  const [draft, setDraft] = useState<Record<string, string>>({});
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");

  useEffect(() => {
    setDraft(clar?.answers ? { ...clar.answers } : {});
    setOpen(false);
    setErr("");
  }, [requirement.id, clar?.status]);

  if (!clar || clar.status === "answered" || clar.status === "skipped") {
    // 无澄清 / 已答完 / 已跳过：不渲染面板（已答完由需求原文区正常展示，无提示必要）
    return null;
  }

  const questions = clar.questions || [];
  const answeredCount = questions.filter((q) => (draft[q.key] || "").trim()).length;

  const submit = async () => {
    setBusy(true);
    setErr("");
    try {
      const answers: Record<string, string> = {};
      for (const q of questions) answers[q.key] = draft[q.key] || "";
      const updated = await api.updateClarification(requirement.id, answers, false);
      onSaved(updated);
    } catch (e) {
      setErr(e instanceof Error ? e.message : "提交澄清失败");
    } finally {
      setBusy(false);
    }
  };

  const skip = async () => {
    setBusy(true);
    setErr("");
    try {
      const updated = await api.updateClarification(requirement.id, null, true);
      onSaved(updated);
    } catch (e) {
      setErr(e instanceof Error ? e.message : "跳过澄清失败");
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="rounded-xl border border-amber-300/70 bg-amber-50/70 dark:bg-amber-950/20 shadow-sm">
      <button
        type="button"
        onClick={() => setOpen(!open)}
        className="flex w-full items-center gap-2 px-4 py-2.5 text-left"
        aria-expanded={open}
      >
        <AlertTriangle className="h-4 w-4 shrink-0 text-amber-600 dark:text-amber-400" aria-hidden="true" />
        <span className="text-[13px] font-bold text-foreground">需求信息待澄清</span>
        <span className="text-[11px] text-muted-foreground">
          正文较短，先补几个关键点，产出会更准（已答 {answeredCount}/{questions.length}）
        </span>
        <span className="ml-auto flex items-center gap-1 text-[11px] text-muted-foreground">
          {open ? <ChevronUp className="h-4 w-4" /> : <ChevronDown className="h-4 w-4" />}
        </span>
      </button>

      {open && (
        <div className="space-y-3 border-t border-amber-300/50 px-4 py-3">
          {questions.map((q) => (
            <div key={q.key} className="space-y-1.5">
              <label className="block text-[12px] font-semibold text-foreground">
                {q.label}
                <span className="ml-1.5 text-[11px] font-normal text-muted-foreground">{q.question}</span>
              </label>
              <textarea
                value={draft[q.key] || ""}
                onChange={(e) => setDraft((prev) => ({ ...prev, [q.key]: e.target.value }))}
                rows={2}
                placeholder="（可留空跳过此题）"
                className="w-full resize-y rounded-md border border-input bg-card px-3 py-2 text-[13px] leading-relaxed text-foreground outline-none focus:border-brand focus:ring-1 focus:ring-brand/20"
              />
            </div>
          ))}

          {err && <div className="text-[12px] text-bad bg-bad/10 rounded-lg px-3 py-2">{err}</div>}

          <div className="flex items-center gap-2">
            <Button size="sm" variant="primary" onClick={submit} disabled={busy}>
              {busy ? "提交中…" : <><Check className="h-3.5 w-3.5" /> 保存澄清</>}
            </Button>
            <Button size="sm" variant="ghost" onClick={skip} disabled={busy}>
              <X className="h-3.5 w-3.5" /> 跳过（就这样，不用澄清）
            </Button>
            <span className="ml-auto text-[11px] text-muted-foreground">
              澄清结果会补充进各阶段，不会改动需求原文
            </span>
          </div>
        </div>
      )}
    </div>
  );
}
