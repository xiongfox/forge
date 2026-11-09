import { useState, type FormEvent } from "react";
import { Lock } from "lucide-react";
import { Button, Input } from "./ui";
import { api, type User } from "../lib/api";

// 登录页：未登录 / 会话过期时全屏展示。登录成功后通过 onLogin 把用户交回 App。
export function Login({ onLogin }: { onLogin: (user: User) => void }) {
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");

  const submit = async (e: FormEvent) => {
    e.preventDefault();
    if (!username.trim() || !password) {
      setErr("请输入用户名和密码");
      return;
    }
    setBusy(true);
    setErr("");
    try {
      const user = await api.login(username.trim(), password);
      onLogin(user);
    } catch (ex) {
      setErr(ex instanceof Error ? ex.message : "登录失败");
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="h-screen flex items-center justify-center bg-background text-foreground">
      <form
        onSubmit={submit}
        className="w-[360px] rounded-2xl border border-border bg-card shadow-xl p-6 space-y-4"
      >
        <div className="flex items-center gap-2.5">
          <div className="w-9 h-9 rounded-lg bg-brand text-brand-foreground flex items-center justify-center font-bold">
            F
          </div>
          <div>
            <h1 className="text-[15px] font-bold leading-tight">forge · 产研一体智能工作台</h1>
            <p className="text-[11px] text-muted-foreground">登录后继续使用</p>
          </div>
        </div>
        {err && (
          <div className="text-xs font-medium text-bad bg-bad-soft rounded-lg px-3 py-2">{err}</div>
        )}
        <div>
          <label className="block text-xs font-semibold text-foreground mb-1.5">用户名</label>
          <Input
            value={username}
            onChange={(e) => setUsername(e.target.value)}
            placeholder="用户名"
            autoFocus
          />
        </div>
        <div>
          <label className="block text-xs font-semibold text-foreground mb-1.5">密码</label>
          <Input
            type="password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            placeholder="密码"
            onKeyDown={(e) => {
              if (e.key === "Enter") submit(e as unknown as FormEvent);
            }}
          />
        </div>
        <Button type="submit" variant="primary" className="w-full" disabled={busy}>
          <Lock className="h-4 w-4" />
          {busy ? "登录中…" : "登录"}
        </Button>
        <p className="text-[11px] text-muted-foreground text-center leading-relaxed">
          初始管理员账号 <span className="font-semibold">admin</span>
          （默认口令为环境变量 FORGE_ADMIN_PASSWORD 的值，登录后请尽快在「用户管理」中修改密码）。
        </p>
      </form>
    </div>
  );
}
