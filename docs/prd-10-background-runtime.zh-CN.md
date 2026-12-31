# 后台运行 PRD（PRD-10 · Background Runtime & Scheduler）

> 版本：v1.0 草案 · 日期：2026-12-22（**实现状态**：`daemon/` + `cli_daemon.py` 已落地——SQLite 状态库/迁移/损坏恢复、作业队列与租约、cron/interval/watch 调度、桌面独占锁与用户活动让位、抢占重排、崩溃恢复、通知与限流、控制 API（Bearer token）、`daemon/job/schedule` CLI 与自启动服务配置；验收 B1–B16 对应测试见 `tests/test_daemon.py`）  
> 关联：`docs/prd-00-overview.zh-CN.md`（总览）、`docs/prd-20-maintenance-interface.zh-CN.md`（维护接口）、`docs/routine-replay-state-machine.zh-CN.md`（回放状态机与抢占矩阵）、`docs/routine-failure-injection-revision.zh-CN.md`  
> 一句话：给 MiniSkydive 增加一个**单机后台服务（daemon）**：把流程脚本当作可排队、可定时、可监听、可恢复的作业来跑；用户在用电脑时**不抢前台**，失败可追踪、可取消、可通知，重启不瞎重放。

---

## 1. 背景与目标

**现状（已核对）**
- `skydive-agent serve` 是交互式 HTTP/WS 服务（默认 `127.0.0.1:8790`，提供 `/health`、`/v1/input/*`、`/v1/control/stop`、`/v1/sessions`、`/v1/stream`、`/v1/session` 等），`start_app.sh` 用 `nohup skydive-agent serve` 拉起；`scripts/start_all.sh` 里已有针对本地 VLM 的 launchd 示例（`com.miniskydive.local-vlm`）。
- **没有**：后台作业队列、调度器（cron/interval/watch）、桌面执行独占锁、作业生命周期与崩溃恢复、后台与前台交互的让位/抢占规则、作业通知、daemon 自启动安装命令、作业状态查询接口。

**要解决的问题**
1. 流程脚本（Routine）目前只能在交互会话里被语音/文本触发；不能“每天 9 点自动跑”“每 30 分钟检查一次”“后台常驻监听（mode: watch）后自动执行”。
2. 若直接在后台跑 GUI 自动化，会与用户操作、语音早动、屏幕监听**抢桌面/抢焦点**——必须有独占锁、空闲检测与抢占策略。
3. 后台作业无人盯着：需要持久化、日志、失败通知、取消/重试/恢复，且**不能把已经点过的动作在崩溃后盲目重放**。

**目标**
- G1 一个单机 `daemon` 进程，通过 CLI / 本机 Admin API 接收作业、管理调度、暴露健康状态。
- G2 支持三类触发：**手动**（CLI/API）、**定时**（interval / cron）、**监听**（`mode: watch` 流程的屏幕变化轮询）。
- G3 后台作业与交互使用同一套 `RoutineRunner`、抢占矩阵、事件与审计；回放主路径 **0 次 LLM**（除 `escalate` 兜底）。
- G4 后台绝不抢前台：用户活跃时让位（defer），Esc/新输入可取消，锁屏/休眠不执行；重启后状态可解释、不重复执行非幂等动作。
- G5 一切可观测、可脚本化：作业表、结构化日志、`/healthz`、通知、单实例与优雅关闭。

**非目标**
- 多机分布式调度、云端任务队列、多租户（v1 明确不做）；
- 服务器化无人值守 VM 农场/无头执行（锁屏/无登录会话不执行）；
- 并发多任务同时操作桌面（GUI 作业串行；`concurrency=1` 硬约束）；
- 完整 cron 表达式超集（v1 支持 5 字段标准 cron + interval + watch）。

---

## 2. 服务边界：`serve` 与 `daemon` 的关系

| 进程 | 职责 | 端口/通道 | 何时运行 |
| :--- | :--- | :--- | :--- |
| `skydive-agent serve`（现有） | 交互服务：App/Web WS 会话、语音流、文本输入、快慢模型对话、屏幕流、`SkydiveAppSession`、`_SkydiveWireExecutor` | `127.0.0.1:8790`（现有 `server.host/port`） | 桌面 App/语音助手使用时 |
| `skydive-agent daemon`（新增） | 后台服务：作业队列、调度器、watch 评估、RoutineRunner、通知、健康检查、控制 API | `127.0.0.1:8791`（默认，`daemon.port`）；token 文件 `runs/daemon/token`（0600） | 常驻（可选开机自启） |
| 桌面 App / 语音 | 用户交互入口；对话或 `mode: watch` 提醒由交互服务承担 | 现有 WS | 用户启动 App 时 |

**协作规则（v1）**
- 两进程共享数据目录 `runs/`（`runs/desktop/...` 持久记忆、`routines/` 在仓库/用户目录）与**桌面独占锁** `runs/daemon/desktop.lock`；
- **交互优先**：当 `serve` 有活动任务（`_state != idle`）或检测到用户正在说话/操作时，daemon worker 不启动新的 GUI 作业（作业保持 `deferred/queued`），并可通过 `serve` 的 `/health` + 本地空闲探测判断；
- 两进程不直接共享内存；daemon 的 RoutineRunner 自行构建 runtime 依赖（executor/locator），并遵守规格一的全部状态机规则；
- 如用户只启动 `serve` 未启动 daemon：交互路径照常工作（`submit_text` 路由）；CLI `job/schedule` 返回 `DAEMON_UNAVAILABLE`（退出码 6）；
- 未来（OQ-01）可提供 `serve --with-daemon` 合并模式，但 v1 默认独立进程，减少对现有交互路径的影响。

---

## 3. 角色与用例

| 编号 | 用户/角色 | 用例 | 结果 |
| :---: | :--- | :--- | :--- |
| UC-B1 | U1 个人用户 | 「每天 09:00 运行签到流程」 | 建 schedule → daemon 到点执行（空闲时）→ 成功通知 |
| UC-B2 | U1 | 「每 30 分钟检查一次邮件里的关键词」 | interval 调度；忙时 defer 并在空闲后补跑一次（可配） |
| UC-B3 | U1 | 「当微信出现老板消息时提醒」 | `mode: watch` 注册为 watch 作业；每 N 秒检查（daemon 空闲时），冷却去抖 |
| UC-B4 | U2 开发者 | 用 CLI 提交一次性回放：`skydive-agent job submit --routine calc-open --dry-run` | 生成作业，跑 dry-run，输出结果与日志 |
| UC-B5 | U1 | 后台作业跑到一半用户开始说话/使用电脑 | 立即让位：在下一步取消点暂停/取消（按策略）；用户空闲后按 misfire 规则决定是否重跑 |
| UC-B6 | U2 | daemon 崩溃/机器重启后恢复 | 重启后之前 `running` 作业标 `orphaned/failed`（不自动重放 GUI 动作），可手动 `job retry` |
| UC-B7 | U3 管理员 | 安装/卸载开机自启 | `daemon install-service` 生成 launchd/systemd/Task 配置；`uninstall-service` 清理 |
| UC-B8 | U4 脚本/CI | 通过 Admin API 提交作业并轮询状态 | `POST /v1/jobs` 返回 job_id；`GET /v1/jobs/{id}` 查询；幂等键防重复 |

---

## 4. 功能需求（FR-B）

### FR-B01 daemon 生命周期
- 子命令：`daemon run`（前台运行，供 systemd/launchd/nohup 使用）、`daemon start`（后台拉起若需要，内部用 `--detach` 或启动服务管理器）、`daemon stop`、`daemon restart`、`daemon status`、`daemon logs`（见 PRD-20 CLI）。
- **单实例**：启动时获取 `runs/daemon/daemon.pid` 文件锁（`fcntl.flock` / Windows 文件锁）；第二个实例启动立即失败并提示已有 PID 与启动时间（退出码 3）。
- **优雅退出**：SIGTERM/SIGINT → `stopping`：停止接收新作业 → 当前作业到达安全取消点（规格一 §8 原子区规则）→ 标记 `cancelled{reason=daemon_stop}` 或 `deferred{reason=daemon_stop}`（可配 `on_stop=requeue|fail`，默认 requeue 未开始、fail 已开始）→ 写日志 → 释放锁退出（≤ `shutdown_grace_s=10`，超时强制）。
- **就绪**：`/healthz` 返回 `180` 后 CLI 才认为就绪。
- 日志：`runs/daemon/daemon.log`（人类可读）+ `runs/daemon/daemon.jsonl`（结构化事件）；`daemon logs [-f] [--json] [--since]`。

### FR-B02 控制面 API 与认证
- 默认绑定 `127.0.0.1:8791`（`[daemon] host/port`）；若非 loopback 地址需显式 `allow_remote=true` 否则拒绝启动并提示。
- 认证：启动时生成/读取 `runs/daemon/token`（32 字节随机，0600；同一用户可读）；请求需 `Authorization: Bearer <token>`；CLI 自动读取。无/错 token → `401 {"ok":false,"error":{"code":"UNAUTHORIZED",...}}`。
- `GET /healthz` 无鉴权（仅返回 `{status, version, pid, uptime_s}` 不含敏感信息）；其余全部鉴权。
- Endpoint 清单见 §9；请求/响应信封与 PRD-20 §9 一致。
- 不支持远程 Web 控制台（v1）；`console` 仍由 `serve` 的 `/console` 提供。

### FR-B03 作业模型与生命周期
- **Job** 字段：`id`（`job_<YYYYMMDDTHHMMSS>_<6hex>`）、`routine_id`、`routine_version`（可选，默认当前 verified）、`mode`（`replay|dry_run`）、`params`（脱敏存库，secret 存引用）、`trigger`（`manual|cron|interval|watch`）、`schedule_id`（可空）、`priority`（`interactive=0`、`manual=1`、`scheduled=2`、`watch=3`，数值越小越优先）、`idempotency_key`（可选，唯一索引）、`created_by`（`cli|api|scheduler|watch|serve`）、`trace_id`、`created_at/started_at/finished_at`、`attempt`、`max_attempts`（默认 1；GUI 作业不自动重试）、`timeout_ms`（默认沿用规格一 120000）、`on_failure`（来自脚本）、`state`、`result`（`completed|failed|cancelled|deferred|expired|orphaned`）、`reason`、`log_path`、`divergence_id`（兜底/失败时）。
- **生命周期状态机**：

```
          submit                 lease (worker)          run
  ┌─────┐ ─────▶ ┌────────┐ ─────▶ ┌────────┐ ───────▶ ┌───────────┐
  │ new │        │ queued │        │ leased │          │  running  │
  └─────┘        └───┬────┘        └───┬────┘          └──┬──┬──┬──┘
                     │ defer           │ lease expired    │  │  │
                     ▼                 ▼                  │  │  └─▶ succeeded
                ┌──────────┐     ┌──────────┐             │  └────▶ failed (含 divergence_id)
                │ deferred │────▶│ orphaned │             └───────▶ cancelled
                └────┬─────┘     └──────────┘
                     │ 空闲/恢复       （重启后 running/leased 且心跳过期）
                     ▼
                   queued / expired（超过 deadline 未执行）
```

  - `deferred`：因用户活跃/锁屏/静默时段/资源策略被推迟；带 `resume_after` 或 `deadline`；到期仍无法执行 → `expired`（记录原因）。
  - `cancelled{reason}`：`user_esc`、`user_stop`、`api_cancel`、`superseded`、`daemon_stop`、`timeout`（timeout 也可归 failed）。
  - 终态不可再变；`job retry <id>` 以原参数新建一个作业（`retry_of` 字段），历史留痕。
- **幂等**：`idempotency_key` 唯一（活跃/已存在作业）；重复 `POST /v1/jobs` 返回已有 job（200 + `deduped=true`），不新建。
- **优先级**：队列按 `priority ASC, created_at ASC` 取作业；`interactive` 预留（见 FR-B08）。

### FR-B04 队列与持久化（SQLite）
- 单文件 `runs/daemon/state.db`（SQLite WAL，`synchronous=NORMAL`，busy_timeout 5s）；目录 `0700`，文件 `0600`。
- 表（示意 DDL 见 §10）：`jobs`、`schedules`、`leases`（或并入 jobs 的 lease_until/worker_id）、`events`（job 状态变更审计）、`meta`（schema_version、daemon_id）、`locks`（辅助）。
- 写入全部经 daemon 单进程串行事务；CLI 只通过 API 读写作业/调度（或只读直连 SQLite 查询，不写）。
- **保留与归档**：终态作业默认保留 30 天或 2000 条（`jobs_retention_days/max`）；过期作业摘要归档到 `runs/daemon/archive/jobs-YYYYMM.jsonl` 后删除；每条作业日志 `runs/daemon/jobs/<job_id>.log`（JSONL，≤5 MB 滚动或直接截断保留尾部 + 归档）。
- **迁移**：`meta.schema_version`；启动时若版本旧则自动备份 `state.db.bak` 后迁移（迁移步骤幂等；失败回退备份并拒绝启动，提示修复命令）。

### FR-B05 Worker、桌面独占锁与租约
- **串行 GUI 约束**：`daemon.concurrency=1`（硬约束，配置拒绝 >1）；一次只运行一个 GUI 作业。
- **桌面独占锁** `runs/daemon/desktop.lock`（JSON：`{holder, pid, job_id, acquired_at, mode}`）：
  - daemon worker 启动作业前原子获取（`O_CREAT|O_EXCL` 或 flock），结束/崩溃清理（启动时若发现死 PID 的锁自动回收并记事件）；
  - 交互进程 `serve` 在启动交互任务前获取同一锁；若被 daemon 持有，则 daemon 必须让位（见 FR-B08）；若被交互持有，daemon 作业保持 `queued/deferred`；
  - 语义：锁代表"正在操作桌面"，与 `RoutineRunner` 的状态机配合（回放期间 partial Suppress / watch Skip 同规格一）。
- **租约**：作业 `running` 时每 `heartbeat_s=5` 续租（`lease_until = now + 15s`）；worker 卡死/丢失后，其他回收逻辑或重启流程把过期租约标 `orphaned`。
- 作业内取消：API cancel / `stop` → 通过 `RoutineRunner` 的取消通道（`_cancel_event` + `task.cancel()`，等价 Esc 语义）在下一取消点停止；原子区动作（单次 `executor.execute`）等返回后停止。
- **用户空闲/占用探测**：daemon 检查（a）`runs/daemon/user_activity.json`（由 `serve`/App 在语音/输入/会话活动时心跳写入；`serve` 未运行时忽略）；（b）锁持有；（c）系统屏幕锁定状态（macOS `CGSessionCopyCurrentDictionary` / Windows / Linux loginctl）；三者共同决定是否可启动 GUI 作业。

### FR-B06 触发器
| 类型 | 配置示例（schedule） | 行为 |
| :--- | :--- | :--- |
| `manual` | CLI `job submit` / API `POST /v1/jobs` | 立即入队（`queued`），受优先级与空闲策略约束；`--immediate` 可选（优先尝试获取桌面锁，与交互规则仍一致） |
| `interval` | `every_s: 1800`、`jitter_s: 30` | 每 N 秒产生一次触发；计算下一次时间，落库 |
| `cron` | `cron: "0 9 * * 1-5"`（5 字段，分 时 日 月 周；支持 `CRON_TZ` 配置 `timezone`） | 标准 5 字段解析；不支持 6/7 字段（秒级）；不合法 → 校验错误并提示 |
| `watch` | `mode: watch` 的 routine，`every_ms: 800`、`cooldown_ms: 60000` | daemon 内 watch 评估循环（仅空闲时采样，或仅事件驱动由 `serve` 送入）；命中规则 → 创建 `trigger=watch` 的作业（受 `cooldown_ms` 与并发去重：同一 watch 未完成时不重复入队） |

- **调度器循环**：每秒 tick 一次（`scheduler.tick_ms=1000`）；提前/延后不超过 tick 误差；改系统时间/休眠唤醒后重新计算下一次触发，不补跑错过的多次（按 misfire）。
- **watch 评估**：v1 在 daemon 内实现简化评估：`every_ms` 采样屏幕（依赖运行时屏幕抓取/FrameOCR 或 `diff_ratio`）→ 调用与交互同款的 watch 条件评估（不调 LLM，谓词白名单）；命中后入队执行 `steps`。为避免与前台冲突：daemon 只在 `desktop_lock` 空闲且用户空闲时采样；采样失败/锁屏 → 跳过本次 tick。
- **链式触发（P2 可选）**：作业成功/失败后触发另一 routine（`on_success_routine` / `on_failure_routine`），带深度上限 3，防环。

### FR-B07 调度策略
- **misfire**（错过触发，如休眠/关机/daemon 未运行）：`misfire_policy: skip | run_once`（默认 `skip`；`run_once` 表示唤醒后补偿一次）；`run_all` 不做（防风暴）。
- **重叠**：同一 schedule 上一作业仍 `queued/running` 时，`overlap_policy: skip | queue | replace`（默认 `skip`，记录 `job.skipped_overlap` 事件）。
- **时区**：`timezone` 默认跟随系统；DST 跳过/重复小时按“跳过不存在时间、重复时间只跑一次”处理。
- **jitter**：0–N 秒随机抖动，避免整点风暴（固定种子仅测试用）。
- **暂停/恢复**：`schedule pause/resume`；暂停期间不产生触发；手动 `schedule run-now` 仍可。
- **deadline 与过期**：作业可设 `not_after_s`（默认 3600s 或到下次触发前）；到期仍未开始/未完成 → `expired` 并通知。
- **静默时段**：`quiet_hours`（如 `23:00–07:00`）内不启动定时/watch 作业（保持 queued/deferred 至结束；`manual` 可配置是否遵守）。
- **队列上限**：`max_queue=50`；超限拒绝新定时触发（记录事件），manual/API 返回 429/`QUEUE_FULL`。

### FR-B08 前台交互让位与抢占
| 事件/条件 | 行为 |
| :--- | :--- |
| 后台作业 `queued`，用户正在使用电脑/说话（`user_activity` 心跳 < `idle_grace_s`，默认 3s；或 `serve` 有活动任务） | 作业保持 `queued`；超过 `defer_before_start_s`（默认 30s 若用户持续活跃）→ 标 `deferred` 并设 `resume_after`；若设了 `not_after_s` 到期则 `expired` |
| `deferred` 作业遇到用户空闲 ≥ `idle_start_s`（默认 30s，可配） | 重新 `queued`，按优先级执行 |
| 后台 `running` 时用户在交互服务/App 发起最终输入（语音终稿/文本） | 交互优先：daemon worker 收到 `preempt` 信号（写 `runs/daemon/preempt` 或 `serve` 调 `POST /v1/jobs/{id}/cancel {reason:"superseded"}`）→ 回放在下一取消点取消，状态 `cancelled{reason=superseded}`（或配置 `on_preempt=requeue`：未过 deadline 的定时作业重新排队，最多 1 次） |
| 后台 `running` 时用户按 Esc | 全局 Esc 取消当前任务（若 Esc 监听属于 daemon 或 `serve` 通知 daemon）；`cancelled{reason=user_esc}` |
| 用户开始说话（voice_partial） | 不打断后台回放（遵循规格一：partial 不抢占），但 `serve` 的 instant 早动在后台回放期间因桌面锁/共享状态被抑制；若用户说出最终指令则按上一行 supersede |
| 锁屏 / 休眠 / 屏保 | 不启动新作业；运行中作业在下一取消点 `deferred`（若尚未执行动作）或 `cancelled{reason=screen_locked}`（记录 checkpoint 已执行步骤；不自动重放已执行动作）；唤醒后 `misfire` 规则决定是否补跑 |
| 手动作业 `job submit --force` | 仅允许：当无交互任务且锁空闲时立即排队；不允许抢占正在运行的用户交互任务；没有绕过桌面锁的 `--force`（防止误用） |

> 与规格一的关系：daemon 内的回放沿用 `routine_running / routine_escalating` 状态、`_active_task` 取消点、partial Suppress / watch Skip 的语义；`desktop_lock` 是跨进程的同一约束。

### FR-B09 崩溃恢复与重启
- 启动时：清理死 PID 的 `desktop.lock`；对 `jobs.state IN ('leased','running')` 且 `lease_until < now` 或心跳超时的作业 → 标 `orphaned`（`result=failed, reason=best_effort_reason`）；**不自动重放已运行过的 GUI 作业**（`max_attempts` 默认 1，`recover=requeue` 仅当作业为只读/明确声明幂等时才允许）。
- `queued/deferred` 作业保留，按 §B07 策略继续；错过触发的 schedule 按 `misfire_policy`。
- 每次重启写 `daemon.started/daemon.recovered {orphaned, requeued, missed_schedules}` 事件；通知用户（若配置）。
- kill -9 后 SQLite WAL 自动恢复；`desktop.lock` 中 PID 不存在则回收；`state.db` 损坏 → 备份坏文件 + 从 `.bak` 恢复（失败则拒绝启动并提示 `migrate`/`restore` 命令）。

### FR-B10 通知
- 触发事件：作业 `failed`（含 `divergence_id`）、作业 `expired`、routine 被 quarantine、`needs_approval`（如修订待批）、daemon 启动恢复发现 orphaned、连续失败告警。
- 通道（配置 `[notify]`）：
  - `system`：macOS 用 `osascript -e 'display notification ...'`；Linux `notify-send`；Windows 可走 PowerShell toast（尽力而为）；
  - `webhook`：`POST url` JSON `{event, job_id, routine_id, state, reason, ts}`，超时 5s，最多 2 次重试，HMAC 签名可选（`secret_ref`）；
  - 通过已绑定 IM bot 的 `sendIMMsg`（可选，配置 `notify.im=true`，复用现有能力）。
- **限流/去重**：同一 `(event, job_id)` 只发一次；同类事件每 5 分钟最多 `notify.max_per_5min=5`；`quiet_hours` 内仅落日志不弹通知（失败类可配 `always`）。
- 绝不把 secret/屏幕内容正文放进通知（只放 job_id、routine_id、失败码、简短原因）。

### FR-B11 可观测性
- `/healthz`（无鉴权）：`{status:"ok", version, pid, uptime_s, jobs:{queued,running}, desktop:{locked,holder}, last_tick_at}`。
- `GET /v1/daemon/status`（鉴权）：完整状态（worker、队列、下次调度时间、最近错误、磁盘占用、schema_version）。
- 日志：`daemon.jsonl`（事件：started/stopped/job.submitted/job.started/job.finished/job.failed/job.deferred/job.cancelled/job.orphaned/schedule.fired/watch.hit/notify.sent/error）；作业日志 `jobs/<job_id>.log`（步骤事件摘录，脱敏）。
- 指标（`GET /v1/daemon/metrics` JSON 或文本）：`jobs_total{state}`、`queue_depth`、`job_duration_ms` 直方图摘要、`worker_busy`、`desktop_lock_wait_ms`、`deferred_total`、`expired_total`。
- 健康判定：tick 超过 `tick_stale_s=10` 未更新、DB 不可写、磁盘剩余 < `min_free_mb=200` → `status="degraded"` 并通知。

### FR-B12 资源与治理
- `[daemon]`：`concurrency=1`（只允许 1）、`max_queue=50`、`max_jobs_per_day=200`、`job_timeout_s=120`（传入 RoutineRunner 预算；脚本自身预算取小者）、`quiet_hours=""`、`run_on_battery=true`、`on_ac_only=false`、`min_free_mb=200`、`log_retention_days=14`、`jobs_retention_days=30`、`jobs_retention_max=2000`。
- `max_jobs_per_day` 超限：定时/watch 触发跳过并记录；manual 返回 `QUOTA_EXCEEDED`。
- 进程优先级：daemon worker 执行时 `nice`（POSIX）可选；避免 CPU 抢占影响前台（具体阈值不做硬保证）。
- 存储配额：`runs/daemon` 超过 `max_disk_mb=2048` 时清理最旧归档并告警。

### FR-B13 安全基线
- 默认仅 loopback；`allow_remote=true` 才可绑定非 loopback（启动时打印警告；强烈建议配合防火墙/反代；v1 不做 TLS）。
- token 文件 0600；请求日志不打印 token；错误信息不回显 token。
- 作业 `params` 中的 secret 仅存引用（`secret_ref`），日志/通知/事件均为 `***`。
- `dry_run` 作业不触碰 OS；`allow_destructive_auto` 默认 false（与规格一一致），后台作业中的破坏性步骤更严格：**后台模式默认一律拒绝**（`mode=background` 时 `requires_confirm` 步骤 → `POLICY_BLOCKED`，除非 `[daemon] allow_destructive_background=true` 且作业显式 `confirm_destructive=true`）。
- 作业日志与归档不含截图副本（引用 `frames/` 路径）；`exclude_apps` 生效。
- 不自动安装自启动项：必须显式 `daemon install-service`（FR-B14）。

### FR-B14 自启动集成（P2）
- `daemon install-service [--user]`：
  - macOS：生成 `~/Library/LaunchAgents/com.miniskydive.daemon.plist`（`RunAtLoad`、`KeepAlive`、日志路径 `runs/daemon/launchd.out/err.log`、`ProgramArguments` 指向当前 `.venv/bin/skydive-agent daemon run --config <abs>`）；
  - Linux：生成 `~/.config/systemd/user/miniskydive-daemon.service`（`Restart=on-failure`）+ 提示 `systemctl --user enable --now`；
  - Windows：生成启动项快捷方式或 `schtasks /Create /SC ONLOGON`（用户级），并说明。
- `daemon uninstall-service`：删除对应文件并 `launchctl bootout` / `systemctl --user disable`（尽力）；不删除数据目录（除非 `--purge-data` 且二次确认）。
- `daemon status --service` 显示服务安装状态与最近退出码。

---

## 5. 配置项（建议）

```toml
[daemon]
enabled = true
host = "127.0.0.1"
port = 8791
allow_remote = false              # 非 loopback 需显式 true
concurrency = 1                   # GUI 作业硬上限
max_queue = 50
max_jobs_per_day = 200
job_timeout_s = 120
shutdown_grace_s = 10
heartbeat_s = 5
lease_ttl_s = 15
idle_grace_s = 3                  # 用户活动心跳容差
idle_start_s = 30                 # 后台作业等待用户空闲
defer_before_start_s = 30         # 等太久转 deferred
on_preempt = "cancel"             # cancel | requeue
on_stop = "requeue"               # requeue | fail
allow_destructive_background = false
jobs_retention_days = 30
jobs_retention_max = 2000
log_retention_days = 14
max_disk_mb = 2048
min_free_mb = 200
run_on_battery = true
quiet_hours = ""                  # 例如 "23:00-07:00"
timezone = ""                     # 默认系统

[scheduler]
tick_ms = 1000
misfire_policy = "skip"           # skip | run_once
overlap_policy = "skip"           # skip | queue | replace
jitter_s = 0
watch_enabled = true

[notify]
system = true
webhook_url = ""
webhook_secret_ref = ""           # keychain ref，不存明文
im = false
max_per_5min = 5
quiet_hours = ""
```

---

## 6. 数据模型（示意 SQL）

```sql
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
-- schema_version

CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY,
  routine_id TEXT NOT NULL,
  routine_version INTEGER,
  mode TEXT NOT NULL DEFAULT 'replay',        -- replay | dry_run
  params_json TEXT NOT NULL DEFAULT '{}',     -- 脱敏后的参数（secret 存引用）
  trigger TEXT NOT NULL,                      -- manual | cron | interval | watch
  schedule_id TEXT,
  priority INTEGER NOT NULL DEFAULT 1,
  idempotency_key TEXT UNIQUE,
  created_by TEXT NOT NULL DEFAULT 'cli',
  trace_id TEXT,
  state TEXT NOT NULL,                        -- queued | deferred | leased | running | succeeded | failed | cancelled | expired | orphaned
  result TEXT,
  reason TEXT,
  attempt INTEGER NOT NULL DEFAULT 1,
  max_attempts INTEGER NOT NULL DEFAULT 1,
  timeout_ms INTEGER NOT NULL DEFAULT 120000,
  not_after_at REAL,
  created_at REAL NOT NULL,
  started_at REAL,
  finished_at REAL,
  lease_until REAL,
  divergence_id TEXT,
  log_path TEXT,
  retry_of TEXT
);
CREATE INDEX IF NOT EXISTS idx_jobs_state_prio ON jobs(state, priority, created_at);
CREATE INDEX IF NOT EXISTS idx_jobs_schedule ON jobs(schedule_id, created_at);

CREATE TABLE IF NOT EXISTS schedules (
  id TEXT PRIMARY KEY,
  routine_id TEXT NOT NULL,
  params_json TEXT NOT NULL DEFAULT '{}',
  kind TEXT NOT NULL,                         -- cron | interval | watch
  expr_json TEXT NOT NULL,                    -- {cron, timezone} | {every_s, jitter_s} | {every_ms, cooldown_ms}
  misfire_policy TEXT NOT NULL DEFAULT 'skip',
  overlap_policy TEXT NOT NULL DEFAULT 'skip',
  enabled INTEGER NOT NULL DEFAULT 1,
  next_fire_at REAL,
  last_fire_at REAL,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS job_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id TEXT NOT NULL,
  ts REAL NOT NULL,
  kind TEXT NOT NULL,                         -- submitted | leased | started | deferred | finished | failed | cancelled | expired | orphaned | preempted
  data_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_job_events_job ON job_events(job_id, ts);
```

---

## 7. HTTP API（Admin/Control，127.0.0.1:8791，Bearer token）

| 方法 | 路径 | 用途 | 主要参数/返回 |
| :--- | :--- | :--- | :--- |
| GET | `/healthz` | 存活与概览（无鉴权） | `{status:"ok",version,pid,uptime_s,jobs:{queued,running},desktop:{locked,holder},last_tick_at}` |
| GET | `/v1/daemon/status` | 完整状态 | 见 FR-B11 |
| GET | `/v1/daemon/metrics` | 指标 | JSON 或 `?format=prometheus`（P2） |
| POST | `/v1/daemon/stop` | 优雅停止 | `{graceful:true}`（供 CLI 使用） |
| GET | `/v1/jobs` | 作业列表 | `?state=&routine_id=&schedule_id=&limit=&cursor=` |
| POST | `/v1/jobs` | 提交作业 | `{routine_id, version?, params?, dry_run?, idempotency_key?, priority?, timeout_ms?, not_after_s?}` → `201 {job}` 或 `200 {job,deduped:true}` |
| GET | `/v1/jobs/{id}` | 作业详情 | `{job, result?, divergence_id?}` |
| GET | `/v1/jobs/{id}/log` | 作业日志（JSONL 文本） | `?tail=200` |
| POST | `/v1/jobs/{id}/cancel` | 取消作业 | `{reason:"api_cancel"}`（执行中走取消点；queued 直接 cancelled） |
| POST | `/v1/jobs/{id}/retry` | 以原参数新建重试作业 | `{job}` |
| GET/POST | `/v1/schedules` | 列出/创建调度 | `{routine_id, kind, expr, params?, misfire_policy?, overlap_policy?}` |
| GET/PATCH/DELETE | `/v1/schedules/{id}` | 查看/修改（启停、策略）/删除 | — |
| POST | `/v1/schedules/{id}/run-now` | 立即触发一次 | `{job}` |
| GET | `/v1/routines` | 流程索引（只读） | 调 RoutineStore；写操作走 CLI（PRD-20） |

标准错误：`400 VALIDATION_ERROR`、`401 UNAUTHORIZED`、`404 NOT_FOUND`、`409 CONFLICT`、`423 LOCKED`（桌面锁等待/维护中，P2）、`429 QUEUE_FULL|QUOTA_EXCEEDED`、`503 DAEMON_UNAVAILABLE`；信封与 PRD-20 §9 一致。

---

## 8. CLI 摘要（完整规范见 PRD-20 §7）

```bash
skydive-agent daemon run [--config ...]          # 前台（由服务管理器调用）
skydive-agent daemon start|stop|restart|status
skydive-agent daemon install-service|uninstall-service
skydive-agent daemon logs [-f] [--since 1h] [--json]

skydive-agent job submit --routine <id> [--version N] [--param k=v]... [--dry-run] [--idempotency-key K] [--not-after S]
skydive-agent job list [--state queued,running,...] [--routine-id R] [--json]
skydive-agent job show <id> [--json]
skydive-agent job logs <id> [--tail 200] [--json]
skydive-agent job cancel <id>
skydive-agent job retry <id>

skydive-agent schedule add --routine <id> --cron "0 9 * * 1-5" [--tz Asia/Shanghai] [--overlap skip] [--misfire skip]
skydive-agent schedule add --routine <id> --every 1800 [--jitter 30]
skydive-agent schedule list|show <id>|pause <id>|resume <id>|remove <id>|run-now <id>
```

---

## 9. 状态迁移表（作业）

| 当前 | 事件 | 守卫 | 下一状态 | 动作/事件 |
| :--- | :--- | :--- | :--- | :--- |
| — | `job submit`（幂等键未命中） | 队列未满、配额未超 | `queued` | `job.submitted` |
| — | 幂等键命中 | — | 原状态 | 返回已有作业 `deduped=true` |
| `queued` | Worker 领取 + 桌面锁空闲 + 用户空闲 | — | `leased → running` | 写 `lease_until`、`job.started` |
| `queued` | 用户活跃/锁被交互占用/静默时段/锁屏/电池策略 | 未超 deadline | `queued` 或 `deferred` | 写 `user_activity` 等待；`job.deferred`（≥ defer_before_start） |
| `deferred` | 条件解除 | — | `queued` | `job.requeued` |
| `queued/deferred` | 超过 `not_after_at` | — | `expired` | `job.expired` + 通知 |
| `running` | `routine.completed` | — | `succeeded` | `job.finished` + 通知（可配） |
| `running` | 断言失败/兜底耗尽/预算/策略 | — | `failed` | 写 `divergence_id`（如有）、`job.failed` + 通知 |
| `running` | API cancel / Esc / preempt / daemon stop | — | `cancelled` | 取消点生效、`job.cancelled`（`on_preempt=requeue` 时定时作业回 `queued` 一次） |
| `running` | 锁屏/休眠 | — | `deferred`（未执行动作）或 `cancelled`（已执行，不自动重放） | 记录 checkpoint、`job.deferred/cancelled` |
| `leased/running` | 心跳超时/daemon 崩溃后重启 | `max_attempts=1`（默认） | `orphaned` | `job.orphaned`，不自动重放；可 `job retry` |
| 终态 | `job retry` | — | 新作业 `queued` | `retry_of=<原 id>` |

---

## 10. 验收标准与测试用例

| # | 用例 | 期望 |
| :---: | :--- | :--- |
| B1 | 启动 daemon；再启动第二个 | 第二个失败（退出码 3，提示 PID）；第一个 `/healthz` 200 |
| B2 | 无 token / 错 token 调 `/v1/jobs` | 401 `UNAUTHORIZED`；`/healthz` 无需 token |
| B3 | `job submit` 带同一 `idempotency_key` 两次 | 只创建 1 个作业；第二次 `deduped=true` |
| B4 | cron `0 9 * * *`、interval `every_s=2`（测试缩短 tick） | 到点入队；`next_fire_at` 正确；时区/DST 用例符合 §B07 |
| B5 | 用户活跃心跳存在时提交定时的 GUI 作业 | 作业保持 `queued`，不抢桌面锁；超过 `defer_before_start_s` 转 `deferred`；空闲后恢复执行 |
| B6 | 作业 `running` 时 API `cancel` | 在下一取消点停止（≤1 个原子区），状态 `cancelled`，`routine.cancelled` + `job.cancelled` |
| B7 | 作业 `running` 时模拟 `serve` 发来 `preempt`（新最终输入） | 后台回放被取消（或按 `on_preempt=requeue` 重排）；不出现两进程同时操作桌面（`desktop.lock` 冲突检测） |
| B8 | `kill -9` daemon（作业 `running` 中）再启动 | 旧作业标 `orphaned`、不自动重放；`.lock` 回收；`queued` 作业继续；写 `daemon.recovered` 事件 |
| B9 | 锁屏状态（模拟 `user_activity` 锁屏标志）提交作业 | 不启动；`deferred`/`cancelled` 原因正确；解锁后按 misfire 处理 |
| B10 | 作业失败（注入 `fallback.fail_immediately`） | 状态 `failed`、带 `divergence_id`、发通知（若开）、日志可查 |
| B11 | 队列达 `max_queue` 后提交 / 超 `max_jobs_per_day` | 返回 `429 QUEUE_FULL` / `QUOTA_EXCEEDED`；定时触发被跳过并记录事件 |
| B12 | 作业含 `secret_ref` 参数 | 数据库/日志/通知/API 输出都为 `***`；值只在执行时从 keychain 解析 |
| B13 | 后台作业含破坏性步骤（默认配置） | `POLICY_BLOCKED` 失败并通知，不执行；显式允许 + `confirm_destructive` 才可 |
| B14 | `daemon stop`（作业 running） | 在宽限期内取消/重排（按 `on_stop`），释放锁，退出码 0；无半截 JSON/DB |
| B15 | `daemon install-service` / `uninstall-service`（macOS 或 Linux） | 生成/删除对应服务文件；`daemon status --service` 能报告；卸载不动数据目录 |
| B16 | `runs/daemon/state.db` 损坏或 schema 版本旧 | 启动时自动备份后迁移/恢复；失败则拒绝启动并给出修复命令；不覆盖原坏文件 |

---

## 11. 分阶段落地

| 阶段 | 内容 | 出口 |
| :---: | :--- | :--- |
| **BG0（2–3 人日）** | daemon 进程骨架：单实例锁、`/healthz`、token、`state.db` 迁移、`daemon run/status/stop`、日志 | B1/B2 通过；`serve` 不受影响 |
| **BG1（4–6 人日）** | 作业模型/队列/Worker + `desktop_lock` + SQLite 表 + `job submit/list/show/logs/cancel/retry` + RoutineRunner 接入（显式 routine、dry-run） | B3/B6/B14 通过；一条真实流程能在后台回放成功 |
| **BG2（4–6 人日）** | 调度器（cron/interval/watch）+ misfire/overlap/quiet_hours + 空闲让位/抢占 + 崩溃恢复 + 通知 | B4/B5/B7/B8/B9/B10/B11 通过 |
| **BG3（3–4 人日）** | 资源治理、指标、`install-service`、文档与运维 runbook（与 PRD-20 一起交付） | B12/B13/B15/B16 通过；`daemon install-service` 可用 |

---

## 12. 风险与开放问题

| 风险 | 缓解 |
| :--- | :--- |
| 后台与用户抢焦点/抢键鼠 | `desktop_lock` + 用户活动心跳 + `idle_start_s` + preempt + 默认串行；测试覆盖并发场景 |
| 崩溃后重复执行 GUI 动作 | 默认 `max_attempts=1`、`orphaned` 不自动重放；仅幂等/只读作业可选 `recover=requeue` |
| macOS 权限弹窗/TCC 在后台触发 | 安装与首次运行引导授予辅助功能/录屏；无权限时 `ENV_PERMISSION` 失败并通知，不重试 |
| 锁屏/休眠导致作业堆积 | misfire=skip 默认、`not_after_s` 过期、`max_queue` 限制；唤醒后不风暴补跑 |
| daemon 与 serve 双写 `/v1/input` | daemon 不调用 `serve` 的 LLM 输入接口；GUI 执行只在持锁 worker；共享数据只读/按锁写 |
| 本地小模型不可用/超时 | 回放主路径 0-LLM；仅 `escalate` 需要模型；作业失败可见可重试，不无限重试 |

**开放问题**：OQ-B1 `serve`/`daemon` 合并模式是否值得做（PRD-00 OQ-01）；OQ-B2 watch 采样与 `serve` 屏幕监听的去重/共享；OQ-B3 `on_preempt=requeue` 的次数上限与用户体验默认值；OQ-B4 Windows/Linux 自启动与锁屏检测的实现细节。
