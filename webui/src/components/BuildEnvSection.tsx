import { useEffect, useRef, useState } from "react";
import {
  AlertTriangle,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Info,
  Loader2,
  RotateCcw,
  Settings2,
  Sparkles,
} from "lucide-react";
import { api, type BuildEnvPreview } from "../lib/api";
import { Button, Callout, Input } from "./ui";

// 构建环境约定（setup / verify / needs）：绑定新增 / 编辑共用。
//
// 人性化设计（2026-12-19 复审）：
// 1. 纵向「标签 | 输入 + 说明」三行，不再挤三列——窄弹窗里 placeholder 被截断、
//    标签和英文 key 挤在一起，读不出「这一格填什么」。
// 2. 「留空会发生什么」直接可见：展开且有本地路径时自动预检，展示
//    自动识别的工程类型 + 留空将执行的命令 + 本机工具就绪/缺失（缺工具标「验不了」而非「未通过」）。
// 3. 自定义 verify 与自动识别不一致时提供「恢复自动识别」一键清空，不逼用户手抄命令。
// 4. 说明文案去黑话：不写「填写后会把已执行阶段标待重跑」这类内部副作用
//    （后端已改为仅改环境约定不标 stale，见 requirements.update_codebase）。

export type BuildEnvKey = "setup" | "verify" | "needs";
export type BuildEnvValue = Record<BuildEnvKey, string>;

export const BUILD_ENV_FIELDS: {
  key: BuildEnvKey;
  label: string;
  hint: string;
  placeholder: string;
  title: string;
}[] = [
  {
    key: "setup",
    label: "依赖准备",
    hint: "构建前在隔离副本里安装依赖；留空 = 不额外安装",
    placeholder: "如 npm ci --prefer-offline",
    title: "setup：构建前在隔离副本内执行的依赖准备命令；复用副本且命令未变时不重复执行",
  },
  {
    key: "verify",
    label: "验证命令",
    hint: "留空 = 按工程文件自动识别；填写后覆盖自动识别结果",
    placeholder: "如 ./mvnw -q -DskipTests compile",
    title: "verify：构建结束后的编译 / 构建验证命令；留空自动探测",
  },
  {
    key: "needs",
    label: "所需工具",
    hint: "验证前先检查这些工具；本机缺少时标「验不了」，不判「未通过」",
    placeholder: "如 mvn, node",
    title: "needs：验证前预检的必需工具，逗号 / 空格分隔；本机缺工具时结果标为「验不了」而不是「未通过」",
  },
];

/** 预检结果条：把「留空会怎样 / 当前命令是否可用」说清楚。 */
function EnvPreviewBar({
  preview, checking, onAdopt, showAdopt,
}: {
  preview: BuildEnvPreview | null;
  checking: boolean;
  onAdopt: () => void;
  showAdopt: boolean;
}) {
  if (!preview) {
    if (!checking) return null;
    return (
      <p className="flex items-center gap-1.5 text-[11px] text-muted-foreground">
        <Loader2 className="h-3 w-3 animate-spin" aria-hidden />
        正在识别工程类型与实际生效命令…
      </p>
    );
  }
  if (!preview.path_exists) {
    return (
      <Callout tone="warn" icon={<AlertTriangle className="h-3.5 w-3.5" aria-hidden />}>
        未找到本地路径，无法预检工程类型；构建时仍会按仓库文件自动识别。
      </Callout>
    );
  }
  const missing = preview.missing_tools || [];
  const autoMissing = preview.auto_missing_tools || [];
  const isCustom = preview.source === "custom";
  const tone: "warn" | "ok" | "info" | "bad" =
    isCustom
      ? (missing.length ? "warn" : "ok")
      : preview.auto_verify
        ? (autoMissing.length ? "warn" : "ok")
        : "info";
  const icon = tone === "warn"
    ? <AlertTriangle className="h-3.5 w-3.5" aria-hidden />
    : tone === "ok"
      ? <CheckCircle2 className="h-3.5 w-3.5" aria-hidden />
      : <Sparkles className="h-3.5 w-3.5" aria-hidden />;

  let statusLine: string;
  if (isCustom) {
    statusLine = missing.length
      ? `当前自定义命令缺少 ${missing.join("、")}：验证会标为「验不了」（不代表代码未通过）`
      : "当前使用自定义验证命令，所需工具已就绪";
  } else if (preview.auto_verify) {
    statusLine = autoMissing.length
      ? `自动命令在本机缺少 ${autoMissing.join("、")}：验证会标为「验不了」（不代表代码未通过）`
      : "所需工具已就绪，留空即按自动识别命令验证";
  } else if (preview.project === "Python") {
    statusLine = "构建时会按本次变更的 .py 文件自动编译；如需整体验证可手动填写「验证命令」";
  } else {
    statusLine = "没有可用的自动验证命令；需要的话请在下方填写「验证命令」";
  }

  return (
    <Callout
      tone={tone}
      icon={icon}
      action={showAdopt ? (
        <Button
          size="xs"
          variant="outline"
          onClick={onAdopt}
          title="清空自定义验证命令和所需工具，改由 Forge 自动识别（若自动命令不适用，例如需要特定 JDK，请保留自定义命令）"
        >
          <RotateCcw className="h-3 w-3" aria-hidden /> 恢复自动识别
        </Button>
      ) : undefined}
    >
      <div role="status" aria-live="polite" className="space-y-1">
        <div>
          {preview.project
            ? <>自动识别：<span className="font-medium">{preview.project}</span> 项目</>
            : "未在仓库根目录识别到常见工程文件"}
          {preview.auto_verify ? (
            <>
              {" · 留空时将执行 "}
              <code className="rounded border border-border bg-card/80 px-1 py-0.5 font-mono text-[11px]">
                {preview.auto_verify}
              </code>
            </>
          ) : null}
        </div>
        <div>{statusLine}</div>
      </div>
    </Callout>
  );
}

export function BuildEnvSection({
  requirementId,
  value,
  onChange,
  open,
  onToggle,
  idPrefix,
  ariaLabel,
  localPath,
}: {
  requirementId: string;
  value: BuildEnvValue;
  onChange: (key: BuildEnvKey, val: string) => void;
  open: boolean;
  onToggle: () => void;
  idPrefix: string;
  ariaLabel: string;
  localPath?: string;
}) {
  const bodyId = `${idPrefix}-body`;
  const configured = BUILD_ENV_FIELDS.filter((f) => value[f.key].trim()).length;
  const path = (localPath || "").trim();
  const [preview, setPreview] = useState<BuildEnvPreview | null>(null);
  const [checking, setChecking] = useState(false);
  const seqRef = useRef(0);

  // 展开且有本地路径时自动预检（防抖 300ms：改命令时不必每个按键都打接口）。
  // 请求序号裁决：快速连续改字段 / 收起时，过期响应一律丢弃。
  useEffect(() => {
    if (!open || !path) {
      seqRef.current += 1;
      setPreview(null);
      setChecking(false);
      return;
    }
    const seq = ++seqRef.current;
    setChecking(true);
    const timer = window.setTimeout(() => {
      api.previewCodebaseEnv(requirementId, {
        local_path: path,
        verify: value.verify,
        needs: value.needs,
      })
        .then((res) => {
          if (seq === seqRef.current) setPreview(res);
        })
        .catch(() => {
          if (seq === seqRef.current) setPreview(null);
        })
        .finally(() => {
          if (seq === seqRef.current) setChecking(false);
        });
    }, 300);
    return () => window.clearTimeout(timer);
  }, [open, path, requirementId, value.verify, value.needs]);

  const showAdopt = !!preview && preview.path_exists
    && preview.source === "custom" && !!preview.auto_verify;

  return (
    <div className="w-full space-y-1.5">
      <button
        type="button"
        aria-label={ariaLabel}
        aria-expanded={open}
        aria-controls={bodyId}
        onClick={onToggle}
        className="inline-flex items-center gap-1.5 rounded-md text-[12px] font-medium text-muted-foreground hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
      >
        {open ? <ChevronDown className="h-3.5 w-3.5" aria-hidden /> : <ChevronRight className="h-3.5 w-3.5" aria-hidden />}
        <Settings2 className="h-3.5 w-3.5" aria-hidden />
        构建环境约定
        <span className="font-normal text-muted-foreground/80">
          {configured ? `· 已配置 ${configured} 项` : "· 选填，留空自动识别"}
        </span>
      </button>
      {open && (
        <div id={bodyId} className="space-y-3 rounded-xl border border-border bg-muted/30 p-3">
          <p className="flex items-start gap-1.5 text-[11px] leading-relaxed text-muted-foreground">
            <Info className="mt-px h-3.5 w-3.5 shrink-0" aria-hidden />
            <span>一般留空即可：Forge 会自动识别工程类型并验证。只有自动识别不准、依赖装不上或需要特殊参数时才填写；只改这里不会作废已有阶段产出。</span>
          </p>
          {path && (
            <EnvPreviewBar
              preview={preview}
              checking={checking}
              showAdopt={showAdopt}
              onAdopt={() => {
                // 清空 → 回到「留空自动识别」，而不是把自动命令抄进自定义字段
                onChange("verify", "");
                onChange("needs", "");
              }}
            />
          )}
          <div className="space-y-3">
            {BUILD_ENV_FIELDS.map((f) => {
              const id = `${idPrefix}-${f.key}`;
              const hintId = `${id}-hint`;
              return (
                <div
                  key={f.key}
                  className="grid grid-cols-[84px_minmax(0,1fr)] items-start gap-x-3 gap-y-1"
                >
                  <label htmlFor={id} className="pt-1.5 text-[12px] font-medium text-foreground">
                    {f.label}
                    <span className="mt-0.5 block font-mono text-[11px] font-normal text-muted-foreground">
                      {f.key}
                    </span>
                  </label>
                  <div className="min-w-0 space-y-1">
                    <Input
                      id={id}
                      aria-describedby={hintId}
                      title={f.title}
                      value={value[f.key]}
                      onChange={(e) => onChange(f.key, e.target.value)}
                      placeholder={f.placeholder}
                      className="h-8 w-full text-[12px] font-mono placeholder:font-sans"
                    />
                    <p id={hintId} className="text-[11px] leading-4 text-muted-foreground">
                      {f.hint}
                    </p>
                  </div>
                </div>
              );
            })}
          </div>
        </div>
      )}
    </div>
  );
}
