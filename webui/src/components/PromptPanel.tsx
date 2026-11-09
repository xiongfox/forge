import { useCallback, useEffect, useState } from "react";
import { MessageSquareCode, Save, Undo2, ChevronDown, ChevronUp, Loader2, TriangleAlert } from "lucide-react";
import { api, type StagePrompts, type StagePromptEntry, type StagePromptHealth } from "../lib/api";
import { Button } from "./ui";

// 覆盖健康度：后端比对「默认模板 vs 自定义覆盖」，缺系统注入占位符时返回 degraded。
// 典型场景：旧版提示词快照残留在「全局自定义」里，yaml 后续演进对它永久失效，
// 模型因此拿不到多代码库专项、代码库现状等关键上下文——必须在面板上醒目提示。
function degradedOf(p: StagePromptEntry): StagePromptHealth | null {
  const h = p.health as StagePromptHealth | undefined;
  return h && h.degraded ? h : null;
}

// 阶段提示词维护面板（看板内联 + 顶栏全局入口共用）：
// - 每个可编辑提示词（doc 类=主提示词；multi_doc=各子阶段）：编辑/保存/恢复默认，
//   自定义后运行阶段即生效（覆盖 config/sdlc.yaml 默认模板）。
export function PromptPanel({ stageId, stageName, defaultOpen = false }: { stageId: string; stageName: string; defaultOpen?: boolean }) {
  const [data, setData] = useState<StagePrompts | null>(null);
  const [loading, setLoading] = useState(false);
  const [vals, setVals] = useState<Record<string, string>>({});
  const [dirty, setDirty] = useState<Record<string, boolean>>({});
  const [savingKey, setSavingKey] = useState<string | null>(null);
  const [openRef, setOpenRef] = useState<Record<string, boolean>>({});
  const [panelOpen, setPanelOpen] = useState(defaultOpen);
  const [err, setErr] = useState("");

  const load = useCallback(async () => {
    setLoading(true);
    setErr("");
    try {
      const d = await api.getStagePrompts(stageId);
      setData(d);
      const v: Record<string, string> = {};
      d.prompts.forEach((p) => { v[p.key] = p.prompt; });
      setVals(v);
      setDirty({});
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setLoading(false);
    }
  }, [stageId]);

  useEffect(() => { load(); }, [load]);

  const doSave = async (key: string) => {
    setSavingKey(key);
    setErr("");
    try {
      await api.saveStagePrompt(stageId, key, vals[key] ?? "");
      await load();
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setSavingKey(null);
    }
  };

  const doReset = async (key: string) => {
    setSavingKey(key);
    setErr("");
    try {
      await api.resetStagePrompt(stageId, key);
      await load();
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setSavingKey(null);
    }
  };

  return (
    <div className="rounded-xl border border-border bg-card shadow-sm">
      <div className="flex items-center gap-2 px-4 py-2.5 border-b border-border">
        <MessageSquareCode className="h-4 w-4 text-brand" />
        <span className="text-[13px] font-bold text-foreground">阶段提示词</span>
        <span className="text-[11px] text-muted-foreground">
          自定义后运行 {stageName} 阶段立即生效；占位符 {'{requirement_content}'} {'{codebase}'} {'{inputs.plan}'} 等运行时注入
        </span>
        <Button size="sm" variant="ghost" className="ml-auto" onClick={() => setPanelOpen((o) => !o)}>
          {panelOpen ? <ChevronUp className="h-4 w-4" /> : <ChevronDown className="h-4 w-4" />}
          {panelOpen ? "收起" : "展开维护"}
        </Button>
      </div>

      {panelOpen && (
        <div className="px-4 py-3 space-y-4">
          {loading && <div className="flex items-center gap-2 text-xs text-muted-foreground py-2"><Spinner /> 加载提示词…</div>}
          {err && <p className="text-[11.5px] text-bad font-semibold">{err}</p>}

          {data && data.skills && data.skills.length > 0 && (
            <div className="rounded-lg border border-border bg-muted/40 p-2.5">
              <div className="flex items-center gap-1.5 flex-wrap">
                <span className="text-[11.5px] font-bold text-foreground mr-1">本阶段引用技能</span>
                {data.skills.map((s) => (
                  <span key={s} className="text-[10.5px] font-mono text-brand bg-brand/10 rounded-full px-2 py-0.5">
                    {s}
                  </span>
                ))}
              </div>
              <p className="text-[10.5px] text-muted-foreground mt-1 leading-tight">
                doc / multi_doc 阶段会把对应 SKILL.md 方法论注入提示词；build 阶段会把它们复制到工作区 .claude/skills 供 Claude Code 直接调用。
              </p>
            </div>
          )}

          {data && data.prompts.map((p) => (
            <div key={p.key} className="rounded-lg border border-border bg-muted/40 p-3 space-y-2">
              <div className="flex items-center gap-2">
                <span className="text-[12.5px] font-bold text-foreground">{p.label}</span>
                {p.custom ? (
                  <span className="text-[10.5px] font-bold text-brand bg-brand/10 rounded-full px-2 py-0.5">已自定义</span>
                ) : (
                  <span className="text-[10.5px] text-muted-foreground">默认（sdlc.yaml）</span>
                )}
                <div className="ml-auto flex items-center gap-1.5">
                  {p.custom && (
                    <Button size="sm" variant="ghost" onClick={() => doReset(p.key)} disabled={savingKey === p.key} title="恢复 sdlc.yaml 默认">
                      <Undo2 className="h-3.5 w-3.5" /> 恢复默认
                    </Button>
                  )}
                  <Button
                    size="sm" variant="primary"
                    onClick={() => doSave(p.key)}
                    disabled={savingKey === p.key || !dirty[p.key] || !(vals[p.key] ?? "").trim()}
                  >
                    {savingKey === p.key ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Save className="h-3.5 w-3.5" />} 保存
                  </Button>
                </div>
              </div>
              <textarea
                value={vals[p.key] ?? ""}
                onChange={(e) => { setVals((v) => ({ ...v, [p.key]: e.target.value })); setDirty((d) => ({ ...d, [p.key]: true })); }}
                className="min-h-[180px] w-full rounded-lg border border-input bg-card p-3 text-[12px] font-mono leading-5 outline-none focus:border-brand focus:ring-2 focus:ring-brand/20 resize-y"
                spellCheck={false}
              />
              {degradedOf(p) && (
                <div className="rounded-md border border-amber-300 bg-amber-50 px-2.5 py-2 text-[11px] leading-relaxed text-amber-800">
                  <div className="flex items-center gap-1 font-bold">
                    <TriangleAlert className="h-3.5 w-3.5" /> 该覆盖已过期，会静默丢弃系统注入内容
                  </div>
                  <p className="mt-0.5">{degradedOf(p)!.warning}</p>
                  <p className="mt-1 font-mono text-[10.5px] text-amber-700">
                    缺失：{degradedOf(p)!.missing_placeholders.join("、")}
                  </p>
                </div>
              )}
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

function Spinner() {
  return <span className="inline-block h-3.5 w-3.5 animate-spin rounded-full border-2 border-brand border-t-transparent" />;
}
