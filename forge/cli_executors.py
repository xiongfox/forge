"""外部 CLI 执行器注册表（执行器适配层）。

forge 原先只支持 Claude Code 一种执行器，命令拼装 / 环境注入 / 事件解析三处都硬编码
`cli == "claude"`。本模块把差异收敛为「执行器描述符」，一处登记、全局生效：

    命令拼装 —— 是否有非交互子命令（trae 是 `traecli exec`）、提示词走 `-p` 还是位置参数、
                工具授权参数怎么拼（`--allowedTools` / `--allowed-tools` / `--allowed-tool`）、
                最终正文怎么拿（stream-json 的 result 事件 / 纯 stdout / 落文件）
    环境注入 —— 是否把代理地址注入成 `ANTHROPIC_*`（claude 系，经 LiteLLM 统一路由）、
                注入成该 CLI 自己的端点变量（codebuddy 的 `CODEBUDDY_BASE_URL`，需
                `use_gateway` 开启；codebuddy 默认 native 用免费模型 hy4flash-free）、
                还是完全交给 CLI 自身的登录态与模型配置
    事件解析 —— stream-json 事件形状各 CLI 不同，统一交给 cli_parsers 归一化

新增执行器只要在 `EXECUTORS` 里加一个描述符即可，runners / prompts / API / 前端下拉
全部自动跟随；不需要再改任何 `cli == "claude"` 分支。

可执行文件定位顺序（用户环境差异大，故三级）：
    1. 环境变量 `FORGE_CLI_<ID>_BIN`（临时指定 / 测试替身）
    2. `config/executors.yaml` 的 `overrides.<id>.bin`（机器级固定路径，如 macOS app 内置 CLI）
    3. `shutil.which()` 依次试 `bins` 里的候选名
"""

import logging
import os
import shutil
import threading

from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
_EXECUTORS_CONFIG = _PROJECT_ROOT / "config" / "executors.yaml"

# Claude Code 的工具 schema + system + environment 实测约 1.7 万 tokens。
# 其他 CLI 的工具面各家不同，量级相近；作为「未单独标定时的保守默认」。
DEFAULT_CLI_FIXED_OVERHEAD_TOKENS = 17_000


@dataclass(frozen=True)
class CliExecutor:
    """一个外部 CLI 执行器的全部差异点。

    新增执行器时**只填字段、不写分支**：runners 侧按这些字段拼命令、注环境、选解析器。
    """

    id: str
    label: str
    # 可执行文件候选名（按序探测）。同一产品的国际版 / 国内版命名不同，都列上。
    bins: Tuple[str, ...]
    install_hint: str
    docs_url: str = ""

    # ---- 命令拼装 ----
    subcommand: Tuple[str, ...] = ()          # 非交互子命令，如 trae 的 ("exec",)
    prompt_style: str = "flag"                # flag = `-p PROMPT`；positional = PROMPT 放末尾
    prompt_flag: str = "-p"
    output_format: Optional[str] = "stream-json"   # None = 该 CLI 不认 --output-format
    output_mode: str = "stream-json"          # stream-json | text | last-message-file
    final_file_flag: Optional[str] = None     # 落最终消息的开关（如 --output-last-message）
    tool_flag: Optional[str] = None           # None = 不传工具授权（如 dsh headless）
    tool_arg_style: str = "repeat"            # repeat = 每个工具一个 flag；csv = 逗号串
    # 文档阶段用 `--tools ""` 关掉全部工具：否则 CLI 仍有 Write，模型会把「直接输出 Markdown」
    # 理解成「写文件再回复一句摘要」；非交互模式下写入被拒，那句拒绝说明就被当成正文存成草稿。
    # None = 该 CLI 无此开关（不猜，按各家 --help 实测登记）。
    no_tools_flag: Optional[str] = None
    # doc 类阶段（research/plan）只读探索模式的工具集（2026-11-24）：绑定代码库挂载进
    # 只读工作区后，允许 CLI 真实读代码。None = 该 CLI 不支持按名授权只读集
    # （工具名体系不同 / 不可枚举），回落到旧行为（不传 tool_flag + 禁工具调用文案）。
    # 只放读类工具——doc 阶段 edit_files=False，写类工具给出去也会被拒，徒增模型困惑。
    readonly_tools: Optional[Tuple[str, ...]] = None
    # 只读探索模式下给 CLI 的权限模式（2026-11-26）：非交互 `-p` 的 default 权限模式会
    # 拒绝工具调用（即便 --allowedTools 已授权），CLI 把「请授权」当最终答案吐出、污染产出。
    # 实测 `--permission-mode bypassPermissions` 能让白名单工具真正执行；因工具集已被
    # readonly_tools 锁死为读类，bypass 只免确认、不放开写（探针验证 Write 仍被拒、未落盘）。
    # None = 该 CLI 不支持此参数 / 未实测，不猜（trae/dsh 留空）。
    readonly_permission_mode: Optional[str] = None
    # build 阶段（edit_files=True，执行器直接改码）给 CLI 的权限模式（2026-12-18 事故）：
    # 非交互 `-p` 下 default 权限模式连 --allowedTools 已授权的 Edit / Write / Bash 也一律
    # 拒绝（实测 codebuddy 构建 0 文件落地、模型全程「Edit is denied / Bash is denied」）。
    # claude/codebuddy 与只读模式同一开关、实测 `--permission-mode bypassPermissions` 有效；
    # 工具范围仍由 --allowedTools 白名单（dev_engineer.allowed_tools）约束。None = 无此参数
    # 或由 build_args 声明（trae 用 `-s workspace-write`；dsh 无）。
    build_permission_mode: Optional[str] = None
    model_flag: Optional[str] = "--model"
    model_style: str = "raw"                  # raw = 原样传；claude-tier = 只能传档位名
    # native 模式（未走网关）且页面没显式选模型时的默认模型 ID（CLI 自身命名空间）。
    # 留空 = 用 CLI 自身默认模型；`executors.yaml` 的 overrides.<id>.model 优先于它。
    # codebuddy 设为 hy4flash-free：免费模型，只在 CLI 自身账号/端点下可用。
    native_default_model: str = ""
    extra_args: Tuple[str, ...] = ()          # 恒定追加
    build_args: Tuple[str, ...] = ()           # edit_files=True（build 阶段）追加

    # ---- 模型清单（前端下拉数据源）----
    # 三家 CLI 的清单来源互不相同，靠这个字段分派探测方式，不在 API 层写 if/elif：
    #   help   跑 `--help` 从文本里抠出内建模型 ID（codebuddy 唯一可行途径，无 models 子命令）
    #   cli    跑专用子命令拿结构化清单（trae 的 `models --json`）
    #   none   无法枚举（dsh headless 没有模型参数）
    models_probe: str = "none"
    model_hint: str = ""                      # 拿不到清单 / 只能留空时给用户的说明

    # ---- 本机登录态（native / 不走网关时）----
    #   none        不做登录态探测
    #   login_probe 用无效哨兵模型发一次 `-p`：未登录时 CLI 在模型校验前就报
    #               Authentication required；已登录则返回「模型不存在 + 账号可用列表」。
    # 产出的登录引导文案由 forge/executor_login.py 统一提供（API / 门禁 / 运行期共用）。
    auth_probe: str = "none"

    # ---- 环境与预算 ----
    env_kind: str = "native"                  # anthropic = 强制走代理；native = 默认用 CLI 自身配置
    requires_proxy: bool = False              # True = 必须解析到 claude_cli 类型的代理后端
    fixed_overhead_tokens: int = DEFAULT_CLI_FIXED_OVERHEAD_TOKENS

    # ---- 代理接入能力（forge 统一 LLM 配置的兼容层）----
    # 形如 {"base_url": "CODEBUDDY_BASE_URL", "api_key": "CODEBUDDY_API_KEY",
    #        "model": "CODEBUDDY_MODEL"}：该 CLI 用哪些环境变量指向自定义端点。
    # 空 dict = 这个 CLI 没有环境变量入口，但仍可能通过 gateway_inject 的其它形态接入。
    # 有值时是否真的注入由 `config/executors.yaml` 的 overrides.<id>.use_gateway 决定
    # （机器级开关：同一台机器是否统一走 LiteLLM 是部署属性，不该逐阶段选）。
    # 默认开启（未配置即 true），仅显式 false/0/no/off 关闭——见 gateway_enabled()。
    gateway_env: Dict[str, str] = field(default_factory=dict)

    # 未显式配置 `use_gateway`（executors.yaml 的 overrides.<id>.use_gateway）时的默认取向。
    # 默认 true = 走 forge 的 LiteLLM 网关（统一出口、模型取 providers.yaml）。
    # codebuddy 例外（2026-12-17）：其免费模型 hy4flash-free 只在 CodeBuddy 自身端点/账号
    # 下可用（网关的 providers.yaml 模型清单里没有它）→ 默认 native（不走网关）。
    gateway_default: bool = True

    # 网关开启时 base_url / model / api_key 通过什么通道下发给 CLI：
    #   env           写 gateway_env 指定的环境变量（claude 走 anthropic 分支、codebuddy 走这里）
    #   config-args   Codex 系（trae）：拼 `-c model_providers.*=...` / `-c model=...`，key 走环境变量
    #   profile-patch dsh：动态生成 profile patch 覆盖 provider + agent-default-model，key 走环境变量
    # 空串 = 该执行器没有网关入口（native-only）。
    gateway_inject: str = ""

    # ---- 展示 ----
    supports_tools: bool = True
    note: str = ""                            # 前端下拉旁的补充说明

    def build_argv(self, exe: str, prompt: str, model: Optional[str] = None,
                   allowed_tools: Optional[Sequence[str]] = None,
                   edit_files: bool = False,
                   disable_tools: bool = False,
                   final_file: Optional[str] = None,
                   gateway_ctx: Optional[Dict[str, str]] = None,
                   permission_mode: Optional[str] = None) -> List[str]:
        """拼出完整启动命令。

        顺序刻意固定为「子命令 → 最终文件开关 → 输出格式 → 恒定参数 → 模型 → 工具 →
        位置参数提示词」：Trae 要求位置参数在选项之后，Claude 要求 `--verbose` 与
        `--output-format stream-json` 同时出现，两端都能满足。

        `gateway_ctx`（仅 gateway_inject 非 env 的执行器用）：
          - base      LiteLLM 根地址（如 http://127.0.0.1:4000）
          - model     providers.yaml 里的模型别名
          - api_key_var  装密钥的环境变量名（密钥由 _build_cli_env 注入，不进 argv）
          - patch_path   profile-patch 用的临时 patch 文件路径（dsh）
        """
        argv: List[str] = [exe, *self.subcommand]
        # 提示词：flag 型跟着子命令走（`-p PROMPT`，与改造前 claude 命令逐字一致）；
        # 位置参数型放最后（trae 的 `exec ... PROMPT`、dsh 的 `--profile headless PROMPT`）
        flag_prompt = self.prompt_style == "flag"
        if flag_prompt:
            argv.extend([self.prompt_flag, prompt])

        ctx = gateway_ctx or {}
        gw_mode = self.gateway_inject if ctx else ""
        if gw_mode == "config-args":
            # Codex 系（trae）：用 -c 覆盖出一个指向 LiteLLM 的 model_provider。
            # base_url 结尾 /v1 由 CLI 自己拼 chat 接口；api_key 走环境变量（env_key）。
            base = ctx.get("base", "").rstrip("/")
            key_var = ctx.get("api_key_var") or (self.gateway_env.get("api_key") or "")
            provider_tbl = (
                '{name="forge",base_url="' + base + '/v1",env_key="' + key_var + '"}'
            )
            argv.extend(["-c", f"model_providers.forge={provider_tbl}"])
            argv.extend(["-c", "model_provider=forge"])
            if ctx.get("model"):
                argv.extend(["-c", f"model={ctx['model']}"])
        elif gw_mode == "profile-patch":
            # dsh：launcher 的 --patch 必须在 app 参数之前（紧跟子命令）。
            patch_path = ctx.get("patch_path")
            if patch_path:
                argv.extend(["--patch", patch_path])

        if final_file and self.final_file_flag:
            argv.extend([self.final_file_flag, final_file])
        if self.output_format:
            argv.extend(["--output-format", self.output_format])
        argv.extend(self.extra_args)
        if edit_files and self.build_args:
            argv.extend(self.build_args)
        # 网关模式下调用方会把 model 置空（env 型走环境变量 / config-args 型走 -c /
        # patch 型走 patch），这里只需按传入的 model 决定：空则不追加，避免 LiteLLM 别名
        # 被 CLI 的内建模型白名单校验拒绝。native 模式 model 非空，照常追加 --model。
        if model and self.model_flag and not gw_mode:
            argv.extend([self.model_flag, model])
        # 只读探索模式：非交互 -p 的 default 权限会拒工具调用，bypassPermissions 只对
        # 已授权的白名单工具免确认（写工具仍被 allowedTools 挡住）。仅在显式传值时注入。
        if permission_mode:
            argv.extend(["--permission-mode", permission_mode])
        if allowed_tools and self.tool_flag:
            if self.tool_arg_style == "csv":
                argv.extend([self.tool_flag, ",".join(allowed_tools)])
            else:
                for t in allowed_tools:
                    argv.extend([self.tool_flag, t])
        if disable_tools and self.no_tools_flag:
            argv.extend([self.no_tools_flag, ""])
        if not flag_prompt:
            argv.append(prompt)
        return argv

    # ---- 可执行文件定位 ----
    def env_bin_var(self) -> str:
        return f"FORGE_CLI_{self.id.upper().replace('-', '_')}_BIN"

    def resolve_executable(self) -> Optional[str]:
        """返回本机可用路径；未安装返回 None。"""
        override = (os.environ.get(self.env_bin_var()) or "").strip()
        if override:
            return override
        cfg_bin = (_load_overrides().get(self.id) or {}).get("bin")
        if cfg_bin:
            p = str(cfg_bin).strip()
            # 配置里写了路径就信任它（用户显式指定，可能不在 PATH 里）
            return p
        for name in self.bins:
            hit = shutil.which(name)
            if hit:
                return hit
        return None

    def command_name(self) -> str:
        """命令行里实际使用的可执行名。

        显式指定（环境变量 / executors.yaml）时用指定值（可能是绝对路径，也可能是测试替身
        脚本）；否则用**裸名**交给 PATH 解析——保持与改造前 `["claude", "-p", ...]` 逐字一致，
        也避免把本机绝对路径写进日志 / 记录。
        """
        override = (os.environ.get(self.env_bin_var()) or "").strip()
        if override:
            return override
        cfg_bin = (_load_overrides().get(self.id) or {}).get("bin")
        if cfg_bin:
            return str(cfg_bin).strip()
        return self.bins[0]

    def is_installed(self) -> bool:
        return self.resolve_executable() is not None

    @property
    def default_model(self) -> str:
        """native 执行器使用的默认模型。

        优先级：`executors.yaml` 的 `overrides.<id>.model`（显式配置，含 "" 清除）
        > 描述符的 `native_default_model`（产品默认，如 codebuddy 的 hy4flash-free）
        > 留空（用 CLI 自身默认）。

        刻意**不**复用 forge 的「模型别名」：那些是 LiteLLM 别名（chat / qwen3:14b），
        传给自带账号体系的 CLI 会被当成不存在的模型直接拒绝。
        """
        ov = _load_overrides().get(self.id) or {}
        if "model" in ov and ov.get("model") is not None:
            return str(ov.get("model") or "").strip()
        return str(self.native_default_model or "").strip()

    def configured_extra_args(self) -> Tuple[str, ...]:
        """`executors.yaml` 里给该执行器追加的额外参数（版本差异兜底，不改代码）。"""
        raw = (_load_overrides().get(self.id) or {}).get("extra_args") or []
        if isinstance(raw, str):
            raw = [raw]
        return tuple(str(x) for x in raw)

    @property
    def supports_model_selection(self) -> bool:
        """该 CLI 是否接受命令行指定模型。

        `model_flag is None` 表示它根本没有这个参数（dsh 的 headless profile 就是这种），
        此时前端不该给模型下拉——即便给了，命令拼装也会丢掉，属于「选了不生效」的假入口。
        """
        return bool(self.model_flag)

    @property
    def supports_gateway(self) -> bool:
        """该 CLI 是否有「指向自定义端点」的能力（不代表已开启）。

        三种注入形态都算有能力：环境变量（codebuddy）、-c 配置参数（trae）、
        profile patch（dsh）。claude 恒走代理，不依赖这个字段。
        """
        return bool(self.gateway_env or self.gateway_inject)

    def gateway_enabled(self) -> bool:
        """是否走 forge 的 LiteLLM 代理（`executors.yaml` 的 `use_gateway`）。

        **这是「兼容 forge LLM 配置」的总开关**：开启后该执行器的模型清单、模型名、
        供应商选择全部回到 providers.yaml / LiteLLM 这一套，不再用 CLI 自带账号。

        未显式配置时取描述符的 `gateway_default`（默认 true）：trae / dsh 默认走网关，
        统一 LLM 出口；**codebuddy 默认 false（native）**——其免费模型 hy4flash-free
        只在 CodeBuddy 自身端点/账号下可用，网关的 providers.yaml 模型清单里没有它。
        显式配置仍可覆盖：`use_gateway: true` 强制回网关，`false` / `0` / `no` /
        `off`（含布尔 False）关闭。claude 无网关能力以外的问题：它
        `requires_proxy=True`，恒走代理，不看这个开关。
        """
        if not self.supports_gateway:
            return False
        raw = (_load_overrides().get(self.id) or {}).get("use_gateway")
        if raw is None:
            return self.gateway_default
        if isinstance(raw, bool):
            return raw
        return str(raw).strip().lower() not in ("", "0", "false", "no", "off")

    def to_public(self) -> Dict[str, object]:
        exe = self.resolve_executable()
        return {
            "id": self.id,
            "label": self.label,
            "bins": list(self.bins),
            "installed": bool(exe),
            "executable": exe,
            "install_hint": self.install_hint,
            "docs_url": self.docs_url,
            "output_mode": self.output_mode,
            "supports_tools": self.supports_tools,
            "routes_via_proxy": self.requires_proxy,
            "env_kind": self.env_kind,
            "note": self.note,
            # 模型清单入口：前端据此决定「给不给下拉」以及去哪拉清单
            "supports_model_selection": self.supports_model_selection,
            "model_flag": self.model_flag,
            "models_probe": self.models_probe,
            "model_hint": self.model_hint,
            # native 模式下未显式选模型时实际使用的模型（codebuddy 为 hy4flash-free）
            "default_model": self.default_model,
            # 代理接入能力：前端据此决定「模型下拉取 providers.yaml 还是取 CLI 内建清单」
            "supports_gateway": self.supports_gateway,
            "gateway_enabled": self.gateway_enabled(),
            "gateway_env_keys": sorted(self.gateway_env),
            "gateway_inject": self.gateway_inject,
        }


# ============================================================================
# 注册表
# ============================================================================
#
# 顺序即前端下拉顺序：claude 在首位（历史默认，保持既有用户习惯）。
EXECUTORS: Dict[str, CliExecutor] = {
    "claude": CliExecutor(
        id="claude",
        label="Claude CLI",
        bins=("claude",),
        install_hint="curl -fsSL https://claude.ai/install.sh | bash",
        docs_url="https://docs.anthropic.com/en/docs/claude-code/cli-reference",
        # -p PROMPT --output-format stream-json --verbose --model <档位名> --allowedTools X
        extra_args=("--verbose",),
        tool_flag="--allowedTools",
        tool_arg_style="repeat",
        no_tools_flag="--tools",   # 实测 `claude --help`：`--tools ""` 禁用全部工具
        readonly_tools=("Read", "Grep", "Glob"),  # doc 阶段只读探索集（工具名与 codebuddy 同源）
        # 实测 claude --help：`--permission-mode bypassPermissions`；非交互下 default 会拒工具。
        readonly_permission_mode="bypassPermissions",
        build_permission_mode="bypassPermissions",
        model_style="claude-tier",
        env_kind="anthropic",
        requires_proxy=True,
        models_probe="none",
        model_hint="经 LiteLLM 代理路由，模型取上方供应商目录里的别名（不是 CLI 内建模型）",
        note="经 LiteLLM 代理路由，模型名由代理统一映射（所有 LLM 调用统一走代理）",
    ),
    "codebuddy": CliExecutor(
        id="codebuddy",
        label="CodeBuddy CLI",
        # 产品名为 CodeBuddy Code，命令 `codebuddy`，官方别名 `cbc`。
        bins=("codebuddy", "cbc"),
        install_hint=("使用 WorkBuddy 桌面版自带的 CodeBuddy CLI："
                      "/Applications/WorkBuddy.app/Contents/Resources/app.asar.unpacked/cli/bin/codebuddy"
                      "（可在 config/executors.yaml 里写死该路径）"),
        docs_url="https://www.workbuddy.cn/docs/workbuddy/Overview",
        extra_args=("--verbose",),
        tool_flag="--allowedTools",
        # 官方文档：--allowedTools 支持逗号或空格分隔，单参数最稳
        tool_arg_style="csv",
        no_tools_flag="--tools",   # 实测 `codebuddy --help`：同样支持 `--tools ""` 全禁用
        # doc 阶段只读探索集：CodeBuddy Code 是 Claude Code 同源 fork，工具名一致（2026-11-24 实测）。
        readonly_tools=("Read", "Grep", "Glob"),
        # 实测 codebuddy --help：`--permission-mode bypassPermissions`；探针验证只读白名单
        # 下 bypass 只免确认、Write 仍被拒未落盘（2026-11-26）。
        readonly_permission_mode="bypassPermissions",
        # build 阶段同一个 bypassPermissions：非交互 -p 下不传则 Edit/Write/Bash 全被拒（0 文件落盘）。
        build_permission_mode="bypassPermissions",
        env_kind="native",
        requires_proxy=False,
        # 2026-12-17：默认走 native（不走网关），模型固定选 CodeBuddy 免费模型 hy4flash-free。
        # hy4flash-free 只在 CodeBuddy 自身账号/端点下可用——网关的 providers.yaml 模型清单
        # 没有它，走网关会以「未知模型」失败（或退化成别的付费模型）。显式 use_gateway: true
        # 仍可切回 LiteLLM 代理（需同时接受模型名回到 providers.yaml 命名空间）。
        gateway_default=False,
        native_default_model="hy4flash-free",
        # `codebuddy --help` 给出产物内置的候选模型（含 models.json 的 custom-local:*），
        # 但**不是账号实际可用集合**：服务端在运行时校验账号。登录后哨兵模型报错会返回
        # 「Currently supported models for your account」——executor_models 优先解析这份
        # 账号清单，未登录才回落到 --help（且禁用产品缓存，避免读到过期候选）；
        # 默认模型始终强制并入下拉。
        models_probe="help",
        # 依赖用户在终端完成 `codebuddy` → `/login`（headless 无法弹登录界面）；
        # 未登录时模型清单接口会带 auth 状态，供前端在选模型处直接给出登录指引。
        auth_probe="login_probe",
        model_hint=("留空 = 用 CodeBuddy 免费模型 hy4flash-free（executors.yaml 的 model 可覆盖）；"
                    "清单优先取当前登录账号实际可用模型，未登录时回落到 --help 候选"),
        # CodeBuddy 官方支持纯环境变量指向自定义端点，且「无需修改 models.json」——
        # 这是唯一能做到进程级隔离（不污染用户全局 ~/.codebuddy）的接入方式；
        # 仅显式 use_gateway: true 时启用（默认 native 不用）。
        gateway_env={
            "base_url": "CODEBUDDY_BASE_URL",
            "api_key": "CODEBUDDY_API_KEY",
            "model": "CODEBUDDY_MODEL",
            # lite（轻量快速）场景单独一个变量，不一起注入的话：主模型走 LiteLLM，
            # 子任务却仍打官方网关，出现「一部分请求经代理、一部分没经」的静默分裂。
            "small_model": "CODEBUDDY_SMALL_FAST_MODEL",
        },
        note="使用 CodeBuddy 自身的登录态，默认免费模型 hy4flash-free（不走 LiteLLM 代理）",
    ),
    "trae": CliExecutor(
        id="trae",
        label="Trae CLI",
        bins=("traecli", "trae"),
        install_hint='sh -c "$(curl -L https://trae.cn/trae-cli/install.sh)" && export PATH=~/.local/bin:$PATH',
        docs_url="https://docs.trae.cn/cli_command-line-parameters",
        # 非交互是独立子命令 exec，不是加 -p；提示词是位置参数（放最后）
        subcommand=("exec",),
        prompt_style="positional",
        # Codex 系（traecli）在非可信目录启动 exec 会硬拦：
        #   "Not inside a trusted directory and --skip-git-repo-check was not specified."
        # forge 的文档阶段 cwd 是 tempfile 空目录、multi_doc 是 scratch 目录，**都不是 git
        # 仓库**，因此每个文档/设计阶段都会撞这条检查。根因是 forge 自己的 cwd 策略（所有
        # 机器一致），不是某台机器的配置差异——故放这里一处修，而不是写进 executors.yaml
        # 的 overrides（那样换台机器又会犯）。build 阶段的 worktree 虽是 git 仓库，统一传
        # 该开关也无害，省得按阶段分叉。
        # traecli 是 codex-rs fork，`--json` 输出标准 Codex JSONL 事件流
        # （item.completed reasoning = 思考 / agent_message = 正文 / turn.completed = 用量）。
        # 之前用 --output-last-message 取正文、stdout 过程日志伪装成 thought，拿不到模型
        # 真正的推理。--json 让思考与正文各取权威来源，cli_parsers 已认这些事件形状。
        extra_args=("--skip-git-repo-check", "--json"),
        output_format=None,
        output_mode="stream-json",
        tool_flag="--allowed-tool",
        tool_arg_style="repeat",
        build_args=("-s", "workspace-write"),
        env_kind="native",
        requires_proxy=False,
        # `traecli exec -m/--model <MODEL>`（顶层 `-c model="..."` 等价）；
        # 清单由 `traecli models --json` 给出，未登录时为空数组。
        model_flag="-m",
        models_probe="cli",
        model_hint="清单来自 `traecli models --json`；为空说明本机尚未登录 traecli",
        # Codex 系（trae）走 LiteLLM：用 -c 注入一个自定义 model_provider，base_url 指向本地代理。
        # api_key 不写进 argv（会 ps 可见），改用环境变量；model/小模型由 -c model= 下发。
        gateway_env={"api_key": "FORGE_TRAE_GATEWAY_KEY"},
        gateway_inject="config-args",
        note="非交互子命令 exec；模型用 -m 指定（留空则用 traecli.toml / 登录态的默认模型）；"
             "用 --json 事件流：thinking 接思考、agent_message 取正文",
    ),
    "dsh": CliExecutor(
        id="dsh",
        label="dsh（DeepSeek Harness）",
        bins=("dsh",),
        install_hint="npm i -g @deepseek-ai/dsh（或 npx @deepseek-ai/dsh）；需 Node 22+",
        docs_url="https://www.deepseek.com/en/harness/",
        # launcher flag 必须在 app 参数之前：dsh --profile headless "任务"
        subcommand=("--profile", "headless"),
        prompt_style="positional",
        # 用 dsh 的按行 JSON 事件流，而非裸 stdout 逐行全收。README 明确：默认模式 stdout
        # 只有最终答案，但中间轮文本/推理仍可能以诊断形式混入；`--json` 把 session/status/
        # text/thinking/tool_call/final 分事件投影，**final.text 是无损最终答案**。文本模式
        # 下 runners_shell 的 clean_text_mode 会把每一行（含过程输出）都收进草稿，这正是
        # dsh 产出质量差的一大来源。切到 stream-json 后复用统一解析器：doc 阶段只取 final。
        extra_args=("--json",),
        output_format=None,
        output_mode="stream-json",
        tool_flag=None,
        env_kind="native",
        requires_proxy=False,
        supports_tools=False,
        # headless profile 没有模型 / reasoning-effort 参数（官方 harness 集成文档明确说明），
        # 模型走 Harness profile 里配置的那条路由。要换模型只能改 dsh 自身设置，
        # 或给它一个专用 DSH_HOME 指向另一份 profile。
        model_flag=None,
        models_probe="none",
        # 固有开销必须单独标定：默认 17k 是 Claude Code 的「工具 schema + system」量级，
        # 而 dsh headless 无工具 schema（supports_tools=False、--help 无工具参数），真实
        # 开销只有 harness 的 persona + 系统提示。沿用 17k 会让 skills_budget / repo_budget
        # 把技能与仓库素材压到下限——同一个局域网模型，dsh 拿到的上下文明显少于自研路径，
        # 表现就是「产出质量差」。6k 是保守估计（约 Claude 的 1/3），宁可高估也不撑爆窗口。
        fixed_overhead_tokens=6_000,
        model_hint="dsh headless 没有模型参数：native 模式模型由 dsh profile 决定；"
                   "开启 use_gateway 后由 forge 生成 patch 指向 LiteLLM，模型取 providers.yaml",
        # dsh 走 LiteLLM：动态生成 profile patch，注入一个 openai-completions provider 指向本地代理，
        # 并把 agent-default-model 切过去。api_key 用 apiKeyEnv 引用环境变量，不写进 patch 文件。
        gateway_env={"api_key": "FORGE_DSH_GATEWAY_KEY"},
        gateway_inject="profile-patch",
        note="headless 模式一次性跑完并打印最终响应；模型与 key 在 dsh 自身设置里配置",
    ),
}

# 与历史 `SHELL_CLIS` 保持同一语义（顺序稳定、可用于白名单校验）
SHELL_CLI_IDS: Tuple[str, ...] = tuple(EXECUTORS.keys())
DEFAULT_SHELL_CLI = "claude"

# 历史别名：早期版本把 CodeBuddy CLI 记作 `workbuddy`，但本机并不存在该可执行文件
# （真实二进制是 `codebuddy`）。库里的 shell_cli 可能残留旧值，读时静默映射，
# 免得被当成「未知执行器」回落到 claude，导致「显示 A、实际跑 B」。
_LEGACY_ALIASES: Dict[str, str] = {"workbuddy": "codebuddy"}


def normalize_cli_id(cli: Optional[str]) -> str:
    """把执行器 id 归一化（去空白、转小写、套历史别名）。"""
    key = (cli or "").strip().lower()
    return _LEGACY_ALIASES.get(key, key)


def get_executor(cli: Optional[str]) -> CliExecutor:
    """按 id 取执行器；未知 id 回落默认执行器（与原 `if cli not in SHELL_CLIS: cli="claude"` 同义）。"""
    return EXECUTORS.get(normalize_cli_id(cli)) or EXECUTORS[DEFAULT_SHELL_CLI]


def is_known_cli(cli: Optional[str]) -> bool:
    return normalize_cli_id(cli) in EXECUTORS


def uses_gateway(ex: CliExecutor) -> bool:
    """该执行器本次运行是否走 forge 的 LiteLLM 代理（统一 LLM 配置的唯一判定口）。

    两种情况都算：
      - `requires_proxy=True`（claude）：没有别的选择，天然必须走代理；
      - `gateway_enabled()`（codebuddy 等）：能力具备 + 机器级开关已开启。

    两者在运行期的处理**完全同构**：解析 claude_cli 后端拿 base_url / api_key /
    context_limit，把请求发到 LiteLLM，模型名用 providers.yaml 里那套。
    区别只在模型名会不会被客户端校验（claude 只认档位名，其余 raw 直传）。
    """
    return ex.requires_proxy or ex.gateway_enabled()


def native_shell_model(override: Optional[dict], ex: CliExecutor) -> str:
    """native 执行器该用的模型名（CLI 命名空间）。

    两套模型名互不通用，混用会直接报错，所以这里的取舍是「宁可用 CLI 默认，也不猜」：

      override["shell_model"]  CLI 内建模型 ID（页面上「执行器模型」下拉写入）
      override["model"]        **不读**——那是自研 / LiteLLM 代理的模型名（chat、qwen3:14b），
                               codebuddy 之类的 CLI 会当未知模型拒绝，比忽略更糟

    取不到就回落到 `executors.yaml` 的 overrides.<id>.model，再取不到留空
    （= 让 CLI 用它自己的默认模型）。
    """
    ov = override or {}
    return str(ov.get("shell_model") or "").strip() or ex.default_model or ""


def build_dsh_gateway_patch(base: str, model: str, api_key_env: str) -> str:
    """生成 dsh profile patch（YAML 文本），把一个 OpenAI 兼容 provider 指向 LiteLLM。

    依据 dsh 自带样例（~/.dsh/settings.yaml.imported）：`llm-pi-ai` 组件的
    config.providers 支持 `api: openai-completions` + baseURL + apiKeyEnv；模型由
    `agent-default-model` 组件的 provider/model 选定。patch 是顶层数组、按 id 定位，
    只覆盖这两处，不碰用户全局 settings（进程级隔离，退出即失效）。

    api_key 只写进 apiKeyEnv（环境变量名），真实密钥由 _build_cli_env 注入子进程，
    不落盘到 patch 文件。
    """
    base_url = base.rstrip("/") + "/v1"
    # 模型 ID 里可能出现引号/反斜杠，YAML 用双引号并转义
    mid = str(model).replace("\\", "\\\\").replace('"', '\\"')
    return (
        "- id: llm-pi-ai\n"
        "  name: '@deepseek-ai/dsh-llm-pi-ai'\n"
        "  config:\n"
        "    providers:\n"
        "      forge:\n"
        "        displayName: Forge LiteLLM\n"
        f"        apiKeyEnv: {api_key_env}\n"
        "        api: openai-completions\n"
        f'        baseURL: "{base_url}"\n'
        "        models:\n"
        f'          - id: "{mid}"\n'
        f'            name: "{mid} · forge"\n'
        "        streamIdleTimeoutMs: 600000\n"
        "- id: agent-default-model\n"
        "  name: '@deepseek-ai/dsh-agent-default-model'\n"
        "  config:\n"
        "    provider: forge\n"
        f'    model: "{mid}"\n'
    )


def describe_all() -> List[Dict[str, object]]:
    """执行器清单（含 installed 探测），供 API / 前端下拉。"""
    return [e.to_public() for e in EXECUTORS.values()]


# ============================================================================
# 配置覆盖（config/executors.yaml）
# ============================================================================
_overrides_lock = threading.Lock()
_overrides_cache: Optional[Dict[str, dict]] = None


def _load_overrides() -> Dict[str, dict]:
    """读 `config/executors.yaml` 的 overrides；文件缺失 / 坏格式一律当日志告警后忽略。"""
    global _overrides_cache
    if _overrides_cache is not None:
        return _overrides_cache
    with _overrides_lock:
        if _overrides_cache is not None:
            return _overrides_cache
        data: Dict[str, dict] = {}
        try:
            if _EXECUTORS_CONFIG.exists():
                import yaml  # 局部导入：本模块在无 yaml 的极简环境下也能被 import
                raw = yaml.safe_load(_EXECUTORS_CONFIG.read_text(encoding="utf-8")) or {}
                ov = raw.get("overrides") or {}
                if isinstance(ov, dict):
                    data = {str(k): v for k, v in ov.items() if isinstance(v, dict)}
        except Exception as e:  # pragma: no cover - 配置损坏不应阻断执行
            logger.warning(f"读取 {_EXECUTORS_CONFIG} 失败（忽略覆盖配置）: {e}")
        _overrides_cache = data
        return data
