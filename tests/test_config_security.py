"""安全与配置一致性守卫。

守三件事（都是「曾经踩过、且靠人肉纪律维持」的类型）：

1. **明文密钥不得回到配置里**：`config/providers.yaml` 的 `api_key` 只允许空串或
   `${VAR}` 引用。历史提交里出现过 `sk-` 字面量（前缀已泄露，见 designs/ 审计结论），
   这类回归一旦发生是静默的——服务照跑，只是密钥进了版本库。
2. **引用到的环境变量必须在 `.env.example` 里声明**：把密钥迁到环境变量后，新增的
   失效模式是「配置引用了 ${X}、模板里没写 X」，部署者照着模板配也配不全。
3. **插值只有一份实现**：`llm_client` 与 `litellm_config_builder` 曾各写一份
   `_expand_env`，靠注释维持一致（F10）。两份漂移会导致「代理侧解析出密钥、forge 侧
   没解析」，排查成本极高，故收口到 `forge/env_expand.py` 并由本测试守住。
"""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = ROOT / "config"
PKG_DIR = ROOT / "forge"

# sk- 开头的长串即视为密钥字面量（真实 key 远长于此，误报概率可忽略）
SECRET_RE = re.compile(r"sk-[A-Za-z0-9]{8,}")
# providers.yaml 里的 ${VAR} / ${VAR:-默认} 引用
ENV_REF_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(:-[^}]*)?\}")


def _yaml_key_values(path: Path, field: str):
    """取出 yaml 中所有 `field: value` 行的原始值（不做 yaml 解析，保留 ${} 原样）。"""
    out = []
    pat = re.compile(rf"^\s*{re.escape(field)}\s*:\s*(.*)$")
    for line in path.read_text(encoding="utf-8").splitlines():
        m = pat.match(line)
        if m:
            out.append(m.group(1).strip())
    return out


def test_provider_api_keys_are_env_refs_only():
    """providers.yaml 的 api_key 只能是空串或 ${VAR}，不得写任何字面量。"""
    values = _yaml_key_values(CONFIG_DIR / "providers.yaml", "api_key")
    assert values, "providers.yaml 中未找到任何 api_key 配置，测试前提失效"
    offenders = []
    for raw in values:
        # 去掉行尾注释后再判断（注释里出现的示例不算配置值）
        val = raw.split("#", 1)[0].strip().strip('"').strip("'")
        if not val or val.startswith("${"):
            continue
        offenders.append(raw)
    assert not offenders, (
        f"providers.yaml 存在明文 api_key 字面量：{offenders}；"
        f"改为 ${{ENV_VAR}} 并在 .env.example 声明"
    )


def test_no_secret_literals_in_shipped_files():
    """配置 / 后端代码 / 启动脚本 / 主要文档里不得出现 sk- 开头的密钥字面量。"""
    targets = []
    targets += sorted(CONFIG_DIR.rglob("*.yaml"))
    targets += sorted(CONFIG_DIR.rglob("*.yml"))
    targets += sorted(PKG_DIR.rglob("*.py"))
    targets += [ROOT / "start.sh", ROOT / "run_forge.py", ROOT / "run_litellm.py"]
    targets += [ROOT / "README.md", ROOT / "SECURITY.md", ROOT / ".env.example"]

    hits = []
    for f in targets:
        if not f.exists():
            continue
        for lineno, line in enumerate(f.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
            if SECRET_RE.search(line):
                hits.append(f"{f.relative_to(ROOT)}:{lineno}")
    assert not hits, f"发现疑似明文密钥：{hits}"


def test_env_refs_declared_in_dotenv_example():
    """providers.yaml 引用的环境变量（无默认值那些）必须在 .env.example 里出现。"""
    example = (ROOT / ".env.example").read_text(encoding="utf-8")
    declared = set(re.findall(r"^\s*#?\s*([A-Z_][A-Z0-9_]*)=", example, re.MULTILINE))

    referenced = {}
    for raw in _yaml_key_values(CONFIG_DIR / "providers.yaml", "provider_url") + \
            _yaml_key_values(CONFIG_DIR / "providers.yaml", "api_key") + \
            _yaml_key_values(CONFIG_DIR / "providers.yaml", "proxy_url"):
        for var, default in ENV_REF_RE.findall(raw):
            referenced[var] = referenced.get(var, False) or bool(default)

    missing = sorted(v for v, has_default in referenced.items()
                     if not has_default and v not in declared)
    assert not missing, (
        f"providers.yaml 引用了未在 .env.example 声明的变量：{missing}；"
        f"部署者照模板配置时不会知道要注入它们"
    )


def test_expand_env_single_implementation():
    """两个入口必须走同一实现：行为一致，且未设置变量时解析为空（不抛错）。"""
    from forge import env_expand, litellm_config_builder, llm_client

    assert litellm_config_builder._expand_env("${FORGE__TEST_UNSET__}") == ""
    assert llm_client._expand_env("${FORGE__TEST_UNSET__}") == ""
    # 带默认值：变量缺失时回落默认，不告警
    assert env_expand.expand_env("${FORGE__TEST_UNSET__:-fallback}") == "fallback"
    # 已设置的变量原样取用
    import os
    os.environ["FORGE__TEST_SET__"] = "value"
    try:
        assert env_expand.expand_env("prefix-${FORGE__TEST_SET__}") == "prefix-value"
        assert litellm_config_builder._expand_env("${FORGE__TEST_SET__}") == "value"
        assert llm_client._expand_env("${FORGE__TEST_SET__}") == "value"
    finally:
        os.environ.pop("FORGE__TEST_SET__", None)


def test_missing_env_warns_only_once(caplog):
    """缺变量告警必须去重：providers.yaml 每次加载都插值，重复告警会刷屏。"""
    from forge import env_expand

    env_expand._MISSING_ENV_WARNED.discard("FORGE__TEST_WARN__")
    with caplog.at_level("WARNING"):
        env_expand.expand_env("${FORGE__TEST_WARN__}")
        env_expand.expand_env("${FORGE__TEST_WARN__}")
    msgs = [r for r in caplog.records if "FORGE__TEST_WARN__" in r.getMessage()]
    assert len(msgs) == 1, f"同一变量重复告警 {len(msgs)} 次"


def test_audit_flags_remote_provider_without_key():
    """启动自检：远程地址 + 空密钥 → 报出来；本机免鉴权后端不误报。"""
    from forge.llm_client import audit_provider_credentials

    providers = {
        "remote_ok": {"provider_url": "https://api.example.com/v1", "api_key": "k"},
        "remote_bad": {"provider_url": "https://api.example.com/v1", "api_key": ""},
        "local_ollama": {"provider_url": "http://127.0.0.1:11434", "api_key": ""},
        "no_backend": {"provider_url": "", "api_key": ""},
    }
    assert audit_provider_credentials(providers) == ["remote_bad"]


@pytest.mark.parametrize("field", ["provider_url", "api_key", "proxy_url"])
def test_provider_urls_have_no_placeholder_junk(field):
    """占位垃圾值（xxxxx / test / <...>）不得冒充可用配置：它们让 F6 跳过逻辑失效。"""
    junk = re.compile(r"^(x{3,}|test|<[^>]*>)$", re.IGNORECASE)
    bad = []
    for raw in _yaml_key_values(CONFIG_DIR / "providers.yaml", field):
        val = raw.split("#", 1)[0].strip().strip('"').strip("'")
        if val and not val.startswith("${") and junk.match(val):
            bad.append(raw)
    assert not bad, f"providers.yaml 的 {field} 仍是占位值：{bad}"
