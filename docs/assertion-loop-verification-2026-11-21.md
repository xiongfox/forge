# R0/R1 根因闭环真模型验证报告

> 日期：2026-11-21
> 结论一句话：**弱模型（qwen3:14b）能做「语义等价 / 同名异业务」的档位判断，但做不好「方向冲突」的意图词识别——`_direction_conflict` 确定性纯函数必须保留，`_core_roles_present` 的「已实现锁定」可逐步交给模型自查。**

---

## 1. 背景与目标

批判式架构审查（`critical-architecture-review-2026-11-21.md`）指出两条根因：

- **R0**：需求正文 7–160 字符，信息赤字。
- **R1**：每个阶段只是一次 `messages=[system,user]` 的单轮补全，147 处兜底/强制覆盖补丁是同一缺陷的投影。

M1 改造已落地「research 最小 loop」：删掉 `prepend_verdict_banner` / `verdict_realized` 两个正则强制改写补丁，改为 R2 断言级自查（`runners_doc._run_assertion_self_check`，只核对不改写），档位判据交由模型依据事实断言表自行判定。

本次验证回答一个具体问题：

> **弱模型（14B 档）在只喂「代码事实断言表 + 需求描述」的前提下，能否把档位判对——判对到足以删掉 `realized_verdict`（系统预判档位的纯函数）？**

## 2. 方法

### 2.1 运行时

```
ollama(11434) → LiteLLM 代理(4000) → qwen3:14b（temperature=0）
```

- 模型：本机 ollama `qwen3:14b`（8.6G，已下载），providers.yaml `ollama` 供应商 `default_model=qwen3:14b`。
- 链路：自研 doc 路径走 `provider_url` 存在 → `is_proxy_routed=True` → 经 LiteLLM 代理别名路由 `ollama/chat`。
- 冷加载耗时：8 样本串行约 3–4 分钟（本地 14B 的预期量级）。

### 2.2 评测集（固化资产）

| 文件 | 职责 |
|------|------|
| `tests/research_assertion_benchmark.py` | 8 条样本 + `build_ground_truth`（ground truth 推导） |
| `scripts/benchmark_assertion_loop.py` | 打分脚本（`--offline` 验证逻辑 / `--live` 真模型） |
| `tests/test_research_assertion_benchmark.py` | ground truth 守卫测试（5 条） |

ground truth 四态（对齐 sdlc.yaml research 四选一 + 无命中边界）：

- **已实现**：`_core_roles_present(roles)` 且无方向冲突
- **不可实现**：`_direction_conflict(text, roles)`（出站意图 + 入站链路）
- **可实现**：命中但缺主体 / 同名异业务
- **无命中**：`any_hit=False`（自查返回空）

标签由 `research_service` 的 `_core_roles_present` / `_direction_conflict` 纯函数推导（单一判据源），仅「同名异业务」（S7）因纯函数盲区需人工 override。

## 3. 结果

### 3.1 真实模型判对率：5/7 = 71.4%

| 样本 | 场景 | 期望 | 判出 | 结果 |
|------|------|------|------|------|
| S1 | 已实现（三角齐备） | 已实现 | 已实现 | ✅ |
| S2 | 可实现（缺编排服务） | 可实现 | 可实现 | ✅ |
| S3 | 方向冲突（出站履约 vs 入站拉取） | 不可实现 | 可实现 | ❌ |
| S4 | 可实现（标题级短需求） | 可实现 | 可实现 | ✅ |
| S5 | 已实现（同义改写） | 已实现 | 已实现 | ✅ |
| S6 | 方向冲突（同步至外部） | 不可实现 | 已实现 | ❌ |
| S7 | 可实现（同名异业务） | 可实现 | 可实现 | ✅ |
| S8 | 无命中 | 无命中 | 空返回 | ✅ |

### 3.2 两个判错样本的根因

- **S3**：模型识别对了方向（"缺乏出站推送能力，需新增推送接口"），但把档位归成「可实现」而非「不可实现」——**档位粒度理解偏差**（"方向相反但可新增"算可实现还是不可实现的边界）。
- **S6**：模型**完全判反**——把"同步至外部渠道"（出站）误判「已实现」，被入站链路的三角角色迷惑，**没有识别出"同步至"这个出站意图词**。

### 3.3 关键发现：`realized_verdict` 的结构性盲区

S7（同名异业务）暴露出 `_core_roles_present` 纯函数**只看角色字符串、不看业务对象**（订单 vs 库存），会把"同名异业务"误锁成"已实现"。这正是 sdlc「业务语义等价性门禁（动作/对象/目的三者一致）」要防、却只能靠模型语义理解判断的事。

**这既是支持删 verdict 的论据（系统预判有盲区），又是反对一刀切删的论据（方向冲突上模型也不可靠）。**

## 4. 架构结论

### 4.1 `_direction_conflict` 确定性纯函数必须保留

弱模型在方向冲突（出站 vs 入站）上不可靠（S3 归错档、S6 判反）。`_direction_conflict` 是唯一能稳定拦截「出站意图 + 入站链路」方向冲突的判据——这正是当初 `prepend_verdict_banner` 锁错的同一类事故。删掉它，S6 类错误会重新出现。

### 4.2 `_core_roles_present` 的「已实现锁定」可逐步交给模型自查

弱模型在语义等价判断（已实现 / 可实现 / 同名异业务）上 5/5 全对，且能识别 `_core_roles_present` 判不出的"同名异业务"。这部分可以由 R2 自查承接。

### 4.3 删 verdict 的实证门槛未达

判对率 71.4% < 80%，方向冲突两个样本全错。**但结论不是"保留 `realized_verdict`"，而是"验证了一个已不存在的问题"**——事后核查发现：M1 改造删掉 `prepend_verdict_banner` 时，`realized_verdict` 就已被摘出生产路径，只剩死方法与测试桩（`realized_implementation` 用的是 `_direction_conflict` / `_core_roles_present`，不调它）。

### 4.4 最终决策（2026-11-22）：删除 `realized_verdict` 死代码

既然判对率验证的是"模型能否替代系统预判"，而系统预判早就不参与生产决策，这个验证就不构成"保留"的理由。反倒是验证暴露的两点——弱模型方向冲突不可靠、`_core_roles_present` 有同名异业务盲区——说明"系统预判档位"这个抽象本身既多余又有害。故整体删除：

- 删 `ResearchService.realized_verdict` + `StageResearchMixin._realized_verdict` 转发；
- 清理 6 处测试死桩 + 3 个纯 verdict 测试 + 2 处混合测试的 verdict 断言；
- 冻结方法集 `THIN_FORWARDERS` 同步移除 `_realized_verdict`；
- 保留 `_direction_conflict` / `_core_roles_present`——它们仍被 `realized_implementation` 的提示词注入使用，不是死代码。

验证报告本身保留为弱模型档位判定能力的历史基线与回归资产。

## 5. 复现方式

```bash
# 打分逻辑自检（桩 LLM，CI 可跑）
./.venv/bin/python scripts/benchmark_assertion_loop.py --offline

# 真实模型评测（需 ollama + LiteLLM 代理在跑）
set -a && . ./.env && set +a
./.venv/bin/python scripts/benchmark_assertion_loop.py --live

# ground truth 守卫
./.venv/bin/python -m pytest tests/test_research_assertion_benchmark.py -q --basetemp=/tmp/forge-pytest
```

## 6. 待办与边界

- [ ] 样本量太小（8 条），判错率需要 ≥20 条才能稳定估计；尤其要补更多「方向冲突」的意图词变体（推给 / 下发 / 同步到 / 履约 / 配送单）。
- [ ] 单次 temperature=0 不代表稳定，需同一样本多次采样看方差。
- [ ] 未测 `deepseek-r1:14b`（推理模型，本机已有 8.4G），其对方向冲突的意图词识别可能更强，值得对比。
- [x] `realized_verdict` 消费方核查（2026-11-22）：确认无生产调用者，`realized_implementation` 只用 `_direction_conflict` / `_core_roles_present`；已连同死桩整体删除，全量测试无回归（1505 passed，2 个既有 providers.yaml 明文密钥失败与本次无关）。
