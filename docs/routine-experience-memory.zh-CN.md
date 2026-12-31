# 经验记忆规格（Experience Memory Spec）

> 状态：v0.14（检索 / 注入 / 维护入口（list/search/show/add/edit/feedback/stats/doctor/forget/prune/export/import）/ 规则版记录侧 / LLM 提炼降级 / 反馈回写 / **平台化范围线索** / **脱敏** / **frontmost_app 弱线索** / **promotion（经验侧）** / **`seed_context.experience_hints` helper**已实现；**已合并上游 66 提交（`5af5911..ea82529`）**；RoutineCompiler 消费候选与 `RoutineRunner` 接入 `seed_context.experience_hints` 已在 routines 包落地）  
> 适用范围：MiniSkydive × RPA 的第四层记忆——**经验库（Experience Store）**：记录 / 检索 / 注入 / 反馈 / 维护入口（CLI + Admin API）  
> v0.14 更新（2026-12-28）：合并上游 `MiG-NJU/MiniSkydive` 的 66 个提交（Windows `.vbs→.bat`、多屏 bounds 传播、ASR sibling profile 隔离、TTS `SpeechOutputEngine`/barge-in、麦克风队列溢出、`coord_space` 进 prompt、MCP post-action 结果保留、Win32 naive-timestamp 保护、Windows 伴侣 UI 玻璃态与 i18n 复审）；冲突在 `agent/runtime.py` / `api/server.py` / `config.py` 三处按「保留双方」解决（经验钩子 + 上游修复 + 新增 `[tts]` 配置段）；合并后本地 487 passed / 2 skipped，模拟 Linux 宿主下经验相关 138 passed；同步 §6.5（新增行 7）。  
> v0.13 更新（2026-12-27）：补齐兜底 `seed_context.experience_hints` 的**经验侧 helper**——`context/experience_inject.build_experience_hints(store, goal, …)`：最多 2 条相关 `failure_lesson` / `success_playbook`（格式 `<摘要>（失败×N · 置信 0.71 · <id>）`），`redact_text` 脱敏，整列 ≤ 600 字符（超预算末条截短 `…（已截断）`）；`RoutineRunner` 调用接入待 routines 包；同步 §7.1、§12 行 6、§13（新增 E22）。  
> v0.12 更新（2026-12-27）：补齐 **promotion（E12）经验侧**——`stats.success_streak`（连续「成功且步骤一致 ≥ 0.70」计数，新建=1、步骤不一致或矛盾归零）；连续成功 ≥ `promote_after_successes`（默认 2）且 `created_at` 过 24h 静默期 → 状态 `promoted_to_routine`、写 `<experience dir>/candidates/<id>.json`（`routine.candidate/v1`，`status: draft`、`verified: false`，不自动 verified）、追加 `experience.promoted` 审计与 runtime 事件；同步 §4.1、§8、§11、§12、§13（E12 ✅）；`RoutineCompiler` 消费候选与 `seed_context.experience_hints` 仍待 routines 包（见 §12 行 12/6）。  
> v0.11 更新（2026-12-27）：补齐 **LLM 提炼阶段**（§5.3 第 2 步 / E5）——`agent/experience_extractor.py` 新增 `build_refinement_messages() / apply_refinement() / refine_card_with_llm()` 与 `ExperienceExtractor.extract_async()`：`extract="hybrid"|"llm"` 且 `llm_extra_call=true` 时后台一次低思考调用（严格 JSON + 校验 + 一次重试），超时 / 异常 / 非法 JSON **降级使用规则半成品**（`source="rule"`，不丢记录、不阻塞）；`llm_calls` / `tokens` 写入 `experience.recorded` 事件与审计；`extract="rules"`（或 `llm_extra_call=false`）零 LLM 调用。同步 §5.3、§12、§13（E5 ✅）。  
> v0.10 更新（2026-12-27）：补齐 **frontmost_app 弱线索**——新增 `context/frontmost_app.py`（`detect_frontmost_app(target)`：macOS 取 `CGWindowListCopyWindowInfo` 首个 layer-0 窗口 owner、Windows 取前台进程名、Linux/Android 与远程 target 返回 `None`，永不抛错），runtime 首步注入把它传给 `inject_for_query(frontmost_app=…)`；同步 §6.1、§12（新增行 16）。  
> v0.9 更新（2026-12-27）：补齐**脱敏** `redact_text() / redact_card()`（启发式密码/验证码/银行卡/API key/Bearer token + `redact_patterns` 正则 + `secret: true` 槽位值 → `***`，记录 `redaction.applied` 与 `fields`）——提取器、`experience add`、`experience import` 入库前调用，注入装配（`build_inject_block`）渲染前再调用一次；同步 §5.5、§12、§13（E9 ✅）。  
> v0.8 更新（2026-12-27）：补齐维护入口最后三条命令——CLI `experience prune / export / import`（`prune` 默认只预览，`--apply` 才退役/淘汰并写 `experience.cleanup` 审计；`export --anonymize` 去掉证据路径与别名；`import` 按 §5.3 匹配键合并、冲突未加 `--merge` 退出码 3）；同步 §5.5、§8、§10.1、§10.2、§12、§13（E14 ✅、新增 E21）。  
> v0.6 更新（2026-12-26）：补齐 **P1**——`target` 贯穿 `build_query/retrieve/inject_for_query`（按目标平台取应用词表、卡片平台与目标平台比对；runtime 传 `resolved_target()`，CLI `--target`、Admin API `?target=` 同效）；新增 §6.5「与上游 v0.2.1 的集成点」；§13 新增 E19。  
> v0.5 更新（2026-12-26）：补上 **P0 反馈回写**（§5.4 / §8 / E10）——任务成功后对被注入卡片 `success_after_hint += 1` 并提升置信度；同失败码（且步骤匹配）的 `failure_lesson` 累计 `contradictions`，连续 2 次自动 `retired`（退役后不再被检索/注入）；无关失败只刷新 `last_used`；写入按 `run_id` 幂等，失败仅记日志不影响任务；新增 `experience.feedback` 事件与审计条目。  
> v0.4 更新（2026-12-26）：补上**记录侧的规则版实现**——`agent/experience_extractor.py`（准入过滤 §5.2 + 规则提炼 §5.3 + 落库审计）、`ExperienceStore.upsert_card()` 合并去重（§5.3）与 `recompute_confidence()` 置信度公式（§5.4）、runtime 终态非阻塞抽取钩子与 `experience.recorded` / `experience.updated` 事件（§5.1 / §11）；LLM 提炼阶段与反馈回写仍为规划。  
> v0.3 更新（2026-12-22）：补经验记忆维护入口——`experience list / edit / forget(delete)` 与回环受限的 Admin API `GET/PATCH/DELETE /v1/experiences`（存储层原子写 + `.bak` + 文件锁 + 审计；共享 service `context/experience_maintenance.py`；见 §5.5、§10.1、§10.2、§10.4、§12、§13 E18）。  
> v0.2 更新（2026-12-22）：注入装配候选窗口统一为 **Top 4**（3 个注入位 + 1 条溢出候选），并补写「末行截断 / 整条丢弃」分支规则与验收 E17（§6.2、§6.3、§7.2、§7.3、§9、§10、§11、§13）。  
> 关联文档：`docs/routine-replay-state-machine.zh-CN.md`（回放状态机与抢占矩阵）、`docs/routine-failure-injection-revision.zh-CN.md`（失败注入与修订格式）、`docs/rpa-explained.html`、`docs/rpa-architecture-animated.html`  
> 定位一句话：**把每次语音控制探索的成功要点与失败教训，沉淀成可检索、可衰减、可撤销的经验卡片，在下一个同类任务的第一步注入提示——只服务 LLM 探索与兜底路径，绝不进入 0-LLM 回放主路径。**

---

## 1. 范围与非目标

**本规格定义**

1. 经验记录格式 `routine.experience/v1`（成功要点、失败教训、ASR 别名、环境备注、用户偏好）；
2. **记录**：触发时机、过滤规则、规则版 / LLM 版提炼、合并去重、置信度、脱敏、存储与保留；
3. **检索**：查询归一化、范围过滤、评分公式、候选窗口 Top 4（3 个注入位 + 1 条溢出候选）与延迟预算（零 LLM）；
4. **注入**：首步 `fast_user_text` 的「相关经验」块格式、预算、禁区（不改 system prompt、不进回放、不进半句早动）、反馈回写、防锚定；
5. 反馈闭环、升级为流程候选（promotion）、ASR 别名、生命周期（active / promoted / retired）；
6. 配置项、事件清单、代码改动清单、验收测试用例；
7. **维护入口（CLI + Admin API）**：`experience list / search / show / add / edit / feedback / stats / doctor / forget(delete) / prune / export / import` 的交互、输出、退出码与错误提示规范，以及本机回环 Admin API `GET / GET id / PATCH / POST feedback / DELETE /v1/experiences`。

**非目标（v1 明确不做）**

- 替代 KV 记忆（`SharedKVCacheMemory32K`）或 `HistoryStore`：经验库不存原始对话流水与截图副本；
- 在 0-LLM 回放路径注入经验：RoutineRunner 只在 `escalate` 时经 `seed_context.experience_hints` 附带失败教训；
- 模型训练 / 微调 / 自动改写系统提示；
- 跨机同步、云端经验市场；
- 自动把未经验证的经验升级为 `verified` 流程（只能产出 routine 候选，仍需走修订门禁）。

---

## 2. 现状基线与四层记忆定位

| 层 | 载体 | 作用域 | 内容 | 局限（为什么还需要经验库） |
| :--- | :--- | :--- | :--- | :--- |
| 1. KV 记忆 | `SharedKVCacheMemory32K`（`context/memory.py:81`） | 当前会话对话窗口（32K，可压缩/驱逐） | 多轮 user/assistant/截图 | 会驱逐，不是可复用知识；换任务/重启即模糊 |
| 2. 轨迹历史 | `HistoryStore`（`history.txt` / `events.jsonl` / `frames/`） | 持久审计 | 每步 raw/结果/耗时/截图/反思 | 流水式，需 `recall_history` 指令翻查；无“要点/教训”提炼 |
| 3. 启动摘要 | `HistoryStore.build_startup_digest()`（`history_store.py:534`，`max_turns=12, max_chars=2400`） | 跨重启的最近对话 | 最近交互与回复摘要 | 只覆盖最近 12 轮对话，不含“哪个应用怎么点、上次为何失败” |
| 4. 流程脚本 | `routines/*.yaml`（见状态机与修订规格） | 重复任务回放（0 LLM） | 确定性步骤 + 断言 + 兜底 | 只沉淀成功路径；失败教训、前提、ASR 误识别别名没处放 |
| **5. 经验库（本规格）** | `runs/<memory_id>/experiences/experiences.json` | 跨会话持久、按目标/应用检索 | 经验卡片（见 §4） | —— |

**数据依据（`runs/desktop/events.jsonl` 实测）**：149 段任务、28 条 `task_completed=true`，但仅 **14 条**含动作动词、**8 条**含 GUI 输入（`click/drag/type`），且混有 `Mhmm.` / `Good.` / `系。` 这类 ASR 噪声“成功段”；「打开计算器」类目标重复出现 7 次——说明语音控制首次成功率不高，同类错误在重复发生，现有三层记忆没有承接“经验”。

**与各层的关系**

```
语音终稿 / 文本（仅最终输入，不含 voice_partial）
   │  归一化 + ASR 别名展开 + 应用范围识别
   ▼
经验检索（0 LLM · 候选 Top 4：3 注入位 + 1 溢出候选 · ≤ 600 字符）──▶ 注入首步 fast_user_text（+ 兜底 seed_context.experience_hints）
   │
   ▼
LLM 探索（快模型 + 反思模型）──失败──▶ DivergenceRecord → seed_context → _run_goal 兜底
   │ 终态（成功 / 失败 / 取消 / 兜底结果）
   ▼
后台异步 ExperienceExtractor（规则必跑 + LLM 可选）
   │
   ▼
经验库 experiences.json ◀── 反馈回写（+成功 / -矛盾 / 衰减 / retire）
   │ 同目标连续成功且步骤一致（promotion）
   ▼
RoutineCompiler 候选（draft）──▶ 完整修订门禁 ──▶ verified 流程（0 LLM 回放）
```

---

## 3. 术语

| 术语 | 含义 |
| :--- | :--- |
| 经验卡片（Experience Card） | 一条结构化经验，schema `routine.experience/v1` |
| 经验类型 `kind` | `success_playbook` / `failure_lesson` / `asr_alias` / `env_note` / `preference` |
| 目标模式 `goal_pattern` | 归一化目标：去标点/语气词/数字与引号内容参数化，如「打开{app}并搜索{keyword}」 |
| 别名 `aliases` | 同一意图的其他说法，含 ASR 常见误识别（如「打开计算机应用」→「打开计算器」） |
| 注入（Inject） | 把检索到的经验渲染为紧凑提示块放进首步动态用户消息，不改 system prompt |
| 反馈（Feedback） | 任务结束后按结果回写被注入经验的 `success_after_hint / contradictions / confidence` |
| 升级（Promotion） | 同一目标多次成功且动作序列一致时，产出 routine 候选（不自动 verified） |
| 退役（Retire） | 置信度过低、矛盾次数过多或 TTL 到期后不再参与检索与注入（保留审计） |
| 排除应用 `exclude_apps` | 隐私/金融类应用：不记录、不检索、不注入 |

---

## 4. 经验记录格式 `routine.experience/v1`

### 4.1 字段规格表

| 字段 | 类型 | 必填 | 说明 |
| :--- | :--- | :---: | :--- |
| `schema` | string | ✔ | 固定 `routine.experience/v1` |
| `id` | string | ✔ | `exp_<YYYYMMDDTHHMMSS>_<6 位 hex>` |
| `kind` | enum | ✔ | `success_playbook` / `failure_lesson` / `asr_alias` / `env_note` / `preference` |
| `created_at` / `updated_at` | string | ✔ | `YYYY-MM-DD HH:MM:SS` |
| `goal_pattern` | string | ✔ | 归一化目标（参数占位 `{app}` `{keyword}` `{n}` 等） |
| `aliases` | string[] | ✔（可空数组） | 同类说法的其他表述 / ASR 误识别 / 用户纠正 |
| `scope` | object | ✔ | `{apps: [], bundle_ids: [], domains: [], platform: "macos"}`；空数组表示不限 |
| `preconditions` | string | ✘ | 经验成立的前提（如「浏览器窗口已打开且首屏加载完成」） |
| `outcome` | object | ✔ | `{result: "success"|"partial"|"failed", failure_code?, step?, recovered_by_llm?}`；`failure_code` 取自失败分类法（见失败修订规格 §4） |
| `playbook` | string[] | success 必填 | 成功要点，每条 ≤ 80 字，2–4 条 |
| `failure_lesson` | string | failure 必填 | 失败教训（1–2 句，≤ 160 字） |
| `do_not` | string[] | ✘ | 明确不要做的动作/策略 |
| `evidence` | object | ✔ | `{trace_ref, events_idx: [start, end], frames: [相对路径], divergence_id?}`；只存引用不存图 |
| `stats` | object | ✔ | `{seen, success_after_hint, contradictions, last_used, last_seen, confidence, success_streak}`；`success_streak` 为连续「成功且步骤一致（Jaccard ≥ 0.70）」次数，新建卡记 1、不一致或矛盾归零（v0.12） |
| `status` | enum | ✔ | `active` / `promoted_to_routine` / `superseded` / `retired` |
| `source` | enum | ✔ | `rule` / `llm` / `human` |
| `redaction` | object | ✔ | `{applied: true, fields: [...]}` |

> `stats.confidence` 必须为 0.00–1.00 的有限数：加载快照时越界或 `NaN`/`Infinity` 卡片按无效卡片跳过并告警（不会进入检索/注入）；维护编辑返回 `SCHEMA_INVALID`。

### 4.2 示例 A：成功要点（`success_playbook`）

```yaml
schema: routine.experience/v1
id: exp_20261221T212046_7c1a9f
kind: success_playbook
goal_pattern: "打开{app}"
aliases: ["打开应用{app}", "启动{app}"]
scope: { apps: ["Calculator"], bundle_ids: ["com.apple.calculator"], domains: [], platform: "macos" }
preconditions: "无"
outcome: { result: success }
playbook:
  - "直接 open_app \"{app}\"，比 cmd+space 更稳（不会切输入法）"
  - "执行后用 wait_for 前台应用命中确认，而不是固定 wait 1000"
do_not: ["不要用 cmd+space 打开应用"]
evidence:
  trace_ref: "runs/desktop/events.jsonl"
  events_idx: [980, 1012]
  frames: ["frames/seq_0290_after_step_1_20261221_212048_101.jpg"]
stats: { seen: 5, success_after_hint: 3, contradictions: 0, last_used: "2026-12-22 14:05:00", last_seen: "2026-12-22 14:05:00", confidence: 0.82 }
status: active
source: llm
redaction: { applied: true, fields: [] }
```

### 4.3 示例 B：失败教训（`failure_lesson`）

```yaml
schema: routine.experience/v1
id: exp_20261222T141530_3d5b2c
kind: failure_lesson
goal_pattern: "打开B站搜索{keyword}并播放第{n}个视频"
aliases: ["在B站搜{keyword}看第{n}个"]
scope: { apps: ["Google Chrome"], bundle_ids: ["com.google.Chrome"], domains: ["bilibili.com"], platform: "macos" }
preconditions: "浏览器窗口存在；页面改版后「搜索」输入框位于顶部栏"
outcome: { result: failed, failure_code: ASSERT_TIMEOUT, step: 2, recovered_by_llm: true }
failure_lesson: "改版后「搜索」输入框移到顶部栏 rel≈[0.35,0.06]；旧锚点 rel=[0.64,0.12] 会点空；AX 树拿不到网页输入框时走 ROI/OCR，不要按 cmd+f"
do_not: ["不要用 cmd+f 当站内搜索"]
evidence:
  trace_ref: "runs/desktop/events.jsonl"
  events_idx: [1088, 1104]
  frames: ["frames/seq_0342_pre_reflect_2_20261222_141530_118.jpg"]
  divergence_id: "div_20261222T141530_a1b2c3"
stats: { seen: 3, success_after_hint: 2, contradictions: 0, last_used: "2026-12-22 14:40:00", last_seen: "2026-12-22 14:40:00", confidence: 0.71 }
status: active
source: llm
redaction: { applied: true, fields: [] }
```

### 4.4 示例 C：ASR 别名（`asr_alias`）

```yaml
schema: routine.experience/v1
id: exp_20261221T211512_9a0e4b
kind: asr_alias
goal_pattern: "打开{app}"
aliases: ["打开计算机应用", "打开计算机"]
scope: { apps: ["Calculator"], domains: [], platform: "macos" }
outcome: { result: success }
playbook: ["ASR 把「计算器」识别成「计算机应用/计算机」，成功打开 Calculator 后确认归并"]
stats: { seen: 2, success_after_hint: 0, contradictions: 0, last_used: "2026-12-21 21:15:12", last_seen: "2026-12-21 21:15:12", confidence: 0.70 }
status: active
source: rule
redaction: { applied: true, fields: [] }
```

> `asr_alias` 的 `aliases` 同时作为检索别名与 `RoutineRouter` 触发归一化的输入（lint 拒绝 1–2 字通用词与非等价别名）。

---

## 5. 记录（Record）

### 5.1 触发时机与异步约束

| 时机 | 说明 |
| :--- | :--- |
| 任务终态之后（`_run_goal` 结束：`task.completed` / `stopped` / `error` / 反思 `task_completed` 判定；或 Routine 兜底 `resolution` 回填之后） | 在 `_run_goal` 结束后 `asyncio.create_task(extractor.extract(...))`，**不阻塞任务返回**（新增耗时 < 5 ms；LLM 提炼 ≤ `extract_timeout_s`）。**已实现（规则版）**：`_run_goal` 正常收尾处调度 `_schedule_experience_extraction()`，用户取消（`stopped`）、`voice_partial`、`proactive_watch` 与 `enabled=false` 时跳过；异常路径不抽取 |
| 每次任务段只提取一次 | 以 `run_id` / segment key 去重；同一段不会因多次事件重复入库。**已实现**：同目标 + 同步骤摘要走合并（`seen += 1`），同目标 + 不同步骤并存并给旧卡记 1 次矛盾 |
| 显式命令 | `skydive-agent experience add --file card.yaml`、`experience feedback <id>` |
| **反馈回写（已实现）** | 任务结束后对**本次被注入**的卡片回写：成功 → `success_after_hint += 1`、置信度 +0.10；同失败码（且步骤匹配）的 `failure_lesson` → `contradictions += 1`、置信度 −0.20，连续 2 次矛盾自动 `retired`；无关失败只刷新 `last_used`。按 `run_id` 幂等（重试不重复计数）；回写失败只记日志，不影响任务结果（§5.4 / §8） |
| 失败注入 / 回归环境 | `[experience] enabled=false` 或环境变量 `SKYDIVE_EXPERIENCE=off` 时完全跳过 |

### 5.2 准入过滤（防噪声入库）

| 规则 | 说明 |
| :--- | :--- |
| 至少 1 个真实动作动词 | 白名单：`open_app / open_url / click / double_click / right_click / drag / scroll / type / press / hotkey / stroke / mouse_down / mouse_up / circle / ellipse`（`tool: bash` 可计）；仅 `say / done / noop / wait / clear / pen / marker / label / caption / escalate` 的段**不记录**（例如 `Mhmm.` + `noop` + `task_completed=true`） |
| 排除半句与早动 | `source="voice_partial"`、`early_partial` 段不单独入库（其最终输入的成功段会正常记录） |
| 取消不入库 | `CANCELLED` / `Stopped`（用户主动取消）不算成功或失败经验 |
| 成功判定 | 反思 `task_completed=true` **且** 至少 1 个 `ok=true` 的动作；`say` 回答类纯问答任务不生成操作经验（可生成 `preference`） |
| 失败判定 | 非取消、未完成或兜底失败；`failure_code` 必须来自失败分类法；有 `DivergenceRecord` 时带 `divergence_id` |
| 成功但有失败动作 | 记为 `outcome.result="partial"`（不建 success_playbook，仅记录失败教训） |
| 排除应用 | 前台应用 / 域名命中 `exclude_apps` → 直接跳过（不记录、不检索） |
| 敏感内容 | 不存密码/验证码/剪贴板/二维码；`secret: true` 字段与命中 `redact_patterns` 的文本替换为 `***`；不复制截图，仅存 `frames/` 相对路径 |

### 5.3 提炼流水线

> **实现状态（v0.11）**：第 1 步「规则阶段」已实现（`agent/experience_extractor.py`，零 LLM、纯规则）；第 2 步「LLM 提炼阶段」已实现（`refine_card_with_llm()` / `ExperienceExtractor.extract_async()`：一次低思考调用 + JSON 校验 + 一次重试，超时/异常/非法 JSON 降级为规则半成品，`llm_calls`/`tokens` 入审计）；第 3 步「合并去重」的**存储侧**（`ExperienceStore.upsert_card()`）已实现；反馈回写已实现（v0.5）。

1. **规则阶段（必跑，纯本地 < 10 ms）**
   - 从 `events.jsonl` 取该 run 的 `user_input`（最终输入）、`fast_action` / `routine_action`、`reflection`、`routine.*`、`bash` 区间（复用 `HistoryStore` 读取接口；记录 `events_idx` 区间）；
   - 归一化目标 → `goal_pattern`（去标点/语气词/空白；数字、引号内容、URL、文件名参数化为 `{n}` `{keyword}` `{url}` `{file}`）；
   - `scope`：从动作与现场推断（`open_app` 的 app 名 → `apps/bundle_ids`；`open_url` 的 host → `domains`；`frontmost_app` → `apps`；`platform` 取当前平台）；
   - 动作摘要：只保留 `verb + 目标描述`（`click` 用锚点文字 / 窗口相对 `rel`，**不存裸像素坐标**；`type` 的参数还原为 `{slot}`）；`say/done/noop/wait` 过滤；
   - 结果与失败：`outcome`、失败步骤、失败码（从 `routine.assert_failed` / `DivergenceRecord.failure.code`）；
   - 证据引用：`trace_ref`、`events_idx`、失败/成功帧、`divergence_id`；
   - 输出“结构化半成品”（没有自然语言要点/教训），写为 `source: rule`（若 `extract = "rules"` 或 LLM 失败则直接入库）。
2. **LLM 提炼阶段（`extract = "hybrid" | "llm"`，后台、低思考、一次调用）**
   - 输入：规则半成品 + 压缩后的动作/结果摘要（≤ ~1200 tokens，不含截图、不含原始 `say` 闲聊、已脱敏）+ 当前脚本（如有）；
   - 输出：严格 JSON（类似 `ReflectionDecision`）：`{kind, playbook[], failure_lesson, do_not[], preconditions, aliases[], confidence_hint}`；带 JSON 校验与一次重试；
   - 超时/不可用/非法 JSON → 降级使用规则半成品入库（不丢记录、不报错、不阻塞）；
   - 预算记录：`llm_calls`、`tokens` 写入 `experience.recorded` 事件审计；`extract="rules"` 时 0 次 LLM。
3. **合并去重（upsert）**——**存储侧已实现**（`ExperienceStore.upsert_card()`）：匹配键 = `normalize(goal_pattern)` + 排序后的 `scope.apps`/`domains` + 平台 + `kind`；步骤相似度用「步骤摘要集合」的 Jaccard（≥ 0.6 视为同一步骤 → 合并），否则并存并给旧卡记 1 次矛盾；置信度按 §5.4 公式重算。
   - 匹配键：`normalize(goal_pattern)` + 排序后的 `scope.apps`/`domains` + 平台；
   - 命中已有卡片且 `kind` 相同、步骤摘要 Jaccard ≥ 0.6 → 合并：`seen += 1`、`last_seen` 更新、`evidence` 追加最新引用（保留最近 3 条）、`confidence` 重算（§5.4）、`playbook/failure_lesson` 仅在语义一致时取更具体者；
   - 同一匹配键但步骤/结论不同 → 不覆盖：`preconditions` 不同则并存；否则新建卡片并给旧卡片记 1 次矛盾（`contradictions += 1`，置信下降）。

### 5.4 置信度公式（透明、可解释）

```
confidence = clamp(
    0.55                                  # 初始
  + 0.10 * success_after_hint             # 注入后被验证有效（上限 0.92）
  + 0.03 * min(seen - 1, 4)               # 重复出现（最多 +0.12）
  - 0.20 * contradictions                 # 被证伪（≥ 2 次 → 自动 retired）
  - 0.05 * floor(days_since_last_used/30) # 长期未使用衰减（每天按整数月扣）
  , 0.05, 0.92)
```

- 失败教训（`failure_lesson`）的“有用”反馈：若注入了该教训的任务不再出现同一步骤同一失败码 → `success_after_hint += 1`；
- 若注入了该教训的任务仍以相同失败码、同一步骤失败 → `contradictions += 1`；
- 应用改版导致大范围失败时由矛盾衰减自然退场；再次成功会重新建立新卡片。

> **实现说明（v0.5）**：回写时置信度按 §5.4 的系数**相对当前值**调整（成功 +0.10、矛盾 −0.20，截断到 0.05–0.92），而不是从 0.55 基数重算——否则一张被证伪的卡第一次矛盾就会跌破注入阈值（0.50），永远攒不到第 2 次矛盾而无法自动退役。
>
> **矛盾计数归属**：只有反馈回写会累加 `contradictions`。§5.3 合并去重的「同目标不同步骤」并存分支**不再**给旧卡记矛盾——那一次失败已经被同一轮的反馈回写记过一次，两处都记会让卡片一次失败就退役。

### 5.5 存储、原子写、上限与保留

| 项 | 规则 |
| :--- | :--- |
| 路径 | `runs/<desktop_memory_id>/experiences/experiences.json`（默认 `runs/desktop/experiences/experiences.json`；随 `context.persistent_desktop_memory` 开关） |
| 快照格式 | `{schema: "routine.experience.store/v1", updated_at, items: [ExperienceCard…]}`；JSON 数组按 `updated_at` 倒序 |
| 写入 | 临时文件 + `os.replace` 原子替换；每次写前把旧文件复制为 `experiences.json.bak`（最近 1 份；若旧主文件不可解析则不轮换，避免用坏快照覆盖可用 `.bak`）；并发写用文件锁（`fcntl.flock` / 进程内互斥）串行化，CLI 与后台提取互不覆盖。维护接口（CLI `edit`/`delete`、Admin API `PATCH`/`DELETE`）复用同一锁与写入流程；`--dry-run` / `?dry_run=true` 不写快照、不生成 `.bak`、不创建锁与审计文件。只读命令（`list` / dry-run / API GET）遇到损坏主文件也不改名 `.corrupt`，仅在写入/恢复路径执行隔离改名 |
| 审计流水 | `experiences/experience_events.jsonl`（只追加）：`recorded / updated / merged / retired / feedback / promoted / forgotten`；手工编辑写 `experience.updated`（含 `changes` 字段级 old/new、`delta_confidence`、`actor`），删除写 `experience.forgotten`（含 `id / kind / goal_pattern / actor`，批量逐条） |
| 维护编辑 | 可编辑字段：`kind / status / goal_pattern / aliases / preconditions / playbook / failure_lesson / do_not / scope / confidence`（或 `stats.confidence`）；`id / schema / created_at / updated_at / source / outcome / evidence / redaction` 等其余字段只读；无变化不写盘；成功编辑更新 `updated_at`；`kind=failure_lesson` 需 `failure_lesson` 非空、`kind=success_playbook` 至少 1 条 `playbook` |
| 上限 | 活跃卡片 ≤ 500（`max_records`）；单应用 ≤ 30（`max_per_app`）；TTL 90 天（`ttl_days`）无使用记录 → 降权并 retire |
| 清理 | 超限时先 retired，再按 `confidence` 最低 + `last_seen` 最旧淘汰；`prune --dry-run` 先展示计划（**已实现**：§10.1 `experience prune`，`--apply` 写入 `experience.cleanup` 审计） |
| 文件损坏 | 读取解析失败 → 尝试 `.bak`（可读则回退加载）；仍失败时：写入/恢复路径把坏文件改名为 `experiences.json.corrupt` 并从空库启动；只读命令与 dry-run 不改名、保持原文件不动并返回空库；上述路径均记录 warning 日志，`doctor` 的 `snapshot_json` 检查报 error（不写审计事件） |
| 脱敏 | 入库前统一过 `redact()`：`secret: true` 槽位、`redact_patterns` 正则、疑似密码/验证码/银行卡/密钥的字符串 → `***`；`redaction.applied=true` 记录被脱敏字段路径（**已实现**：`redact_text()/redact_card()`，提取器 / `add` / `import` 入库前调用，注入装配前再调用一次，见 §7.5） |

---

## 6. 检索（Retrieve）

### 6.1 查询构造（零 LLM，目标延迟 < 10 ms）

- 触发点：最终输入进入 `submit_text` 时（或 `_run_goal` 入口）；**不对 `voice_partial`、`proactive_watch`、routine 回放调用**；
- 归一化：NFKC、小写、去标点/语气词、空白折叠；用 `asr_alias` 卡片的 `aliases` 做别名展开（把「打开计算机应用」映射为规范化目标串）；
- 范围线索：复用 `parser.py` 的**按平台应用词表**（上游 v0.2.1 为 `_INSTANT_APP_KEYWORDS` / `_INSTANT_APPS_BY_TARGET`，每个目标平台一张）与 `_INSTANT_SITES`（站点与平台无关）；同时取当前 `frontmost_app` 作为弱线索（**已实现**：`context/frontmost_app.py` 的 `detect_frontmost_app(target)`——macOS 取 `CGWindowListCopyWindowInfo` 首个 layer-0 窗口的 owner，Windows 取前台进程名，Linux/Android 与远程 target 返回 `None`；runtime 首步注入传入 `inject_for_query(frontmost_app=…)`，命中得 0.7 弱范围分）；
- **`target` 参数（已实现）**：`build_query()` / `retrieve()` / `inject_for_query()` 接受 `target`（`macos|windows|linux|android|auto`），用于①选择该平台的应用词表（“打开记事本”在 Windows 命中 Notepad、在 macOS 不命中）②把卡片的 `scope.platform` 与**目标平台**比对（显式传入的 `platform` 优先，其次 target，最后宿主平台）。runtime 注入时传 `self._resolved_target()`，CLI `--target` 与 Admin API `?target=` 同样生效；
- 查询对象：`{normalized_goal, tokens, alias_expansions, app_hints, domain_hints, platform}`。

### 6.2 候选过滤

1. `status == active`；
2. 平台匹配（`scope.platform` 为空或等于当前平台）；
3. 范围匹配：`scope.apps/bundle_ids/domains` 为空（通用）或与 `app_hints/domain_hints/frontmost_app` 有交集；**若卡片限定应用而线索完全不匹配 → 排除**；
4. `confidence >= min_confidence`（默认 0.45）；
5. 未过期（`updated_at` 在 TTL 内或 `last_used` 在 TTL 内）；
6. 排除命中 `exclude_apps` 的应用；
7. 同一目标按 kind 去重，最多保留 4 条：1 条 `success_playbook` + 1 条 `failure_lesson` + 1 条 `asr_alias`/`env_note` + 1 条 `preference`（与 §6.3 / §7.2 的 Top 4 候选窗口一致）。

### 6.3 评分公式

```
score = 0.45 * text_sim            # 目标/别名/关键词相似度（默认 BM25 + 字符 3-gram Jaccard；optional 本地 embedding 余弦）
      + 0.20 * scope_match         # 应用/域名命中 1.0；通用 0.5；仅 frontmost 弱线索 0.7
      + 0.25 * confidence          # 卡片置信度
      + 0.10 * recency             # exp(-days_since_last_used / 30)
      + 0.10 * alias_boost         # 命中 aliases 精确匹配 +0.10（封顶总分 1.0）
```

- `text_sim` 取 `max(BM25归一化分, 字符 n-gram Jaccard)`；别名精确命中时 `text_sim = 1.0`；
- 排序取 `score` 降序；`score < 0.35` 丢弃；
- 排序后取前 `max_candidates = max_inject + 1 = 4` 条作为**注入候选窗口**（3 个注入位 + 1 条溢出候选，装配规则见 §7.2）；第 5 名及以后不进入本次注入装配，不参与截断/丢弃判定；
- `experience search --top N` 只影响命中列表的展示条数，不改变注入候选窗口；
- 返回 `ExperienceHit {experience_id, score, breakdown{text_sim, scope_match, confidence, recency, alias_boost}, matched_by[]}`，供 `--explain` 与事件审计。

### 6.4 索引与性能

- 进程内缓存：启动/首次使用时加载 `experiences.json`，建立轻量倒排（token → id）与别名表；文件 `mtime/size` 变化才重载（每次检索前 `stat`，< 0.1 ms）；
- 500 卡片以内纯 Python 检索 ≤ 10 ms（单次）；不用每次调 LLM；
- `embedding = "local"` 为可选增强（onnxruntime 小模型），默认 `off`。

### 6.5 与上游 v0.2.1 的集成点

> 本节记录经验记忆与上游 `MiG-NJU/MiniSkydive` v0.2.1（合并自 `19013b5..5af5911`）的耦合点，避免后续同步时踩坑。
>
> **v0.14 补充（2026-12-28）**：上游又推进 66 个提交（`5af5911..ea82529`，含 Windows `.vbs→.bat`、多屏 bounds 传播、ASR sibling profile 隔离、TTS barge-in 与 `SpeechOutputEngine`、麦克风队列溢出、`coord_space` 进 prompt、MCP post-action 结果保留、Win32 naive-timestamp 保护、Windows 伴侣 UI 玻璃态与 i18n 复审）。本分支已把这些提交合并进来（`a7299dc`），冲突集中在 3 个文件并按「保留双方」解决：`agent/runtime.py`（经验检索/注入钩子 + 上游 `frame_retention_from_config`）、`api/server.py`（`/v1/experiences*` 维护端点 + 上游 ASR profile / TTS 导入）、`config.py`（`[experience]` 段 + 上游新增 `[tts]` 段）。上游对经验记忆无破坏性改动；新增的 `[tts]` 配置段与 `[experience]` 段互不影响，`load_config` 同时加载两段。

| # | 上游变化 | 对经验记忆的影响 | 本仓库的处理 |
| :---: | :--- | :--- | :--- |
| 1 | **平台化 system prompt**：`agent/prompts.py` 新增 `build_system_prompt(target)`，`SHARED_SYSTEM_PROMPT = build_system_prompt("macos")`；`memory.set_system_prompt()` 支持热切换（`prefix_epoch` 递增并触发预填充） | 经验块仍只进**动态用户消息**，不改 Message 0 → 前缀缓存不受影响；但“system prompt 字节一致”不再等于“全平台同一串” | 注入断言改为对比 `build_system_prompt(rt._resolved_target())`（平台无关）；经验块位置不变（`Step:` 行后） |
| 2 | **按平台的应用词表**：`actions/parser.py` 用 `_INSTANT_APP_KEYWORDS` / `_INSTANT_APPS_BY_TARGET` 取代单一 `_INSTANT_APPS` | 范围线索必须跟着目标平台走，否则 Windows 目标会拿到 macOS 的应用名（“访达→Finder”），平台专属卡片永远命中不了 | §6.1 的 `target` 参数贯穿 `build_query/retrieve/inject_for_query`；`scope.platform` 与目标平台比对 |
| 3 | **本地 API 跨站防护**：`api/security.py` 的 `LocalOriginGuard` 中间件覆盖全部路由（含 WebSocket），新增 `[server] allowed_hosts / allowed_origins` | 经验维护 API（`GET/PATCH/DELETE /v1/experiences*`）自动获得同源 / DNS 重绑定防护 | 保留自身的 `_is_loopback_request`（客户端回环校验），与中间件形成双层防护；非回环请求由中间件直接 403 |
| 4 | **测试重组**：24 个零散测试文件折叠为 13 个模块套件（`test_runtime_and_watch.py`、`test_api_and_session.py` 等） | 上游 WebSocket 测试原本只收 10 个事件，新增经验事件会把 `task.completed` 挤出窗口 | 放宽该窗口到 40 并注明原因；经验测试独立命名（`test_experience_*.py`），不并入上游套件 |
| 5 | **VAD 兜底**：`make_vad("silero")` 加载失败回退 EnergyVAD；安装脚本不再因 silero-vad 安装失败而中断 | 与经验记忆无直接耦合，但影响“任务是否真的跑起来”，进而影响提炼样本量 | 记录在 §14 的观察项 |
| 6 | `HistoryStore` 事件流（`user_input / fast_action / reflection / screenshot / bash`） | 证据区间引用与提炼输入 | 新增 `HistoryStore.event_seq` 供 `evidence.events_idx` 引用；提炼器直接使用 runtime 内存中的 `ActionResult`，避免二次解析 |
| 7 | **上游 66 提交增量**（`5af5911..ea82529`）：Windows `.vbs→.bat`、多屏 bounds 传播、ASR sibling profile 隔离、TTS `SpeechOutputEngine` + barge-in、麦克风队列溢出、`coord_space` 进 prompt、MCP post-action 结果保留、Win32 naive-timestamp 保护、companion UI 玻璃态与 i18n 复审 | 与经验记忆无耦合，但改了 `agent/runtime.py`、`api/server.py`、`config.py`——正是经验记忆接线的三个文件；上游新增 `[tts]` 配置段 | 已合并（`a7299dc`），冲突按「保留双方」解决：经验钩子与上游修复同时保留；`load_config` 同时加载 `[tts]` 与 `[experience]`；经验测试保持独立命名不与上游套件冲突；合并后本地 487 passed / 2 skipped |

---

## 7. 注入（Inject）

### 7.1 注入位置与硬约束

| 位置 | 是否注入 | 说明 |
| :--- | :---: | :--- |
| 首步 `[MODE: FAST_ACTION]` 用户消息（`runtime.py:1104` `fast_user_text` 拼装处，`step == 1`） | ✔ | 仅最终输入任务（`source ∈ {voice, text, api}`）；在 `Goal:/Step:` 行后追加「相关经验」块 |
| 反思后换策略的首个 fast 步（`from_reflect` 后仅当策略与首轮不同且首轮未注入过？） | 视需要 | v1 仅在首步注入一次；若首步之后超过 `max_fast_burst` 进入新 burst 且任务尚未结束，可**最多再注入 1 次**（同类卡片不重复）；由 `inject_max_times_per_run = 1` 控制，默认 1 |
| `SHARED_SYSTEM_PROMPT`（`agent/prompts.py`） | ✘ **禁止** | 必须保持跨调用字节一致以命中 vLLM 前缀缓存；经验块只能进动态用户消息 |
| `voice_partial` 早动（`early_partial`） | ✘ | 避免延迟与噪声；half-sentence 不做检索 |
| `proactive_watch`（屏幕变化触发） | ✘ | 无用户目标，不注入 |
| Routine 回放（`routine_running`） | ✘ | 0-LLM 主路径不读经验库；不增加耗时与不确定性 |
| Routine 兜底（`escalate` → `seed_context`） | ✔ | `seed_context.experience_hints` 最多 2 条相关 `failure_lesson`/`playbook`（脱敏、带 id 与置信度，≤ 600 字符）——**已实现**：`build_experience_hints()`（见 §12 行 6）与 `RoutineRunner` 构造 `seed_context` 时的接入（`routines/runner.py::_experience_hints()`） |

### 7.2 渲染格式与预算

**硬预算**：候选窗口 `max_candidates = 4`（= `max_inject + 1`：**3 个注入位 + 1 条溢出候选**）；最多注入 `max_inject = 3` 条，整块 ≤ `max_inject_chars = 600` 字符（约 150–220 tokens）；单卡摘要 ≤ `max_card_chars = 180` 字符；按 `score` 从高到低装配。

**候选窗口（Top 4）**

- 按 §6.3 评分降序取前 4 条进入注入装配：前 3 条占注入位，第 4 条作为**溢出候选**参与预算判定；
- 第 5 名及以后不进入本次装配（属于正常“未入选”，**不计为丢弃**，不产生丢弃文案）；`experience search --top N` 只影响展示条数，不改变候选窗口；
- 窗口内不足 4 条时按实际条数装配（1–3 条可全部注入；预算不足时同样按下述规则截断或整条丢弃）。

**装配规则（按 score 降序逐条处理，维护 `kept` = 已注入行数与已用预算；首尾声明先扣减）**

1. **整行可容纳**：整行 `- [前缀 · 置信 x.xx] 摘要` 放得下且 `kept < max_inject` → 整行注入，继续处理下一条；
2. **末行截断（截断分支）**：整行放不下、但 `kept < max_inject`，计算本行最大可用长度
   `max_line = max_inject_chars − len(header) − len(footer) − 2 − Σ已保留行长度 − kept`
   （`2` 为首尾声明各 1 个换行、`kept` 为已保留行及其分隔换行占用的字符数；即保证 `header\n<已保留行>\n<本行>\nfooter` 整块 ≤ 600）；
   若摘要还能保留 ≥ `min_partial_chars = 16` 个字符 → 把摘要截短为「`摘要[:budget] + "…（已截断）"`」后注入（`…（已截断）` 计入该行长度），记 `trimmed_card` 与 `trimmed_chars = 原摘要长度 − 保留摘要长度`；此时预算贴顶，继续看下一条是否触发整条丢弃。若截短摘要去掉尾部标点后剩余字符 < `min_partial_chars`，视为「缩短后仍不够」，按规则 3 整条丢弃；
3. **整条丢弃（丢弃分支）**：命中以下任一情况时，**从该条起**候选窗口内所有更低分卡片全部整条丢弃——不写入注入块、不占注入位，记 `dropped_count`、`dropped_from`、`dropped_ids`：
   - 还有注入位但「连缩短后的行也放不下」：本行摘要预算 < `min_partial_chars`（或缩短后/去尾标点后摘要不足 `min_partial_chars` 或为空）；
   - 注入位已满（`kept = max_inject`）或预算已满，且下一条候选的**整行**放不下（缩短也放不下）；
4. **仅因 3 条上限未入选（不算丢弃）**：`kept = max_inject` 或预算已满时，若下一条候选的整行仍放得下 → 只是超过「最多注入 3 条」上限，`dropped_count` 保持 0，不产生“丢弃”文案；
5. 达到 `kept = max_inject` 或处理完候选窗口即结束；命中为空时不注入任何内容。

**不变量与记账**

- 最终块长 ≤ `max_inject_chars`（600）；每行要么是完整卡片行，要么是「前缀 + 缩短摘要 + `…（已截断）`」；**整条丢弃的卡片在注入块中不出现任何字符**（前缀与摘要都不写入）；
- 开头声明「【相关经验 · 仅供参考，以当前画面为准】」与结尾声明「（若当前界面与经验不符，……）」始终保留，截断/丢弃不得删改；
- 装配结果与 `experience.injected` 事件必须带上可观测字段：`candidates`（候选窗口条数，≤ 4）、`injected`（写入块的行数）、`raw_chars`（候选窗口整行原文 + 首尾声明）、`chars`（最终块长）、`trimmed_card` / `trimmed_chars`、`dropped_count` / `dropped_from` / `dropped_ids`；
- 调试预览与 `experience search --explain` 使用同一套文案，不裸给「已截断」三个字：
  - 仅截断（无丢弃）：`已注入 3 条 · 600 / 600 字符 · 已截断（原文 635 字符）`
  - 截断 + 整条丢弃：`已注入 3 条 · 丢弃 1 条 · 600 / 600 字符 · 已截断（原文 825 字符）`
  - 截断 + 整条丢弃的提示行：`⚠ 已触发 600 字符预算截断：第 3 条摘要截去 41 字符；第 4 条低分卡片（用户偏好 · 置信 0.64）整条丢弃、未注入。候选原文 825 字符 → 注入 3 条 600 字符；「…（已截断）」之后的内容与整条丢弃的卡片不会进入首步提示，完整内容见经验库卡片。`
  - 未触发截断/丢弃（前 3 条整行都放得下）：保持 `已注入 N 条 · x / 600 字符`，不追加任何「已截断」或「丢弃」提示。

**模板（中文；英文环境用对应英文模板，保持同样语气）**

```text
【相关经验 · 仅供参考，以当前画面为准】
- [成功×{seen} · 置信 {confidence:.2f}] {playbook 摘要 或 failure_lesson 摘要}
- [失败×{seen} · 置信 {confidence:.2f}] {failure_lesson 摘要}
- [别名 · 置信 {confidence:.2f}] 「{alias}」≈「{goal_pattern 示例}」
（若当前界面与经验不符，请忽略经验并重新观察当前截图；不要跳过断言与确认）
```

**渲染规则**

- `success_playbook`：取 `playbook` 前 2 条 + 必要时 `do_not` 1 条；`failure_lesson`：取 `failure_lesson` + `do_not` 1 条（若有）；`asr_alias`：只渲染「别名 ≈ 目标」一行；`env_note`/`preference`：单行；
- 禁止把 `evidence` 帧路径、`events_idx`、内部 id 长串塞进提示（可保留短 `id` 供事件审计，不占提示字符；默认不显示 id）；
- 若卡片 `confidence < 0.6`，在行尾加 `（低置信）`，并排在高置信之后；
- 提示块必须带「仅供参考，以当前画面为准」与「若不符请忽略」声明；
- 若检索为空：不添加任何占位文字（保持首步提示与原来完全一致）。

### 7.3 示例注入文本（真实形态）

```text
【相关经验 · 仅供参考，以当前画面为准】
- [成功×5 · 置信 0.82] 打开应用：直接 open_app「计算器」，比 cmd+space 更稳（不会切输入法）；执行后用 wait_for 前台应用确认，不要固定 wait 1000
- [失败×3 · 置信 0.71] B 站搜索：改版后「搜索」输入框移到顶部栏 rel≈[0.35,0.06]，旧锚点 rel=[0.64,0.12] 会点空；AX 拿不到网页输入框时走 ROI/OCR，不要按 cmd+f
（若当前界面与经验不符，请忽略经验并重新观察当前截图；不要跳过断言与确认）
```

**示例 D：Top 4 候选 → 第 3 条截断 + 第 4 条整条丢弃（原文 825 → 600 字符）**

```text
【相关经验 · 仅供参考，以当前画面为准】
- [成功×9 · 置信 0.84] 批量重命名分两步走：先 dry-run 列出每个文件的「旧名 → 新名 → 金额 → 月份」映射，……（整行 190 字符，完整保留）
- [失败×5 · 置信 0.72] 下载目录里很容易出现「发票.pdf」「发票(1).pdf」同名或近名文件；……（整行 186 字符，完整保留）
- [环境备注 · 置信 0.69] 扫描件 PDF 的文本层为空，……超过 300dpi 的图先缩到 1600…（已截断）
（若当前界面与经验不符，请忽略经验并重新观察当前截图；不要跳过断言与确认）
```

- 第 1、2 条整行保留（190 + 186 字符）；第 3 条摘要 178 → 137 字符（`trimmed_chars = 41`），加前缀与 `…（已截断）` 后该行 162 字符，整块正好 600 字符；
- 第 4 条 `[用户偏好 · 置信 0.64]` 整行 189 字符：注入位已满且预算已贴顶，**整条丢弃**——注入块里不出现它的前缀与摘要；记账 `candidates=4, injected=3, chars=600, raw_chars=825, trimmed_card=3, trimmed_chars=41, dropped_count=1, dropped_from=4`；
- 对应提示行：`⚠ 已触发 600 字符预算截断：第 3 条摘要截去 41 字符；第 4 条低分卡片（用户偏好 · 置信 0.64）整条丢弃、未注入。……`；
- 对比：若只命中 3 条（窗口内没有第 4 条溢出候选），第 3 条摘要 178 → 137 字符（截去 41 字符），整块 635 → 600 字符，`dropped_count = 0`，只出现截断提示。

### 7.4 使用记录与反馈回写

1. 注入时在 run 上下文记 `injected_experiences: [ids]`，追加 `experience.injected {run_id, step, ids[], candidates, injected, dropped_count, dropped_from, dropped_ids[], trimmed_card, trimmed_chars, raw_chars, chars, query}` 事件；
2. 任务终态由 `ExperienceExtractor.feedback(...)` 回写：
   - 任务成功（`task_completed=true` 且动作验证通过）：每条被注入卡片 `success_after_hint += 1`、`last_used` 更新、`confidence` 重算；
   - 任务失败且失败码/步骤与某条 `failure_lesson` 的 `failure_code/step` 相同：该卡片 `contradictions += 1`、置信下降；连续 2 次矛盾 → `retired`；
   - 失败但与注入卡片无关（如 ASR 噪声、权限问题）：不改置信度，只记 `last_used`；
   - 追加 `experience.feedback {id, outcome, delta_confidence, reason}`；
3. 反馈回写失败（文件锁冲突等）记日志但不影响任务结果。

### 7.5 防锚定与安全边界

- 经验是**建议**，不是规则：不改变断言、`on_failure`、破坏性确认、`verified` 门禁；
- 每次注入强制带「以当前画面为准」声明；低置信默认过滤，`< 0.5` 不注入；
- 不注入裸像素坐标（`playbook` 中的锚点只写 `rel`/文字/窗口限定）；不注入未经 `events.jsonl` 证据支撑的无源内容；
- 注入块不含 secret、不含用户隐私文本（入库时已脱敏，注入前再过一次 `redact()` 金丝雀检查）。

---

## 8. 反馈、升级与生命周期

```
          记录（rule / llm / human）
                    │
                    ▼
   ┌──────────┐  反馈回写（+成功 / -矛盾 / 衰减）   ┌─────────────┐
   │  active  │◀──────────────────────────────────│  active     │
   └────┬─────┘                                    └──────┬──────┘
        │ 同目标连续成功 ≥2 且步骤一致（Jaccard ≥0.7）        │ contradictions ≥2 或 confidence < 0.25 或 TTL 到期
        ▼                                                 ▼
┌────────────────────┐                              ┌──────────┐
│ promoted_to_routine│──进入 RoutineCompiler 候选──▶│ retired  │（保留审计，不再检索/注入；人工可 restore）
└────────────────────┘   （draft → 人审 → 回归门禁）    └──────────┘
```

| 规则 | 默认值 | 说明 |
| :--- | :---: | :--- |
| 升级为 routine 候选 | 连续成功 ≥ 2 次、归一化动作序列一致度 ≥ 0.7 | **已实现（经验侧）**：`stats.success_streak ≥ promote_after_successes` 且合并时 `step_similarity ≥ promote_consistency`（默认 0.70）且过 24h 静默期 → 状态 `promoted_to_routine`，写 `<experience dir>/candidates/<id>.json`（`routine.candidate/v1`，`status: draft`、`verified: false`），追加 `experience.promoted` 审计与事件；`RoutineCompiler` 消费草稿（lint + 回归门禁 + 人审）已实现（`routines/compiler.py`） |
| 别名升级 | `asr_alias` 出现 ≥ 2 次且由成功任务验证 | 合并进 `RoutineRouter` 归一化别名表（需 lint 拒绝过短/歧义词） |
| 退役阈值 | `contradictions ≥ 2`（**已实现**：反馈回写累计到 2 次即 `retired`，退役后不再被检索/注入）或 `confidence < 0.25` 或超过 TTL 未使用（后两条由 `experience prune --apply` 执行，见 §10.1） | 状态 `retired`；`experience forget` 可物理删除 |
| 人工纠正 | `experience feedback <id> --wrong` / `--helpful` | 直接调整置信度与备注，写审计事件；`--wrong` 两次自动 retired |
| 冲突解决 | 新经验与旧卡片步骤不一致 | 按 `preconditions` 并存（**已实现**：并存分支不累加矛盾计数，矛盾只由反馈回写累计）；无前提区分时新卡片 `superseded` 旧的或两者都降权（取较新者为默认，审计记录） |
| 静默期 | 新记录 24 小时内不参与升级 | 避免单次偶发成功被过早升级（**已实现**：`created_at` 距今不足 24 小时不触发 promotion，`success_streak` 照常累计） |

---

## 9. 配置项（`[experience]`，建议）

```toml
[experience]
enabled = true
dir = "experiences"              # 位于 runs/<desktop_memory_id>/ 下
extract = "hybrid"               # rules | hybrid | llm
extract_timeout_s = 12.0
async_extract = true             # 终态后台提炼，不阻塞任务返回
inject_first_step = true
inject_max_times_per_run = 1     # 单次任务最多注入 1 次（首步）
max_inject = 3                   # 最多注入 3 条
max_candidates = 4               # 注入装配候选窗口（默认 max_inject + 1：3 注入位 + 1 溢出候选）
max_inject_chars = 600
max_card_chars = 180
min_partial_chars = 16           # 末行截断时摘要至少保留的字符数；不足则该条起整条丢弃
min_confidence = 0.45            # 检索过滤阈值
inject_min_confidence = 0.50     # 注入过滤阈值（低于则只检索不注入）
initial_confidence = 0.55
ttl_days = 90
max_records = 500
max_per_app = 30
promote_after_successes = 2
promote_consistency = 0.70
exclude_apps = []                # 如 ["Banking", "1Password", "com.apple.Passwords"]
redact_patterns = []             # 追加正则
embedding = "off"                # off | local
llm_extra_call = true            # false 时等同 extract="rules"
```

---

## 10. CLI 规格（`skydive-agent experience ...`）

> 遵循项目 CLI 风格：子命令分组、丰富 `--help`、彩色分级输出（`--color=auto|always|never`）、`--json`、`--dry-run`、逐步进度与可操作错误提示（哪个字段/文件 + 为什么 + 怎么改）。
>
> **实现状态（v0.8）**：已实现 `experience list / search / show / add / edit / feedback / stats / doctor / forget / prune / export / import`（`delete` 为 `forget` 的别名）；`prune` 默认只预览、`--apply` 才写入（退役到期/矛盾/低置信卡片 + 超限淘汰，审计 `experience.cleanup`）；`export` 产出 `routine.experience.export/v1`（`--anonymize` 去掉证据路径与别名）；`import` 按 §5.3 匹配键合并（冲突未加 `--merge` 退出码 3，重复导入幂等）。已实现命令共享公共参数 `--config PATH`、`--runs-dir DIR`、`--memory-id ID`、`--json`、`--color=auto|always|never`、`--no-color`；写命令支持 `--dry-run` 与 `--lock-timeout SECONDS`（默认 10）。`--help` 的 `EPILOG` 含可复制示例。

### 10.1 子命令与参数

| 命令 | 用途 | 关键参数 |
| :--- | :--- | :--- |
| `experience list` | 列出卡片（只读，不创建目录/文件） | `--kind K` `--app APP` `--status active|retired|promoted_to_routine|superseded` `--min-confidence F` `--sort confidence|recent|seen` `--target macos\|windows\|linux\|android`（按平台过滤 + 检索词表）`--limit N`（默认 20，范围 1–500）`--offset N`（默认 0）`--json` |
| `experience edit <id>` | 按字段编辑卡片（校验 + 差异 + 原子写 + 审计；`--dry-run` 只预演） | `--confidence F` `--status S` `--kind K` `--goal-pattern TEXT` `--precondition TEXT` `--playbook TEXT`（可重复，整体替换；`""` 清空）`--failure-lesson TEXT` `--do-not TEXT`（可重复）`--alias TEXT`（可重复；`""` 清空）`--app APP` `--bundle-id ID` `--domain DOMAIN` `--platform PLATFORM` `--dry-run` `--lock-timeout S` `--json` |
| `experience search <query>` | 用真实检索引擎测试命中，并输出注入装配预览（§7.2） | `--app APP` `--top N`（默认 5，仅影响命中列表展示条数，不改变 Top 4 注入候选窗口）`--explain`（展开评分分解、`matched_by` 与截断/整条丢弃提示）`--json`（含 `inject_preview{candidates, injected, dropped_count, dropped_from, dropped_ids, chars, raw_chars, truncated, trimmed_card, trimmed_chars}`） |
| `experience show <id>` | 查看完整卡片、证据与最近反馈 | `--json` |
| `experience add --file <json\|yaml>` | 人工新增卡片（`source: human`；按 schema 校验、缺省字段自动补全、kind 必填校验） | `--dry-run` `--json`（YAML 需安装 PyYAML，否则提示改用 JSON） |
| `experience feedback <id>` | 手工反馈（`--helpful` 置信度 +0.10；`--wrong` 矛盾 +1、置信度 −0.20，两次自动退役） | `--helpful` / `--wrong` 二选一；`--note "..."`；`--dry-run` `--json` |
| `experience forget <id> | --app APP | --all`（别名 `experience delete`） | 物理删除（写 `.bak` + 审计；`--dry-run` 只预览） | `--yes`（`--app/--all` 批量必需；非交互缺 `--yes` 退出码 3）`--dry-run` `--lock-timeout S` `--json` |
| `experience prune` | 按 TTL / 矛盾 / 低置信 / 上限预览或执行清理与退役 | `--dry-run`（默认只预览）`--apply` `--lock-timeout S` `--json` |
| `experience export <path>` | 导出卡片与统计（`routine.experience.export/v1`） | `--anonymize`（去掉证据路径与别名）、`--json` |
| `experience import <path>` | 导入并合并（按匹配键 upsert；冲突需 `--merge`，退出码 3） | `--merge` `--dry-run` `--lock-timeout S` `--json` |
| `experience stats` | 汇总：数量按 kind/status、平均置信度、Top 应用、最旧/最新卡片、审计计数（记录/更新/反馈/删除） | `--json` |
| `experience doctor` | 自检：目录/权限、JSON 可解析、`.bak` 可用性、上限与过期数量、索引加载耗时、exclude_apps 生效（**只读，不改名/不写盘**） | `--json` |

> `--app` 过滤规则（`list` / `forget --app`）：归一化后精确匹配，或提示词长度 ≥ 3 时做不区分大小写子串匹配（如 `chrome` 命中 `Google Chrome`）；显式空串/过短提示不匹配任何卡片，避免 `experience forget --app ""` 误删全部卡片。

### 10.2 输出示例

**`experience list`（彩色表格）**

```text
经验库：runs/desktop/experiences/experiences.json · 共 18 条（活跃 16 · 退役 2，上限 500）
ID                           KIND              STATUS    CONF  SEEN  GOAL / 摘要
exp_20261221T212046_7c1a9f   success_playbook  active    0.82  5     打开{app} — 直接 open_app…
exp_20261222T141530_3d5b2c   failure_lesson    active    0.71  3     打开B站搜索{keyword} — 改版后「搜索」在顶部栏…
exp_20261221T211512_9a0e4b   asr_alias         active    0.70  2     打开{app} — 「打开计算机应用」≈「打开{app}」
显示第 1–18 条 / 筛选后 18 条 / 库内 18 条
提示：编辑 `skydive-agent experience edit <id> --help` · 删除 `skydive-agent experience delete <id> --dry-run` · 机器可读 `--json`
```

**`experience edit exp_... --confidence 0.90 --status retired --dry-run`**

```text
预演（未写入）：将更新 exp_20261221T212046_7c1a9f（2 个字段）
  · status: "active" → "retired"
  · confidence: 0.82 → 0.90
提示：去掉 --dry-run 以写入；写入前旧快照自动备份为 runs/desktop/experiences/experiences.json.bak。
运行中的 runtime 下一次首步检索会按 mtime 自动重载经验库。
```

去掉 `--dry-run` 后首行变为 `✓ 已更新 …（2 个字段）`，并追加 `已写入：…`、`旧快照备份：…` 与验证提示（`skydive-agent experience list --json`）；字段值无变化时输出 `✓ 无需修改：<id> 的字段值没有变化（未写入文件）`。列表整行替换用 `--playbook`/`--alias`/`--do-not`/`--app` 重复传入，传空字符串（如 `--alias ""`）清空列表。

**`experience delete exp_... --dry-run` / `experience forget --all --yes`**

```text
预演（未写入）：将删除 1 条经验卡片
  · exp_20261221T212046_7c1a9f · success_playbook · status=active · conf=0.82 · 打开{app}
提示：去掉 --dry-run 执行删除；删除前旧快照自动备份为 runs/desktop/experiences/experiences.json.bak。
```

```text
错误 · NEEDS_CONFIRM · 退出码 3
  位置：runs/desktop/experiences/experiences.json · 字段 yes
  原因：批量删除需要确认：将删除 5 张经验卡片（全部卡片）
  怎么改：将删除 5 条（全部卡片）；确认后加 --yes 执行，或先用 --dry-run 预览。非交互环境不会弹出询问。
```

（`--all` / `--app` 批量删除按规格 §8.2：非交互环境缺 `--yes` 返回退出码 3；`--dry-run` 始终只预览。）

**`experience search "打开计算机应用" --app Calculator --explain`**

```text
查询：归一化 "打开计算机应用" → 别名展开 "打开计算器" · app_hints=[Calculator]
命中 2 条（耗时 2.4 ms）

1) exp_20261221T211512_9a0e4b  asr_alias   score 0.93  conf 0.70
   breakdown: text_sim=1.00(alias) scope=1.00 conf=0.70 recency=1.00 alias=+0.10
   matched_by: [alias:打开计算机应用, app:Calculator]
2) exp_20261221T212046_7c1a9f  success_playbook  score 0.78  conf 0.82
   breakdown: text_sim=0.62 scope=1.00 conf=0.82 recency=0.96 alias=0.00
   matched_by: [keyword:打开, app:Calculator]
```

当命中 ≥ 4 条且预算不足时，搜索输出末尾追加注入装配预览（不新增命令；`--top` 只影响上面的命中列表，不改变 Top 4 候选窗口）：

```text
首步注入预览：已注入 3 条 · 丢弃 1 条 · 600 / 600 字符 · 已截断（原文 825 字符）
  ⚠ 已触发 600 字符预算截断：第 3 条摘要截去 41 字符；第 4 条低分卡片（用户偏好 · 置信 0.64）整条丢弃、未注入
```

> 字段口径见 §7.2；未触发截断/丢弃时只显示 `已注入 N 条 · x / 600 字符`。`--json` 的 `inject_preview`（`candidates / injected / dropped_count / dropped_from / dropped_ids / chars / raw_chars / truncated / trimmed_card / trimmed_chars`）与上述数字一致。

**`experience prune --dry-run`**

```text
将处理 2 条（未执行；加 --apply 才会写入）：
  retire  exp_..._old1  TTL 112 天未使用（> 90 天）
  retire  exp_..._old2  contradictions=2（≥ 2）
  keep    exp_..._ok3  置信 0.82 · 最近使用 2 天前
上限检查：活跃 18 → 16 / 500 · 单应用 ≤ 30 · TTL 90 天 → 无需淘汰
提示：确认后加 --apply 执行（写入前自动备份 .bak 并追加 experience.cleanup 审计）；机器可读加 --json
```

`--apply` 后首行变为 `✓ 已清理：退役 2 条 · 删除 0 条 · 保留 16 条`，并追加 `已写入：… · 备份：…` 与 `审计：experience.cleanup 已追加到 …`；没有可清理卡片时输出 `无需清理：0 条需要处理（未写入文件）`，不产生 `.bak` 与审计。超限淘汰时逐条列出 `delete  exp_...  单应用 Calculator 超限（31 / 30）` 或 `delete  exp_...  总数超限（501 / 500）`。

**`experience export runs/backup/experiences.json --anonymize`**

```text
✓ 已导出 18 张卡片 → runs/backup/experiences.json（12.3 KB · 已匿名化（去掉证据路径与别名））
格式：routine.experience.export/v1 · 导出时间：2026-12-27 18:40:00
提示：迁移到另一台机器：`skydive-agent experience import runs/backup/experiences.json --dry-run` 先预览
```

导出文件结构：`{schema:"routine.experience.export/v1", exported_at, anonymized, store, stats{library_total,active,retired,by_kind,by_status,avg_confidence,top_apps,expired,max_records}, items[ExperienceCard…]}`；`--anonymize` 把 `aliases`、`evidence.trace_ref`、`evidence.frames` 清空，不改动线上快照。

**`experience import runs/backup/experiences.json --dry-run` / `--merge`**

```text
预演（未写入）：新增 3 张 · 合并 1 张 · 冲突 0 张（共 4 张）
来源：runs/backup/experiences.json → runs/desktop/experiences/experiences.json
  add     exp_a  success_playbook  整理下载目录里的发票
  merge   exp_b  failure_lesson    打开{app}
提示：去掉 --dry-run 执行导入（写入前自动备份 .bak 并追加审计）
```

```text
错误 · NEEDS_CONFIRM · 退出码 3
  位置：runs/desktop/experiences/experiences.json · 字段 merge
  原因：导入冲突：1 张卡片与库内已有卡片匹配（未加 --merge）
  怎么改：加 --merge 按匹配键合并导入（幂等），或先用 --dry-run 预览冲突清单
```

（`--merge` 按 §5.3 匹配键合并：置信度 / `seen` / `success_after_hint` / `contradictions` 取较大者、内容取较新卡片，重复导入同一文件幂等不膨胀；写入追加 `experience.recorded`（新增）与 `experience.updated`（`reason: import_merged`），并轮换 `.bak`。）

### 10.3 退出码与错误规范

| 退出码 | 含义 |
| :---: | :--- |
| `0` | 成功 |
| `1` | 未找到（id 不存在 / 删除目标为空）或执行失败 |
| `2` | 用法或配置错误（参数冲突、YAML/JSON 解析失败、schema 校验失败） |
| `3` | 冲突/保护（导入冲突未加 `--merge`、非交互环境 `forget --all` 缺 `--yes`） |

**错误提示必须包含「位置 + 原因 + 怎么改」**，例如：

```text
错误：经验卡片校验失败（routines/experiences/incoming.yaml:12）
  字段 `kind` = "success_tip" 不受支持
  允许值：success_playbook | failure_lesson | asr_alias | env_note | preference
  怎么改：把 kind 改为 success_playbook，并补充 playbook（2–4 条）；或运行 `experience add --help` 查看模板
```

`--json` 模式：成功输出 `{schema:"skydive.cli/v1", ok:true, data, meta:{command, version, ts, trace_id, elapsed_ms}}` 到 stdout（字段与 PRD-20 §7.1 一致）；错误输出同信封 `{schema:"skydive.cli/v1", ok:false, data:null, error:{code, message, path, field, hint}, meta}` 到 **stderr**，退出码与 `error.code` 对应：`NOT_FOUND`→1；`VALIDATION_ERROR` / `SCHEMA_INVALID` / `USAGE_ERROR` / `CONFIG_*`→2；`NEEDS_CONFIRM` / `LOCKED`→3；`PERMISSION_DENIED`→5；`EXECUTION_FAILED`→1。`LOCKED` 消息在 POSIX 附带持锁 pid，Windows 仅给出锁文件路径。人类可读错误固定三行：`错误 · CODE · 退出码 N` + `位置：…` + `原因：…` + `怎么改：…`。

### 10.4 Admin API 维护入口（与 CLI 共享 service · 仅本机回环）

沿用 `api/server.py` 的 `_is_loopback_request`：非回环请求返回 `403` + `PERMISSION_DENIED`。响应统一使用 PRD-20 §7.1 信封 `{schema:"skydive.api/v1", ok, data, error?, meta:{trace_id, ts}}`，错误对象固定五字段 `{code, message, path, field, hint}`；HTTP 状态码：200 / 400（`VALIDATION_ERROR`、`SCHEMA_INVALID`）/ 403（`PERMISSION_DENIED`）/ 404（`NOT_FOUND`）/ 423（`LOCKED`）/ 500（`EXECUTION_FAILED`）。

| 方法与路径 | 对应 CLI | 关键参数 / Body | 成功 `data` |
| :--- | :--- | :--- | :--- |
| `GET /v1/experiences` | `experience list`（带 `q` 参数等价 `experience search` 检索） | `q` / `query`、`kind`、`app`、`status`、`min_confidence`、`sort`、`limit`（默认 50，1–500）、`cursor`（或 `offset`）、`explain` | `{mode:"list"|"search", items[], total, library_total, limit, offset, next_cursor, status_counts, filters, store}`；搜索模式下每条 item 附带 `hit{experience_id, score, breakdown, matched_by}` |
| `GET /v1/experiences/{id}` | `experience show <id>` | — | `{card, store, last_feedback}` |
| `PATCH /v1/experiences/{id}` | `experience edit <id>` | JSON Body：可编辑字段（`kind / status / goal_pattern / aliases / preconditions / playbook / failure_lesson / do_not / scope / confidence` 或 `stats.confidence`）+ 可选 `dry_run: true`；不可变字段返回 400 且 `field` 指向该字段 | `{id, changed, dry_run, changes{field:{old,new}}, card, store, backup?}` |
| `DELETE /v1/experiences/{id}` | `experience delete <id>` / `experience forget <id>` | `?dry_run=true` 预演 | `{id, deleted, dry_run, card, store, remaining, backup?}` |
| `POST /v1/experiences/{id}/feedback` | `experience feedback <id>` | JSON Body：`{"outcome": "helpful"\|"wrong", "note": "..."}` | `{id, outcome, action, delta_confidence, reason, confidence, status, card, store}` |

示例（编辑预演）：

```bash
curl -s -X PATCH http://127.0.0.1:8790/v1/experiences/exp_20261222T170800_4a1b2c \
  -H 'Content-Type: application/json' \
  -d '{"confidence": 0.90, "status": "retired", "dry_run": true}'
```

```json
{"schema":"skydive.api/v1","ok":true,"data":{"id":"exp_20261222T170800_4a1b2c","changed":true,"dry_run":true,"changes":{"confidence":{"old":0.82,"new":0.9},"status":{"old":"active","new":"retired"}},"card":{"schema":"routine.experience/v1","id":"exp_20261222T170800_4a1b2c","kind":"success_playbook","status":"retired","stats":{"confidence":0.9}},"store":"runs/desktop/experiences/experiences.json"},"meta":{"trace_id":"tr_20261222T152001_a1b2c3","ts":"2026-12-22 15:20:01"}}
```

- 写操作与 CLI 共用文件锁、原子写、`.bak` 与 `experience_events.jsonl` 审计（`actor: "api"`）；`dry_run` 不触碰磁盘（不写快照 / 不建 `.bak` / 不建锁与审计文件；损坏快照上也不改名 `.corrupt`）。
- `kind` / `app` 在 list 与 search 模式下都作为**严格过滤条件**生效（`app` 规则同 §10.1 注）；`sort` 仅 list 模式生效，search 模式按检索 score 降序；`filters` 回显实际应用的过滤条件。
- 搜索模式（`q` / `query`）默认只检索 `status=active` 且 `confidence ≥ [experience].min_confidence`（默认 0.45）的卡片；显式传 `status` 时按该状态检索（支持 `retired` 等历史卡片），显式传 `min_confidence` 时覆盖检索阈值（可放宽到 0.00 或收紧）。
- 典型错误：`404 NOT_FOUND`（`field:"id"`，`hint` 提示用 `GET /v1/experiences` 或 `experience list` 查可用 id）、`400 SCHEMA_INVALID`（如 `confidence` 超出 0.00–1.00）、`423 LOCKED`（另一进程持锁）、`403 PERMISSION_DENIED`（非回环请求）。
- 当前交互服务 `:8790` 沿用回环校验（无独立 Bearer token）；PRD-20 §9 的 daemon `:8791` + Bearer token 方案仍为规划。
- `POST /v1/experiences/{id}/feedback` 已实现（v0.7）：`helpful` → 置信度 +0.10；`wrong` → 矛盾 +1、置信度 −0.20，连续两次自动 `retired`；非法 `outcome` 返回 400 `VALIDATION_ERROR`，未知 id 返回 404 `NOT_FOUND`。

---

## 11. 事件清单（新增 `EngineEvent.type`）

| 事件 | 关键字段 | 触发时机 |
| :--- | :--- | :--- |
| `experience.injected` | `run_id, step, ids[], candidates, injected, dropped_count, dropped_from, dropped_ids[], trimmed_card, trimmed_chars, raw_chars, chars, query, hits` | 首步（或 seed_context）注入前 |
| `experience.recorded` | `id, kind, confidence, source, llm_calls` | 新卡片入库后 |
| `experience.updated` | `id, delta_confidence, seen, reason, changes?, actor?` | 合并 / 反馈更新后；手工编辑（CLI `edit` / Admin API `PATCH`）写 `changes{field:{old,new}}`、`delta_confidence`（如有）与 `actor` |
| `experience.retired` | `id, reason, contradictions?` | 自动或人工退役 |
| `experience.feedback` | `id, outcome, delta_confidence, reason`（`reason`: `task_succeeded` / `same_failure_code` / `different_failure`） | 任务终态回写反馈（已实现：runtime 后台回写 + `experience_events.jsonl` 审计） |
| `experience.forgotten` | `id, kind, goal_pattern, actor`（批量逐条） | 手工删除后（CLI `forget/delete` / Admin API `DELETE`）写入 `experience_events.jsonl` |
| `experience.promoted` | `id, routine_candidate` | 升级为 routine 候选时（**已实现**：runtime 后台抽取触发 promotion 后写 `experience_events.jsonl` 并发出 `experience.promoted {id, routine_candidate, success_streak}`） |
| `experience.cleanup` | `retired, deleted, kept` | `prune` / 超限清理后（CLI 写 `experience_events.jsonl`） |

> 运行时事件写当前会话 `events.jsonl`；CLI 的操作同时写 `runs/<memory_id>/experiences/experience_events.jsonl`。

---

## 12. 代码改动清单

| # | 位置 / 新模块 | 改动 |
| :--- | :--- | :--- |
| 1 | `context/experience_store.py` | 卡片/存储 schema、加载与索引（BM25 + 别名表 + 范围）、`retrieve()` 评分（**`target` 参数：按平台取应用词表 + 平台比对**，见 §6.5）；已实现 `snapshot_dict()/save()` 原子写 + `.bak` + 文件锁 + 审计、`get()/replace_card()/remove_card()/replace_cards()`、`locked_experience_store()`、**`upsert_card()`（匹配键 + 步骤相似度合并 / 并存）**、**`recompute_confidence()`（§5.4 公式）**、**`record_feedback()`（成功涨分 / 同失败码记矛盾 / 两次矛盾退役）**、**`redact_text() / redact_card()`（启发式密码/验证码/银行卡/密钥 + `redact_patterns` + secret 槽位值 → `***`，并记 `redaction.fields`）**；`prune/export/import` 的存储侧读写复用 `save()` 与锁（见行 15） |
| 2 | 新增 `agent/experience_extractor.py` | **已实现（规则版 + LLM 提炼阶段 + promotion）**：终态非阻塞抽取（准入过滤 §5.2 + `goal_pattern` 归一化 + 无坐标动作摘要 + scope 推导 + 落库审计 + `experience.recorded/updated` 事件）、**`derive_failure_code()`（同失败码匹配用的稳定失败码）**、**入库前 `redact_card()`（secret 槽位值 + `redact_patterns` 脱敏）**、**`build_refinement_messages() / apply_refinement() / refine_card_with_llm()` / `extract_async()`（§5.3 第 2 步：一次低思考调用 + 严格 JSON 校验 + 一次重试，超时/异常/非法 JSON 降级规则半成品；`llm_calls`/`tokens` 入审计；`extract="rules"` 或 `llm_extra_call=false` 零 LLM）**、**`success_streak` + `_promotion_ready()`（§8 连续成功 ≥ 2 且步骤一致度 ≥ 0.70 + 24h 静默期 → `promoted_to_routine` + 草稿 + `experience.promoted`）** |
| 3 | `agent/runtime.py:1104` 附近 | `fast_user_text` 首步拼装 `experience_hint`（仅最终输入任务、`step==1`、`source∈{voice,text,api}`、非 watch/partial）；不改 `prompts.py` |
| 4 | `agent/runtime.py` `_run_goal` | **已实现**：入口生成检索 query；run 上下文记 `injected_experiences`；任务正常收尾后 `asyncio.create_task()` 调度抽取（取消 / `voice_partial` / `proactive_watch` 跳过）——`extract="hybrid"|"llm"` 且 `llm_extra_call=true` 走 `extract_async()` 做一次 LLM 提炼（失败降级规则卡），否则走纯规则 `extract()`；随后对被注入卡片回写反馈（成功涨分 / 同失败码记矛盾 / 两次矛盾退役），并追加 `experience.recorded`（含 `source` / `llm_calls` / `tokens` / `fallback`）/ `experience.updated` / `experience.feedback` / `experience.promoted` 事件 |
| 5 | `agent/runtime.py:583` `submit_text` | 任务开始执行零 LLM 检索（< 10 ms）；记录 `experience.injected`（若命中） |
| 6 | `routines/state.py` / `runner.py`（状态机规格） | **经验侧已实现**：`context/experience_inject.build_experience_hints(store, goal, …)` 产出 `seed_context.experience_hints`（最多 2 条相关 `failure_lesson` / `success_playbook`，格式 `<摘要>（失败×N / 成功×N · 置信 0.71 · <id>）`，经 `redact_text` 脱敏，整列 ≤ 600 字符，超预算末条以 `…（已截断）` 截短、剩余不足 16 字则跳过）；**已由 routines 包接入**：`RoutineEscalation.to_seed_context()` 输出 `divergence_id` / `experience_hints`，`RoutineRunner._experience_hints()` 调用该 helper，兜底完成后回填 `routine.divergence/v1` 的 `resolution` |
| 7 | `agent/prompts.py` | **不改**（保持 system prompt 字节一致）；可选在 `FAST_OUTPUT` 等常量里保留不动 |
| 8 | `types.py:87` | `EngineEvent.type` 追加 §11 事件字面量 |
| 9 | `config.py` / `config.toml` | 新增 `[experience]` 配置段（§9） |
| 10 | `cli.py` + 新增 `cli_experience.py` | 注册 `experience` 子命令组（§10）；已实现 `list / search / show / add / edit / feedback / stats / doctor / forget(delete) / prune / export / import`，统一 `--json`（`skydive.cli/v1` 信封）、`--color`、退出码与错误三要素 |
| 11 | `api/server.py` | 已实现 `GET /v1/experiences`（list/search）、`GET /v1/experiences/{id}`、`PATCH /v1/experiences/{id}`（edit）、`DELETE /v1/experiences/{id}`（forget/delete）；列表/检索支持 `target`（按目标平台过滤 + 取该平台应用词表，见 §6.5）；仅 loopback 可访问（沿用 `_is_loopback_request`，并叠加上游 `LocalOriginGuard`）；`POST /v1/experiences/{id}/feedback`（**已实现**：手工反馈 helpful/wrong） |
| 12 | `routines/compiler.py` | **已实现（经验侧 → routine 草稿）**：`candidate_to_script()` 把 promotion 候选 `<experience dir>/candidates/<id>.json`（`routine.candidate/v1`，`status: draft`、`verified: false`）编译为 `routine.script/v1` 草稿（步骤摘要 → 动作步骤；覆盖层/按住噪声跳过；`goal_pattern` 占位符 → `params`）；`compile_candidate()` 依 §7.5 门禁顺序跑 `lint → dry_run → regression → human_review`（无 reviewer 时 `human_review` 为 `pending`、**不自动 verified**；`risk=high` 需 `confirm_high_risk`）；`publish_result()` 写 `<routines dir>/<id>.json`（verified）、`.history/<id>/v1.draft.json`、`tests/<id>/<case_id>.json` 并追加 `revisions.jsonl` 的 `approve` / `apply` 条目。静态回归门禁对比 dry-run plan 与 `expect.actions`（完整 fixture 回放执行器已实现：`routines/regression.py`；`RoutineRunner` 已可执行回放） |
| 13 | `routines/matcher.py` | 合并 `asr_alias` 表进触发词归一化（lint 规则同 trigger：拒绝 1–2 字/重叠） |
| 14 | `context/experience_store.py`（或独立 `context/experience_inject.py`） | `build_inject_block(candidates)`：按 §7.2 装配 Top 4 候选——整行保留 / 末行截断为 `…（已截断）` / 从该条起整条丢弃低分卡片；返回 `{text, chars, raw_chars, candidates, injected, trimmed_card, trimmed_chars, dropped_count, dropped_from, dropped_ids}`，不变量与记账字段见 §7.2 |
| 15 | 新增 `context/experience_maintenance.py` | CLI 与 Admin API 共享维护 service：`list_experience_cards / get_experience_card / apply_card_changes / edit_experience / delete_experience / delete_experiences / resolve_experience_store_path / MaintenanceError`（五字段错误 + 退出码/HTTP 状态映射、可编辑字段白名单、scope 合并、dry-run、审计、锁冲突映射）+ **`write_back_feedback()`（按 `run_id` 幂等 + `experience.feedback` 审计）** + **`prune_experiences()`（TTL / 矛盾 / 低置信退役 + `max_per_app` / `max_records` 淘汰；`experience.retired` / `experience.forgotten` / `experience.cleanup` 审计）**、**`export_experiences()`（`routine.experience.export/v1`，`--anonymize`）**、**`import_experiences()`（按匹配键合并、冲突 `NEEDS_CONFIRM` 退出码 3、幂等）** |
| 16 | 新增 `context/frontmost_app.py` | **已实现**：`detect_frontmost_app(target)` 取宿主前台应用名作为弱范围线索（macOS `CGWindowListCopyWindowInfo` 首个 layer-0 owner、Windows 前台进程 basename、其他平台与远程 target 返回 `None`，永不抛错）；runtime `_inject_first_step_experience` 传给 `inject_for_query(frontmost_app=…)` |

---

## 13. 验收测试用例（E1–E17）

| # | 用例 | 期望 |
| :--- | :--- | :--- |
| E1 | 仅有 `say/noop` 的噪声“成功段”（如 `Mhmm.` + `task_completed=true`） | 不生成任何经验卡片；`experience.recorded` 不触发；`stats` 不变 |
| E2 | 用户 Esc 取消的任务 / `voice_partial` 早动段 | 不入库 |
| E3 | 有真实动作且 `task_completed=true` 的任务 | ✅ 规则版已实现：生成 `success_playbook`（含 `goal_pattern/scope/playbook/evidence/stats`）；`events_idx` 区间正确；`confidence≈0.55` |
| E4 | 断言失败的 `escalate` 任务（有 `DivergenceRecord`） | ⚠️ 部分：规则版已实现 `failure_lesson`（`outcome.result="failed"`、`failure_code`、`failure_lesson`）；`evidence.divergence_id` 与兜底轨迹回填待 Routine 接入 |
| E5 | 提炼 LLM 超时 / 返回非法 JSON | ✅ 已实现：规则半成品始终可用；`refine_card_with_llm()` 在严格 JSON 校验失败时重试一次（`llm_calls=2`），仍失败或超时 / 异常时降级使用规则半成品并以 `source: rule` 入库（不丢记录、不阻塞、不抛错）；成功时 `source: llm`，`llm_calls` / `tokens` 写入 `experience.recorded` 事件与审计；`extract="rules"` 或 `llm_extra_call=false` 时 0 次 LLM 调用 |
| E6 | 任务返回延迟 | 异步提炼开启时，`_run_goal` 返回耗时不因经验提取增加 > 5 ms（mock extractor 可控延迟时验证不等待） |
| E7 | 检索 `打开计算机应用`（`asr_alias` 存在）+ `--explain` | 别名卡片排第一（`matched_by` 含别名）；候选窗口取评分前 4 条（Top 4）、实际注入 ≤ 3 条、渲染块 ≤ 600 字符；`score < 0.35` 被丢弃；`exclude_apps` 应用完全不返回 |
| E8 | 注入位置 | 仅出现在首步 `fast_user_text`（`step==1`、最终输入）；`voice_partial`、`proactive_watch`、routine 回放不注入；`SHARED_SYSTEM_PROMPT` 字节不变（hash 与注入前一致） |
| E9 | 注入声明与脱敏 | ✅ 已实现：提示块以「相关经验 · 仅供参考，以当前画面为准」开头且以「若不符请忽略…」结尾；`redact_text()/redact_card()` 在提取器 / `add` / `import` 入库前与注入装配前把 `secret: true` 槽位值、`redact_patterns` 与疑似密码/验证码/银行卡/密钥串替换为 `***`（`redaction.applied=true` + `fields`）；`secret.canary` 值不出现在提示、事件、卡片、CLI 输出 |
| E10 | 反馈回写 | ✅ 已实现：注入后任务成功 → `success_after_hint+1`、置信度上升；注入后失败码与步骤与教训一致 → `contradictions+1`、置信下降；连续 2 次矛盾 → `retired` 且不再被检索/注入；无关失败只刷新 `last_used`；按 `run_id` 幂等 |
| E11 | 合并去重 | ✅ 存储侧已实现：同 `goal_pattern + scope + kind` 且步骤摘要相似（Jaccard ≥ 0.6）→ 只保留 1 张卡片，`seen=2`、`evidence` 保留最近引用；步骤不同则并存并给旧卡记 1 次矛盾 |
| E12 | 升级 promotion | ✅ 已实现（经验侧）：连续成功 2 次（`stats.success_streak ≥ promote_after_successes`）且合并时动作摘要 Jaccard ≥ `promote_consistency`（0.70）且过 24h 静默期 → 状态 `promoted_to_routine`、写 `<experience dir>/candidates/<id>.json`（`routine.candidate/v1`，`status: draft`、`verified: false`）、审计与 runtime 事件 `experience.promoted {id, routine_candidate, success_streak}`；步骤不一致（相似度 < 0.70 的合并）、矛盾反馈与 `wrong` 反馈把 streak 归零；升级后卡片不再被检索/注入；`RoutineCompiler` 消费候选已实现（`routines/compiler.py`） |
| E13 | ASR 别名 | `asr_alias` 入库后被检索命中；`RoutineRouter` 归一化使用该别名；lint 拒绝 1–2 字别名 |
| E14 | 上限与清理 | ✅ 已实现：超过 `max_records`（500）/ `max_per_app`（30）/ TTL 90 天 / `contradictions ≥ 2` / `confidence < 0.25` → `prune --dry-run` 给出计划不写盘（无 `.bak` 无审计）；`--apply` 退役（`experience.retired`）并淘汰低置信 + 最久未用（`experience.forgotten`）、写 `experience.cleanup` 审计；`.bak` 保留 |
| E15 | CLI 规格 | 已实现子命令 `list / edit / forget(delete)` 的 `--json` 输出可解析且字段一致；退出码 0/1/2/3 正确；`edit --dry-run` / `delete --dry-run` 不写盘；`forget --all` / `--app` 缺 `--yes` 返回 3 并给提示；schema 错误输出含 path/field/允许值/怎么改（其余子命令为规划） |
| E16 | 并发与损坏恢复 | 后台提取与 CLI 同时写不产生半截 JSON（原子替换 + 锁）；主文件损坏时从 `.bak` 恢复，仍失败则改名 `.corrupt` 并从空库启动并报错提示（当前已覆盖 flock 锁冲突含 pid + 原子替换 / 损坏回退 / 只读不改名；后台提炼器与并发写入集成测试已补齐：`tests/test_experience_concurrency_e16.py` 并发运行 `ExperienceExtractor.extract` 与 CLI `edit_experience`，验证无半截 JSON/无丢卡/审计可解析） |
| E17 | 注入装配的末行截断与整条丢弃（§7.2） | 4 条长摘要候选（各约 170–180 字符）：注入 3 条，第 3 条缩短并以 `…（已截断）` 收尾（`trimmed_card=3`、`trimmed_chars` 等于被截去摘要字符数），第 4 条**整条丢弃**（`dropped_count=1`、`dropped_from=4`、`dropped_ids` 含第 4 条；注入块不含其前缀与摘要）；块长 ≤600 且首尾声明完整；meta / `experience.injected` 事件 / CLI 同时给出截断与丢弃文案。仅 3 条候选时 `dropped_count=0`（原文 635 → 600）；注入位已满但下一条整行仍放得下时不计丢弃 |
| E18 | 经验维护入口（CLI + Admin API） | `experience list` 过滤/排序/分页与 `GET /v1/experiences` 的 items/total/next_cursor 及错误五字段 envelope 一致；搜索模式按 `q/kind/app/status/min_confidence` 严格过滤（默认 active + 配置阈值，显式 `status`/`min_confidence` 覆盖）；`edit`（CLI 与 `PATCH /v1/experiences/{id}`）校验可编辑字段白名单与必填约束、`dry_run` 不写快照/备份/审计/锁、真实写入生成 `.bak` 与 `experience_events.jsonl` 的 `experience.updated`（含 `changes` / `delta_confidence` / `actor`）；`delete/forget`（CLI 与 `DELETE`）审计 `experience.forgotten`；文件锁冲突返回 `LOCKED`（退出码 3 / HTTP 423）；Admin API 仅回环（非回环 403 `PERMISSION_DENIED`）；缺失 id 返回 `NOT_FOUND`（退出码 1 / HTTP 404）；只读/dry-run 遇损坏快照不改名 `.corrupt` |
| E19 | 目标平台感知的范围线索（上游 v0.2.1 按平台词表） | `build_query/retrieve/inject_for_query` 的 `target` 参数选择该平台的应用词表：「打开记事本」在 Windows 命中 Notepad 卡片、在 macOS 不命中；「打开访达」只在 macOS 命中 Finder；卡片 `scope.platform` 与目标平台比对（平台无关卡片始终可见）；CLI `--target` 与 Admin API `?target=` 行为一致；runtime 按 `resolved_target()` 注入对应平台的卡片 |
| E20 | 维护入口完整性（CLI + Admin API） | `experience search` 返回真实检索命中与首步注入装配预览（`inject_preview` 含 candidates/injected/dropped_*/chars/raw_chars/truncated/trimmed_*）；`show` 输出完整卡片 + 证据 + 最近反馈；`add --file` 按 schema 校验（kind 必填）、`--dry-run` 零写入、写入生成 `.bak` 与 `experience.recorded` 审计；`feedback --helpful/--wrong` 调整置信度（+0.10 / 矛盾+1 −0.20，两次自动退役）；`stats` 汇总数量/平均置信度/Top 应用/审计计数；`doctor` 只读自检（目录/快照/备份/上限/过期/加载耗时）且不修改文件；Admin API `POST /v1/experiences/{id}/feedback` 与 CLI 行为一致 |
| E21 | 清理与导入导出（`prune / export / import`） | `prune` 默认只预览（无写入 / 无 `.bak` / 无审计）；`--apply` 后到期、`contradictions ≥ 2`、`confidence < 0.25` 的活跃卡片退役；超 `max_per_app` / `max_records` 时按 `confidence` 最低 + `last_seen` 最旧淘汰并写 `experience.retired` / `experience.forgotten` / `experience.cleanup` 审计；`export` 产出 `routine.experience.export/v1`（含 stats + items），`--anonymize` 清空 `aliases` 与 `evidence.trace_ref/frames` 且不改线上快照；`import` 新增卡片写 `experience.recorded`，冲突未加 `--merge` 退出码 3（`NEEDS_CONFIRM`，dry-run 可预览冲突数），`--merge` 按 §5.3 匹配键合并（取较高置信 / 计数与较新内容，重复导入幂等）并写 `experience.updated (reason: import_merged)`；损坏 / 缺字段的导入文件返回 `SCHEMA_INVALID`（退出码 2）且 `field` 指向具体字段 |
| E22 | 兜底 `seed_context.experience_hints`（经验侧） | ✅ 已实现 helper：`build_experience_hints()` 用真实检索取前 2 条相关 `failure_lesson` / `success_playbook`（忽略 `asr_alias` / `env_note` / `preference`、已退役与低于 `inject_min_confidence` 的卡片）；每条含「失败×N / 成功×N · 置信 x.xx · id」；经 `redact_text` 脱敏（密码 / 验证码 / `redact_patterns`）；整列 ≤ `max_chars`（默认 600），超预算末条截短为 `…（已截断）`、剩余不足 16 字跳过；无相关卡片返回 `[]`；支持 `app_hints` / `domain_hints` / `frontmost_app` / `target`。`RoutineRunner` 构造 `seed_context` 时已接入该 helper（`routines/runner.py`） |

---

## 14. 分阶段落地与指标

| 阶段 | 内容 | 验收指标 |
| :--- | :--- | :--- |
| **P0 · 规则版经验台账（1–2 天）** | 仅规则提炼（无 LLM）：终态写结构化卡片（goal_pattern / scope / 动作摘要 / outcome / failure_code / evidence），首步注入 top 1–2 条动作要点；CLI `list / search / show / forget / stats` | 噪声/取消入库数 = 0；首步检索 < 10 ms；注入 ≤ 600 字符；同目标二次任务成功率相对基线提升；相同（失败码 + 步骤）重复次数下降 |
| **P1 · 混合提炼（3–5 天）** | 后台 LLM 生成 `playbook / failure_lesson / asr_alias / do_not / preconditions`；反馈回写与置信度；`seed_context.experience_hints`；CLI 全量（prune/doctor/export/import/feedback） | LLM 失败降级率 100% 可用；注入命中率与 `success_after_hint` 可统计；金丝雀脱敏测试通过 |
| **P2 · 升级与增强** | promotion → RoutineCompiler 候选；`asr_alias` 接入 Router 归一化；可选本地 embedding；`doctor` 与指标报表 | 升级候选全部经 lint + 回归门禁；经验→流程转化率有报表；无未审自动 verified |

---

## 15. 对技术方案文档的修订索引（本次已同步）

| 文档 / 章节 | 修订点 |
| :--- | :--- |
| `rpa-explained.html` §02 | 新增「经验记忆（Experience Memory）」块：四层定位、记录→检索→注入→反馈→升级链路、硬约束（不改进 system prompt、不进回放、仅首步候选 Top 4 / 注入 ≤3 条且 ≤600 字符）与规格链接 |
| `rpa-explained.html` §05 | 触发卫生补 `asr_alias` 别名归一化来源 |
| `rpa-explained.html` §07 | APA 落点补“经验记忆是 Routine 的上游漏斗” |
| `rpa-explained.html` §08 | 守卫条补经验注入边界、噪声/取消过滤、脱敏与 exclude_apps；代码落点新增经验规格卡片 |
| `rpa-architecture-animated.html` | 顶栏/页脚加「经验记忆规格」链接；场景 1 摘要与第 2/8 步补首步注入与异步提炼；场景 5 的 `seed_context` 补 `experience_hints`；组件卡新增「经验记忆」 |
| `routine-replay-state-machine.zh-CN.md` | 头关联本文档；`seed_context` 示例加 `experience_hints` |
| `routine-failure-injection-revision.zh-CN.md` | 头关联本文档；修订来源表增加 `experience`（promotion → draft 候选） |

> **v0.2 同步（2026-12-22）**：注入候选窗口由 Top 3 改为 **Top 4**（3 注入位 + 1 溢出候选），并补写「末行截断 / 整条丢弃」规则；已写入本规格 §6.2 / §6.3 / §7.2 / §7.3 / §7.4 / §9 / §10.1 / §10.2 / §11 / §12 / §13（E7、E17），并同步 `prd-00-overview.zh-CN.md`（S4、FR-603、NFR-01、文档地图）、`prd-20-maintenance-interface.zh-CN.md`（FR-M07 与 `experience search` 命令说明）、`rpa-pain-points-and-solutions.zh-CN.md`（工作流 D）、`rpa-explained.html` 与 `rpa-architecture-animated.html` 的 Top 4 文案。

> **v0.14 同步（2026-12-28）**：合并上游 66 个提交（`5af5911..ea82529`）到 `feature/experience-memory`（提交 `a7299dc`）——Windows `.vbs→.bat`、多屏 bounds 传播、ASR sibling profile 隔离、TTS `SpeechOutputEngine`/barge-in、麦克风队列溢出、`coord_space` 进 prompt、MCP post-action 结果保留、Win32 naive-timestamp 保护、Windows 伴侣 UI 玻璃态与 i18n 复审；冲突集中在 `agent/runtime.py`（经验检索/注入钩子 + 上游 `frame_retention_from_config`）、`api/server.py`（`/v1/experiences*` + 上游 ASR profile / TTS 导入）、`config.py`（`[experience]` + 上游 `[tts]`）三处，按「保留双方」解决；合并后本地 487 passed / 2 skipped（上游新增 89 个测试），模拟 Linux 宿主下经验相关 138 passed；同步 §6.5（新增上游增量行）。

> **v0.13 同步（2026-12-27）**：补齐兜底 `seed_context.experience_hints` 的经验侧 helper——`context/experience_inject.build_experience_hints()`（最多 2 条相关 `failure_lesson` / `success_playbook`，带 `失败×N/成功×N`、置信度与 id，`redact_text` 脱敏，≤ 600 字符预算，截断/跳过规则同注入装配）；`RoutineRunner` 构造 `seed_context` 时调用该 helper 仍待 routines 包；同步 §7.1、§12 行 6、§13（新增 E22）与 `prd-00-overview.zh-CN.md`（v1.7）。

> **v0.12 同步（2026-12-27）**：补齐 promotion 经验侧——`ExperienceStats` 新增 `success_streak`；`agent/experience_extractor.py` 新增 `_next_success_streak() / _promotion_ready()` 并在 `_persist_card()` 中更新 streak、过门槛后写 `routine.candidate/v1` 草稿（`context/experience_maintenance.write_routine_candidate()` → `<experience dir>/candidates/<id>.json`，`status: draft`、`verified: false`）、置 `promoted_to_routine`、追加 `experience.promoted` 审计；runtime 发出 `experience.promoted` 事件；`ExperienceStore.record_feedback()` 在矛盾 / `wrong` 时清零 `success_streak`；同步 §4.1、§8、§11、§12、§13（E12 ✅）与 `prd-00-overview.zh-CN.md`（v1.6）。

> **v0.11 同步（2026-12-27）**：补齐 LLM 提炼阶段——`agent/experience_extractor.py` 新增 `build_refinement_messages()`（紧凑输入 + 脱敏）、`apply_refinement()`（严格 JSON 字段校验 + 置信度截断 + 一致性检查）、`refine_card_with_llm()`（一次低思考调用 + 非法 JSON 重试一次；超时/异常/非法 JSON 降级为规则半成品，`llm_calls` / `tokens` 记账）与 `ExperienceExtractor.extract_async()`；runtime 终态抽取按 `extract` / `llm_extra_call` 选择 `extract_async()` 或纯规则 `extract()`，`experience.recorded` 事件与审计带 `source` / `llm_calls` / `tokens` / `fallback`；同步 §5.3、§12、§13（E5 ✅）。另：依赖核心 LLM 调用计数的既有测试改为显式 `extract="rules"`（LLM 提炼由 `tests/test_experience_llm_extract.py` 覆盖）。

> **v0.10 同步（2026-12-27）**：补齐 frontmost_app 弱线索——新增 `context/frontmost_app.py`（`detect_frontmost_app`，macOS Quartz / Windows 进程名 / 其余平台与远程 target 返回 `None`），runtime `_inject_first_step_experience` 把它作为 `frontmost_app` 传入 `inject_for_query`；同步 §6.1 与 §12（新增行 16）。

> **v0.9 同步（2026-12-27）**：补齐脱敏边界——`context/experience_store.py` 新增 `redact_text()` / `redact_card()`（密码/验证码/银行卡/API key/Bearer token 启发式 + `redact_patterns` + secret 槽位值；`redaction.applied` 与 `fields` 记录被脱敏字段路径），接入 `agent/experience_extractor.py`（`build_card`）、`experience add`、`experience import` 与 `context/experience_inject.py`（`build_inject_block` 渲染前再脱敏一次）；同步 §5.5、§12、§13（E9 ✅）。

> **v0.8 同步（2026-12-27）**：补齐维护入口的最后三条命令——CLI `experience prune / export / import`（service `prune_experiences / export_experiences / import_experiences`，审计 `experience.cleanup` / `experience.retired` / `experience.forgotten` / `experience.recorded` / `experience.updated`）；同步 §1、§5.5、§8、§10.1、§10.2、§12、§13（E14 ✅、新增 E21）与 `prd-20-maintenance-interface.zh-CN.md`（v1.5）、`prd-00-overview.zh-CN.md`（v1.5）。

> **v0.7 同步（2026-12-26）**：补齐维护入口的其余命令——CLI `experience search / show / add / feedback / stats / doctor`（`search` 用真实检索引擎并给出首步注入装配预览；`add` 按 schema 校验并支持 `--dry-run`；`feedback` 手工纠正 helpful/wrong；`stats` 汇总；`doctor` 只读自检）与 Admin API `POST /v1/experiences/{id}/feedback`；同步 §1、§10.1、§10.4、§12、§13（新增 E20）。

> **v0.6 同步（2026-12-26）**：补齐 **P1 平台化范围线索**与**上游 v0.2.1 集成点**——`target` 参数贯穿 `build_query / retrieve / inject_for_query`（按目标平台取应用词表、卡片平台与目标平台比对），runtime 传 `resolved_target()`，CLI `experience list --target`、Admin API `GET /v1/experiences?target=` 同效；新增 §6.5「与上游 v0.2.1 的集成点」小节（平台化 prompt / 按平台词表 / LocalOriginGuard / 测试重组 / VAD 兜底 / 事件流），并同步 §6.1、§10.1、§10.4、§12、§13（新增 E19）。

> **v0.5 同步（2026-12-26）**：补上 P0 反馈回写——`ExperienceStore.record_feedback()`（成功涨分 / 同失败码记矛盾 / 两次矛盾退役）、`experience_maintenance.write_back_feedback()`（按 `run_id` 幂等 + 审计）、runtime 终态回写钩子与 `experience.feedback` 事件、`derive_failure_code()` 稳定失败码；同步 §1、§5.1、§5.4（增量式置信度与矛盾计数归属）、§8、§11、§12、§13（E10 ✅）。

> **v0.4 同步（2026-12-26）**：补上记录侧规则版实现——`agent/experience_extractor.py`（准入过滤 §5.2 + 规则提炼 §5.3 + 落库审计）、`ExperienceStore.upsert_card()` / `recompute_confidence()`（§5.3 合并去重、§5.4 置信度公式）、runtime 终态非阻塞抽取钩子与 `experience.recorded` / `experience.updated` 事件（§5.1 / §11）；同步 §1 状态、§5.1、§5.3、§11、§12、§13（E3/E4/E5/E10/E11 标注实现状态）。LLM 提炼、反馈回写与升级仍为规划。

> **v0.3 同步（2026-12-22）**：补经验记忆维护入口并同步实现状态——本规格更新 §1、§5.5、§10.1、§10.2、§10.3、§10.4、§11、§12、§13（E15、E18）与 §15；同步 `prd-20-maintenance-interface.zh-CN.md`（v1.2：FR-M07、命令树、Admin API §9 经验行与回环写例外、M15/M17、变更记录）、`prd-00-overview.zh-CN.md`（v1.2：文档地图、FR-605、变更记录）与 `rpa-console.html`（经验库维护入口说明与模拟终端命令）。
