# 失败注入与修订格式规格（Failure Injection, Divergence Record & Routine Revision Spec）

> 状态：草案 v0.1（**已全部实现**：`routines/errors.py`（10 失败码）、`divergence.py`（完整记录/脱敏/回填/保留清理）、`inject.py`（10 注入点/确定性 profile/默认关闭）、`regression.py`（fixture/golden/live、覆盖率、verify、`--update-golden` 约束）、`revision.py`（提案/白名单/风险/门禁/apply/rollback/隔离恢复）；`runner.py` 已接入完整 divergence 与注入；`routine test/verify/proposal/rollback/divergence` CLI 已落地；验收 S1–S16 见 `tests/test_routine_failure_injection.py` / `test_routine_regression.py` / `test_routine_revision.py` / `test_routine_cli.py`）  
> 适用范围：MiniSkydive × RPA 流程层的失败记录、离线修订、版本升版、回归用例与失败注入测试  
> 关联文档：`docs/routine-replay-state-machine.zh-CN.md`（回放状态机与抢占矩阵）、`docs/routine-experience-memory.zh-CN.md`（经验记忆：记录 / 检索 / 注入 / CLI）  
> 术语约定：`DivergenceRecord` = 分叉点记录；`RevisionProposal` = 修订提案；`RegressionCase` = 回归用例；`FailureInjectionRule` = 失败注入规则

---

## 1. 范围与非目标

**本规格定义**

1. 失败分类法（taxonomy）与统一失败码；
2. 分叉点记录 `DivergenceRecord` 的 JSON 格式、落盘位置、写入时机、脱敏与保留策略；
3. 失败注入框架（`FailureInjectionRule`、注入点、支持的故障类型），用于离线测试与演练；
4. 修订提案 `RevisionProposal`、风险分级、审核流程、版本号与升版 / 回滚 / 隔离（quarantine）规则；
5. 回归用例 `RegressionCase`（fixture / golden_trace / live 三类）、运行器、结果格式与门禁（`routine verify`）；
6. 与回放状态机、`seed_context`、`events.jsonl` 的衔接；
7. 代码改动清单与验收测试用例。

**非目标（v1 明确不做）**

- **运行期自动改写脚本**：自动流程最多生成 `draft` 提案，**不能**把改动直接写入 `verified` 版本；必须经人审与门禁；
- LLM 在回放循环内“顺手修脚本”：修订只发生在离线阶段；
- 跨机共享 / 分布式版本库：v1 为单机文件版本库；
- 生产环境随机混沌注入：失败注入仅允许在测试 / 演练配置下启用（默认关闭）。

---

## 2. 现状基线与衔接

| 事实 | 位置 / 说明 |
| :--- | :--- |
| 失败在现有代码中的形态：`executor.execute` 返回 `ActionResult{ok:false,error}`，`history.log_actions` 把 raw/结果/耗时写 `events.jsonl`；反思模型给 `task_completed/should_continue/next_action_plan` | `actions/executor.py:239`、`context/history_store.py:368` |
| 成功轨迹语料：149 段任务、28 条 `task_completed=true`，其中仅 14 条含动作动词、8 条含 GUI 输入（`click/drag/type`），且混有 ASR 噪声“成功段” | `runs/desktop/events.jsonl` 统计 |
| 回放事件（来自状态机规格）：`routine.assert_failed`、`routine.budget_exceeded`、`routine.escalated`、`routine.cancelled`、`routine.completed`、`routine.failed` | `docs/routine-replay-state-machine.zh-CN.md` §11 |
| `seed_context` 已约定注入：原目标、已完成步骤、分叉点、变量、`frame_seq`、`fallback_index` | 同上 §10.2 |
| 现有 `-` 分叉点无结构化记录（只有自然语言 history），无法自动对比、无法生成回归用例 | 本规格要补的空白 |
| 现有测试框架：`pytest >= 8.0`（`pyproject.toml`），测试目录 `tests/` | 新用例可直接纳入 |

**衔接关系**

```
RoutineRunner 失败
   │
   ├─▶ 写 DivergenceRecord（本规格 §5）──▶ 追加 events.jsonl: routine.divergence
   │
   └─▶ 构建 seed_context（含 divergence_id）──▶ _run_goal 兜底
                                                    │
                              兜底结束 ──▶ 回填 DivergenceRecord.resolution
                                         ──▶ events.jsonl: routine.divergence_resolved
                                                    │
                          离线：DivergenceRecord ──▶ RevisionProposal（§7）
                                         ──▶ 人审 + lint + 回归门禁（§8）
                                         ──▶ 新版本 verified / 回滚 / 隔离
```

---

## 3. 术语

| 术语 | 含义 |
| :--- | :--- |
| 失败（Failure） | 回放步骤未满足预期：定位失败、断言失败/超时、动作报错、预算超限、策略拒绝等（不含用户主动取消） |
| 分叉点（Divergence） | 回放预期路径与实际现场第一次不一致的位置，用 `DivergenceRecord` 结构化记录 |
| 兜底恢复（Recovery） | `on_failure: escalate` 后 LLM 续跑成功完成任务；`resolution.recovered=true` |
| 修订提案（RevisionProposal） | 基于一个或多个分叉点/回归失败/人工反馈生成的脚本改动方案（含 diff、理由、风险、证据） |
| 基线版本（base_version） | 提案所基于的已归档版本号；提案只能在其上生成 `base+1` |
| 版本指纹（script_sha256） | 对脚本做规范化（解析 YAML → 去注释 → 键排序 → 紧凑 JSON）后的 SHA-256，用于防并发覆盖与检测手工漂移 |
| 回归用例（RegressionCase） | 可重复执行的回放场景：给定初始帧 / 每步帧 / OCR 夹具 / 注入规则，断言事件序列与终态 |
| 失败注入（Failure Injection） | 在测试 / 演练中按规则主动制造定位未命中、断言为假、动作报错、预算超限等故障，验证兜底与修订链路 |
| 隔离（Quarantine） | 版本连续失败或回归失败后自动撤下路由命中资格，需人工复核才能恢复 |

---

## 4. 失败分类法（Failure Taxonomy）

统一失败码（`failure.code`），写入 `DivergenceRecord.failure.code` 与 `routine.assert_failed` / `routine.failed` 事件：

| 失败码 | 含义 | 典型触发 | 可重试 | 是否写 Divergence | 期望 `on_failure` 行为 |
| :--- | :--- | :--- | :---: | :---: | :--- |
| `LOCATE_MISS` | 定位漏斗所有层均未命中目标 | UI 改版、窗口移出屏幕、文本被遮挡 | 是（新帧） | ✔ | escalate / abort |
| `ASSERT_TIMEOUT` | `wait_for` 在 `timeout_ms` 内条件未成立 | 页面加载慢、网络卡、弹窗遮挡 | 是 | ✔ | escalate / abort |
| `ASSERT_MISMATCH` | 本地断言结果与期望不符（文本相似度不足、窗口/应用不符） | 改版换文案、切错窗口 | 否 | ✔ | escalate / abort |
| `ACTION_ERROR` | `executor.execute` 返回 `ok=false` 或抛异常 | 权限缺失、目标已消失、应用崩溃 | 视错误码 | ✔ | escalate / abort |
| `POSTCOND_MISSING` | 动作 `ok=true` 但前后帧变化未达阈值 / 后续断言失败 | 点击被遮挡、无响应 | 是 | ✔ | escalate / abort |
| `BUDGET_EXCEEDED` | 步数、墙钟、`loop.max_iterations`、`call` 深度超限 | 死循环、脚本范围失控 | 否 | ✔ | 按 `on_failure`（默认 escalate 或 abort） |
| `POLICY_BLOCKED` | 策略拒绝：未 `verified` 自动命中、破坏性步骤未确认、凭据/剪贴板规则、权限拒绝 | 安全门禁 | 否 | ✔ | abort（不调 LLM） |
| `ENV_CHANGED` | 环境类失败：目标应用不在前台、显示器/缩放变化、窗口 bounds 越界 | 多显示器、分辨率切换 | 是（重定位） | ✔ | 先尝试单次重定位；仍失败则 escalate |
| `LLM_FALLBACK_FAILED` | 兜底后 LLM 仍未完成任务 / 兜底失败 | 模型不可用、现场无解 | 否 | 更新已存在记录（不新建） | abort |
| `CANCELLED` | Esc / stop / supersede / aclose 导致的主动取消 | 用户操作 | — | ✘（不算失败，不写记录） | 不兜底 |

**填写约束**

- 每个失败只能有一个主失败码；附加信息（如多层 miss）放 `failure.locator.tier_results`，不新增失败码；
- `POLICY_BLOCKED` 不允许配置 `escalate`（不得把策略拒绝交回模型绕过）；
- 失败码由 `routines/errors.py` 的枚举定义，`types.py` 事件字段使用同一枚举字符串。

---

## 5. 分叉点记录格式 `DivergenceRecord`

### 5.1 存储位置与命名

| 项 | 规则 |
| :--- | :--- |
| 文件路径 | `runs/<session_id>/divergences/<divergence_id>.json`（如 `runs/desktop/divergences/div_20261222T141530_a1b2c3.json`） |
| 命名 | `div_<UTC/LOCAL 时间戳 YYYYMMDDTHHMMSS>_<6 位随机 hex>`，全局唯一 |
| 索引事件 | 同步追加 `events.jsonl`：`{"kind":"routine.divergence","divergence_id":"...","code":"ASSERT_TIMEOUT","step":2,"step_kind":"wait_for","routine_id":"...","routine_version":2}`（事件只存索引字段；完整记录在 JSON 文件） |
| 写入方式 | 先写临时文件再 `os.replace` 原子落盘；**必须先于** `seed_context` 构造与 `routine.escalated` 事件 |
| 保留 | 默认保留最近 500 条或 90 天（`[routines.revision] divergence_retention`）；被回归用例引用的记录保留到用例删除 |
| 不复制大文件 | 截图仅存相对路径引用（`frames/seq_0342_...jpg`），不内嵌 base64 |

### 5.2 完整示例（真实形态，`routine.divergence/v1`）

```json
{
  "schema": "routine.divergence/v1",
  "divergence_id": "div_20261222T141530_a1b2c3",
  "ts": 1797910530.123,
  "ts_str": "2026-12-22 14:15:30.123",
  "run_id": "run_20261222T140912_c4d5e6",
  "session_id": "desktop",
  "routine": {
    "id": "bilibili-search-play",
    "version": 2,
    "status": "verified",
    "script_sha256": "9f2c1e7b...d41a"
  },
  "goal": "打开 B 站搜索咖啡，播放第 2 个视频",
  "params": { "keyword": "咖啡", "n": 2 },
  "failure": {
    "code": "ASSERT_TIMEOUT",
    "step": 2,
    "step_kind": "wait_for",
    "attempt": 1,
    "message": "text_appears \"搜索\" not found within 8000 ms",
    "expectation": {
      "kind": "text_appears",
      "text": "搜索",
      "where": { "app": "Google Chrome", "region": null },
      "timeout_ms": 8000
    },
    "locator": {
      "order": ["roi", "window", "screen"],
      "tiers_tried": [1, 2, 3],
      "tier_results": [
        { "tier": 1, "result": "miss", "elapsed_ms": 96,  "roi": [0.58, 0.06, 1.0, 0.20], "hits": 0 },
        { "tier": 2, "result": "miss", "elapsed_ms": 184, "window": "Google Chrome", "hits": 0 },
        { "tier": 3, "result": "miss", "elapsed_ms": 312, "hits": 0 }
      ]
    },
    "observed": {
      "frontmost_app": "Google Chrome",
      "window_title": "哔哩哔哩 (゜-゜)つロ 干杯~",
      "ocr_hits": [],
      "screen_diff_ratio": 0.004,
      "cursor_display": 1
    },
    "budget": { "steps_used": 1, "wall_ms": 8120 }
  },
  "completed_steps": [
    { "step": 1, "kind": "action", "raw": "open_url \"https://www.bilibili.com\"", "ok": true, "elapsed_ms": 140 }
  ],
  "vars": { "keyword": "咖啡", "n": 2 },
  "environment": {
    "platform": "macos",
    "display_id": 1,
    "display_bounds": [0, 0, 1728, 1117],
    "frame_seq": 342,
    "frame_size": [1280, 827],
    "frame_scale": 0.7407,
    "dpi": 2.0,
    "window_bounds": [0, 24, 1280, 780],
    "cursor_display": 1
  },
  "artifacts": {
    "frame_before": "frames/seq_0341_after_step_1_20261222_141522_004.jpg",
    "frame_at_failure": "frames/seq_0342_pre_reflect_2_20261222_141530_118.jpg",
    "reference_patch": "routines/assets/bilibili-search/step2_search.png",
    "history_ref": "runs/desktop/history.txt#L812",
    "events_ref": "runs/desktop/events.jsonl#idx=1104"
  },
  "seed_context_ref": "seed_20261222T141530_a1b2c3",
  "resolution": {
    "path": "escalated",
    "llm_fallback_index": 1,
    "llm_outcome": null,
    "recovered": null,
    "resolved_ts": null,
    "after_actions": [],
    "recovery_evidence": null
  },
  "redaction": { "applied": true, "fields": ["params.secret", "vars.token"] },
  "provenance": {
    "source_trace": "runs/desktop/events.jsonl",
    "compiled_from": ["2026-12-21 21:20:45..21:20:47"],
    "recorded_by": "RoutineRunner v0.1"
  }
}
```

### 5.3 字段规格表

| 字段 | 类型 | 必填 | 说明 |
| :--- | :--- | :---: | :--- |
| `schema` | string | ✔ | 固定 `routine.divergence/v1` |
| `divergence_id` / `ts` / `ts_str` | string / number / string | ✔ | 唯一 ID 与时间 |
| `run_id` / `session_id` | string | ✔ | 关联回放任务与会话 |
| `routine.id` / `.version` / `.status` / `.script_sha256` | string / int / enum / string | ✔ | 触发失败时的脚本版本与指纹 |
| `goal` | string | ✔ | 用户原目标（去除敏感内容） |
| `params` | object | ✔ | 触发匹配提取的参数（`secret: true` 的字段整体替换为 `"***"`） |
| `failure.code` / `.step` / `.step_kind` / `.message` | enum / int / enum / string | ✔ | 失败码（§4）、步骤序号（从 1 起）、步骤类型、可读信息 |
| `failure.expectation` | object | ✔ | 期望：谓词 / 动作 / 文本 / 超时 |
| `failure.locator.tiers_tried` / `.tier_results[]` | int[] / object[] | 定位类必填 | 每层 `tier`(0–3)/`result`(hit/miss/skipped)/`elapsed_ms`/`hits`/区域 |
| `failure.observed` | object | ✔ | 现场观测：前台应用、窗口标题、OCR 命中、帧差 |
| `failure.budget` | object | ✔ | 已用步数与墙钟 |
| `completed_steps[]` | object[] | ✔ | 已完成步骤：`step / kind / raw / ok / elapsed_ms`（secret 步骤 `raw` 用 `***` 替换） |
| `vars` | object | ✔ | 运行时变量（脱敏） |
| `environment` | object | ✔ | 平台、显示器 `display_id/bounds`、帧尺寸与缩放、DPI、窗口 bounds、光标所在显示器 |
| `artifacts` | object | ✔ | 仅相对路径引用：失败前帧、失败时帧、参考图 patch、history 行号、events 索引 |
| `resolution` | object | ✔ | 初始 `path` 为 `escalated`（等待回填）或 `failed`；兜底结束后回填 `llm_outcome / recovered / resolved_ts / after_actions / recovery_evidence` |
| `redaction` | object | ✔ | 脱敏标记与字段列表（用于审计） |
| `provenance` | object | ✔ | 来源轨迹、编译区间、记录者 |

### 5.4 写入时机与回填

| 时机 | 写入者 | 内容 |
| :--- | :--- | :--- |
| `routine.assert_failed` / `routine.budget_exceeded` 之后、`routine.escalated` 之前（仅 `on_failure=escalate` 或 `abort` 的失败；`cancelled` 不写） | `RoutineRunner` → `routines/divergence.py` | 完整记录，`resolution.path = "escalated" | "failed"`；追加 `routine.divergence` 事件；`seed_context.divergence_id = divergence_id` |
| LLM 兜底结束（完成 / 失败 / 取消） | `_run_goal` 结束后由 RoutineRunner 的收尾回调 | 回填 `resolution`（`llm_outcome`、`recovered`、`resolved_ts`、`after_actions`—脱敏、`recovery_evidence`）；追加 `routine.divergence_resolved` 事件 |
| 策略拒绝（`POLICY_BLOCKED`） | `RoutineRunner` | 写记录（`resolution.path="aborted"`），不调 LLM |

**约束**

- `DivergenceRecord` 是**只追加 + 终态回填**：除 `resolution` 外字段写入后不可改；
- 回填采用「读 → 改 `resolution` → 临时文件 → `os.replace`」，写入前校验 `divergence_id` 一致；
- `seed_context` 中的 `divergence_id` 与 `failure` 摘要必须与记录一致（创建后渲染）；
- 失败的 `after_actions` 来自兜底期间 LLM 的 `fast_action` 结果（`events.jsonl` 中同一 run 的事件），只作证据，不作自动应用。

---

## 6. 失败注入框架

### 6.1 启用条件（默认关闭，防误用）

```toml
[routines.test]
allow_failure_injection = false   # 默认关闭；仅测试/演练环境设为 true
injection_file = ""               # 可选：默认规则文件路径；CLI --inject 可覆盖
default_timeout_ms = 2000
live_tests = false
```

- 仅当 `[routines.test] allow_failure_injection = true` **且** 通过 CLI `routine test/run --inject <file>`（或回归用例的 `inject:` 字段）显式提供规则时才生效；否则规则文件被忽略并打印告警；
- 每次注入都追加 `routine.injection_applied {rule_id, at, step, behavior}` 事件，便于断言与审计；
- 注入不改变脚本本身与产品代码路径：通过可替换的接口/Hook 注入（见 6.2）。

### 6.2 注入点与 Hook 接口

| 注入点 `at` | 作用对象 | 行为枚举 | 说明 |
| :--- | :--- | :--- | :--- |
| `clock` | 预算/超时时钟 | `freeze` / `advance(ms)` | 模拟墙钟超限、超时判定 |
| `locator` | `Locator.locate()` | `tier_miss`（指定 tier 或 `all`）、`delay(ms)`、`wrong_bbox(offset)`、`no_text` | 模拟 ROI/整窗/全屏未命中或偏移 |
| `ocr` | `FrameOCR` | `empty` / `wrong_text` / `slow(ms)` | 模拟 OCR 返回空或识别错 |
| `assert` | 断言判定 | `force_false` / `force_true` / `timeout` | 模拟断言失败/误判 |
| `executor` | `executor.execute()` | `error(code, msg)`、`ok_false`、`no_effect`、`hang(ms)` | 模拟动作报错或执行了但界面无变化 |
| `extract` | `extract` 步骤 | `empty` / `bad_pattern` | 模拟抓取失败 |
| `env` | 环境快照 | `frontmost(app)`、`window_moved(dx,dy)`、`scale(f)`、`frame_frozen(n)` | 模拟窗口被挪、切前台、分辨率变化、画面冻结 |
| `secret` | 脱敏检查 | `canary("CANARY-7f3a")` | 把金丝雀值放入参数，断言它绝不出现在日志/事件/记录中 |
| `fallback` | `_run_goal` 兜底 | `fail_immediately`、`complete_after(k)` | 模拟兜底失败或兜底成功（用于回填 `resolution` 测试） |
| `budget` | 预算检查 | `force_exceeded(kind)` | 模拟步数/循环/墙钟超限 |

### 6.3 规则格式 `FailureInjectionRule`

```yaml
schema: routine.injection/v1
rules:
  - id: inj-roi-miss-step2
    match:
      routine_id: bilibili-search-play
      version: ">=2"
      step: 2                 # 步骤序号；或 kind: wait_for + 文本匹配
      kind: wait_for
      text: "搜索"
      attempt: 1              # 第几次尝试才触发（默认 1）
    inject:
      at: locator
      behavior: tier_miss
      tier: 1                 # 1 | 2 | 3 | 0 | all
      elapsed_ms: 96          # 可选：伪造耗时
    times: 1                  # 最多触发次数；0 = 不限
  - id: inj-fallback-fail
    match: { routine_id: bilibili-search-play, step: 2 }
    inject: { at: fallback, behavior: fail_immediately }
    times: 1
```

**随机故障配置（演练用，需固定种子）**

```yaml
schema: routine.injection/v1
profile:
  seed: 20261222
  p_locator_miss_tier1: 0.35
  p_locator_miss_tier2: 0.10
  p_assert_timeout: 0.05
  p_action_error: 0.02
  p_delay_ms: { min: 10, max: 200 }
```

种子与生成的每条规则写入 run 日志，保证可复现。

### 6.4 注入 → 期望行为对照（必须由回归用例覆盖）

| 注入 | 期望状态迁移 | 期望事件 / 记录 |
| :--- | :--- | :--- |
| `locator.tier_miss tier=1`（之后 tier2 命中） | 继续 `STEPPING`，不失败 | `routine.step` 的 `target_tier=2`；无 `DivergenceRecord` |
| `locator.tier_miss tier=all` | `STEPPING → ESCALATING`（或 `FAILED`） | `routine.assert_failed{code:LOCATE_MISS or ASSERT_TIMEOUT}` → `routine.divergence` → `routine.escalated` |
| `assert.force_false` | 同上 | `ASSERT_MISMATCH` / `ASSERT_TIMEOUT` |
| `executor.error` / `ok_false` | 同上（按 `on_failure`） | `ACTION_ERROR` + `DivergenceRecord` |
| `executor.no_effect` + `POSTCOND_MISSING` | 同上 | `POSTCOND_MISSING` |
| `budget.force_exceeded` | `STEPPING → ESCALATING/FAILED` | `routine.budget_exceeded` + `BUDGET_EXCEEDED` |
| `fallback.fail_immediately` | `ESCALATING → HANDED_OFF → LLM 失败` | `DivergenceRecord.resolution.llm_outcome="failed"`、`recovered=false`；不二次兜底 |
| `fallback.complete_after(1)` | `HANDED_OFF → LLM 完成` | `resolution.recovered=true`、`llm_outcome="completed"`、`after_actions` 已填 |
| `secret.canary` | 执行继续，记录完成 | 金丝雀值不出现在 `events.jsonl`、`history.txt`、memory、`DivergenceRecord`、`seed_context`、`RevisionProposal` |
| 注入规则存在但 `allow_failure_injection=false` | 忽略注入，正常回放 | 告警日志 `routine.injection_ignored`；无 `routine.injection_applied` |

---

## 7. 修订流程与版本升版

### 7.1 触发来源与提案生成

| 来源 `source` | 触发 | 谁生成提案 | 默认风险 |
| :--- | :--- | :--- | :--- |
| `divergence` | `DivergenceRecord.resolution.recovered=true`（LLM 兜底跑通） | 离线脚本/离线 LLM：对比兜底动作与原脚本，产出最小 diff | low / medium |
| `regression` | `routine test` 回归失败（fixture/golden 不通过） | 人手工或离线工具生成 | low / medium |
| `manual` | 用户/开发者直接编辑或提出修订 | 人 | 按 diff 计算 |
| `feedback` | 运行失败但未兜底（`resolution.path="failed"`） | 人 / 离线工具 | 按 diff 计算 |
| `experience` | 经验卡片标记 `promoted_to_routine`（同目标连续成功 ≥2 且步骤一致度 ≥0.7） | 规则 / 离线工具从经验卡片转 draft | low |

**自动生成原则（离线，可使用一次 LLM，但不写 `verified`）**

- 输入：`DivergenceRecord` + 兜底轨迹（`events.jsonl` 中该 run 的 LLM 动作）+ 当前脚本 + 参考证据帧；
- 输出：`RevisionProposal`（§7.2），**只包含白名单操作**（§7.3）；
- 生成后写 `routines/<id>.proposals/<proposal_id>.yaml`（状态 `open`），不触碰当前脚本；同一 `divergence_id` 已有 open 提案时去重合并 `divergence_refs`。

### 7.2 修订提案格式 `RevisionProposal`

```yaml
schema: routine.revision/v1
proposal_id: rev_bilibili-search-play_0003
routine_id: bilibili-search-play
base_version: 2
base_sha256: 9f2c1e7b...d41a
target_version: 3
created_at: "2026-12-22 14:30:05"
source: divergence
divergence_refs: [div_20261222T141530_a1b2c3]
status: open                    # open | approved | rejected | applied | superseded
summary: "改版后「搜索」输入框移入顶部栏：补充等待条件、更新锚点与超时"
changes:
  - path: steps[1].wait_for
    op: replace
    before:
      kind: text_appears
      text: "搜索"
      where: { app: "Google Chrome" }
      timeout_ms: 8000
    after:
      kind: text_appears
      text: "搜索"
      where: { app: "Google Chrome" }
      fallback_anchors:
        - { kind: anchor_text, text: "搜索", rel: [0.35, 0.06], patch: assets/bilibili-search/step2_search_v3.png }
      timeout_ms: 12000
    reason: "旧锚点 rel=[0.64,0.12] 落在旧版导航区；兜底轨迹点击 rel=[0.35,0.06] 命中"
  - path: steps[1].timeout_ms
    op: replace
    before: 8000
    after: 12000
    reason: "改版后首屏渲染变慢，8s 不足"
risk: low                       # low | medium | high
requires_human_approval: true
proposed_by: offline_llm        # offline_llm | human | rule
evidence:
  divergence_ids: [div_20261222T141530_a1b2c3]
  recovery_actions:
    - 'click 478 92'
    - 'type "咖啡"'
    - 'press enter'
  frames:
    failure: "runs/desktop/divergences/../frames/seq_0342_....jpg"
    recovered: "frames/seq_0350_....jpg"
gates:                          # 由 routine verify 填充
  lint: null                    # pass | fail | null
  dry_run: null
  regression: null
  live_trial: null
decision:
  actor: null                   # 审核人 / API 身份
  ts: null
  note: null
```

### 7.3 允许的改动与风险分级

| 操作 | 示例路径 | 风险 | 是否可自动生成提案 | 升版要求 |
| :--- | :--- | :---: | :---: | :--- |
| 更新锚点 / 参考图 / ROI 参数 | `steps[i].target.rel`、`.patch`、`.roi_pad`、`.fallback_anchors` | low | ✔ | version + 1，回归通过即可 |
| 调整超时与等待条件 | `steps[i].timeout_ms`、`wait_for.timeout_ms`、`every_ms` | low | ✔ | version + 1 |
| 新增 `wait_for` / `expect_text` 断言 | 在步骤前后 `op: add` | low | ✔ | version + 1 |
| 参数默认值 / 类型转换 | `params.*.default` | medium | ✔ | version + 1，需人审 |
| 调整 `nth` / 枚举映射 / 触发词补充 | `triggers[]`、`steps[i].target.nth` | medium | 仅补充不扩大歧义 | version + 1，需人审；lint 检查重叠 |
| 修改 / 删除 / 新增动作步骤（含破坏性步骤） | `steps[]` | high | ✘（仅人） | version + 1，需显式人审 + 全部回归 + live trial |
| 修改 `on_failure`、兜底次数、`allow_destructive_auto` | `on_failure.*` | high | ✘ | 需显式人审，且不允许削弱安全策略（如关闭断言、关闭 fallback 上限校验） |
| 修改 `secret` 相关槽位或输入路径 | `secret: true`、`secret_ref` | high | ✘ | 需显式人审，lint + 金丝雀回归 |
| 仅注释 / 空行 / 排版改动 | — | none | ✘ | 不升版；规范化 `script_sha256` 不变 |

**禁止提案规则（lint 直接拒绝）**

- 删除所有断言使流程“裸奔”；
- 把 `on_failure.escalate` 改为无上限 / 把 `max_llm_fallbacks` 调大超过 1；
- 把 trigger 放宽到 1–2 字的通用词或与其它 routine 重叠；
- 引入明文凭据、把 secret 写成固定字符串；
- 修改 `loop.max_iterations` 超过 50 或 `call` 形成递归环。

### 7.4 版本号、归档与指纹

| 规则 | 说明 |
| :--- | :--- |
| 版本号 | 整数 `version`，从 1 开始单调递增；**任何行为性改动（low 及以上）必须 `version + 1`** |
| 当前文件 | `routines/<id>.yaml` 始终是当前激活版本（含 `version:` 字段）；写入必须原子替换 |
| 历史归档 | 每次应用修订时，旧版本归档到 `routines/.history/<id>/v<base>.yaml`；新版本在 `verified` 前也先归档草稿 `v<target>.draft.yaml` |
| 指纹 `script_sha256` | 规范化：`yaml.safe_load` → 移除注释 → 键排序 → 紧凑 JSON → SHA-256；只变注释/缩进时指纹不变，不改版本号 |
| 并发保护 | 应用提案时校验当前文件 `script_sha256 == proposal.base_sha256`；不一致则拒绝（`conflict`），要求基于最新版本重建提案 |
| 回滚 | `routine rollback <id> --to <v>`：把历史版本复制为新的 `version = current+1`（**不重用旧号**），写入审计日志，走同一套 lint + 回归门禁 |
| 状态机 | `draft → verified → quarantined → retired`；只有 `verified` 参与自动路由命中；`draft` 只能显式 `routine run <id> --version N --draft` |

**审计日志 `routines/<id>.revisions.jsonl`（只追加）**

```json
{"ts":"2026-12-22 14:41:02","actor":"human:ricky","op":"approve","proposal_id":"rev_bilibili-search-play_0003","base_version":2,"target_version":3,"base_sha256":"9f2c...","gate_results":{"lint":"pass","dry_run":"pass","regression":"pass","live_trial":"pass"}}
{"ts":"2026-12-22 14:41:03","actor":"cli","op":"apply","routine_id":"bilibili-search-play","from_version":2,"to_version":3,"proposal_id":"rev_bilibili-search-play_0003","script_sha256":"ab12..."}
{"ts":"2026-12-22 15:02:11","actor":"runtime","op":"quarantine","routine_id":"bilibili-search-play","version":3,"reason":"3 consecutive failures"}
```

### 7.5 升版门禁（必须全过才允许 `verified` 并激活）

| 顺序 | 门禁 | 命令/入口 | 通过标准 |
| :---: | :--- | :--- | :--- |
| 1 | schema + lint | `routine lint` | 无错误：schema 合法、trigger 卫生、凭据规则、预算上限、无递归 |
| 2 | dry-run | `routine run <id> --version <target> --dry-run` | 能解析出完整步骤计划、目标锚点与参数展开，无未定义变量 |
| 3 | 回归套件 | `routine test <id> --version <target>` | 该 routine 的**全部** fixture + golden 用例通过（含 §9.4 必备用例类型） |
| 4 | 人工审核 | `routine proposal approve <proposal_id>` | 审核人明确批准（high 风险必须 `--confirm-high-risk`） |
| 5 | 实机试跑（可选/高风险必做） | `routine run <id> --version <target> --trial` | 至少 1 次真实运行 `routine.completed`，无 fallback；截图与轨迹留档 |
| 6 | 激活 | 自动在 approve/apply 后 | 设 `status: verified`；`revisions.jsonl` 记录 `op: apply`；router 开始命中 |

任一门禁失败：提案保持 `open/rejected`，不改变当前激活版本；失败输出必须给「哪一项、期望什么、实际什么、怎么改」。

### 7.6 隔离（Quarantine）与恢复

| 规则 | 默认值（可配置） |
| :--- | :--- |
| 连续失败阈值 | 同一版本连续 `failure`（含 `escalated` 后 `LLM_FALLBACK_FAILED`）**3 次** → `quarantined` |
| 窗口兜底率 | 最近 10 次运行中 fallback ≥ 6 次（60%）→ 警告；≥ 8 次 → `quarantined` |
| 隔离效果 | Router 立即停止自动命中该 routine（显式 `routine run` 仍可带 `--draft`/`--force`）；`events.jsonl` 记 `routine.quarantined`；CLI/API 告警 |
| 恢复 | 必须提交修订提案并走完 §7.5 门禁；或人工 `routine proposal approve ... --reinstate`（仍要过 lint + 回归） |
| 历史版本降级 | 若存在上一 `verified` 版本且回归通过，可自动降级激活上一版本（`op: rollback_auto`），否则路由不命中 |

---

## 8. 回归用例格式 `RegressionCase`

### 8.1 目录与命名

```
routines/
  <id>.yaml
  .history/<id>/v<N>.yaml
  <id>.revisions.jsonl
  <id>.proposals/<proposal_id>.yaml
  tests/<id>/
    <case_id>.yaml
    fixtures/<case_id>/manifest.json + frames/*.jpg + ocr/*.json
```

### 8.2 用例示例（fixture 类，CI 主用）

```yaml
schema: routine.regression/v1
id: bilibili-search-play__roi-hit
routine_id: bilibili-search-play
applies_to: ">=2"                 # 版本约束：>=2 / 2..4 / =3
kind: fixture                     # fixture | golden_trace | live
tags: [happy, locator]

fixture:                          # kind=fixture 必填
  package: routines/tests/bilibili-search-play/fixtures/roi-hit/
  manifest: manifest.json         # 帧序列、OCR 结果、窗口/显示器快照、时钟刻度
  clock_ms: 1000

inject: []                        # 可选：FailureInjectionRule 列表（§6.3）

expect:
  final_status: completed         # completed | escalated | failed | cancelled
  llm_calls: 0
  steps_executed: 5
  actions:                        # 与产出 ActionCommand 的 raw 行逐一比对（忽略空白）
    - 'open_url "https://www.bilibili.com"'
    - 'click 812 120'
    - 'type "咖啡"'
    - 'press enter'
    - 'click 640 360'
  target_tiers: {2: 1, 4: 1}      # 步骤号 → 命中层级（验证三级漏斗）
  divergences: 0                  # 生成的 DivergenceRecord 数量
  events_must_include: [routine.started, routine.step, routine.completed]
  events_must_exclude: [routine.escalated, routine.assert_failed]
```

### 8.3 三类用例

| `kind` | 数据来源 | 执行环境 | 用途 | 是否可在 CI 跑 |
| :--- | :--- | :--- | :--- | :---: |
| `fixture` | 录制帧 + 手写/录制 OCR 夹具 + 假执行器 + 时钟 | 纯离线，不触屏不点鼠标 | 断言动作序列、定位层级、失败路径、脱敏 | ✔ |
| `golden_trace` | 用 `routine compile --from-trace` 从真实成功轨迹自动生成期望；帧与 OCR 夹具同 fixture | 纯离线 | 防止修订破坏已录制的成功路径；漂移回归 | ✔ |
| `live` | 无夹具，真实桌面运行 | 真机 GUI（需 `[routines.test] live_tests=true` 或 `--live`） | 发版前实机试跑、高风险变更验证 | ✘（手动/nightly） |

**fixture 约定**

- `manifest.json`：`initial_frame`、`frames[]`（每步执行后的新帧）、`focus`（前台应用/窗口 bounds/display）、`ocr`（每帧每区域的文本与 bbox，供 `FrameOCR` 返回）、`clipboard` 初值、`clock` 起始值；
- 假执行器（`FakeExecutor`）：不调用 OS，记录 `ActionCommand` 并推进到下一帧；遇到 `expect.actions` 不匹配时仍继续（由 runner 统一判定）；
- OCR 夹具：`ocr/<frame_seq>.json = [{text, bbox, confidence}]`；`FrameOCR` 在 fixture 模式下只读夹具，不加载真实 OCR 引擎；
- 所有夹具文件随用例目录版本化，不写入 `runs/`。

### 8.4 每个 routine 必须覆盖的用例类型（`routine verify` 检查覆盖率）

| 类型 | 最少数量 | 说明 |
| :--- | :---: | :--- |
| `happy` | 1 | 正常路径 `completed`、0 次 LLM、0 条 divergence |
| `locator_fallback` | 1（使用定位器时） | 注入第 1 层 miss → 第 2/3 层命中，不进入兜底 |
| `failure_fallback` | 1 | 注入所有层 miss 或断言失败 → `escalated` + `DivergenceRecord` + `seed_context` 注入，且 `resolution` 回填正确 |
| `failure_abort` | 1（`max_llm_fallbacks=0` 或 `on_failure=abort` 时） | 失败后不调用 LLM，直接 `failed` |
| `budget` | 1 | 步数 / `loop.max_iterations` / 墙钟超限 |
| `cancellation` | 1 | 注入点在 `wait_for` 长等待时触发 Esc → `cancelled`，不生成 divergence |
| `secret_redaction` | 1（使用 `secret` 时） | 金丝雀值不出现在事件、history、记录、提案、`seed_context` |
| `trigger_hygiene` | 1 | 过短 / 重叠 / 噪声 trigger 被 lint 拒绝或不被路由命中 |

缺失必需类型时 `routine verify` 返回失败并列出缺哪类、怎么补。

### 8.5 运行器与结果

**CLI**

```bash
skydive-agent routine test <id>                  # 跑该 routine 全部离线用例（fixture + golden）
skydive-agent routine test <id> --case <case_id>
skydive-agent routine test <id> --version 3 --json
skydive-agent routine test <id> --update-golden  # 仅更新 golden_trace 用例的 expect 段（见约束）
skydive-agent routine verify <id> --version 3    # lint + dry-run + test + 覆盖率检查，输出门禁表
skydive-agent routine proposal list|show|approve|reject <proposal_id>
skydive-agent routine rollback <id> --to <v>
```

**结果 JSON（`--json`）**

```json
{
  "schema": "routine.regression.result/v1",
  "routine_id": "bilibili-search-play",
  "version": 3,
  "started_at": "2026-12-22 15:10:00",
  "summary": { "total": 7, "passed": 6, "failed": 1, "errors": 0, "skipped": 0 },
  "cases": [
    {
      "case_id": "bilibili-search-play__page-redesign",
      "status": "pass",
      "duration_ms": 42,
      "final_status": "escalated",
      "llm_calls": 1,
      "divergences": 1,
      "expected": { "final_status": "escalated", "llm_calls": 1, "divergences": 1 },
      "diff": []
    },
    {
      "case_id": "bilibili-search-play__roi-hit",
      "status": "fail",
      "duration_ms": 38,
      "diff": [
        { "path": "actions[1]", "expected": "click 812 120", "actual": "click 830 124" }
      ]
    }
  ],
  "coverage": { "required_types_present": true, "missing": [] }
}
```

- 退出码：`0` 全部通过；`1` 有失败；`2` 配置/解析错误；`3` 覆盖率缺失；
- `--update-golden` 约束：仅允许在 `kind: golden_trace` 且实际运行 `final_status: completed` 时更新 `expect`，必须在变更说明里写明原因，且不得用于把失败改写成通过；`fixture` / `live` 的 expect 只能人工修改。

---

## 9. 配置项（新增）

```toml
[routines.revision]
require_human_approval = true       # 所有升版必须人审；high 风险额外 --confirm-high-risk
auto_propose_from_fallback = true   # 兜底跑通后离线生成提案（仅 open，不应用）
max_open_proposals_per_routine = 5
quarantine_consecutive_failures = 3
quarantine_fallback_rate = 0.8      # 最近 10 次 fallback 比例 ≥ 0.8 触发隔离
history_archive = true
divergence_retention_days = 90
divergence_retention_max = 500

[routines.test]
allow_failure_injection = false     # 仅测试/演练环境打开
injection_file = ""
default_timeout_ms = 2000
live_tests = false
require_coverage_for_verify = true
```

---

## 10. 事件清单（对状态机规格 §11 的扩展）

| 事件 | 关键字段 | 触发时机 |
| :--- | :--- | :--- |
| `routine.divergence` | `divergence_id, code, step, step_kind, routine_id, routine_version, path?` | `DivergenceRecord` 落盘后、`routine.escalated` 之前 |
| `routine.divergence_resolved` | `divergence_id, llm_outcome, recovered, fallback_index` | LLM 兜底结束回填 `resolution` 后 |
| `routine.injection_applied` | `rule_id, at, behavior, step, tier?` | 失败注入规则命中时（仅测试配置） |
| `routine.injection_ignored` | `rule_count, reason` | 存在注入规则但 `allow_failure_injection=false` |
| `routine.quarantined` | `routine_id, version, reason, consecutive_failures?` | 触发隔离时 |
| `routine.revision_applied` | `routine_id, from_version, to_version, proposal_id` | 运行时感知激活版本切换（写 history/日志即可，不参与控制流） |

> 修订审批、测试结果等离线操作写 `routines/<id>.revisions.jsonl`，不写入会话 `events.jsonl`。

---

## 11. 代码改动清单

| # | 位置 / 新模块 | 改动 |
| :--- | :--- | :--- |
| 1 | 新增 `routines/errors.py` | 失败码枚举 `FailureCode`（§4）与分类辅助函数 |
| 2 | 新增 `routines/divergence.py` | `DivergenceRecord` 数据类、校验、脱敏 `redact()`、原子写入/回填、保留清理、按 `divergence_id` 查询 |
| 3 | 新增 `routines/revision.py` | `RevisionProposal` 数据类、diff 白名单校验、风险分级、`apply()`（校验 `base_sha256`、归档、版本 +1、写 `revisions.jsonl`）、`rollback()`、隔离/恢复、门禁结果汇总 |
| 4 | 新增 `routines/inject.py` | `FailureInjectionRule` 解析、匹配器、可替换 Hook（`LocatorHook`、`ExecutorHook`、`ClockHook`、`AssertHook`、`EnvHook`、`FallbackHook`）与 `injection_applied` 事件 |
| 5 | 新增 `routines/regression.py` | `RegressionCase` schema、fixture 加载器、`FakeExecutor`/`FixtureOCR`/fixture 时钟、用例运行器、结果 JSON、覆盖率检查、golden 更新 |
| 6 | `routines/runner.py` | 失败时先调用 `divergence.record()` → 再构造含 `divergence_id` 的 `seed_context` → 发 `routine.escalated`；兜底完成后调用 `divergence.resolve()`；隔离触发检查（连续失败计数） |
| 7 | `routines/state.py` | `RunResult` 增加 `divergence_id`；`RoutineEscalation` 增加 `divergence_id` |
| 8 | `routines/store.py` | **已实现**：`RoutineStore` — 无 PyYAML 的 YAML 子集读写（`dump_yaml()` / `parse_yaml_text()`，注释/流式 `{}`/`[]`/引号/标量 + 三要素解析错误）、当前文件 `routines/<id>.yaml`（兼容读取/保留 compiler 的 `.json`）原子替换、版本归档 `.history/<id>/v<N>.yaml` 与草稿归档 `v<N>.draft.yaml`、`<id>.revisions.jsonl` 追加/读取（损坏行带行号报错）、`script_sha256()` 规范化（注释/缩进/键序不变；行为性改动必须 `version + 1`，纯注释改动不升版）、状态机 `draft/verified/quarantined/retired` 校验（`set_status()` 写审计 op `verify/quarantine/reinstate/retire/demote`；`quarantined → verified` 复检 lint）、`save()` 始终拒绝明文凭据 `SECRET_PLAINTEXT` 且 `verified` 要求 lint 无错误、`scan()/list_scripts()/lint_file()` 带路径/字段/修复建议的体检接口 |
| 9 | `agent/runtime.py` | `_run_goal` 结束时把 `llm_outcome` 返回给调用方（或回调），供 `divergence.resolve()` 回填；其余不改 |
| 10 | `types.py` | `EngineEvent.type` 追加 §10 的事件字面量 |
| 11 | `cli.py` | 子命令：`routine test|verify|proposal|rollback|divergence`（配 `--json`、`--inject`、`--version`、`--draft`、`--live`、`--confirm-high-risk`；错误提示带修复建议） |
| 12 | `api/server.py` / `mcp_server.py` | `GET /v1/routines/{id}/divergences`、`GET/POST /v1/routines/{id}/proposals`、`POST /v1/routines/{id}/rollback`；MCP 工具 `routine_list / routine_run / routine_proposals` |
| 13 | 新增 `routines/tests/<id>/...` | 示例用例与 fixtures（从现有轨迹 + 录制帧生成） |

---

## 12. 验收测试用例（针对本规格的测试工具链）

| # | 用例 | 期望 |
| :--- | :--- | :--- |
| S1 | 回放触发 `ASSERT_TIMEOUT` 且 `on_failure=escalate` | 落盘 `DivergenceRecord`（§5.3 必填字段齐全、`schema=routine.divergence/v1`、`resolution.path="escalated"`）；事件顺序 `routine.assert_failed → routine.divergence → routine.escalated`；`seed_context.divergence_id` 一致 |
| S2 | 回放被 Esc 取消 | 不产生 `DivergenceRecord`；无 `routine.divergence` 事件 |
| S3 | 参数含 `secret: true` 或 `secret.canary` 注入 | 金丝雀值不出现在 `DivergenceRecord`、`events.jsonl`、`history.txt`、memory、`seed_context`、`RevisionProposal`；`redaction.applied=true` 且字段列出 |
| S4 | 兜底成功（`fallback.complete_after(1)`） | `DivergenceRecord.resolution` 回填 `llm_outcome="completed"`、`recovered=true`、`after_actions`（脱敏）、`resolved_ts`；发出 `routine.divergence_resolved` |
| S5 | 兜底失败（`fallback.fail_immediately`） | `resolution.llm_outcome="failed"`、`recovered=false`；不二次兜底；不新建第二条 divergence |
| S6 | 注入 `locator.tier_miss tier=1`，tier2 命中 | 回放完成、无 `DivergenceRecord`；`routine.step.target_tier=2`；出现 `routine.injection_applied` |
| S7 | 注入规则存在但 `allow_failure_injection=false` | 注入被忽略并记录 `routine.injection_ignored`；回放按真实夹具结果执行 |
| S8 | 应用提案时当前脚本 `script_sha256 != proposal.base_sha256` | 拒绝应用，返回 `conflict`；当前版本不变 |
| S9 | 纯注释改动后比较 `script_sha256` | 指纹不变、版本号不升；行为改动（改 `timeout_ms`）则指纹变化并必须 `version + 1` |
| S10 | `high` 风险提案（改 `on_failure` / 新增动作）未带 `--confirm-high-risk` | `approve` 被拒绝并提示原因；带参数且门禁全过才 `applied` |
| S11 | 同一 routine 连续 3 次失败 | 第 3 次后自动 `quarantined` 并写 `routine.quarantined`；Router 不再自动命中；显式 `routine run` 仍可用并提示隔离状态 |
| S12 | `routine rollback --to 2`（当前 v3） | 生成 `version=4`（不重用旧号）、内容等于 v2、归档与审计日志完整、门禁全过后 `verified` |
| S13 | 回归运行器跑 fixture 用例（含注入 `tier_miss` 与 `fallback.fail_immediately`） | 输出 `routine.regression.result/v1` JSON，status/diff/coverage 正确；退出码：全过 0、失败 1、缺必需类型 3 |
| S14 | 缺少必需用例类型（如无 `cancellation`）时 `routine verify` | 返回失败并列出缺失类型与建议用例模板 |
| S15 | 失败注入规则匹配 `routine_id + version 范围 + step + attempt` | 仅在匹配的 run/步骤触发，`times` 用尽后不再触发；随机 profile 同 seed 两次运行结果一致 |
| S16 | `DivergenceRecord` 并发回填与保留清理 | 原子替换不产生半截 JSON；超过保留上限/天数的最旧记录被清理，被回归用例引用的保留 |

---

## 13. 对技术方案文档的修订索引（本次已同步，见下）

| 文档 / 章节 | 修订点 |
| :--- | :--- |
| `rpa-explained.html` §02 状态机摘要卡 | 允许规则补「先写 `DivergenceRecord`（分叉点）→ 再 `seed_context` 移交」；规格链接新增「失败注入与修订规格」 |
| `rpa-explained.html` §04 生命周期流程图 | 兜底框补「写分叉记录 → 修订提案 v+1（人审 + 回归）」 |
| `rpa-explained.html` §05 条件与变量 | 编译说明补「每次编译附带回归用例；兜底跑通 → 修订提案 → 人审 + lint + 回归通过才升版」 |
| `rpa-explained.html` §08 细节与守卫 | 细节 3 补 DivergenceRecord / 修订提案 / 人审 + 回归；守卫条补版本只升不降、回归门禁、修订需人审；代码落点新增规格卡片 |
| `rpa-architecture-animated.html` | 场景 5 第 5/6 步补 `DivergenceRecord` → 修订提案 → 人审 + 回归；组件卡更新「失败兜底与修订」并新增「失败注入与回归」；顶栏/页脚加规格链接 |
| `routine-replay-state-machine.zh-CN.md` | 文档头关联规格二；§10.2 的 `seed_context` 增加 `divergence_id` 引用 |
