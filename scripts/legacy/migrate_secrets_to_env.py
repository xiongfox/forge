"""P0-2 一次性迁移：明文密钥 → 环境变量（.env + ${FORGE_LLM_KEY} 插值）。

安全约定：
- 密钥只在内存与 .env（chmod 600）中流转，任何输出不回显密钥原文；
- 只做「行级替换」，保留 yaml 注释与格式（不用 safe_dump 重序列化）；
- 迁移后 config/ 与 run_litellm.py 中不再含 sk- 字面量，可安全纳入 git。

幂等：重复执行检测到已是 ${FORGE_LLM_KEY} 即跳过。
"""
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]  # scripts/legacy/ → 工程根
PROVIDERS = ROOT / "config" / "providers.yaml"
LITELLM = ROOT / "config" / "litellm_config.yaml"
ENV_FILE = ROOT / ".env"
KEY_RE = re.compile(r"sk-[A-Za-z0-9]{16,}")
PLACEHOLDER = "${FORGE_LLM_KEY}"

changed = []


def read(p: Path) -> str:
    return p.read_text(encoding="utf-8")


def write(p: Path, text: str):
    p.write_text(text, encoding="utf-8")


# 1) 取当前密钥（从 providers.yaml 第一个字面量；已迁移过则从 .env 读）
current_key = ""
m = KEY_RE.search(read(PROVIDERS))
if m:
    current_key = m.group(0)
elif ENV_FILE.exists():
    em = re.search(r"^FORGE_LLM_KEY=(.+)$", read(ENV_FILE), re.M)
    if em:
        current_key = em.group(1).strip()
if not current_key:
    print("❌ 未找到密钥来源（providers.yaml 无字面量且 .env 不存在），终止")
    sys.exit(1)
print(f"密钥来源: {'providers.yaml 字面量' if m else '.env'}（长度 {len(current_key)}，不回显）")

# 2) 写 .env（不存在才写；已存在则确保含 FORGE_LLM_KEY）
env_text = read(ENV_FILE) if ENV_FILE.exists() else ""
if "FORGE_LLM_KEY=" not in env_text:
    header = (
        "# forge 本地环境变量（含密钥，已被 .gitignore 排除，切勿提交/外传）\n"
        "# 轮换密钥后只需改这里 + 重启 start.sh，无需动 config/*.yaml\n"
    )
    env_text = header + env_text + ("" if env_text.endswith("\n") or not env_text else "\n") \
        + f"FORGE_LLM_KEY={current_key}\n"
    write(ENV_FILE, env_text)
    ENV_FILE.chmod(0o600)
    changed.append(f".env（新建，权限 600）")
else:
    print(".env 已含 FORGE_LLM_KEY，跳过写入")


def sub_file(path: Path, patterns, label):
    """按 patterns [(regex, repl)] 做行内替换，保留注释/格式。"""
    text = read(path)
    orig = text
    n = 0
    for pat, repl in patterns:
        text, k = re.subn(pat, repl, text)
        n += k
    if text != orig:
        write(path, text)
        changed.append(f"{label}（{n} 处）")
        print(f"✅ {label}: 替换 {n} 处")
    else:
        print(f"· {label}: 无需替换（已是目标形态）")


# 3) providers.yaml：三个 api_key 字面量 → ${FORGE_LLM_KEY}
sub_file(
    PROVIDERS,
    [(re.compile(r"(?m)^(\s*api_key:\s*)sk-[A-Za-z0-9._-]+"), r"\1" + PLACEHOLDER)],
    "config/providers.yaml",
)

# 4) litellm_config.yaml：master_key + api_key 字面量 + 注释里的 curl 示例
sub_file(
    LITELLM,
    [
        (re.compile(r"(?m)^(\s*master_key:\s*)sk-[A-Za-z0-9._-]+"), r"\1" + PLACEHOLDER),
        (re.compile(r"(?m)^(\s*api_key:\s*)sk-[A-Za-z0-9._-]+"), r"\1" + PLACEHOLDER),
        (re.compile(r"(Bearer\s+)sk-[A-Za-z0-9._-]+"), r"\1" + PLACEHOLDER),
    ],
    "config/litellm_config.yaml",
)

# 5) 验证：目标文件不再含 16+ 位 sk- 字面量；yaml 仍可解析
import yaml  # noqa: E402

for p in (PROVIDERS, LITELLM):
    left = KEY_RE.findall(read(p))
    status = "✅ 无残留" if not left else f"❌ 仍残留 {len(left)} 处"
    print(f"{p.name}: {status}")
    try:
        yaml.safe_load(read(p))
        print(f"   yaml 解析: ✅")
    except Exception as e:
        print(f"   yaml 解析: ❌ {e}")
        sys.exit(1)

print("\n迁移项：", changed if changed else "（无，均已迁移）")
print("下一步（人工）：")
print("  1. 轮换该密钥（已在明文文件中存在过，必须在 LLM 网关控制台作废重签）")
print("  2. 轮换后只需更新 .env 的 FORGE_LLM_KEY 并重启 start.sh")
