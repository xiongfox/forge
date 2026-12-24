"""外部 CLI 执行器的「内建模型清单」探测。

前端在「执行方式」里选中某个 CLI 后，需要给出**该 CLI 自己认识**的模型名，而不是
forge 的 LiteLLM 别名（chat / qwen3:14b）。两者语义完全不同：前者是 CLI 内置/自定义
供应商里的模型 ID，后者是代理上的路由名。填错一侧，CLI 会直接报「未知模型」或静默
回落到自己的默认模型，用户看到的现象是「我明明选了 A，跑的还是 B」。

三家 CLI 的清单来源互不相同，这也是本模块存在的原因：

  codebuddy  `codebuddy --help` 的 `--model` 说明列出产物内置的候选 ID
             （「Currently supported: (fast-model, ..., custom-local:chat)」）
             —— 它没有 models 子命令，help 是唯一可枚举来源，但**不是账号实际可用
             集合**：服务端运行时按账号校验。实测 help 里的 hy4-preview 被账号侧
             拒绝，账号支持的是 hy4flash-free（不在 help 中）。因此探测只给候选，
             默认模型必须强制并入清单，且提示用户以运行时报错的可用列表为准。
  trae       `traecli models --json` 给出结构化清单；未登录时返回 `[]`
  dsh        headless profile 根本没有模型参数，模型绑在 Harness profile 上
  claude     走 LiteLLM，模型来自 forge 的供应商目录，不在本模块范围（返回 source=proxy）

所有探测都是**只读子命令**，不承载业务提示词；结果按 (执行器, 可执行路径) 缓存，
避免每次打开阶段卡片都 fork 一次 CLI（`--help` 约 0.3~1s，前端下拉是高频入口）。
"""

import asyncio
import json
import logging
import os
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .cli_executors import CliExecutor, get_executor, uses_gateway
from .runners.common import _inherited_env
from .executor_login import (
    login_guidance,
    looks_like_authenticated_probe,
    looks_like_login_error,
)

logger = logging.getLogger(__name__)

# 清单本身很少变（登录、换账号、改自定义模型时才会变），缓存长一点；
# 用户可以在前端点「刷新」传 refresh=true 绕过。
_CACHE_TTL_SECONDS = 300
_PROBE_TIMEOUT_SECONDS = 8.0

# key = "<executor id>:<可执行路径>"，换 bin 后自然失效，不需要手动清缓存
_cache: Dict[str, Tuple[float, dict]] = {}

# 登录态探测（`probe_executor_login`）：未登录时 CLI 退出码仍为 0，只能靠输出文本判别；
# 用**无效哨兵模型**发一次 `-p`——未登录时 CLI 在模型校验前先报 Authentication required，
# 已登录则报「模型不存在 + 账号可用清单」。实测一次约 6s（CLI 启动开销），因此只缓存
# **已登录**的正向结果（TTL 内跳过探测）；「未登录」不缓存——用户随时可能刚登录完
# 回点「重新运行」，缓存住会让他明知登录了还被拦。
_LOGIN_SENTINEL_MODEL = "__probe__"
_LOGIN_PROBE_TIMEOUT_SECONDS = 20.0
_LOGIN_OK_TTL_SECONDS = 180.0
_login_cache: Dict[str, Tuple[float, dict]] = {}

# codebuddy help 里的模型清单段，可能跨行（终端宽度不同），用 DOTALL
_HELP_MODELS_RE = re.compile(r"Currently supported:\s*\((.*?)\)", re.S)
# 哨兵探测（无效模型）报错里的**账号实际可用清单**：
#   400 model [__probe__] service info not found
#   Currently supported models for your account:
#     - hy4std
#     - hy4flash-free
#   ...
# 这是服务端按账号返回的权威集合，比 --help 的内建候选（还会受本机产品缓存影响）
# 可靠得多：用户能选的必须真是这个账号能跑的模型。
_ACCOUNT_MODELS_RE = re.compile(
    r"Currently supported models for your account:\s*\n((?:\s*[-*•]\s*\S+.*(?:\n|$))+)",
    re.I,
)


def _dedupe_keep_order(items: List[dict]) -> List[dict]:
    seen = set()
    out: List[dict] = []
    for it in items:
        mid = it.get("id")
        if not mid or mid in seen:
            continue
        seen.add(mid)
        out.append(it)
    return out


def _parse_help_models(text: str) -> List[str]:
    """从 `--help` 文本里抠出内建模型 ID 清单。

    只认 `Currently supported: (...)` 这一段——同一份 help 里还有 `--fallback-model`、
    `--text-to-image-model` 等多个以 model 结尾的参数，宽泛匹配会把它们的说明也当成
    模型名塞进下拉。
    """
    m = _HELP_MODELS_RE.search(text)
    if not m:
        return []
    raw = m.group(1)
    out: List[str] = []
    for part in raw.split(","):
        # help 里既有 `custom-local:custom/chat` 这种带冒号斜杠的，也有纯短横线名，
        # 统一只做去空白 + 去引号，不做任何形状假设。
        mid = part.strip().strip("\"'`")
        if mid and " " not in mid:
            out.append(mid)
    return out


def _parse_account_models(text: str) -> List[str]:
    """从哨兵模型报错里解析**账号实际可用**的模型 ID 清单。

    只认 `Currently supported models for your account:` 后面的短横线列表，
    不回落到 `--help` 的 `Currently supported: (...)`——两段语义不同：前者是
    服务端按当前登录账号返回的可跑集合，后者只是产物内建候选（可能与账号不符）。
    """
    m = _ACCOUNT_MODELS_RE.search(text or "")
    if not m:
        return []
    out: List[str] = []
    for line in m.group(1).splitlines():
        mid = line.strip().lstrip("-*•").strip().strip("\"'`")
        # 只收单 token 模型 ID（`custom-local:custom/chat` 这类带冒号斜杠的照常收）
        if mid and " " not in mid and mid not in out:
            out.append(mid)
    return out


def _codebuddy_custom_models() -> List[dict]:
    """读 `~/.codebuddy/models.json` 里的自定义模型，补上展示名。

    help 文本已经包含 `custom-local:<id>`（CLI 自己会列），这里只是把 id 换成更好读的
    中文名（「chat · 局域网」），并兜底清单解析失败的情况。

    文件有两种历史形态：早期（以及测试夹具）是裸数组 `[{"id": ...}]`，当前 CLI 实际
    写的是对象 `{"models": [{"id": ...}]}`——两种都要认，否则自定义模型只剩裸 ID、
    没有中文展示名。
    """
    p = Path(os.path.expanduser("~/.codebuddy/models.json"))
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return []
    if isinstance(data, dict):
        data = data.get("models") or []
    if not isinstance(data, list):
        return []
    out: List[dict] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        mid = str(item.get("id") or "").strip()
        if not mid:
            continue
        if not mid.startswith("custom-local:"):
            mid = f"custom-local:{mid}"
        out.append({
            "id": mid,
            "label": str(item.get("name") or mid),
            "source": "custom",
        })
    return out


async def _run_probe(exe: str, args: List[str],
                     timeout: float = _PROBE_TIMEOUT_SECONDS,
                     env_extra: Optional[Dict[str, str]] = None) -> Tuple[int, str, str]:
    """跑一次只读探测子命令并取回文本输出。

    环境用 `_inherited_env()`（CLI_ALLOWED_ENV 白名单：PATH / HOME / USER / LANG /
    XDG_* / NODE_* / SSL_* 等）——**不能全量继承父进程 env**：forge 若由 WorkBuddy /
    CodeBuddy 宿主会话拉起，父进程带着 `CODEBUDDY_SANDBOX_BROKER_*`、`BASH_ENV`、
    `CODEBUDDY_SESSION_ID` 等宿主沙箱变量；codebuddy CLI 一旦看到这些会尝试走宿主
    broker IPC 鉴权（execution attempt 早已关闭 → 失败），直接报 Authentication
    required，即使 `~/.codebuddy` 里用户已登录也被判成未登录（2026-12-18 实测：
    同一二进制在前台终端 --help/哨兵模型正常，经该 env 探测 1s 即失败）。
    白名单仍保留 HOME / XDG_*，用户级登录态与自定义模型照常可读。
    风险可控——这里只跑 `--help` / `models` / 无效哨兵模型，不传任何业务提示词。
    """
    env = _inherited_env()
    if env_extra:
        env.update({str(k): str(v) for k, v in env_extra.items()})
    proc = await asyncio.create_subprocess_exec(
        exe, *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
            await proc.wait()
        except Exception:
            pass
        raise
    return (proc.returncode or 0,
            out.decode("utf-8", errors="ignore"),
            err.decode("utf-8", errors="ignore"))


async def probe_executor_login(ex: CliExecutor, exe: Optional[str] = None,
                               refresh: bool = False) -> dict:
    """探测 native 执行器的本机登录态（API / 门禁 / 运行期共用这一份）。

    返回体：
      logged_in: True=已登录 / False=未登录（确定）/ None=无法判定（超时、未安装、
                 认证不在此执行器、已走网关）
      probe:     探测方式（``auth_probe`` 的原值）
      guidance:  登录引导（``executor_login.login_guidance``，唯一文案源）
      error:     探测本身失败时的原因（不抛异常——探测失败不能拦住正常阶段）

    只有 ``logged_in is False`` 才应触发「引导登录」；None 一律放行（宁可不提示，
    不可把网络抖动 / CLI 升级误报成未登录）。
    """
    guidance = login_guidance(
        ex.id, ex.label, command=(ex.bins[0] if ex.bins else ""))
    out: dict = {
        "logged_in": None,
        "probe": ex.auth_probe,
        "guidance": guidance,
        "error": "",
        # 哨兵报错里带的账号可用模型清单（已登录时才有）：
        # 模型下拉优先用它，避免把 --help 的过期候选当成可跑模型。
        "account_models": [],
    }
    if ex.auth_probe != "login_probe" or uses_gateway(ex):
        return out
    exe = exe or ex.resolve_executable()
    if not exe:
        return out

    key = f"{ex.id}:{exe}"
    now = asyncio.get_event_loop().time()
    if not refresh:
        hit = _login_cache.get(key)
        if hit and now - hit[0] < _LOGIN_OK_TTL_SECONDS:
            return dict(hit[1])

    try:
        _rc, out_text, err_text = await _run_probe(
            exe,
            ["-p", "hi", "--output-format", "text", "--model", _LOGIN_SENTINEL_MODEL],
            timeout=_LOGIN_PROBE_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        out["error"] = f"登录态探测超时（>{int(_LOGIN_PROBE_TIMEOUT_SECONDS)}s）"
        return out
    except Exception as e:  # 探测失败只记录原因，保持 logged_in=None（放行）
        logger.warning(f"探测 {ex.id} 登录态失败：{e}")
        out["error"] = str(e)[:200]
        return out

    text = f"{err_text}\n{out_text}"
    if looks_like_login_error(text):
        out["logged_in"] = False
        return out
    if looks_like_authenticated_probe(text):
        out["logged_in"] = True
        out["account_models"] = _parse_account_models(text)
        _login_cache[key] = (asyncio.get_event_loop().time(), dict(out))
        return out
    # 输出两种特征都不像（CLI 版本变了 / 启动即崩）：不妄判未登录
    out["error"] = "未能从探测输出判定登录态"
    return out


async def _probe_codebuddy(ex: CliExecutor, exe: str,
                           auth: Optional[dict] = None) -> dict:
    """优先取账号实际可用模型；未登录 / 取不到时回落到 `--help` 候选。

    模型下拉要回答的是「这个账号现在能跑哪些模型」：
      - 已登录：哨兵探测的报错里带 `Currently supported models for your account:`
        清单，这是服务端按账号返回的权威集合（source=account）；
      - 未登录 / 输出变更解析不到：回落到 `--help` 的内建候选（source=help）。
        注意 `--help` 的清单会被本机产品缓存影响（同一二进制在不同 env 下可能吐出
        新旧两套清单），所以这里显式禁用产品缓存取 CLI 自带的那套当前候选。
    自定义模型（~/.codebuddy/models.json）始终并入：它们只在本机生效，且带中文展示名。
    """
    account: List[str] = []
    if auth and auth.get("logged_in") and auth.get("account_models"):
        account = [str(x) for x in auth["account_models"] if str(x).strip()]
    # 自定义模型放前面：用户自己接的模型通常是首选，且 models.json 里有中文展示名
    # （「chat · 局域网」），去重时保留它会话更可读；服务端清单里的同名项仅作兜底。
    models = _codebuddy_custom_models()
    if account:
        source = "account"
        models.extend({"id": mid, "label": mid, "source": "account"} for mid in account)
        error = ""
    else:
        try:
            _rc, out, err = await _run_probe(
                exe, ["--help"],
                env_extra={"CODEBUDDY_DISABLE_PRODUCT_CACHE": "1"},
            )
            ids = _parse_help_models(out) or _parse_help_models(err)
        except asyncio.TimeoutError:
            raise
        except Exception:
            ids = []
        source = "help"
        models.extend({"id": mid, "label": mid, "source": "builtin"} for mid in ids)
        error = "" if (models or ids) else "未能从 --help 解析出模型清单（版本差异？）"
    # 账号实际可用的模型可能不在 help 里（2026-12-17 实测：账号支持 hy4flash-free，
    # help 却列着账号拒绝的 hy4-preview）。默认模型必须可见，否则用户选了别的模型后
    # 再想切回来，下拉里找不到它，只能删掉选择——那就绕过了「显式选模型」的语义。
    default_model = ex.default_model
    if default_model and not any(m.get("id") == default_model for m in models):
        models.insert(0, {"id": default_model, "label": default_model, "source": "default"})
    models = _dedupe_keep_order(models)
    if not models and account:
        error = "账号未返回可用模型清单"
    return {"models": models, "source": source, "error": error}


async def _probe_trae(ex: CliExecutor, exe: str,
                      auth: Optional[dict] = None) -> dict:
    """`traecli models --json` → 账号可用模型清单（未登录为空）。"""
    _rc, out, err = await _run_probe(exe, ["models", "--json"])
    text = (out or "").strip()
    # 有的版本会先打一行 WARNING 再输出 JSON，取第一个 `[` / `{` 起始的片段
    start = min([i for i in (text.find("["), text.find("{")) if i >= 0], default=-1)
    data = None
    if start >= 0:
        try:
            data = json.loads(text[start:])
        except Exception:
            data = None
    if data is None:
        try:
            data = json.loads(text) if text else None
        except Exception:
            data = None

    models: List[dict] = []
    if isinstance(data, list):
        for item in data:
            if isinstance(item, str):
                models.append({"id": item, "label": item, "source": "builtin"})
            elif isinstance(item, dict):
                mid = str(item.get("id") or item.get("model") or item.get("name") or "").strip()
                if mid:
                    models.append({
                        "id": mid,
                        "label": str(item.get("name") or item.get("display_name") or mid),
                        "source": "builtin",
                    })
    models = _dedupe_keep_order(models)
    return {
        "models": models,
        "source": "cli",
        # error 只说明「没取到」这个事实，具体怎么办交给 hint（避免两行一模一样的文案）
        "error": "" if models else "traecli models 返回空清单",
        "hint": ex.model_hint,
    }


async def list_executor_models(cli: str, refresh: bool = False) -> dict:
    """返回某执行器可选的模型清单（含来源与失败原因，失败不抛异常）。

    返回体：
      executor / installed / executable / supports_model_selection / models / source / error / hint

    `source` 取值：
      account    —— 从哨兵探测的账号可用清单解析得到（服务端权威，随账号变化）
      help       —— 未登录 / 取不到账号清单时，从 CLI `--help` 枚举的内建候选
      cli        —— 从专用子命令拿结构化清单（trae 的 `models --json`）
      proxy      —— 该执行器走 LiteLLM，模型不在这里选（前端应展示供应商/别名下拉）
      none       —— 无法枚举（dsh 无此参数），此时 models 为空
    """
    ex = get_executor(cli)
    exe = ex.resolve_executable()
    base = {
        "executor": ex.id,
        "label": ex.label,
        "installed": bool(exe),
        "executable": exe or "",
        "supports_model_selection": ex.supports_model_selection,
        "model_flag": ex.model_flag or "",
        "models": [],
        # native 且未选模型时实际使用的默认模型（codebuddy 为免费模型 hy4flash-free）
        "default_model": ex.default_model,
        "source": ex.models_probe if ex.models_probe != "none" else "none",
        "error": "",
        "hint": ex.model_hint,
    }

    # 走代理的执行器（claude 恒走；trae / dsh 默认也走；codebuddy 默认 native，
    # 仅显式 use_gateway: true 时走）：模型来自 forge 的供应商目录（providers.yaml），
    # 与 CLI 内建模型无关。前端此时应复用「供应商 + 模型」那套下拉，而不是本接口的清单。
    if uses_gateway(ex):
        base.update(
            source="proxy",
            hint=(ex.model_hint if ex.requires_proxy
                  else "走 forge 代理：模型取 providers.yaml 的供应商目录（与自研同一套）"),
        )
        return base

    if not exe:
        base["error"] = f"未安装：尝试过 {' / '.join(ex.bins)}"
        return base

    if ex.models_probe == "none":
        # 无法枚举是**已知事实**，不是错误：dsh 确实没有这个参数，
        # 标成 error 会让前端每次都弹一条无意义的告警。
        return base

    key = f"{ex.id}:{exe}"
    now = asyncio.get_event_loop().time()
    if not refresh:
        hit = _cache.get(key)
        if hit and now - hit[0] < _CACHE_TTL_SECONDS:
            return dict(hit[1])

    # 登录态探测要在模型探测之前：它同时带回「账号实际可用模型清单」（codebuddy），
    # 模型探测直接消费这份结果，不重复 fork 哨兵进程。
    auth: Optional[dict] = None
    if ex.auth_probe != "none":
        auth = await probe_executor_login(ex, exe, refresh=refresh)

    probe = {"help": _probe_codebuddy, "cli": _probe_trae}.get(ex.models_probe)
    if probe is None:
        return base
    try:
        result = await probe(ex, exe, auth)
    except asyncio.TimeoutError:
        result = {"models": [], "source": ex.models_probe,
                  "error": f"探测超时（>{int(_PROBE_TIMEOUT_SECONDS)}s）"}
    except Exception as e:  # 探测失败不能影响页面渲染
        logger.warning(f"探测 {ex.id} 模型清单失败：{e}")
        result = {"models": [], "source": ex.models_probe, "error": str(e)[:200]}

    base.update(result)
    if not base.get("hint") and not base["models"]:
        base["hint"] = "没有取到模型清单，留空即用该 CLI 的默认模型"
    # 本机登录态：探测方式由执行器描述符声明（codebuddy 的免费模型依赖终端 /login）。
    # 未登录时前端据此展示「未登录 + 登录步骤」，而不是等跑完只拿到一句看不懂的报错。
    if auth is not None:
        base["auth"] = auth
    # 明确判否（未登录）的结果不进 300s 清单缓存：与 probe_executor_login 只缓存
    # 「已登录」正向结果同口径。否则用户终端登录后刷新页面仍读到旧的未登录状态
    # （要等 5 分钟缓存过期或手动 ↻ 才能恢复），表现为「明明登录了还报未登录」。
    if not (auth and auth.get("logged_in") is False):
        _cache[key] = (asyncio.get_event_loop().time(), dict(base))
    return base


def invalidate_cache(executor_id: Optional[str] = None) -> None:
    """清缓存（测试 / 切换登录后手动刷新）。不传 id 则全清。"""
    if not executor_id:
        _cache.clear()
        _login_cache.clear()
        return
    for k in [k for k in _cache if k.startswith(f"{get_executor(executor_id).id}:")]:
        _cache.pop(k, None)
    for k in [k for k in _login_cache if k.startswith(f"{get_executor(executor_id).id}:")]:
        _login_cache.pop(k, None)
