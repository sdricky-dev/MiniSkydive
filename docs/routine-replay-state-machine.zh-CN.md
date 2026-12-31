# 回放状态机与抢占矩阵规格（Routine Replay State Machine & Preemption Spec）

> 状态：草案 v0.1（核心模块与外围已全部落地：`routines/state.py`、`schema.py`、`lint.py`、`matcher.py`（含 `asr_alias` 归一化）、`compiler.py`、`runner.py`、`locators.py`、`store.py`、`errors.py`、`divergence.py`、`inject.py`、`regression.py`、`revision.py`；`routine`/`divergence` CLI 与 PRD-10 后台 daemon 已实现；验收 T1–T13 与 S1–S16 见 `tests/test_routine_*.py`）  
> 适用：MiniSkydive × RPA 流程回放层（`routines/runner.py`、`routers` 与 `runtime.py` 接入点）  
> 关联文档：`docs/rpa-explained.html`（原理图解）、`docs/rpa-architecture-animated.html`（可动架构沙盘）、`docs/routine-failure-injection-revision.zh-CN.md`（失败注入与修订格式：DivergenceRecord / RevisionProposal / RegressionCase）、`docs/routine-experience-memory.zh-CN.md`（经验记忆：记录 / 检索 / 注入 / CLI）

---

## 1. 范围与非目标

**本规格定义**

1. `RoutineRunner` 的内部状态机（步骤级 + 运行级）与终态语义；
2. 运行时 `SkyDiveRuntime` 新增状态，以及回放与现有输入通道（最终输入、`voice_partial` 早动、屏幕监听 `screen_watch`、Esc/stop、soft pause）之间的**抢占矩阵**；
3. 取消点（checkpoint）、原子区、步数与墙钟预算；
4. 回放期间的 memory / history / events 写入规则，以及失败兜底 `escalate → _run_goal` 的上下文注入（`seed_context`）与脱敏要求；
5. 代码改动清单与验收测试用例。

**非目标（v1 明确不做）**

- 多流程排队 / 优先级调度队列：新最终输入一律抢占（Supersede），不排队；
- 后台无头（headless）执行与锁屏运行：回放复用用户桌面会话，锁屏/无头不在 v1 范围；
- 跨机分布式状态与并发运行同一流程；
- 运行期自动改写脚本（只记录分叉点，离线修订）。

---

## 2. 现状基线（已核对源码与语料）

| 事实 | 位置 / 数据 |
| :--- | :--- |
| 运行时状态 `_state` 现有取值：`idle` / `running` / `early_acting` / `watching` / `stopping` | `src/skydive_agent/agent/runtime.py` |
| `is_idle = (_state == "idle") and (_active_task is None or done)` | `runtime.py:128-130` |
| 最终输入 `submit_text`：先 `stop_current("superseded_by_new_input")`，再 `_state="running"`、`_active_task = create_task(_run_goal)` | `runtime.py:583-616` |
| `stop_current` 只取消 `self._active_task`，设 `stopping → idle`，`user_esc/user_stop` 时写取消提示 memory | `runtime.py:559-582` |
| `voice_partial` instant 分支：仅在 `_state == "early_acting"` 时停当前任务；否则**直接执行 instant 动作**（可能与正在运行的任务并发） | `runtime.py:636-663` |
| `voice_partial` 非 instant 分支：**无条件 `stop_current("superseded_by_partial_speech")`**，清 `_cancel_event`，再起 `early_acting` 任务 | `runtime.py:666-688` |
| `submit_screen_watch` 仅在 `is_idle and not vad.in_speech` 时触发，状态 `watching` | `runtime.py:795-825` |
| `_run_goal` 的 `finally` 无条件执行 `self._state = "idle"`（旧任务可能覆盖新任务状态） | `runtime.py:1828-1834` |
| instant 路径直接写 memory：`append_user(tag="fast_partial_instant")` / `append_assistant` | `runtime.py:651-660` |
| `_run_goal` 每步写 memory：`append_user(tag="fast_prompt_step_{n}")` / `append_assistant` | `runtime.py:1169 / 1180 / 1313 / 1353` |
| `type` 对非 ASCII / 多行 / >48 字符走 `pbcopy + cmd+V + pbpaste 恢复`（共享剪贴板） | `executor.py:533-554` |
| 配置：`early_action_on_partial = true`、`max_steps_per_task = 36`、`proactive_screen_watch = true`、`watch_max_edge = 1280` | `config.toml:61,70,77,80` |
| 成功轨迹语料实况：149 段任务、28 条 `task_completed=true`，但仅 **14 条**含动作动词、**8 条**含 GUI 输入动词（`click/drag/type`），去重后 10 种（「打开计算器」类占 7 条）；其余多为 ASR 噪声（`Mhmm.`/`Good.`/`系。`） | `runs/desktop/events.jsonl` 统计 |

**结论**：若 RoutineRunner 以普通 `_active_task` 运行而不做隔离，`voice_partial` 的两条现有路径会分别导致「并发抢鼠标」和「回放被半句话取消」。本规格即为此而写。

---

## 3. 术语

| 术语 | 含义 |
| :--- | :--- |
| 回放任务（Routine Run） | 一次 `RoutineRunner` 执行，持有唯一 `run_id`，占用 `_active_task` |
| 最终输入 | 语音终稿（`source="voice"`）、文本输入、`/v1/input/text` 等进入 `submit_text` 的完整请求 |
| 半句输入 | `voice_partial`：流式 ASR 中间结果，分成 instant 匹配与非 instant 推测两类 |
| 外部取消 | Esc（`user_esc`）、API/UI stop（`user_stop`）、新最终输入（`superseded_by_new_input`）、进程关闭（`aclose`） |
| 内部失败 | 定位失败、断言失败、`wait_for` 超时、动作 `ok=false`、预算超限 |
| 兜底移交 | 内部失败后按 `on_failure: escalate` 交回现有 `_run_goal`（LLM 路径） |
| 抢占 | 某事件导致当前活动任务被取消、替换或抑制 |
| Suppress（抑制） | 该输入被直接丢弃：不执行动作、不调模型、不改状态、不清 `_cancel_event`、不排队 |
| Skip（跳过） | 触发条件不满足（非 idle）而跳过，语义与现有 `submit_screen_watch` 相同 |
| Supersede（顶替） | 先按原因取消当前任务，再立即启动新任务（现有 `submit_text` 语义） |
| 原子动作区 | 单次 `executor.execute()` 调用；运行在 `asyncio.to_thread` 中不可中途打断，返回后才响应取消 |

---

## 4. 运行时状态扩展（`SkyDiveRuntime._state`）

在现有取值基础上新增 2 个状态，并新增**任务归属标记** `_task_kind`：

| `_state` | 含义 | `_active_task` |
| :--- | :--- | :--- |
| `idle` | 无任务、无监听任务 | `None` 或已完成 |
| `running` | LLM 任务（`_run_goal`，含 routine 兜底移交后的阶段） | LLM 任务 |
| `routine_running` | 回放任务执行中（定位 / 等待 / 动作 / 断言） | RoutineRunner 任务 |
| `routine_escalating` | 回放已失败，正在构建 `seed_context`、记录分叉点并准备移交 | RoutineRunner 任务（即将进入 `running`） |
| `early_acting` | 现有半句推测早动（仅 LLM 路径） | 早动任务 |
| `watching` | 现有屏幕变化监听（仅 LLM 路径） | watch 任务 |
| `stopping` | 取消进行中（`stop_current` 已置取消标记、正在等任务退出） | 被取消的任务（短暂存在） |

`_task_kind ∈ {"llm", "routine", "routine_fallback", "early", "watch"}`，与 `_task_token`（单调递增整数或 `asyncio.current_task()` 身份）一起用于：

1. `is_idle` 语义**保持不变**：`_state == "idle" and _active_task done`；因此 `routine_running / routine_escalating` 期间 `is_idle == False`，`submit_screen_watch` 的现有守卫天然跳过回放中的 watch 触发。
2. **终态归属守卫**：任何任务在 `finally` 里恢复 `_state="idle"` / 清 `_current_goal` 之前，必须确认自己仍是当前任务（`self._active_task is asyncio.current_task()` 或 `token` 一致）；否则不写。`_run_goal:1829` 现有的无条件复位需加同一守卫。

---

## 5. RoutineRunner 内部状态机

### 5.1 运行级状态

```
 matched (RoutineRouter)
      │
      ▼
 ┌──────────┐  build run_id / params / budget / memory turn
 │ PREPARED │────────────────────────────────────────────┐
 └────┬─────┘                                            │
      ▼                                                  │
 ┌────────────┐   all steps passed    ┌───────────┐      │
 │  STEPPING  │──────────────────────▶│ COMPLETED │──┐   │
 │ (见 5.2)   │                       └───────────┘  │   │
 └──┬──┬──┬───┘                                      │   │
    │  │  └─ 内部失败且 on_failure=escalate ─▶ ┌──────────┐ │
    │  │                                       │ESCALATING│ │
    │  │                                       └────┬─────┘ │
    │  │                          移交成功（LLM 接管）│       │
    │  │                                            ▼       │
    │  │                                     HANDED_OFF     │
    │  └─ 预算超限 / on_failure=abort ─▶ ┌────────┐         │
    │                                    │ FAILED │         │
    │                                    └────────┘         │
    └─ 取消点命中 / CancelledError ───▶ ┌───────────┐       │
                                         │ CANCELLED │       │
                                         └───────────┘       │
                                                            ▼
                                    finally: 归属守卫 → _state="idle", 清理 _active_task
```

运行终态（`RoutineRunResult.status`）：`completed`、`escalated`（已移交 LLM，结果由 `_run_goal` 决定）、`cancelled`、`failed`。

### 5.2 步骤级状态

每步按步骤类型进入下列阶段（`→` 为顺序，`∥` 为按需）：

| 步骤类型 | 阶段序列 |
| :--- | :--- |
| `action`（有 `target` / 定位器） | `STEP_BEGIN → LOCATING → CHECKPOINT → EXECUTING → OBSERVING(可选) → STEP_END` |
| `action`（无坐标动词：`open_app/open_url/press/hotkey/...`） | `STEP_BEGIN → CHECKPOINT → EXECUTING → STEP_END` |
| `wait_for` | `STEP_BEGIN → WAIT_FOR(轮询：定位 + 谓词判定) → STEP_END` |
| `extract` | `STEP_BEGIN → EXTRACT(OCR/剪贴板/...) → STEP_END` |
| `if` | `STEP_BEGIN → 条件判定（本地谓词）→ 进入 then/else 子步骤 → STEP_END` |
| `loop` / `call` | `STEP_BEGIN → 迭代控制（计数 + 上限）→ 子步骤或子流程 → STEP_END` |
| `tool: bash` | `STEP_BEGIN → CHECKPOINT → BASH(带超时) → STEP_END` |

`LOCATING` 内部按三级漏斗逐层执行（⓪ AX/窗口列表 → ① ROI 模板/局部 OCR → ② 整窗 OCR → ③ 全屏 OCR），**层与层之间是取消点**；任一层命中后执行 `CHECKPOINT` 再进入 `EXECUTING`。`WAIT_FOR` 的轮询睡眠使用 `asyncio.sleep`，`task.cancel()` 可立即打断。

---

## 6. 状态迁移表（运行级）

| 当前状态 | 事件 / 触发 | 守卫条件 | 下一状态 | 动作 | 事件 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `PREPARED` | 开始执行 | `_cancel_event` 未置位 | `STEPPING` | 写 `routine_user` memory turn（脱敏参数） | `routine.started` |
| `PREPARED` | 取消已置位 | — | `CANCELLED` | 不发任何动作 | `routine.cancelled` |
| `STEPPING` | 步骤通过 | 非最后一步 | `STEPPING` | step++；检查预算 | `routine.step` |
| `STEPPING` | 全部步骤通过 | — | `COMPLETED` | 写总结 memory / history | `routine.step` + `routine.completed` |
| `STEPPING` | 定位失败 / 断言失败 / `wait_for` 超时 / 动作 `ok=false` | `on_failure=escalate` 且 `fallback_used < max_llm_fallbacks` | `ESCALATING` | 记 `routine.assert_failed`；构造 `RoutineEscalation` | `routine.assert_failed` |
| `STEPPING` | 同上 | `on_failure=abort` 或 fallback 额度用尽 | `FAILED` | 落盘失败原因；不调用 LLM | `routine.failed` |
| `STEPPING` | 预算超限（步数 / 墙钟 / 循环上限） | — | `ESCALATING` 或 `FAILED`（按 `on_failure`） | 记录已用预算 | `routine.budget_exceeded` |
| `STEPPING` / `LOCATING` / `WAIT_FOR` / `EXTRACT` | 取消点命中或 `CancelledError` | — | `CANCELLED` | 中止当前 await；清理 | `routine.cancelled` |
| `EXECUTING`（原子动作区） | 外部取消到达 | — | `EXECUTING` 保持至动作返回 | 不中断 OS 调用；立即返回后转入取消分支，不再执行后续步骤 | 动作返回后 `routine.cancelled` |
| `ESCALATING` | 移交准备完成，且无取消挂起 | `fallback_used < max_llm_fallbacks` | `HANDED_OFF`（`_state="running"`） | 写分叉记录；`seed_context` 注入 `_run_goal`；`fallback_used++` | `routine.escalated` |
| `ESCALATING` | 取消挂起（Esc / stop / 新最终输入） | — | `CANCELLED` | 不进入 LLM | `routine.cancelled` |
| `HANDED_OFF` | LLM 任务结束（成功/失败/取消） | — | — | 由 `_run_goal` 负责 `task.completed / stopped / failed` 与 memory | 现有事件不变 |
| 任意 | `finally` | 任务归属仍是自己 | `_state="idle"` | 清 `_active_task`、`_current_goal`、`_task_kind` | — |

---

## 7. 抢占矩阵（核心）

### 7.1 外部事件 × 当前活动任务

图例：**Allow** = 现有行为不变；**Supersede** = 先取消当前任务再启动新任务；**Cancel** = 仅取消当前任务；**Suppress** = 丢弃该输入（不执行/不排队/不改状态）；**Skip** = 条件不满足跳过（不排队）；**—** = 无操作。

| 外部事件（来源） | `idle` 无任务 | `running` LLM 任务（含 routine 兜底阶段） | `early_acting` | `routine_running` / `routine_escalating` | `stopping` | `watching` |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **E1 最终输入** `submit_text`（语音终稿 / 文本 / `/v1/input/text`） | Allow：启动新任务 | Allow（现有 Supersede：`superseded_by_new_input`） | Allow（现有 Supersede） | **Supersede**：`stop_current("superseded_by_new_input")` → `routine.cancelled{reason=superseded_by_new_input}` → 启动新任务 | 等 `stop_current` 完成（`submit_text` 内部已 `await`，天然串行）后启动 | Allow（现有 Supersede） |
| **E2 API / UI stop** `stop_current(reason="user_stop")` | — | Cancel（现有） | Cancel（现有） | **Cancel**：`routine.cancelled{reason=user_stop}`；不兜底 | 幂等（重复 cancel 无副作用） | Cancel（现有） |
| **E3 全局 Esc** `stop_current(reason="user_esc")` | Allow（清 overlay 等现有行为） | Cancel（现有） | Cancel（现有） | **Cancel**：`routine.cancelled{reason=user_esc}`；不兜底 | 幂等 | Cancel（现有） |
| **E4 半句 instant 匹配** `voice_partial` + `match_instant_partial_prep`（如 open_app/open_url/clear） | Allow（现有 instant） | Allow（现有：直接执行 instant 动作） | Allow（现有） | **Suppress**：返回 `{status:"skipped", reason:"routine_running"}`；**不执行 executor、不写 memory、不清 `_cancel_event`**；记录 `routine.partial_suppressed{source:"instant"}` | Suppress（`reason:"stopping"`） | Allow（现有） |
| **E5 半句非 instant** `voice_partial` 推测步（快模型） | Allow（现有 `early_acting`） | Allow（现有：`superseded_by_partial_speech`） | Allow（现有排队/顶替） | **Suppress**：返回 `{status:"skipped", reason:"routine_running"}`；**不取消回放、不调模型、不改状态**；记录 `routine.partial_suppressed{source:"speculative"}` | Suppress（`reason:"stopping"`） | Allow（现有） |
| **E6 屏幕变化触发** `submit_screen_watch` | Allow（→ `watching`） | Skip（现有 `busy_or_speaking`） | Skip（现有） | **Skip**（`is_idle == False`，现有守卫天然生效，补回归测试） | Skip | Skip |
| **E7 常驻 watch 流程命中**（`mode: watch` 的 routine） | Allow（→ `routine_running`，受 `cooldown_ms` 约束） | Skip（不排队） | Skip | **Skip**（忙；不排队、不打断当前回放） | Skip | Skip |
| **E8 回放内部失败**（断言/定位/超时/动作失败） | — | — | — | **仅 `routine_running` → `routine_escalating`**（若已有取消挂起则转 `CANCELLED`） | — | — |
| **E9 回放预算超限** | — | — | — | `routine_running` → `ESCALATING` 或 `FAILED`（按 `on_failure`） | — | — |
| **E10 显式运行流程**（API / CLI / MCP 指定 `routine_id`） | Allow（启动） | Allow（等同 E1 Supersede） | Allow | **Supersede**（等同 E1） | 等停止完成后启动 | Allow |
| **E11 双击 Esc 软暂停** `set_soft_pause` | Allow（仅影响监听） | 不改变当前任务 | 不改变当前任务 | **不改变当前回放**（只暂停 7×24 监听与 watch 触发） | — | 不改变当前任务 |
| **E12 进程关闭** `aclose` | — | Cancel | Cancel | **Cancel**：`routine.cancelled{reason=aclose}` | — | Cancel |

### 7.2 优先级（同时到达时由事件循环串行化，先到先处理，第二条按新状态重新判定）

1. **P0 外部取消**：Esc / stop API / `aclose`；
2. **P1 新最终输入**：`submit_text`（Supersede，含显式运行流程）；
3. **P2 回放内部失败/预算**：仅 `routine_running` 内产生，且检查取消标记后才允许进入 `ESCALATING`；
4. **P3 常驻 watch / 屏幕变化监听**：仅 `idle` 生效；
5. **P4 半句推测（非 instant）**：在 `routine_running / routine_escalating` 中一律 Suppress；
6. **P5 半句 instant**：在 `routine_running / routine_escalating` 中一律 Suppress。

### 7.3 关键规则说明

1. **回放只被「最终输入 / Esc / stop / 关闭进程」打断**；半句话、屏幕变化、常驻 watch 一律不能打断或并发执行。
2. **兜底阶段的语义**：一旦进入 `HANDED_OFF`（`_state="running"`、`_task_kind="routine_fallback"`），后续完全按现有 LLM 任务规则处理（允许半句顶替、允许 watch 在结束后触发等），不设特殊分支。
3. **为什么 instant partial 也要 Suppress**：instant 动作如 `open_app` / `open_url` 会切换前台窗口，直接破坏回放正在定位的界面；且 instant 路径会写 memory（`fast_partial_instant`），污染回放上下文。
4. **为什么非 instant partial 不能沿用现有 `stop_current`**：回放是确定性流程，半句 ASR 噪声（语料里大量 `Mhmm.` / `就咧拉咪嗯`）会把流程打断在半路；用户真正要改主意时说完整句（最终输入）或按 Esc 即可。
5. **不排队**：`v1` 对所有「忙时到达」的触发一律 Skip/Suppress；如需排队属于 v2 的调度器议题。

### 7.4 回放期间的输入行为对照（改前 vs 改后）

| 输入 | 现状（无隔离） | 改后 |
| :--- | :--- | :--- |
| 最终输入 | 取消回放 → 起新任务（可接受，保持） | 不变（Supersede，发 `routine.cancelled`） |
| 半句 instant（如“打开B站”） | `_state=="running"` 时**直接执行**，与回放并发 | Suppress + `routine.partial_suppressed` |
| 半句非 instant | `stop_current("superseded_by_partial_speech")` **取消回放** | Suppress，回放继续 |
| 屏幕变化 watch | `is_idle` 守卫跳过 | 不变（补测试） |
| 常驻 watch 命中 | 无此功能 | 仅 idle 可启动；忙时 Skip |
| Esc / stop | `stop_current` 取消 `_active_task` | 不变（回放注册为 `_active_task`，发 `routine.cancelled`） |

---

## 8. 取消点、原子区与清理

**取消点（每处都检查 `self._cancel_event.is_set()` 并通过 `await asyncio.sleep(0)` / 可取消 await 让出）**

1. 每个步骤开始前、`loop` 每次迭代前、`if` 分支进入前；
2. 定位漏斗每一层开始前（⓪/①/②/③ 之间）；
3. 生成 `ActionCommand` 之后、调用 `executor.execute()` 之前；
4. `wait_for` 每次轮询 sleep（`asyncio.sleep(interval)` 可被 `task.cancel()` 立即打断，底层条件 `_stop_event` 同步等待）；
5. `extract` / `tool:bash` 前后（bash 用 `asyncio.create_subprocess_exec` + 超时，取消时 terminate）；
6. 进入 `ESCALATING` 之前（若已取消则直接 `CANCELLED`，不调 LLM）。

**原子动作区**：单次 `executor.execute()` 不中途打断；等待其返回（动作耗时上限约 1–2 s，`wait` 动作本身可取消），返回后立即响应取消，不再启动下一步。

**取消清理（`CancelledError` 分支 + `finally`）**

- 不吞掉 `CancelledError`；
- 发 `routine.cancelled{run_id, step, reason}`（若取消来自 `stop_current`，reason 取传入值：`user_esc` / `user_stop` / `superseded_by_new_input` / `aclose`）；
- 清理本 run 的临时状态（未完成的定位/OCR 任务、bash 子进程、临时变量）；
- 不进入兜底、不重试；
- memory 由 `stop_current` 既有逻辑写 `[USER STOPPED TASK ...]`（保持）；若因 supersede 取消，保持现有不写取消提示的行为；
- `finally` 做归属守卫后恢复 `_state="idle"`。

---

## 9. 预算、循环与步数上限

| 限制 | 默认 | 说明 |
| :--- | :--- | :--- |
| 总动作步数 | `cfg.agent.max_steps_per_task = 36`（共享上限） | 回放步骤 + 兜底后 LLM 步骤合计不超过 36；回放期间每个 `action`（无坐标动词/点击）计 1 步，`wait_for` 轮询不计步但受 `timeout_ms` 限制，`extract`/`if` 不计步，`loop` 每次迭代计入 1 步 |
| 回放墙钟上限 | `[routines] max_wall_ms = 120000`（可配置） | 超限 → `routine.budget_exceeded` → 按 `on_failure`（默认 escalate，若 `escalate` 则同样检查 fallback 额度） |
| 单次定位上限 | `wait_for.timeout_ms`，缺省 3000 ms；每层漏斗也受总 timeout 约束 | 层间切换不重置总预算 |
| `loop.max_iterations` | 必填，硬上限 50（lint 校验） | 超出即失败，不得无限循环 |
| `call` 嵌套深度 | 硬上限 3 层，禁止递归调用自身 | 编译期 lint 拒绝环 |
| LLM 兜底次数 | `on_failure.max_llm_fallbacks = 1`（单次回放内） | 用尽后失败直接 `FAILED`，不重复兜底 |
| 危险动作 | `allow_destructive_auto = false` | 命中破坏性清单的步骤在无人工确认时拒绝执行并走失败路径 |

---

## 10. 记忆、历史、事件与兜底注入

### 10.1 回放期间的写入（必须与 LLM 路径等价，否则后续对话/兜底缺上下文）

| 时机 | history | memory | 说明 |
| :--- | :--- | :--- | :--- |
| 任务开始 | 已由 `submit_text` / watch 入口写 `log_user_input` | `append_user("[MODE: ROUTINE_REPLAY]\nUser goal: {goal}\nRoutine: {id}@{version}\nParams: {redacted}\nSteps: {n}", frame=None, tag="routine_user")` | 让后续用户追问、兜底后的 LLM 都知道刚刚执行了哪条流程；参数脱敏 |
| 每个动作步骤 | `log_actions(step, raw, results)` | `append_assistant(raw, tag=f"routine_reply_step_{step}")` | 与 fast 路径同一格式；`raw` 中若含 secret 参数则替换为 `***` |
| 每步事件 | — | — | 复用 `action.emit` / `action.result`；新增 `routine.step` |
| 完成 | 追加 `routine.completed` 记录（经 `_append_event`） | `append_assistant("Routine {id}@{version} completed in {n} steps.", tag="routine_completed")` | `llm_calls: 0` |
| 取消 | 记录取消原因 | 由 `stop_current` 既有逻辑处理（`user_esc/user_stop` 写取消提示；supersede 不写） | — |
| 兜底移交 | 不重复写 `log_user_input`（`source="routine_fallback"` 跳过） | 见 10.2 | 分叉记录写 `events.jsonl` |

### 10.2 `escalate → _run_goal` 注入（`seed_context`）

`_run_goal` 新增可选参数 `seed_context: dict | None = None`，并接受 `source="routine_fallback"`。`RoutineRunner` 在 `ESCALATING` 状态构造并传入：

```json
{
  "kind": "routine_escalation",
  "routine_id": "bilibili-search-play",
  "routine_version": 2,
  "goal": "打开 B 站搜索咖啡，播放第 2 个视频",
  "params": {"keyword": "咖啡", "n": 2},
  "completed_steps": [
    "open_url \"https://www.bilibili.com\"",
    "wait_for text_appears \"搜索\" -> ok (tier1 roi, 63 ms)"
  ],
  "divergence": {
    "step": 2,
    "step_kind": "wait_for",
    "expectation": "text_appears \"搜索\" in window Google Chrome",
    "observed": "tier1 miss; tier2 miss; tier3 miss; timeout_ms=8000",
    "tiers_tried": [1, 2, 3],
    "elapsed_ms": 8120
  },
  "vars": {"keyword": "咖啡"},
  "frame_seq": 342,
  "fallback_index": 1,
  "divergence_id": "div_20261222T141530_a1b2c3",
  "experience_hints": [
    "改版后「搜索」输入框移到顶部栏 rel≈[0.35,0.06]；旧锚点会点空（失败×3 · 置信 0.71）"
  ]
}
```

> `divergence_id` 指向进入 `ESCALATING` 前落盘的 `DivergenceRecord`（见 `docs/routine-failure-injection-revision.zh-CN.md` §5）；记录必须先于 `seed_context` 构造与 `routine.escalated` 事件写入。`experience_hints` 为可选字段：最多 2 条与当前目标/应用相关的失败教训或成功要点（脱敏、≤ 600 字符，见 `docs/routine-experience-memory.zh-CN.md` §7.1）。

**注入方式（唯一实现路径）**

1. `_run_goal` 在构造首个 `[MODE: FAST_ACTION]` 用户消息时，把 `seed_context` 渲染为一段紧凑的「前情提要」块（routine id@version、原目标、已完成步骤 raw 行、分叉点：第几步 / 期望 / 实际尝试层级与超时、当前变量），并随首帧（当前现场截图）一起 `memory.append_user(...)`；
2. 不得只把内容拼进 `goal` 字符串冒充用户输入；不得重复写 `history.log_user_input`；
3. `frame` 必须使用失败后的最新现场帧（若无新帧则用触发失败的那帧），并记录 `frame_seq`；
4. 兜底阶段事件：`routine.escalated {run_id, step, reason, fallback_index}`；之后完全走现有 `_run_goal` 事件（`task.started` / `reflection.*` / `task.completed` 等）。

### 10.3 凭据与剪贴板（回放路径的硬约束）

1. **凭据槽位**：参数/变量支持 `secret: true`（或 `{secret_ref: "KEYCHAIN:service/account"}`），**明文不入 YAML、`events.jsonl`、`history.txt`、memory、`routine.escalated`**，统一渲染为 `***`；落盘防线：`RoutineStore.save()` 每次写入前执行 lint 凭据规则，命中 `SECRET_PLAINTEXT` 直接拒绝（不产生任何文件）；
2. **lint**：`routine lint` 对 `type` 文本形如密码/验证码/密钥、或参数名命中 `password|passwd|secret|token|otp|cvv|pin` 且未标 `secret: true` 的步骤直接报错；
3. **剪贴板**：回放期间 `type` 步骤串行执行（同一时间只允许一个 `type`）；非 ASCII/多行走 `pbcopy` 时，执行前后恢复剪贴板并**禁止把 secret 写入剪贴板**（改用逐字符 Unicode 事件；若长度超限则中止并走失败/人工确认）；
4. 无人值守的 watch 流程禁止包含 `secret: true` 的 `type` 步骤（lint 拒绝）。

---

## 11. 事件清单（新增 `EngineEvent.type`）

| 事件 | 关键字段 | 触发时机 |
| :--- | :--- | :--- |
| `routine.matched` | `routine_id, version, trigger, slots, source` | RoutineRouter 命中并完成槽位提取 |
| `routine.started` | `run_id, routine_id, version, total_steps, mode` | 进入 `PREPARED → STEPPING` |
| `routine.step` | `run_id, step, kind, raw?, target_tier?, ok, elapsed_ms` | 每步结束（成功或失败） |
| `routine.assert_failed` | `run_id, step, check, expected, observed, timeout_ms` | 断言/定位/超时失败（进入 `ESCALATING`/`FAILED` 前） |
| `routine.budget_exceeded` | `run_id, limit_kind, limit, used` | 步数 / 墙钟 / 循环超限 |
| `routine.partial_suppressed` | `source: "instant"\|"speculative", partial` | 回放中收到半句输入被抑制 |
| `routine.escalated` | `run_id, step, reason, fallback_index` | 完成 `seed_context` 构造、移交 `_run_goal` |
| `routine.completed` | `run_id, steps_executed, elapsed_ms, llm_calls: 0` | 全部步骤与断言通过 |
| `routine.cancelled` | `run_id, step, reason` | Esc / stop / supersede / aclose |
| `routine.failed` | `run_id, step, reason` | 不可兜底失败（abort / 配额用尽） |

涉及 `EngineEvent.type` 的 `Literal` 需同步扩展（`src/skydive_agent/types.py:87`），`SkydiveAppSession._on_runtime_event` 需透传新事件（日志/UI 可按需消费）。

---

## 12. 配置项（`[routines]`，已实现）

```toml
[routines]
enabled = true
dir = "routines"
suppress_partial_during_replay = true   # 回放中抑制半句 instant / 推测早动
max_wall_ms = 120000                    # 单次回放墙钟上限
max_llm_fallbacks = 1                   # 单次回放内最大兜底次数
allow_destructive_auto = false          # 破坏性步骤是否允许无人确认执行
ocr_cache = true                        # FrameOCR 按 frame.seq 缓存
```

---

## 13. 代码改动清单（按现有仓库位置）

| # | 位置 | 改动 |
| :--- | :--- | :--- |
| 1 | `agent/runtime.py:618` `submit_partial_speech` 入口 | **已实现**：函数最前加 `routine_running` / `routine_escalating` / `stopping` 守卫，发 `routine.partial_suppressed` 并返回 `skipped`（不执行、不取消回放、不清 `_cancel_event`）；函数最前（`early_action_on_partial`／instant 匹配／任何 `stop_current`／`_cancel_event.clear()` 之前）加守卫：`if self._state in ("routine_running", "routine_escalating"): emit routine.partial_suppressed; return {"status": "skipped", "reason": "routine_running"}; if self._state == "stopping": return {"status": "skipped", "reason": "stopping"}` |
| 2 | `agent/runtime.py:128` `is_idle` | 不改（新状态自动满足 `is_idle == False`） |
| 3 | `agent/runtime.py:795` `submit_screen_watch` | 不改守卫；补测试确认 `routine_running` 下返回 `skipped` |
| 4 | `agent/runtime.py:583` `submit_text` | **已实现**：先 `stop_current` 再启动；RoutineRouter 命中 `verified` 脚本时走 `_run_routine`（`_state=routine_running`、`_task_kind=routine`、发 `routine.matched`），否则原 `_run_goal` 路径（`_task_kind=llm`）；语义不变（先 `stop_current` 再启动）；保证 `stop_current` 可取消回放任务（因回放是 `_active_task`） |
| 5 | `agent/runtime.py:559` `stop_current` | **已实现**：取消前记录 `self._cancel_reason = reason` 供 runner 写 `routine.cancelled.reason`；取消前记录取消原因到运行时（如 `_cancel_reason`）供 runner 写入 `routine.cancelled.reason`；其余不变 |
| 6 | `agent/runtime.py:876` `_run_goal` | **已实现**：新增 `seed_context` 参数与 `source="routine_fallback"`：渲染「前情提要」块进首个 fast 用户消息（`render_seed_context`）、不重复 `log_user_input`；`finally` 改为 `_release_task_if_owner()` 归属守卫；新增 `seed_context` 参数与 `source="routine_fallback"`：渲染「前情提要」进首个 fast 用户消息并写 memory；不重复 `log_user_input`；`finally`（1829 行）加任务归属守卫 |
| 7 | `agent/runtime.py:651-660` instant 路径 | 不改；但被 #1 守卫挡住（回放中不会走到） |
| 8 | `types.py:87` `EngineEvent.type` | **已实现**：增加第 11 节全部 `routine.*` 字面量；增加第 11 节全部 `routine.*` 字面量 |
| 9 | 新增 `routines/state.py` | **已实现**：`RunPhase`、`RunResult`、`TaskKind` 枚举与 `RoutineEscalation` 数据类（`to_seed_context()` 输出 §10.2 的 `seed_context`，secret 键脱敏为 `***`） |
| 10 | 新增 `routines/runner.py` | **已实现**：`RoutineRunner` 状态机（PREPARED → STEPPING → COMPLETED / ESCALATING → HANDED_OFF / FAILED / CANCELLED）、取消点与原子动作区、步数 / 墙钟 / loop 预算、`routine.*` 事件、history/memory 写入、`routine.divergence/v1` 落盘 + `seed_context` 构造与回填、归属守卫收尾；`load_scripts()` 读 `*.yaml` / `*.json`（经 `store` 内置 YAML 子集解析，无需 PyYAML）；状态机实现、取消点、预算、事件/历史/memory 写入、`seed_context` 构造、归属守卫 finally |
| 11 | 新增 `routines/matcher.py`、`routines/compiler.py`、`routines/locators.py`、`routines/store.py` | 路由（ASR 归一化 + trigger lint）、编译（过滤无动作成功段）、定位漏斗、YAML 读写与 lint（凭据规则）；**已实现 `routines/schema.py`（`routine.script/v1` 解析与校验）、`routines/lint.py`（trigger 卫生 / 凭据规则 / 预算上限 / 占位符校验）、`routines/matcher.py`（`RoutineRouter`：精确/`{slot}` 模式匹配 + 类型化槽位 + `asr_alias` 归一化 + 仅 `verified` 自动路由）、`routines/compiler.py`（`RoutineCompiler`：候选草稿 → lint → dry-run → 静态回归 → 人审 → `verified`，写 `.history/` 与 `revisions.jsonl`）、`routines/locators.py`（`Locator`：⓪ AX/窗口列表 → ① ROI 模板匹配/局部 OCR → ② 整窗 OCR → ③ 全屏 OCR 的漏斗、`tier_results` 记账、层间取消点、`FrameOCR` 按 `(frame.seq, region)` 缓存、numpy NCC 模板匹配；谓词经 `routine_predicate` / `routine_locator` 注入 runner）与 `routines/store.py`（`RoutineStore`：无 PyYAML 的 YAML 子集读写 + 结构化报错、`.history/<id>/v<N>.yaml` / `v<N>.draft.yaml` 版本归档、`<id>.revisions.jsonl` 追加/读取、`script_sha256` 规范化指纹（注释/缩进/键序不变）、状态机 `draft → verified → quarantined → retired`（`quarantined → verified` 复检 lint）、行为性改动强制 `version + 1`、`verified` 需 lint 无错误、`save()` 始终拒绝 `SECRET_PLAINTEXT` 明文凭据写盘、`scan()/list_scripts()` 带路径/原因/修复建议的错误清单）** |
| 12 | `api/skydive_session.py` `_on_runtime_event` | **已实现**：`routine.*` 事件透传到 App（`self.emit(ev.type, **ev.data)`）；透传/记录 `routine.*` 事件；`_start_task` 已有 `stop_current` 后再 `submit_text`，无需额外改 |
| 13 | `config.py` / `config.toml` | **已实现**：增加 `[routines]` 配置段（第 12 节：`enabled` / `dir` / `suppress_partial_during_replay` / `max_wall_ms` / `max_llm_fallbacks` / `allow_destructive_auto` / `ocr_cache`；`RoutinesConfig` dataclass + `load_config` 加载 + `config.toml` 默认段） |

> 兼容性：现有 LLM 路径（`idle / running / early_acting / watching` 内部行为）保持不变；新增状态与守卫只作用于 `routine_running / routine_escalating`。

---

## 14. 验收测试用例

**单元 / 组件测试（`pytest -q`，新增 `tests/test_routine_state_machine.py`）**

| # | 用例 | 期望 |
| :--- | :--- | :--- |
| T1 | `routine_running` 下调用 `submit_partial_speech("打开B站…")`（命中 instant 匹配） | 返回 `skipped reason="routine_running"`；`executor.execute` 不被调用；memory 无 `fast_partial_instant` 写入；`_cancel_event` 仍为未置位；发 `routine.partial_suppressed` |
| T2 | `routine_running` 下调用 `submit_partial_speech("帮我查一下…")`（非 instant） | 返回 `skipped`；回放任务继续并最终 `routine.completed`；未调用 `stop_current`、未调用 LLM |
| T3 | `routine_running` 下 `submit_screen_watch(frame)` | 返回 `skipped busy_or_speaking`；无 `[Proactive]` 任务 |
| T4 | `routine_running` 下 `stop_current("user_esc")`（处于 `wait_for` 轮询） | 在 ≤ 1 个轮询周期（默认 100–300 ms）内取消；`routine.cancelled{reason:"user_esc"}`；`_state` 回 `idle`；不触发兜底 |
| T5 | `routine_running` 下取消发生在 `executor.execute()` 原子区 | 等该动作返回（≤ 动作耗时）后停止；后续步骤不再执行；`routine.cancelled` |
| T6 | `routine_running` 下 `submit_text("打开计算器")` | 回放收到 `routine.cancelled{reason:"superseded_by_new_input"}`；新任务 `task.started` 并运行；旧任务 `finally` 不把新任务的 `_state` 复位为 `idle` |
| T7 | `routine_running` 断言失败且 `on_failure.escalate` | 顺序事件 `routine.assert_failed → routine.escalated`；`_run_goal` 收到 `seed_context`（含已完成步骤、分叉点、脱敏参数、frame_seq）；`history` 无重复 `user_input`；`_state` 变 `running` |
| T8 | 同 T7 但在 `routine_escalating` 阶段收到 Esc | 不调用 `_run_goal`；`routine.cancelled{reason:"user_esc"}` |
| T9 | `max_llm_fallbacks=1`，兜底后 LLM 仍失败 | 不二次兜底；任务失败结束 |
| T10 | 回放循环 36 步以上 / `loop.max_iterations` 超限 / 墙钟超限 | 在 36 步处停止并 `routine.budget_exceeded`；按 `on_failure` 走 escalate 或 failed；无死循环 |
| T11 | `secret: true` 参数 / `secret_ref` 槽位 | YAML lint 拒绝明文凭据；`events.jsonl`、`history.txt`、memory、`seed_context` 中均为 `***`；`type` secret 不写剪贴板 |
| T12 | 编译器处理「无动作成功段」（`Mhmm.`、`task_completed=true`、动词仅 `noop/say/done`） | 不生成流程；lint 拒绝 1–2 字触发词；`verify` 统计给出「含动作成功段」数量 |
| T13 | 两个任务交接：supersede 后旧 runner 的 `finally` 晚于新任务启动执行 | 归属守卫生效：新任务 `_state` 不被改写为 `idle` |

> 已落地：`tests/test_routine_state_machine.py` 覆盖 T1–T11、T13 与 `seed_context` / `routine.divergence/v1` 落盘（18 个用例）；`tests/test_routine_schema_lint.py` / `test_routine_matcher.py` / `test_routine_compiler.py` / `test_routine_locators.py` / `test_routine_store.py` / `test_routine_config.py` 覆盖 schema、lint、路由、编译与人审、三级定位漏斗、YAML 读写/版本归档/修订审计/状态机/凭据拒绝与配置（routines 相关 111 个用例；全量 598 passed / 2 skipped，模拟 Linux 宿主下 routines 111 passed）。

**回归**

- 现有 `tests/test_streaming_partial_asr.py`、`tests/test_skydive_session.py`、`tests/test_proactive_watch.py` 必须全绿（LLM 路径行为不变）；
- 手工验收：回放中按键 Esc / 说完整新请求 / 半句插话 / 改变屏幕内容，各执行一次观察见第 7 节矩阵。

---

## 15. 对技术方案文档的修订索引

| 文档 / 章节 | 修订点 |
| :--- | :--- |
| `rpa-explained.html` §02 双车道架构 | 新增「回放状态机与抢占规则（摘要）」块：状态徽章 + 抢占规则 + 链接本规格；车道 B 第 3 步补充「回放中屏蔽 partial 早动与 watch」 |
| `rpa-explained.html` §04 生命周期流程图 | 步骤 ⑩ 补「注册为 `_active_task` · 每步取消检查」；兜底补「`seed_context` 注入（原目标 + 已完成步骤 + 现场截图 + 脱敏变量）与分叉记录」 |
| `rpa-explained.html` §05 条件与变量 | 常驻 watch 仅 `idle` 触发、不抢占回放；触发词先做 ASR 归一化，lint 拒绝过短/重叠 trigger；编译器过滤无动作成功段 |
| `rpa-explained.html` §06 定位漏斗 | `rel` 以窗口为参照并记录显示器 id（现有坐标按光标所在显示器换算）；OCR 依赖现实（无 Vision/opencv/winsdk；模板匹配 numpy 可行） |
| `rpa-explained.html` §07 APA | 语料实情：28 条成功轨迹中仅 14 条含动作、8 条含 GUI 输入，需补录 10–20 条多步 GUI 轨迹 |
| `rpa-explained.html` §08 细节 + 代码落点 | 细节 2/3 补条件等待与 `seed_context`；守卫条补回放抢占、secret、`type` 串行；删除「28 条可直接作为第一批编译语料」的过时说法 |
| `rpa-architecture-animated.html` | 场景 3/4 文案补抢占规则；场景 5 第 3 步改为 `seed_context` 注入与脱敏；组件卡补 Runner/兜底/接入；顶部与页脚加规格链接 |
