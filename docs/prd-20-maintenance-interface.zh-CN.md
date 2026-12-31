# 维护脚本接口 PRD（PRD-20 · Maintenance Script Interface）

> 版本：v1.6 草案 · 日期：2027-01-01（v1.6：**实现状态**——`cli_routine.py` / `cli_daemon.py` / `cli_maintenance.py` 已落地统一命令树（routine/divergence/daemon/job/schedule/doctor/status/schema/backup/restore/migrate/audit/secrets/cache/diagnostics/notify/completion）；`--json` 信封、退出码、错误三要素、`--dry-run`/`--yes` 安全默认、ops 脚本库 `scripts/ops/` 与 `docs/ops-runbook.zh-CN.md` 已交付；验收测试见 `tests/test_routine_cli.py` / `test_daemon.py` / `test_maintenance_cli.py`；v1.5：经验维护入口补齐 `experience prune / export / import`（规格三 v0.8，验收 E14/E21）；v1.4：经验维护入口补齐 search/show/add/feedback/stats/doctor 与 Admin API `POST /v1/experiences/{id}/feedback`；v1.3：经验记忆平台化范围线索 `target` 与上游 v0.2.1 集成点；v1.2：同步经验维护入口 `experience list/edit/forget(delete)` 与回环受限 Admin API `GET/PATCH/DELETE /v1/experiences`；v1.1：同步经验注入候选 Top 4 与整条丢弃的 `inject_preview` 字段）  
> 关联：`docs/prd-00-overview.zh-CN.md`（总览）、`docs/prd-10-background-runtime.zh-CN.md`（后台运行）、三份规格（状态机 / 失败修订 / 经验记忆）  
> 一句话：给运维、开发者和自动化脚本一套**稳定、可脚本化、安全默认、会解释自己**的维护接口——以 `skydive-agent` CLI 为主入口，同一 service 层同时暴露本机 Admin API 和标准运维脚本/runbook；所有命令默认先只读、输出可 `--json`、退出码可判、错误给「在哪 + 为什么 + 怎么改」。

---

## 1. 背景与目标

**现状（已核对）**
- CLI 目前已有 `serve`、`asr-serve`、`mic`、`smoke` 与 **`experience list / edit / forget(delete)`**（`cli.py` + `cli_experience.py`）；`doctor/status/routine/job/schedule/...` 与其他 `experience` 子命令仍为规划。
- 现有 HTTP 服务暴露 `/health`、`/v1/config`、`/v1/sessions`、`/v1/input/*`、`/v1/control/stop`、`/v1/shutdown` 等交互接口，并在 `api/server.py` 增加了**仅本机回环**的经验维护接口 `GET / GET id / PATCH / DELETE /v1/experiences*`；daemon `:8791` 的作业/审计/备份/诊断接口仍为规划。
- 启动/停止逻辑散落在 `start_app.sh`（`app|brain|tunnel|stop|doctor`）、`scripts/start_all.sh`（含 launchd 安装 local-vlm 的示例）与 App 打包脚本里；没有统一的 `doctor`、备份/恢复、迁移、审计导出等运维能力。
- 3 份规格分别定义了 `routine` / `experience` 的 CLI（如 `experience list/edit/forget/...`、`routine test/verify/proposal/...`）以及 PRD-10 的 `daemon/job/schedule` 命令——需要一个统一规范把它们收口到同一个命令树、同一套输出/退出码/错误模型。

**目标**
- G1 一套**契约稳定**的 CLI 命令树：人类可读 + `--json` 机器可读，stdout 只放结果、stderr 放日志/进度。
- G2 同一 service 层同时服务 CLI 与本机 Admin HTTP API（PRD-10 的 8791 端口），结果一致。
- G3 **安全默认**：只读命令无副作用；破坏性命令必须 `--yes` 或 `--dry-run` 预演；secret 不进 argv/stdout；与 daemon 不会双写；审计可查。
- G4 提供**标准运维脚本库**（巡检、回归、备份/恢复、清理、隔离处置、失败演练、诊断包）及 runbook，全部只调用本接口。
- G5 错误可操作：每条错误包含 `code / message / path / field / hint`；TTY 下彩色分级；非交互环境不提问。

**非目标**
- 不做图形化管理后台（Web Dashboard 为后续可选）；不做远程多机管理/集群运维；
- 不做 RBAC/SSO（本机单用户：文件权限 + 本机 token）；
- 不替代企业监控（提供 `diagnostics`/`audit export`/metrics JSON，可被外部采集）。

---

## 2. 用户与任务

| 用户 | 任务（JTBD） |
| :--- | :--- |
| U1 个人用户 | 一键体检机器状态（权限/模型/OCR/daemon/流程 lint）、查看哪里坏了、按提示修 |
| U2 开发者/维护者 | 起草/编译/校验流程，跑回归与失败注入，提交/取消/重试后台作业，查日志与分叉记录，处置隔离 |
| U3 团队管理员 | 备份/恢复全部自动化资产、迁移 schema、查/导出审计、生成脱敏诊断包给支持 |
| U4 脚本/CI | 用 `--json` + 退出码做流水线：`routine verify` 做门禁、`routine lint --all` 做检查、`backup` 做定时备份、`diagnostics` 做采集 |

---

## 3. 设计原则（接口契约的 12 条）

1. **契约优先**：命令名、参数、输出字段、错误码、退出码都是一等公民；变更遵守语义化版本（`--json` 信封含 `schema` 版本）。
2. **stdout / stderr 分离**：stdout 只放结果（表格/文本/JSON），进度、提示、警告、日志一律 stderr；`--quiet` 静默非错误输出。
3. **`--json` 一致**：所有命令支持 `--json`，返回统一信封（§7.1）；`--json` 时错误也输出 JSON（到 stderr）。
4. **稳定退出码**：0–7 语义固定（§7.3），脚本永不靠解析文本判断成败。
5. **默认只读，写操作预演**：`prune / restore / rollback / forget / import / migrate` 等默认 `--dry-run` 或先展示计划；真正执行需 `--apply`/`--yes`（明确规则见 §8.2）。
6. **非交互**：非 TTY 或缺 `--yes` 时绝不 prompt；需要确认的操作返回退出码 3/4 并给提示。
7. **幂等与锁**：重复执行同一命令结果一致；写操作先获取文件锁（`--lock-timeout` 默认 10s），锁冲突退出码 3；与 daemon 运行中时，写操作经 Admin API 委托（单写者）。
8. **secret 不进 argv/stdout**：`secrets set` 只从 stdin 或 keychain 读取；任何输出用 `redact()`，显示 `***`。
9. **友好输出**：TTY 自动彩色 + 表格对齐；`--color=auto|always|never`；`--no-color` 兼容；长列表默认分页/限制并提示如何翻页；`--help` 带分组与真实示例。
10. **错误三要素**：位置（文件/字段/路径）+ 原因 + 怎么改；禁止裸堆栈（`-v/--verbose` 才显示 traceback，`--trace-id` 便于排查）。
11. **可观测**：每个命令生成 `trace_id`；写操作追加审计记录（谁/何时/什么/结果）；耗时可在 `-v` 或 `--json meta` 中看到。
12. **向后兼容**：`--json` 字段只增不删（大版本例外）；配置未知键告警不致命（可配严格模式）。

---

## 4. 接口总览（三层，一套 service）

```
                ┌──────────────────────────────────────────────┐
  人类/脚本 ──▶ │ A. CLI：skydive-agent <group> <cmd> [flags]   │
                └───────────────────────┬──────────────────────┘
                                        │ 调用（同进程或经本机 API）
  自动化/CI ──▶ B. 本机 Admin API (127.0.0.1:8791, Bearer token) ─┤
                └───────────────────────┬──────────────────────┘
                                        ▼
                ┌──────────────────────────────────────────────┐
                │ Service 层：RoutineStore / Runner / Experience │
                │ Store / Revision / Regression / Audit / Backup │
                │ / JobScheduler(daemon) / Doctor               │
                └───────────────────────┬──────────────────────┘
                                        ▼
                ┌──────────────────────────────────────────────┐
  cron/告警 ──▶ │ C. 运维脚本库 scripts/ops/*.sh + runbook 文档 │（只调用 A/B，不绕过 service）
                └──────────────────────────────────────────────┘
```

---

## 5. 功能需求（FR-M）

| ID | 需求 | 优先级 | 验收摘要 |
| :--- | :--- | :---: | :--- |
| **FR-M01** | 全局参数与命令发现：`--help`（分组+示例）、`--version`、`--config`、`--json`、`--color`、`--yes`、`--dry-run`、`--verbose/-v`、`--quiet`、`--timeout`、`--trace-id`、`--daemon-url`、`--lock-timeout` | P0 | 每个子命令 `--help` 含描述/参数/2 个示例；全局参数可放在子命令前后 |
| **FR-M02** | 输出/错误/退出码契约（§7）：`--json` 信封、错误对象 5 字段、退出码 0–7 | P0 | JSON Schema 校验通过；退出码测试全过 |
| **FR-M03** | `doctor` / `selfcheck`：环境/权限/依赖/模型/OCR/配置/数据/daemon/lint 汇总；按严重级（ERROR/WARN/INFO）输出 + 修复命令 | P0 | 缺权限/缺 OCR/daemon 不可达/坏配置能准确报告；`--json` |
| **FR-M04** | `status`：一屏总览（版本、配置摘要、daemon 状态、活跃会话、流程/经验/分叉计数、最近失败、磁盘占用） | P0 | `--json` 字段完整；daemon 不可达时降级为文件态并提示 |
| **FR-M05** | `routine` 命令组：`draft / compile / lint / list / show / run / verify / test / proposal(list,show,approve,reject) / revisions / rollback / quarantine(status,lift) / export / import` | P1 | 与规格一/二/三对齐；`verify` 返回门禁表；错误含位置+原因+怎么改 |
| **FR-M06** | `divergence` 命令组：`list / show <id> / export / resolve <id> --note` / `prune [--dry-run]` | P1 | 分页过滤；引用不丢；prune 默认只预览 |
| **FR-M07** | `experience` 命令组（规格三 §10）：`list / search / show / add / edit / feedback / forget(delete) / prune / export / import / stats / doctor`；已全部实现：`--json` 信封、`--dry-run`、`--lock-timeout`、退出码 0/1/2/3、错误三要素；`search --explain/--json` 附带注入装配预览（候选窗口 Top 4、末行截断与整条丢弃字段见规格三 §7.2）；`prune` 默认只预览（TTL / 矛盾 / 低置信退役 + 超限淘汰），`export --anonymize`，`import` 冲突需 `--merge`（退出码 3） | P1 | 规格三 E14、E15、E17、E18、E20、E21 通过；`forget --all` 非交互必须 `--yes`；`prune --apply` 才写入 |
| **FR-M08** | `job` 与 `schedule` 命令组（PRD-10 §8）：`job submit/list/show/logs/cancel/retry`；`schedule add/list/show/pause/resume/remove/run-now` | P1 | 与 daemon API 对齐；daemon 未运行返回退出码 6 + 提示启动命令 |
| **FR-M09** | `daemon` 命令组（PRD-10）：`run/start/stop/restart/status/logs/install-service/uninstall-service` | P1 | 服务安装/卸载可用；状态含锁与队列 |
| **FR-M10** | `backup` / `restore`：bundle（`tar.gz`）含 `manifest.json`（版本、时间、文件列表、sha256；是否含 state.db 快照/配置脱敏版/审计/经验/分叉/流程与提案/回归结果）+ 数据；`--dry-run` 预览，恢复前自动备份当前，恢复后校验 | P1 | 备份→改坏→恢复后核心数据一致；`manifest` 校验和不符拒绝；默认不含 secret 明文 |
| **FR-M11** | `migrate` / `schema`：查看版本、备份、按序迁移、失败回滚；`--to`、`--dry-run` | P2 | 旧 schema 数据升级成功且可回滚；错误含修复建议 |
| **FR-M12** | `audit`：`query`（按时间/类型/actor/对象/结果过滤、分页）、`export --format jsonl|csv --since/--until`、`verify`（`revisions.jsonl` / `experience_events.jsonl` / `daemon` 事件链哈希完整性） | P2 | 导出可解析；篡改可被 verify 检出（有链时） |
| **FR-M13** | `secrets`：`set <name>`（值从 stdin 或 `--from-keychain`，绝不从 argv）、`list`（只显示名称/来源/是否已设置）、`remove <name>`、`check`（引用可达性） | P1 | 值不出现在任何输出/日志；未设置引用被 `doctor` 报出 |
| **FR-M14** | `cache` / 数据清理：`cache stats/clear --what ocr|frames|tmp`；保留期清理任务（由 daemon 或手动 `prune --apply`） | P2 | dry-run 展示将删除数量/字节；不删被引用证据 |
| **FR-M15** | `diagnostics collect`：生成脱敏诊断包 zip（版本、OS、配置脱敏版、`doctor --json`、daemon status、最近日志尾部、最近失败摘要、schema 版本；默认不含截图/不含 secret/不含用户输入原文，可用 `--include-frames`/`--include-text` 显式附加），金丝雀检查 | P2 | 包内无 secret（扫描通过）；可附给支持排障 |
| **FR-M16** | `notify test`：验证系统通知/webhook/IM 通道配置 | P2 | 成功/失败有明确结果与错误原因 |
| **FR-M17** | Shell 补全与帮助完善：`completion bash|zsh|fish`；子命令分组可见；`--help` 每个命令含示例 | P2 | 补全脚本安装说明可用 |
| **FR-M18** | 并发与单写者：写命令与 daemon 协调（daemon 运行时通过 Admin API 委托；daemon 未运行时用 `runs/daemon/locks/<name>.lock` + 超时）；读命令可在 daemon 运行时直接读文件/API | P0 | 并发写不损坏数据；锁冲突退出码 3 且提示等待/`--lock-timeout` |
| **FR-M19** | 批量与过滤/分页：`--limit/--offset/--cursor/--all`（限制最大页）、`--filter`；表格与 JSON 均支持 | P1 | 大数据量不一次性输出；`--all` 有上限提示 |
| **FR-M20** | Admin HTTP API 规范（§9）：`/v1` 前缀、Bearer、统一信封、分页、错误码、与 CLI 一一对应；OpenAPI 文档（可选但建议） | P1 | curl 示例与 CLI 结果一致；401/400/404/409 信封正确 |

---

## 6. 命令树（完整）

```text
skydive-agent [--config PATH] [--json] [--color auto|always|never] [--yes] [--dry-run] [-v] [-q]
│
├── serve | asr-serve | mic | smoke                  # 现有交互/服务命令（保持兼容）
│
├── daemon
│   ├── run [--foreground]                # 以前台方式运行（launchd/systemd 调用）
│   ├── start | stop | restart            # 后台启停（start 检测已有实例）
│   ├── status [--json] [--service]       # 运行状态、队列、锁、服务安装状态
│   ├── logs [-f] [--since 1h] [--level warn] [--json]
│   ├── install-service [--user]          # launchd/systemd/Task 安装（macOS/Linux/Windows）
│   └── uninstall-service [--purge-data]
│
├── job
│   ├── submit --routine <id> [--version N] [--param k=v]... [--dry-run]
│   │          [--idempotency-key K] [--priority P] [--not-after S] [--timeout S]
│   ├── list [--state ...] [--routine-id R] [--limit N] [--offset N] [--json]
│   ├── show <job_id>
│   ├── logs <job_id> [--tail 200] [--json]
│   ├── cancel <job_id> [--reason "..." ]
│   └── retry <job_id>
│
├── schedule
│   ├── add --routine <id> (--cron "0 9 * * 1-5" [--tz Asia/Shanghai] | --every 1800 [--jitter 30])
│   │        [--param k=v]... [--overlap skip|queue|replace] [--misfire skip|run_once]
│   ├── list | show <id> | pause <id> | resume <id> | remove <id> | run-now <id>
│
├── routine
│   ├── draft --session <id> [--since TS] [--until TS] [--name <id>]      # events 轨迹 → 草案
│   ├── compile <draft.yaml> --out routines/<id>.yaml
│   ├── lint [<file>|--all] [--json]                 # schema/trigger/secret/预算/循环
│   ├── list [--status active|verified|quarantined|retired] [--json]
│   ├── show <id> [--version N] [--json]
│   ├── run <id> [--version N] [--draft] [--param k=v]... [--dry-run] [--inject rule.yaml]
│   ├── verify <id> [--version N]                    # lint + dry-run + 回归 + 覆盖率
│   ├── test <id> [--case C] [--version N] [--update-golden] [--json]
│   ├── proposal list [--status open] | show <pid> | approve <pid> [--confirm-high-risk] | reject <pid> --reason "..."
│   ├── revisions <id> [--json]                      # 审计日志
│   ├── rollback <id> --to <version> [--dry-run]
│   ├── quarantine status [<id>] | lift <id> --reason "..."
│   └── export <id> <file> | import <file> [--merge]
│
├── divergence
│   ├── list [--routine R] [--code C] [--since 7d] [--limit N] [--json]
│   ├── show <divergence_id>
│   ├── resolve <divergence_id> [--note "..."]        # 标记已处理（不删）
│   ├── export [--format jsonl|csv] [--since/--until] > file
│   └── prune [--older-than 90d] [--max 500] [--dry-run] [--apply]
│
├── experience
│   ├── list [--kind K] [--app A] [--status S] [--min-confidence F] [--sort confidence|recent|seen] [--target P] [--limit N] [--offset N] [--json]
│   ├── edit <id> [--confidence F] [--status S] [--kind K] [--goal-pattern T] [--precondition T] [--playbook T]... [--failure-lesson T] [--do-not T]... [--alias T]... [--app A]... [--bundle-id ID]... [--domain D]... [--platform P] [--dry-run] [--lock-timeout S] [--json]
│   ├── search <query> [--app A] [--kind K] [--status S] [--target P] [--top N] [--explain] [--json]   # 真实检索 + 首步注入装配预览（inject_preview）；--top 仅展示条数
│   ├── show <id> [--json]                       # 完整卡片 + 证据 + 最近反馈
│   ├── add --file <json|yaml> [--dry-run] [--json] [--lock-timeout S]   # 按 schema 校验；YAML 需安装 PyYAML
│   ├── feedback <id> --helpful|--wrong [--note "..."] [--dry-run] [--json] [--lock-timeout S]
│   ├── stats [--json] | doctor [--json]          # doctor 只读自检
│   ├── forget (<id> | --app A | --all) [--yes] [--dry-run] [--lock-timeout S] [--json]   # 别名 delete（同参数）
│   ├── prune [--dry-run] [--apply] [--lock-timeout S] [--json] | export <file> [--anonymize] [--json] | import <file> [--merge] [--dry-run] [--json]   # prune 默认只预览；import 冲突未加 --merge 退出码 3
│
├── doctor [--json] [--fix-preview]                   # 全局体检（见 FR-M03）
├── status [--json]
├── backup --out <file.tar.gz> [--include state|config|audit|all] [--dry-run]
├── restore --from <file.tar.gz> [--dry-run] [--yes]  # 先备份当前
├── migrate [--to N] [--dry-run]
├── schema [--json]                                   # 各数据文件 schema 版本
├── audit query [--kind K] [--actor A] [--since/--until] [--limit N] [--json]
├── audit export --out <file> --format jsonl|csv [--since/--until]
├── audit verify [--json]
├── secrets set <name> [--stdin] [--from-keychain service/account] | list | remove <name> | check
├── cache stats | cache clear --what ocr|frames|tmp [--dry-run]
├── diagnostics collect [--out <zip>] [--since 24h] [--include-frames] [--include-text]
├── notify test [--channel system|webhook|im]
└── completion bash|zsh|fish
```

**参数命名约定**：`--id` 用位置参数；布尔用 `--flag`/`--no-flag`；数量 `--limit`；时间支持 `7d/24h` 或 ISO；重复参数 `--param k=v` 可多次；输出文件用 `--out`（`-` 表示 stdout）；破坏性确认 `--yes`。

---

## 7. 输出、错误与退出码契约

### 7.1 `--json` 信封（所有命令统一）

```json
{
  "schema": "skydive.cli/v1",
  "ok": true,
  "data": { },
  "meta": {
    "command": "routine.lint",
    "version": "0.3.0",
    "ts": "2026-12-22 15:20:01",
    "trace_id": "tr_20261222T152001_a1b2c3",
    "elapsed_ms": 42
  }
}
```

失败时（stdout 不放数据或放 `data:null`；错误信封写到 **stderr**，`--json` 时仍为 JSON）：

```json
{
  "schema": "skydive.cli/v1",
  "ok": false,
  "error": {
    "code": "SCHEMA_INVALID",
    "message": "经验卡片 kind 字段值不受支持",
    "path": "routines/experiences/incoming.yaml:12",
    "field": "kind",
    "hint": "允许值：success_playbook | failure_lesson | asr_alias | env_note | preference；改完后重跑 `experience add --file <file> --dry-run`"
  },
  "meta": { "command": "experience.add", "trace_id": "tr_...", "ts": "..." }
}
```

**规则**：`error` 五个键固定；`path/field/hint` 无值时可 `null` 但必须存在；`meta.trace_id` 用于日志关联；列表类 `data` 含 `items`、`total`、`limit`、`offset`、`next_cursor`（可空）。

### 7.2 错误码表（固定枚举，按模块前缀扩展）

| 类别 | code | 含义 | 退出码 |
| :--- | :--- | :--- | :---: |
| 输入/校验 | `VALIDATION_ERROR` / `SCHEMA_INVALID` / `USAGE_ERROR` | 参数冲突、缺必填、schema 不合法 | 2 |
| 配置 | `CONFIG_INVALID` / `CONFIG_MISSING` | 配置解析失败或不存在 | 2 |
| 认证 | `UNAUTHORIZED` | Admin API token 缺失/错误 | 5（API 401） |
| 未找到 | `NOT_FOUND` | id/文件/记录不存在 | 1 |
| 冲突/保护 | `CONFLICT` / `LOCKED` / `PROTECTED` / `NEEDS_CONFIRM` / `APPROVAL_REQUIRED` | 版本冲突、文件锁、删数据需 `--yes`、high 风险需确认、待人审 | 3 或 4 |
| 权限/环境 | `PERMISSION_DENIED` / `ENV_UNAVAILABLE` / `DAEMON_UNAVAILABLE` / `MODEL_UNAVAILABLE` | OS 权限、daemon 未跑、模型不可达 | 5 / 6 |
| 执行失败 | `EXECUTION_FAILED` / `PARTIAL_SUCCESS` / `TIMEOUT` | 运行失败、部分成功、超时 | 1 / 7 / 1 |
| 配额 | `QUOTA_EXCEEDED` / `QUEUE_FULL` | 日限额/队列满 | 1 |

### 7.3 退出码（全局稳定）

| 码 | 含义 |
| :---: | :--- |
| `0` | 成功（含 `--dry-run` 成功预演、`--help`、空列表） |
| `1` | 执行失败 / 未找到 / 超时 / 校验不通过（如 lint 有 error、verify 门禁失败、回归失败） |
| `2` | 用法或配置错误（参数、schema、配置文件解析） |
| `3` | 冲突 / 锁 / 保护（版本冲突、文件锁、缺 `--yes`、缺 `--apply`、`--update-golden` 不允许） |
| `4` | 需要审批 / 高风险确认（`approve` 缺 `--confirm-high-risk`、改动需人审） |
| `5` | 权限或认证被拒（OS 辅助功能/录屏权限缺失、API 401/403） |
| `6` | 依赖不可用（daemon 未运行、模型端点不可达、OCR 引擎缺失、服务文件不存在） |
| `7` | 部分成功（批量操作中部分失败；`--json` 的 `data.failures[]` 列出明细） |

> 说明：不同子命令在文档里可以进一步标注具体映射，但不得发明 0–7 之外的新码；`--json` 的 `ok` 与退出码 0/非 0 必须一致（退出码 7 时 `ok=false` 且 `data.partial=true`）。

### 7.4 人类可读输出规范（TTY）

- **颜色**：`--color=auto`（TTY 且有 `TERM`）启用；错误红、警告黄、成功绿、标题/命令青、暗淡次要信息；`NO_COLOR` 环境变量尊重；`--color=never` 关闭。
- **结构**：标题行 + 状态汇总 + 明细表/键值 + 下一步提示（`Next:` / `提示：` 列出可复制命令）。
- **进度**：耗时 > 1s 的批量命令向 stderr 输出 `[3/20] ...`（`--json` 时禁用；`-q` 禁用）。
- **错误示例**（STDERR）：

```text
错误 · LOCKED · 退出码 3
  位置：runs/daemon/locks/routines.lock（被 pid 4821 持有，已 12s）
  原因：另一个进程正在写入流程库（daemon 正在应用修订 rev_...0003）
  怎么改：等待几秒后重试；或加 --lock-timeout 30；查看 `skydive-agent job list --state running`
```

---

## 8. 安全、确认与审计

### 8.1 安全默认

- 只读命令（`list/show/search/stats/status/doctor/audit query/schema/…`）永不修改文件（经验库损坏快照的 `.corrupt` 隔离改名属于写入/恢复路径；只读命令与 dry-run 保持原文件不动，仅回退 `.bak` 或空库并告警）。
- 写命令在 daemon 运行时**优先经 Admin API 委托**（单写者）；daemon 未运行时才直接写文件（先取 `runs/daemon/locks/<scope>.lock`，默认锁超时 10s，支持 `--lock-timeout`）。
- 所有输出经过 `redact()`：`secret_ref` 引用只显示名称；环境变量值绝不打印；token 文件路径可显示，内容不显示。
- 不要求 sudo；安装服务时提示需要用户级权限，不自动提权。
- 诊断包默认脱敏（不含截图/用户文本/secret），`--include-frames`/`--include-text` 需显式且再次打印警告。

### 8.2 哪些命令需要 `--dry-run` / `--yes` / `--apply`

| 命令 | 默认行为 | 真正执行需要 |
| :--- | :--- | :--- |
| `routine run` | 真实执行（交互式桌面有一个明确动作） | `--dry-run` 可选预演 |
| `routine test/verify/lint` | 只跑不写（除 `--update-golden`） | `--update-golden`（且仅 golden_trace） |
| `routine proposal approve` | 只检查并显示门禁结果 | 门禁全过；high 风险需 `--confirm-high-risk` |
| `routine rollback` | **展示将切换的版本（默认 dry-run）** | `--apply --yes` |
| `routine import` / `experience import` | 展示将合并/新增/冲突数量（dry-run） | `--apply`（冲突且无 `--merge` → 退出码 3）——**已实现**：`experience import` 无 `--merge` 遇冲突返回 `NEEDS_CONFIRM` 退出码 3，`--dry-run` 可预览 |
| `experience prune` / `divergence prune` | 默认 dry-run 展示计划 | `--apply`（大删除再加 `--yes`）——**已实现**：`experience prune --apply` 才写入（`--dry-run` 与 `--apply` 互斥，退出码 2） |
| `experience edit` | 真实写入校验结果（默认执行） | `--dry-run` 仅预演 |
| `experience forget --all` / `--app` | 缺 `--yes` 拒绝并给提示 | `--yes`（非交互必需；缺 `--yes` → 退出码 3）；`--dry-run` 仅预览 |
| `experience forget/delete <id>` | 真实物理删除（写 `.bak` + 审计） | `--dry-run` 仅预览 |
| `restore` | 默认 dry-run 展示将恢复的文件与校验和 | `--yes`（内部先自动备份当前到 `runs/backup/pre-restore-*.tar.gz`） |
| `migrate` | 展示迁移计划 | `--apply --yes`（自动备份，失败回滚） |
| `secrets set/remove` | 真实写 keychain/引用 | `remove` 需 `--yes` |
| `cache clear` | 展示将删除数量/字节 | `--apply` |
| `daemon stop` / `job cancel` | 真实执行 | — |
| `job submit` | 真实入队 | `--dry-run` 作业只预演不操作 OS |

- 非 TTY 环境：任何需要确认而未给 `--yes` 的命令**立即失败**（退出码 3，提示加 `--yes` 或先 `--dry-run`），绝不挂起等待输入。

### 8.3 审计

- 每个写命令追加一条审计记录到 `runs/audit/ops.jsonl`：`{ts, trace_id, actor: "cli:<user>"|"daemon"|"api", command, target, dry_run, result, exit_code, duration_ms}`（不含 secret/正文）；`audit query/export` 可查。
- `routine` 修订/经验操作本就有 `revisions.jsonl` / `experience_events.jsonl`，不重复写；`ops.jsonl` 记录“谁在何时通过哪个入口触发”。
- `audit verify` 校验：有哈希链的文件（`runs/audit/ops.jsonl`、`revisions.jsonl` 可选 `prev_hash` 字段）逐行校验；无链文件只校验 JSON 可解析与时间单调（输出局限说明）。

---

## 9. 本机 Admin HTTP API 规范（与 CLI 共享 service）

- 基址：`http://127.0.0.1:8791`（daemon）与现有交互服务 `:8790`（保留原交互路由；维护类新接口统一放 daemon 的 8791，避免改动现有 server 行为）。
- 认证：`Authorization: Bearer <runs/daemon/token>`；`/healthz` 免鉴权。
- 信封：与 §7.1 相同（`{schema:"skydive.api/v1", ok, data, error?, meta:{trace_id, ts}}`）；HTTP 状态码与业务错误码对应：200/201/204、400、401、403、404、409、423、429、500、503。
- 分页：`?limit=50&cursor=...` → `data:{items, total, limit, next_cursor}`。
- 版本化：路径 `/v1/...`；不兼容变更走 `/v2`（并提供过渡期）。

| 领域 | 方法与路径 | 对应 CLI |
| :--- | :--- | :--- |
| 健康 | `GET /healthz`、`GET /v1/daemon/status`、`GET /v1/daemon/metrics` | `status`、`doctor --json`、`daemon status` |
| 作业/调度 | PRD-10 §7 全部 `/v1/jobs*`、`/v1/schedules*` | `job *`、`schedule *` |
| 流程 | `GET /v1/routines`、`GET /v1/routines/{id}`、`POST /v1/routines/{id}/run`（= submit 作业或同步回放，默认异步）、`GET /v1/routines/{id}/proposals` | `routine list/show/run/proposal list` |
| 分叉 | `GET /v1/divergences`、`GET /v1/divergences/{id}` | `divergence list/show` |
| 经验 | `GET /v1/experiences`（list + `q` search，支持 `target` 按平台过滤/取词表）、`GET /v1/experiences/{id}`、`PATCH /v1/experiences/{id}`（edit，支持 `dry_run`）、`POST /v1/experiences/{id}/feedback`（手工反馈 helpful/wrong）、`DELETE /v1/experiences/{id}`（forget/delete，支持 `?dry_run=true`） | `experience list/search/show/add/edit/feedback/stats/doctor/forget(delete)` |
| 维护 | `POST /v1/maintenance/backup`、`POST /v1/maintenance/diagnostics` | `backup`、`diagnostics collect` |

> 治理类写操作（approve/rollback/migrate）**不暴露 HTTP 写接口**（v1 只允许本机 CLI 执行；读/作业类可走 API），减少误用面。**唯一例外**：规格三 §10.4 规定的经验维护写操作（`PATCH/DELETE /v1/experiences/{id}`）在现有本机交互服务 `:8790` 上以 `_is_loopback_request` 强制仅回环可访问，并支持 `dry_run` 预演、复用 CLI 的同一 service / 文件锁 / `.bak` / 审计；daemon `:8791` 的 Bearer token 鉴权仍为规划（当前 `:8790` 无独立 token，非回环直接 403 `PERMISSION_DENIED`）。HTTP 文档只公开这一受限维护面 + 读取 + 作业调度。

---

## 10. 运维脚本库与 Runbook（`scripts/ops/`）

所有脚本是**薄封装**：`set -euo pipefail` + 只调用 `skydive-agent ... --json` + 用 `jq`/python 解析；不直接操作内部 JSON 文件。脚本都支持 `--dry-run` 透传与 `-v`。

| 脚本 | 用途/频率 | 核心命令序列 | 成功判据 | 失败处理 |
| :--- | :--- | :--- | :--- | :--- |
| `ops-preflight.sh` | 每次升级/每日巡检 | `doctor --json` → `daemon status --json` → `routine lint --all --json` → `experience doctor --json` → `audit verify` | 全部退出码 0 且无 ERROR | 打印首个 ERROR 的 `hint`；退出非 0 |
| `ops-regression.sh` | 每次改动/每晚 | `routine list --status verified --json` → 逐个 `routine verify <id> --json` | 全部 `passed` | 输出失败 case/diff 路径；通知 |
| `ops-backup.sh` | 每日/每周 | `backup --out backups/miniskydive-$(date +%F).tar.gz`（保留 14 份，轮转） | 退出码 0；manifest 校验通过 | 保留上次备份并告警 |
| `ops-restore.sh` | 灾难恢复（手动） | `restore --from <file> --dry-run` → 人工确认 → `restore --from <file> --yes` → `doctor` | 恢复后 doctor 通过 | 恢复前自动备份当前；失败可回滚旧备份 |
| `ops-upgrade.sh` | 发布新版本后 | 停 daemon → `schema --json` → `migrate --dry-run` → `migrate --apply --yes` → `routine lint --all` → 起 daemon → `ops-preflight.sh` | 迁移与体检通过 | 失败用 `restore`/迁移自动回滚 + 恢复旧版本 |
| `ops-prune.sh` | 每周 | `experience prune --dry-run --json` → `divergence prune --dry-run --json` → 确认后 `--apply`；`cache clear --dry-run` | 释放字节与条数输出；不删活跃记录 | dry-run 结果异常则中止并报告 |
| `ops-quarantine-triage.sh` | 收到隔离告警 | `routine quarantine status --json` → `routine show <id>` → `divergence list --routine <id> --since 7d` → `routine verify <id>` | 给出下一步（提修订/回滚/恢复）命令 | 无自动恢复；需人审 |
| `ops-failure-drill.sh` | 每周/回归 | `routine run <id> --inject rules/tier-miss.yaml --dry-run`（或测试环境）→ 校验 `DivergenceRecord` 与 `seed_context` 日志 | 注入命中、兜底路径与记录符合规格 | 输出期望 vs 实际 diff |
| `ops-diagnostics.sh` | 用户报障时 | `diagnostics collect --out diag-$(date +%s).zip` → 打印脱敏检查结果 | zip 生成、金丝雀扫描通过 | 提示关闭 `--include-*` 再试 |
| `ops-import-export.sh` | 迁移机器 | `backup --out ...` → 目标机 `restore --dry-run` → `restore --yes` → `doctor` | 机器间流程/经验/审计一致 | 校验和不符拒绝恢复 |

**Runbook 模板**（每份运维文档结构固定）：`目的 / 适用版本 / 前置检查 / 步骤命令 / 期望输出 / 回滚步骤 / 相关告警与联系`。

---

## 11. 性能与并发

- 单次 `--json` 命令冷启动目标：`--help`/`version` < 200 ms；`status/list`（≤100 条）< 500 ms；`doctor` < 2 s（不含 OCR 模型加载）；`routine test` 依用例数线性。
- 分页默认 `limit=20/50`（按命令），`--all` 上限 1000 并提示；大导出流式写文件。
- 文件锁等待默认 10 s（`--lock-timeout`），daemon 委托调用超时 15 s；锁获取失败返回 `LOCKED` + 持锁信息（持锁 pid 在 POSIX 提供；Windows 仅给锁文件路径与等待时长）。

---

## 12. 验收测试（M1–M16）与完成定义

| # | 用例 | 期望 |
| :---: | :--- | :--- |
| M1 | 任意命令 `--help` / `--json` / 错参数 | 有示例；JSON 信封符合 §7.1；参数错误退出码 2 + `USAGE_ERROR` + hint |
| M2 | `doctor` 在缺权限/缺 OCR/daemon 未启/配置损坏场景 | 准确分级报告并给出修复命令；`--json` 可解析；退出码：仅 WARN 为 0，有 ERROR 为 1 |
| M3 | `status --json` 在 daemon 运行时与未运行时 | 均可返回；未运行时字段标明 `daemon.available=false` 并提示启动命令 |
| M4 | `routine lint` 有错/无错；`routine verify` 门禁失败 | 退出码 1；JSON 含 `issues[]`（path/field/hint）；verify 输出门禁表 |
| M5 | `routine rollback` 未加 `--apply` | 仅展示计划、退出码 0、不修改文件；`--apply --yes` 才执行并生成新版本号 |
| M6 | `experience forget --all` 非交互缺 `--yes` | 退出码 3、`NEEDS_CONFIRM`、提示加 `--yes`；加 `--dry-run` 仅展示 |
| M7 | `secrets set API_KEY` 从 stdin 输入金丝雀值 | 输出/审计/日志中无金丝雀；`secrets list` 只显示名称与 `已设置`；`secrets check` 正常 |
| M8 | `job submit` 在 daemon 未运行时 | 退出码 6、`DAEMON_UNAVAILABLE`、hint 为 `skydive-agent daemon start` |
| M9 | 两个进程同时对 `routines` 写（模拟锁占用） | 后者退出码 3、`LOCKED`、含持锁 pid 与重试建议；数据未损坏 |
| M10 | `backup` → 篡改/删除一条流程与经验 → `restore --dry-run` → `restore --yes` | dry-run 显示将恢复文件与校验结果；恢复后数据一致、`doctor` 通过；恢复前自动生成 pre-restore 备份 |
| M11 | `restore` 使用被篡改的 bundle（checksum 不符） | 退出码 1 或 3 拒绝恢复，数据不变 |
| M12 | `migrate --dry-run` / `--apply --yes`（旧 schema fixture） | 展示步骤；成功升级并写 schema_version；失败自动回滚备份 |
| M13 | `audit export --format csv --since 7d` 与 `audit verify` | 导出可解析（表头/行数正确）；篡改 `ops.jsonl` 一行后 `verify` 返回非 0 |
| M14 | `diagnostics collect`（含 secret 金丝雀与截图） | 默认 zip 内无金丝雀、无截图；`--include-frames` 才含截图并再次提示 |
| M15 | CLI 与 Admin API 一致性（`job list` vs `GET /v1/jobs`、`routine list` vs `GET /v1/routines`、`experience list` vs `GET /v1/experiences`） | 数据、分页与 error 信封一致；无 token 401（daemon 规划）；经验维护接口非 loopback 被拒（403） |
| M16 | 所有 `--json` 输出统一跑 JSON Schema 校验；退出码矩阵脚本 | 全部通过；`ok` 与退出码一致（退出码 7 时 `ok=false`） |
| M17 | 经验维护入口（`experience list/edit/forget(delete)` + `GET/PATCH/DELETE /v1/experiences`） | 列表过滤/排序/分页与 error 信封和 CLI 一致；搜索模式按 `q/kind/app/status/min_confidence` 严格过滤并返回 `hit` 评分（CLI `search` 规划）；`edit` 白名单校验 + `dry_run` 零写入 + `.bak`/`experience.updated` 审计；`delete` 写 `experience.forgotten`；锁冲突退出码 3 / HTTP 423；缺 id 退出码 1 / HTTP 404；非回环 403 |

**完成定义（DoD）**：每条 FR 有对应实现 + 至少 1 条自动化测试（上述 M 或规格内 T/S/E 用例）；`--help` 有示例；文档（PRD-20 + runbook + CLI 参考页）同步更新；无 secret 泄露测试通过；`serve` 现有测试全绿。

---

## 13. 分阶段落地

| 阶段 | 内容 | 出口 |
| :---: | :--- | :--- |
| **MT0（3–4 人日）** | 全局参数/JSON 信封/退出码/错误渲染框架；`doctor`、`status`、`schema`、`audit verify`（只读）、`routine lint/list/show`、`experience list/search/show/stats/doctor` | M1/M2/M3/M15/M16 通过；只读排障可用 |
| **MT1（4–6 人日）** | 写命令与锁框架；`routine run/verify/test/proposal/revisions/rollback/quarantine/export/import`、`experience add/feedback/forget/prune/export/import`、`divergence *`、`secrets`、`audit query/export` | M4–M7/M9/M13 通过；运维脚本 `ops-preflight/regression/prune` 可用 |
| **MT2（4–6 人日）** | `job *`、`schedule *`、`daemon *`（对接 PRD-10）、`backup/restore`、`notify test`、Admin API 读接口 | M8/M10–M12/M15 通过；`ops-backup/restore/quarantine-triage/import-export` 可用 |
| **MT3（2–3 人日）** | `diagnostics collect`、`cache`、`completion`、Admin API 其余读接口与 OpenAPI、runbook 完善 | M14 通过；全部运维脚本与 runbook 交付；CLI 参考文档完整 |

---

## 14. 风险与开放问题

| 风险 | 缓解 |
| :--- | :--- |
| 命令一多、选项不一致 | 统一全局参数与信封/退出码模板；CI 跑“所有命令 `--help`/`--json`/错参数”契约测试（M1/M16） |
| CLI 与 daemon 双写损坏数据 | 单写者：daemon 运行时委托 API；否则文件锁 + 原子写 + 备份；写前校验 schema 版本 |
| `--yes` 被脚本滥用 | 破坏性命令默认 dry-run；`forget --all`/`restore`/`migrate` 必须显式 `--apply` 与 `--yes`；写审计；`--json` 返回明确影响计数 |
| 输出泄露 secret | 全局 `redact()`；`secrets` 仅 stdin/keychain；M7/M14 金丝雀测试；诊断包默认排除 |
| 文档/命令漂移 | `--help` 由同一注册表生成；runbook 命令在测试中用 `--dry-run` 冒烟 |
| 只实现“能跑”，体验差 | 每个命令必须有成功/失败/下一步提示示例；错误三要素；彩色与表格；分页；符合“丰富且人性化”的工具标准 |

**开放问题**：OQ-M1 Admin API 是否暴露写类维护操作（当前仅经验维护 `PATCH/DELETE /v1/experiences/{id}` 在回环受限下开放，其余治理写过仍仅 CLI）；OQ-M2 是否内置基于 Web 的只读状态页；OQ-M3 `audit verify` 是否对所有审计文件引入哈希链（v1 先 `ops.jsonl`）；OQ-M4 备份是否默认包含 `state.db` 与 frames（当前默认含 state.db 快照、frames 按 `--include frames`）。

---

## 15. 变更记录

| 版本 | 日期 | 变更 |
| :---: | :---: | :--- |
| v1.0 | 2026-12-22 | 首版维护脚本接口 PRD：CLI 命令树、`--json`/退出码/错误契约、本机 Admin API、运维脚本库、备份/恢复/迁移/诊断、FR-M01–M20、M1–M16 |
| v1.1 | 2026-12-22 | 同步经验注入 Top 4 候选窗口与末行截断/整条丢弃的 `inject_preview` 字段（FR-M07、`experience search` 说明） |
| v1.5 | 2026-12-27 | 补齐经验维护入口最后三条命令：CLI `experience prune / export / import`（`prune` 默认只预览、`--apply` 退役/淘汰并写 `experience.cleanup` 审计；`export --anonymize`；`import` 按匹配键合并、冲突未加 `--merge` 退出码 3、重复导入幂等）；FR-M07、命令树与 §8.2 同步；记录经验库侧 v0.8 与验收 E14/E21 |
| v1.4 | 2026-12-26 | 补齐经验维护入口：CLI `experience search / show / add / feedback / stats / doctor`（真实检索 + 注入装配预览、schema 校验新增、手工纠正、汇总、只读自检）与 Admin API `POST /v1/experiences/{id}/feedback`；命令树与 §9 经验行同步；记录经验库侧 v0.7 与验收 E20 |
| v1.3 | 2026-12-26 | 同步经验记忆的平台化范围线索与上游集成点：Admin API `GET /v1/experiences` 支持 `target`（按目标平台过滤 + 取该平台应用词表，与 CLI `experience list --target` 一致）；记录经验库侧 v0.6（target 贯穿检索、§6.5 集成点、验收 E19） |
| v1.2 | 2026-12-22 | 补经验维护入口：`experience list/edit/forget(delete)`（公共参数、`--dry-run`、`--lock-timeout`、JSON 信封与退出码）与回环受限 Admin API `GET/GET id/PATCH/DELETE /v1/experiences`；协调 §9 HTTP 写例外；命令树补 `edit`；新增 FR-M07 实现范围、M17 与 `experience edit/delete` 安全默认 |
