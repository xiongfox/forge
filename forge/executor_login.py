"""执行器本机登录态：识别、引导文案（单一判据源）。

部分 native 执行器（codebuddy）的模型只在 CLI **自身账号**下可用——forge 不代持
账号凭据，也代替不了交互式登录：登录必须在用户本机终端完成（`codebuddy` 进入
TUI 后 `/login`），登录态落本机磁盘，之后 forge 拉起的子进程自动复用。

但未登录时 CLI 的 `-p` 行为很坑：**退出码仍是 0**，报错文本只出现在 stderr / JSON
事件里（codebuddy stream-json 是一条 `assistant` 文本 + 一条 `is_error=true` 的
`result` 事件）。若不显式识别，forge 会把「Authentication required...」当模型产出
落成草稿，或只报一句看不懂的通用失败。

本模块集中三件事，API / 门禁 / 运行期错误共用同一份，避免各处各写一套文案：
1. ``looks_like_login_error`` / ``looks_like_authenticated_probe``：只认 CLI 明确的
   认证提示与探测哨兵响应，**不**把泛化的 401 / unauthorized 算作未登录（那可能是
   模型服务或代理鉴权问题）。
2. ``login_guidance``：可照做的登录步骤（命令 / 文案）。命令从执行器描述符的
   ``bins[0]`` 取，不在此处写死。
3. 供 UI 展示的短句 ``hint`` 与完整多行 ``text``；结构化字段给前端/门禁消费。
"""

from typing import Dict, List

# CLI 明确表示「未登录」的措辞（大小写不敏感）。刻意收窄：只放 CLI 自己的登录
# 提示，不放 unauthorized / 401 / token 这类跨场景都会出现的泛化词。
_LOGIN_ERROR_MARKERS = (
    "authentication required",
    "please use /login",
    "not logged in",
    "login required",
    "sign in to your account",
)

# 登录态探测用**无效哨兵模型**时的响应特征：未登录时 CLI 先拒绝认证；已登录则通过
# 认证进入模型校验并报「model [xxx] service info not found / Currently supported...」。
_AUTH_OK_MARKERS = (
    "service info not found",
    "currently supported models",
)


def looks_like_login_error(text: str) -> bool:
    """文本是否是 CLI 明确的「未登录」错误。"""
    s = (text or "").lower()
    return any(m in s for m in _LOGIN_ERROR_MARKERS)


def looks_like_authenticated_probe(text: str) -> bool:
    """探测输出是否表明 CLI 已通过认证（能走到模型清单校验这一步）。"""
    s = (text or "").lower()
    return any(m in s for m in _AUTH_OK_MARKERS)


def login_guidance(cli: str, label: str = "", command: str = "") -> Dict[str, object]:
    """未登录时给用户的登录引导（唯一文案源）。

    返回：
      command: CLI 可执行名（终端里输入它进入 TUI）
      hint:    一句短提示（卡片/下拉旁展示）
      steps:   有序登录步骤（前端可逐条展示）
      text:    多行完整提示（门禁拦截 / 运行失败 banner 使用）
    """
    cmd = (command or cli or "codebuddy").strip()
    name = (label or cli or cmd).strip()
    steps: List[str] = [
        f"打开终端，运行 `{cmd}`",
        "输入 `/login` 回车，按提示在浏览器完成授权（登录态保存在本机，forge 不代持凭据）",
        "登录成功后回到本页点 ↻ 重新探测，或重新运行本阶段",
    ]
    hint = f"在终端运行 `{cmd}` 后输入 `/login` 完成登录"
    text = (
        f"⛔ {name} 尚未登录，无法调用模型。\n"
        "请先在本机终端完成登录（headless 模式无法弹出登录界面）：\n"
        + "\n".join(f"   {i}. {s}" for i, s in enumerate(steps, 1))
        + f"\n（登录态保存在本机；登录后 {name} 会自动复用，无需改 forge 配置）"
    )
    return {"command": cmd, "hint": hint, "steps": steps, "text": text}
