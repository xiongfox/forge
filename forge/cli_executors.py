"""外部 CLI 执行器注册表（执行器适配层）。

forge 原先只支持 Claude Code 一种执行器，命令拼装 / 环境注入 / 事件解析三处都硬编码
`cli == "claude"`。本模块把差异收敛为「执行器描述符」，一处登记、全局生效：

    命令拼装 —— 是否有非交互子命令（trae 是 `traecli exec`）、提示词走 `-p` 还是位置参数、
                工具授权参数怎么拼（`--allowedTools` / `--allowed-tools` / `--allowed-tool`）、
                最终正文怎么拿（stream-json 的 result 事件 / 纯 stdout / 落文件）
    环境注入 —— 是否把代理地址注入成 `ANTHROPIC_*`（claude 系，经 LiteLLM 统一路由），
                还是完全交给 CLI 自身的登录态与模型配置（workbuddy / qoder / trae / dsh）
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
    model_flag: Optional[str] = "--model"
    model_style: str = "raw"                  # raw = 原样传；claude-tier = 只能传档位名
    extra_args: Tuple[str, ...] = ()          # 恒定追加
    build_args: Tuple[str, ...] = ()           # edit_files=True（build 阶段）追加

    # ---- 环境与预算 ----
    env_kind: str = "native"                  # anthropic = 注入代理；native = 用 CLI 自身配置
    requires_proxy: bool = False              # True = 必须解析到 claude_cli 类型的代理后端
    fixed_overhead_tokens: int = DEFAULT_CLI_FIXED_OVERHEAD_TOKENS

    # ---- 展示 ----
    supports_tools: bool = True
    note: str = ""                            # 前端下拉旁的补充说明

    def build_argv(self, exe: str, prompt: str, model: Optional[str] = None,
                   allowed_tools: Optional[Sequence[str]] = None,
                   edit_files: bool = False,
                   final_file: Optional[str] = None) -> List[str]:
        """拼出完整启动命令。

        顺序刻意固定为「子命令 → 最终文件开关 → 输出格式 → 恒定参数 → 模型 → 工具 →
        位置参数提示词」：Trae 要求位置参数在选项之后，Claude 要求 `--verbose` 与
        `--output-format stream-json` 同时出现，两端都能满足。
        """
        argv: List[str] = [exe, *self.subcommand]
        # 提示词：flag 型跟着子命令走（`-p PROMPT`，与改造前 claude 命令逐字一致）；
        # 位置参数型放最后（trae 的 `exec ... PROMPT`、dsh 的 `--profile headless PROMPT`）
        flag_prompt = self.prompt_style == "flag"
        if flag_prompt:
            argv.extend([self.prompt_flag, prompt])

        if final_file and self.final_file_flag:
            argv.extend([self.final_file_flag, final_file])
        if self.output_format:
            argv.extend(["--output-format", self.output_format])
        argv.extend(self.extra_args)
        if edit_files and self.build_args:
            argv.extend(self.build_args)
        if model and self.model_flag:
            argv.extend([self.model_flag, model])
        if allowed_tools and self.tool_flag:
            if self.tool_arg_style == "csv":
                argv.extend([self.tool_flag, ",".join(allowed_tools)])
            else:
                for t in allowed_tools:
                    argv.extend([self.tool_flag, t])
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
        """native 执行器使用的模型（来自 executors.yaml 的 `overrides.<id>.model`）。

        刻意**不**复用 forge 的「模型别名」：那些是 LiteLLM 别名（chat / qwen3:14b），
        传给自带账号体系的 CLI 会被当成不存在的模型直接拒绝。留空 = 用 CLI 自身默认，
        这是最不容易出错的选择。
        """
        return str((_load_overrides().get(self.id) or {}).get("model") or "").strip()

    def configured_extra_args(self) -> Tuple[str, ...]:
        """`executors.yaml` 里给该执行器追加的额外参数（版本差异兜底，不改代码）。"""
        raw = (_load_overrides().get(self.id) or {}).get("extra_args") or []
        if isinstance(raw, str):
            raw = [raw]
        return tuple(str(x) for x in raw)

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
        model_style="claude-tier",
        env_kind="anthropic",
        requires_proxy=True,
        note="经 LiteLLM 代理路由，模型名由代理统一映射（所有 LLM 调用统一走代理）",
    ),
    "workbuddy": CliExecutor(
        id="workbuddy",
        label="WorkBuddy CLI",
        # WorkBuddy 桌面版内置的 CLI 就是 codebuddy 二进制；两者参数同源。
        bins=("workbuddy", "codebuddy"),
        install_hint=("使用 WorkBuddy 桌面版自带的 CLI："
                      "/Applications/WorkBuddy.app/Contents/Resources/app.asar.unpacked/cli/bin/codebuddy"
                      "（可在 config/executors.yaml 里写死该路径）"),
        docs_url="https://www.workbuddy.cn/docs/cli/headless",
        extra_args=("--verbose",),
        tool_flag="--allowedTools",
        # 官方文档：--allowedTools 支持逗号分隔字符串，单参数最稳
        tool_arg_style="csv",
        env_kind="native",
        requires_proxy=False,
        note="使用 WorkBuddy 自身的登录态与模型配置（支持 custom-local:<模型> 自定义模型）",
    ),
    "qoder": CliExecutor(
        id="qoder",
        label="Qoder CLI",
        # 国际版 qoder；国内版 qodercn / qoderclicn
        bins=("qoder", "qodercn", "qoderclicn"),
        install_hint="见 https://docs.qoder.com/zh/cli（登录后 qoder -p \"...\" 可用）",
        docs_url="https://docs.qoder.com/zh/cli/run-in-scripts",
        tool_flag="--allowed-tools",
        tool_arg_style="csv",
        env_kind="native",
        requires_proxy=False,
        note="使用 Qoder 账号登录态；Headless 模式需预先配好权限（--permission-mode）",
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
        output_format=None,
        # exec 支持 --output-last-message，把「智能体最后一条消息」写文件：
        # 比解析自有 JSONL 事件格式可靠得多（其事件结构未公开稳定）
        output_mode="last-message-file",
        final_file_flag="--output-last-message",
        tool_flag="--allowed-tool",
        tool_arg_style="repeat",
        build_args=("-s", "workspace-write"),
        env_kind="native",
        requires_proxy=False,
        model_flag=None,
        note="非交互子命令 exec；模型在 traecli.toml / 登录态里配置；"
             "最终产出从 --output-last-message 落文件读取，stdout 仅作过程展示",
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
        output_format=None,
        output_mode="text",
        tool_flag=None,
        model_flag=None,
        env_kind="native",
        requires_proxy=False,
        supports_tools=False,
        note="headless 模式一次性跑完并打印最终响应；模型与 key 在 dsh 自身设置里配置",
    ),
}

# 与历史 `SHELL_CLIS` 保持同一语义（顺序稳定、可用于白名单校验）
SHELL_CLI_IDS: Tuple[str, ...] = tuple(EXECUTORS.keys())
DEFAULT_SHELL_CLI = "claude"


def get_executor(cli: Optional[str]) -> CliExecutor:
    """按 id 取执行器；未知 id 回落默认执行器（与原 `if cli not in SHELL_CLIS: cli="claude"` 同义）。"""
    key = (cli or "").strip().lower()
    return EXECUTORS.get(key) or EXECUTORS[DEFAULT_SHELL_CLI]


def is_known_cli(cli: Optional[str]) -> bool:
    return (cli or "").strip().lower() in EXECUTORS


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


def reload_overrides() -> None:
    """测试 / 热更新用：清空配置缓存与探测结果。"""
    global _overrides_cache
    with _overrides_lock:
        _overrides_cache = None
