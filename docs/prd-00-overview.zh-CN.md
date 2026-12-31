# MiniSkydive × RPA — 产品需求总览（PRD-00）

> 版本：v1.10 草案 · 更新日期：2027-01-01（v1.10：routines 失败注入/修订/回归执行器 + `routine`/`divergence` CLI + PRD-10 后台 daemon + PRD-20 维护接口 + ops 脚本库全部落地；`asr_alias` 接入 Router；E16 并发写入集成测试补齐；v1.8：routines 核心包落地——`state.py` / `schema.py` / `lint.py` / `matcher.py` / `compiler.py` / `runner.py` / `locators.py` / `store.py`（YAML 子集读写、`.history/` 归档、`revisions.jsonl`、`script_sha256`、状态机与凭据落盘拒绝）；v1.7：`seed_context.experience_hints` 经验侧 helper；v1.6：经验 promotion 经验侧（`success_streak` + routine candidate 草稿 + `experience.promoted`）；v1.5：经验维护入口补齐 `prune/export/import`；v1.4：经验维护入口补齐 search/show/add/feedback/stats/doctor + Admin API feedback；v1.3：经验记忆平台化范围线索 `target` + 上游 v0.2.1 集成点；v1.2：经验维护入口 `experience list/edit/forget(delete)` + 回环 Admin API `/v1/experiences*`；v1.1：经验注入候选窗口 Top 4 + 整条丢弃规则）  
> 状态：设计定稿候选（经验记忆检索/注入/规则提炼/LLM 提炼降级/反馈回写/脱敏/frontmost_app 弱线索/promotion 经验侧/`seed_context.experience_hints` helper/维护入口（含 prune/export/import）已按规格三实现，`asr_alias` 已接入 Router；routines 核心包 `state/schema/lint/matcher/compiler/runner/locators/store` 已按规格一/二实现；失败注入/修订/回归执行器（`errors/divergence/revision/inject/regression`）、`routine`/`divergence` CLI 子命令、PRD-10 后台 daemon（`daemon/` + `cli_daemon.py`）、PRD-20 维护接口（`cli_maintenance.py`）与 `scripts/ops/` 运维脚本库均已落地，全量测试通过）  
> 本文是「所有方案与 PRD」的总入口：产品定位、能力地图、需求编号、文档地图、阶段计划、指标与风险都从这里索引。

---

## 1. 文档体系与阅读顺序

| 顺序 | 文档 | 类型 | 职责 | 状态 |
| :---: | :--- | :--- | :--- | :--- |
| 0 | **PRD-00（本文）** `docs/prd-00-overview.zh-CN.md` | 总览 PRD | 定位、用户、能力地图、FR/NFR 总表、里程碑、文档索引 | 本次新增 |
| 1 | 调研评估 `docs/rpa-pain-points-and-solutions.zh-CN.md` | 调研 + 评估 | 互联网 RPA 痛点（12 条带来源）、逐条可解性评级、工作流规划、指标与风险 | 已有 |
| 2 | 原理图解 `docs/rpa-explained.html` | 交互式说明 | 双车道架构、实例对比、条件与变量、三级定位漏斗、状态机/经验摘要、RPA 痛点与 APA | 已有 |
| 3 | 可动沙盘 `docs/rpa-architecture-animated.html` | 交互动画 | 5 个可播放场景（探索/编译/回放/回退/修订）、组件卡、数据结构 | 已有 |
| 4 | 规格一 `docs/routine-replay-state-machine.zh-CN.md` | 技术规格 | 回放状态机、抢占矩阵、取消点、预算、seed_context、事件清单 | 已有（v0.1） |
| 5 | 规格二 `docs/routine-failure-injection-revision.zh-CN.md` | 技术规格 | 失败分类、`DivergenceRecord`、失败注入、`RevisionProposal`、版本升版/回滚/隔离、`RegressionCase` | 已有（v0.1） |
| 6 | 规格三 `docs/routine-experience-memory.zh-CN.md` | 技术规格 + CLI | 经验卡片、记录/检索/注入（候选 Top 4：3 注入位 + 1 溢出候选；末行截断 / 整条丢弃）、规则版 + LLM 提炼（含降级）、反馈回写与自动退役、promotion（routine 候选草稿）、`seed_context.experience_hints` helper、平台化范围线索（`target`）、脱敏、frontmost_app 弱线索、维护入口 `experience list/search/show/add/edit/feedback/stats/doctor/forget(delete)/prune/export/import` 与回环 Admin API `/v1/experiences*`、22 条验收 | 已有（v0.14） |
| 7 | **PRD-10** `docs/prd-10-background-runtime.zh-CN.md` | PRD + 技术设计 | **后台运行**：daemon、作业生命周期/队列、调度/触发、独占锁与前台让位、崩溃恢复、通知、自启动 | **本次新增** |
| 8 | **PRD-20** `docs/prd-20-maintenance-interface.zh-CN.md` | PRD + 接口规范 | **维护脚本接口**：CLI 命令树、`--json`/退出码/错误契约、本机 Admin API、运维脚本库与 runbook、备份/恢复/迁移/诊断 | **本次新增** |
| 9 | 上游同步 `docs/upstream-sync.zh-CN.md` | 运维指南 + 工具 | **个人派生版本的及时合并上游能力**：`scripts/upstream_sync.py`（`doctor/init/check/fetch/log/merge/push/pr/sync` 九个子命令，`--dry-run`/`--json`/彩色输出、`git merge-tree` 冲突预判、上游 push 熔断、仓库锁、测试门禁、退出码 0/1/2/3）、`.github/workflows/upstream-sync.yml`（每日定时 + 手动派发，无冲突即合并开同步 PR，有冲突写 Job Summary）、冲突手工处理流程与排障 | **本次新增（v1.0）** |

**通用约定**：所有路径相对仓库根；`runs/desktop/` 为默认持久记忆目录（`context.desktop_memory_id="desktop"`）；经验存储/检索/首步注入/维护入口（`context/experience_*.py`、`cli_experience.py`、`api/server.py` 的 `/v1/experiences*`）已实现；`routines/` 已落地 `state.py`（`RunPhase` / `RunResult` / `TaskKind` / `RoutineEscalation`）、`schema.py`（`routine.script/v1`）、`lint.py`（trigger 卫生 / 凭据 / 预算上限 / 占位符）、`matcher.py`（`RoutineRouter`：精确 / `{slot}` 触发 + 类型化槽位 + `asr_alias` 归一化，仅 `verified` 自动路由）、`compiler.py`（`RoutineCompiler`：候选草稿 → lint → dry-run → 静态回归 → 人审 → `verified` + `.history/` / `revisions.jsonl`）、`runner.py`（`RoutineRunner` 状态机、取消点 / 原子动作区、步数 / 墙钟 / loop 预算、抢占守卫、`seed_context` + `routine.divergence/v1` 落盘）、`locators.py`（三级定位漏斗 ⓪ AX → ① ROI 模板/OCR → ② 整窗 OCR → ③ 全屏 OCR + `FrameOCR` 缓存）与 `store.py`（`RoutineStore`：无 PyYAML 的 YAML 子集读写、`.history/` 版本/草稿归档、`revisions.jsonl` 审计、`script_sha256` 规范化、状态机与凭据落盘拒绝），routines 核心包、失败注入/修订/回归执行器、`routine`/`divergence` CLI、PRD-10 后台 daemon 与 PRD-20 维护接口均已落地；各文档验收表与测试为最终依据。

> **仓库定位与上游同步**：本仓库是上游 `MiG-NJU/MiniSkydive` 的个人派生版本，不向上游提交 PR，日常需要的是"**及时把上游更新合并进来**"。该能力已落地为 `scripts/upstream_sync.py`（九个子命令 + 冲突预判 + 测试门禁 + 退出码契约）与 `.github/workflows/upstream-sync.yml`（每日定时检查，无冲突即合并并开同步 PR），详见 `docs/upstream-sync.zh-CN.md`。上游改动与本地定制的高频冲突区是 `src/skydive_agent/agent/reflector.py` 与 `agent/runtime.py`，本地经验记忆相关代码集中在 `context/experience_*.py` 以降低冲突面。

---

## 2. 背景与要解决的问题

传统 RPA 的四个结构性矛盾（详见调研评估文档）：**脆性**（UI/流程一变就坏）、**只吃结构化规则**（例外靠人）、**维护成本吞噬预算**（60–75% 预算用于维护）、**凭据与治理风险**（影子 bot、共享账号、审计弱）。行业数据：30–50% RPA 项目失败/停滞、60% 流程含 RPA 无法处理的例外；而纯 AI Agent 替代同样不可靠（上线后 70–95% 失效、Gartner 预计 2027 年前 40%+ agentic 项目被取消）。2026 的共识是**混合架构**：Agent 做大脑（理解/例外），确定性执行做手脚，治理做护栏。

本项目把混合架构落到**个人桌面**：

```
LLM 探索一次 → 成功轨迹编译成流程脚本 → 0-LLM 确定性回放
     ↑                                          │ 失败
     └── 经验记忆（提升首次成功率）        DivergenceRecord → seed_context → LLM 兜底
           ↑                                  │ 跑通后
           └── 反馈 / 升级流程候选        RevisionProposal → 人审 + lint + 回归门禁 → 新版本
```

---

## 3. 产品定位与边界

**一句话定位**：MiniSkydive × RPA = **个人桌面级混合自动化**——说一句话即可让计算机完成多步操作；重复时由确定性流程脚本 0-LLM 回放；现场变化时交回大模型续跑，并把每一次成功与失败沉淀为可复用的流程、修订与经验。

| 范围内（In Scope） | 范围外（Out of Scope / 由外部系统承接） |
| :--- | :--- |
| 个人/团队桌面上的高频、长尾、多步 GUI 流程（打开/搜索/填表/点选/固定标注绘制等） | 企业级无人值守服务器农场 / 大规模并发事务 |
| 首次语音/文本任务的 LLM 探索与兜底 | 多租户 SaaS、跨机分布式调度、云端任务队列 |
| 流程脚本、编译、校验、回放、失败自愈、回归、版本治理 | 流程挖掘（process mining）与跨部门流程建模 |
| 经验记忆（成功要点/失败教训/ASR 别名/偏好） | RBAC/SSO/PAM/NHI 全生命周期（只做最小基线，企业可外接） |
| 单机后台运行：调度、队列、watch、恢复、通知、自启动 | SOC 2 / ISO 27001 / EU AI Act 合规认证包 |
| 维护脚本接口：CLI、本机 Admin API、运维 runbook、备份/恢复/迁移/诊断 | SIEM 集成、WORM 不可变审计存储（提供导出，由外部承接） |
| 本地/私有化模型选项、数据脱敏与 `exclude_apps` | 手机端深度自动化（已有 Android 执行器，但不作为本 PRD 重点） |

**成功不是“替代 RPA”**：评测以「个人桌面重复任务节省的时间、同一任务第二次是否不用模型就能做成、失败后多久修好」为准。

---

## 4. 用户与核心场景

| 角色 | 画像 | 核心诉求 |
| :--- | :--- | :--- |
| **U1 个人重度用户**（主要） | 每天在桌面重复操作（搜索、填表、签到、截图整理、固定绘图标注） | 说一句话就能做；下次同样的话不用等模型；失败了别卡死 |
| **U2 开发者 / 维护者** | 需要调试流程、看日志、改脚本、跑回归 | 有 lint/dry-run/回归/注入测试；错误能定位到步骤与原因 |
| **U3 团队管理员（轻量）** | 管理若干机器的流程与经验、做备份与巡检 | 有 `doctor`/审计导出/备份恢复/隔离处理；权限边界清晰 |
| **U4 自动化脚本 / CI** | 用脚本或 HTTP 调用能力做定时任务或流水线 | `--json` 稳定输出、退出码可判、幂等、可并发安全 |

**核心场景（Job Stories）**

- S1 首次语音任务：说「打开 B 站搜索咖啡，播放第 2 个视频」→ 经验提示辅助 → LLM 探索成功 → 自动生成可编译轨迹。
- S2 重复流程：同样请求 → RoutineRouter 命中 → 0-LLM 回放（ROI 命中）→ 完成。
- S3 现场变化：窗口被挪动/改版 → 三级定位回退 → 仍不行则写 `DivergenceRecord` 交 LLM 兜底 → 离线修订提案 → 人审 + 回归 → 新版本。
- S4 经验沉淀：每次任务终态异步提炼 `success_playbook / failure_lesson / asr_alias`；下次首步从 Top 4 候选中注入 ≤3 条、≤600 字符（超预算末行截断并以 `…（已截断）` 收尾，放不下/预算已满的低分卡片整条丢弃）。
- S5 常驻监听：说「当老板发消息时提醒我」→ 注册 `watch` 规则 → daemon 在后台按间隔检查（仅空闲时触发）。
- S6 后台定时：每天 09:00 自动运行「签到」流程 → daemon 调度，用户正在用电脑时自动让位/延后，完成后通知。
- S7 维护巡检：`skydive-agent doctor` / `routine lint --all` / `audit verify` 一键体检，失败给出修复建议。
- S8 故障恢复：daemon 崩溃或机器重启 → 重启后自动识别孤儿作业、不盲目重放已发生的 GUI 动作。

---

## 5. 产品目标与成功指标

| 类型 | 指标 | 基线（须先测） | 目标（P2 后） | 度量来源 |
| :--- | :--- | :--- | :--- | :--- |
| **北极星** | 每周被自动化替代的重复操作次数（回放完成 + 兜底完成） | 0 | 持续增长；3 条以上高频流程 0-LLM 回放 | `events.jsonl` / `routine.completed` / daemon jobs |
| 效率 | 首次语音任务成功率（含动作任务中 completed 比例） | 待基线（现有 149 段/28 标记成功/14 含动作/8 GUI 输入，不能直接当成功率） | 相对基线 +30% | 新增 `task.outcome` |
| 复用 | 0-LLM 回放占比 | 0 | ≥30%（个人高频流程） | 事件统计 |
| 稳定 | 兜底率（`routine.escalated / routine.started`） | — | ≤10% | 事件统计 |
| 学习 | 同目标二次任务成功率 | 未统计 | ≥ 首次 +15pp | 经验规格 `goal_pattern` 聚合 |
| 学习 | 重复失败率（同失败码+同步骤） | 未统计 | 下降 ≥50% | 经验/分叉聚合 |
| 维护 | 平均修复时长（首次 divergence → 新版本 verified） | 人工数小时–数天 | <30 分钟 | revisions.jsonl |
| 成本 | 每次成功任务 LLM 调用数 | ≥2 | 回放任务 0；整体下降 ≥50% | events 统计 |
| 后台 | 定时作业按时完成率（非用户占用导致延迟） | — | ≥95%；用户占用时让位不打断 | daemon jobs 表 |
| 守护指标 | 数据丢失/重复写、secret 泄露、未授权 API 访问、后台抢占前台 | — | 0 | 注入测试 / 金丝雀 / 审计 |

---

## 6. 总体架构

```
┌──────────────────────────── 入口层 ────────────────────────────┐
│ 语音/文本/桌面 App WS │ CLI（routine/experience/job/daemon…）│ 本机 Admin API │ 调度触发（cron/watch）│
└───────────────┬───────────────────────────────┬────────────────┘
                ▼                               ▼
┌────────────────────────── 交互服务（serve） ──────────────┐   ┌──────────── 后台服务（daemon，PRD-10）────────────┐
│ SkydiveAppSession / WS / 快慢双模型 / VAD / 反思           │   │ Control API(127.0.0.1:8791) · Scheduler · Queue   │
│ submit_text → RoutineRouter（命中→车道 B；否则→_run_goal） │◀─▶│ (SQLite state.db) · Worker(RoutineRunner) ·       │
│ 回放状态机 + 抢占矩阵（规格一）                            │   │ Watch 评估 · Notifier · Autostart · 独占桌面锁    │
└───────────────┬──────────────────────────────────────────┘   └──────────────────────┬──────────────────────────┘
                ▼                                                                     ▼
┌────────────────────────── 核心能力层 ──────────────────────────────────────────────────────────────┐
│ RoutineStore/Lint · Compiler · Router · Runner · Locator（0/1/2/3 级，FrameOCR 缓存）              │
│ Divergence/Revision/Regression/Injection（规格二）· ExperienceStore/Extractor（规格三）           │
│ Memory(KV 32K + History + 启动摘要) · Reflector · Prompt(prompts.py 不变)                          │
└───────────────┬────────────────────────────────────────────────────────────────────────────────────┘
                ▼
┌────────────────────────── 执行层与数据层 ────────────────────────────────────────────┐
│ Executors: MacOS(Quartz) · Windows · Linux · Android · Wire(App) · DryRun/Fake(测试) │
│ 数据：runs/desktop/{events.jsonl,frames/,history.txt,divergences/,experiences/} ·   │
│       routines/*.yaml(+.history/.proposals/.revisions.jsonl/tests/) ·                │
│       runs/daemon/{state.db,desktop.lock,daemon.jsonl,token} · audit/               │
└──────────────────────────────────────────────────────────────────────────────────────┘
```

**关键不变量（每个模块都必须遵守）**

1. **唯一交汇点**：两条车道只通过 `ActionCommand` 调用同一个 `executor.execute`；执行层不感知来源。
2. **0-LLM 主路径**：Routine 回放不读经验库、不调模型；仅 `escalate` 时经 `seed_context` 交回 `_run_goal`；经验只在首步/兜底注入且不改 `SHARED_SYSTEM_PROMPT`。
3. **单一桌面写者**：同一时刻只有一个执行者能操作桌面——交互任务优先于后台作业；回放期间 `voice_partial` 早动被 Suppress、watch 被 Skip；`desktop_lock` 跨进程互斥。
4. **先记录再兜底**：`routine.assert_failed → DivergenceRecord → seed_context → routine.escalated` 顺序不可换；取消不写分叉记录。
5. **人审门禁**：自动流程只能生成 `open` 提案；任何行为改动必须 `version + 1`、过 lint + dry-run + 回归 + 人审才能 `verified`；`verified` 才自动命中。
6. **后台不抢前台**：daemon 作业仅在用户空闲/允许时执行；用户 Esc/新输入可取消或顶替。
7. **脚本化优先**：所有维护能力先有 CLI（`--json` + 稳定退出码），HTTP API/脚本/文档都围绕同一 service 层。
8. **不破坏既有 LLM 路径**：`serve`、`voice_partial`、`watching`、`early_acting` 对非回放任务的既有行为不变。

---

## 7. 功能需求总表（FR）

> 优先级：**P0** = MVP 必须；**P1** = 闭环必须；**P2** = 增强/治理；**P3** = 可选。验收细节见对应文档；本文只做索引与统一口径。

### MOD-1 交互与输入（既有 + 小改）

| ID | 需求 | 优先级 | 验收摘要 | 详情 |
| :--- | :--- | :---: | :--- | :--- |
| FR-101 | 保留 `serve` 的 HTTP/WS/语音/文本/屏幕流交互与快慢双模型 | P0 | 现有测试全绿，行为不变 | `agent/runtime.py`、`api/server.py` |
| FR-102 | 最终输入进入 `submit_text` 时支持 Routine 路由（命中走回放，否则走原 LLM） | P1 | 未命中时行为与现在完全一致；命中时 0 次 LLM 调用 | 规格一 §7 |
| FR-103 | 回放期间 `voice_partial` 早动/推测 Suppress、watch Skip；Esc/stop/最终输入可取消/顶替 | P0 | 用例 T1–T6、T13 | 规格一 §7 |
| FR-104 | 新增结构化 `task.outcome {result, failure_code, actions_count, gui_actions, had_fallback, source}` 写入 `events.jsonl` | P0 | 基线指标可统计 | 本文 §5、调研评估 §8 |

### MOD-2 流程脚本与编译（规格一/二 + 原图解）

| ID | 需求 | 优先级 | 验收摘要 | 详情 |
| :--- | :--- | :---: | :--- | :--- |
| FR-201 | 声明式流程脚本 schema `routines/*.yaml`（triggers/params/steps/wait_for/if/loop/extract/on_failure/mode） | P0 | schema 校验通过；lint 规则齐备 | `rpa-explained.html` §05；规格一 §9 |
| FR-202 | 离线编译器：`events.jsonl` 成功轨迹 → 去噪/切段/相对坐标/锚点 patch/槽位/断言 → draft YAML | P0 | 过滤无动作“成功段”；输出 draft 附回归用例 | `rpa-explained.html` §03/§04；经验规格 §5.3 |
| FR-203 | 脚本状态机 `draft → verified → quarantined → retired`、版本整数递增、归档 `.history/`、`script_sha256` 校验 | P0 | **已实现**（`routines/store.py`）：行为性改动强制 `version + 1`、纯注释/排版不改指纹不升版、版本/草稿归档、`revisions.jsonl`、状态机校验（`quarantined → verified` 复检 lint）、明文凭据拒绝写盘；冲突拒绝 | 规格二 §7.3–7.6 |
| FR-204 | ASR 归一化与触发卫生（别名表、拒绝 1–2 字/重叠 trigger） | P1 | lint 拒绝；别名来自经验 `asr_alias` | 经验规格 §6.1/§8 |

### MOD-3 路由与回放（规格一）

| ID | 需求 | 优先级 | 验收摘要 | 详情 |
| :--- | :--- | :---: | :--- | :--- |
| FR-301 | `RoutineRouter`：精确/正则触发 + 槽位提取（零 LLM，仅最终输入） | P0 | 命中返回 routine_id/version/slots；未命中不改变原路径 | 规格一 §7 |
| FR-302 | `RoutineRunner`：steps → 定位器/动作/断言，复用同一 executor 与 `action.*` 事件、`log_actions` | P0 | 回放完成 `llm_calls=0`、`routine.completed` | 规格一 §5/§6 |
| FR-303 | 运行时状态 `routine_running / routine_escalating`、`_active_task` 注册、终态归属守卫 | P0 | T4/T5/T6/T13 通过 | 规格一 §4/§5 |
| FR-304 | 取消点与原子区、预算（步数 ≤36、墙钟 120 s、loop ≤50、call 深度 ≤3、fallback ≤1） | P0 | T4/T5/T10 通过 | 规格一 §8/§9 |
| FR-305 | 回放写入 memory / history（`routine_user`、`routine_reply_step_N`、`routine_completed`） | P0 | 后续 LLM 问答上下文连续 | 规格一 §10.1 |
| FR-306 | 显式运行入口（CLI/API/MCP：指定 routine_id/version、`--draft`、`--dry-run`） | P1 | 可绕过路由直接运行；draft 只能显式运行 | PRD-20 §7 |

### MOD-4 三级定位漏斗（规格一 + 原图解 §06）

| ID | 需求 | 优先级 | 验收摘要 | 详情 |
| :--- | :--- | :---: | :--- | :--- |
| FR-401 | 第 0 层：AX 树 / 窗口列表 / Android uiautomator，不依赖 OCR | P1 | 原生控件定位毫秒级；失败进入下探 | `rpa-explained.html` §06 |
| FR-402 | 第 1 层：ROI（上次坐标/patch，放大 1.5–2×）模板匹配或局部 OCR；`FrameOCR` 按 `frame.seq` 缓存 | P1 | 同帧只 OCR 一次；命中返回 `target_tier=1` | 同上 §06 |
| FR-403 | 第 2/3 层：整窗 OCR → 全屏 OCR（受 `timeout_ms` 约束），仍未命中触发 `on_timeout` | P1 | 场景 4 用例；无重复全屏识别 | 同上 §06 |
| FR-404 | 锚点以窗口为参照（`rel`）、记录显示器 id 与源帧缩放；跨屏错位检测 | P1 | 移动窗口后可回退定位成功 | 同上 §06 |
| FR-405 | OCR 引擎适配：macOS Vision 或 onnxruntime 模型；Windows WinRT OCR；Android `uiautomator dump` | P1 | 平台缺失时降级：仅第 0 层 + 显式报错 | 同上 §06 现状段 |

### MOD-5 失败自愈与修订（规格二）

| ID | 需求 | 优先级 | 验收摘要 | 详情 |
| :--- | :--- | :---: | :--- | :--- |
| FR-501 | 失败分类法 10 个失败码与事件 `routine.assert_failed / budget_exceeded / failed` | P0 | 失败码枚举一致；`POLICY_BLOCKED` 不 escalate | 规格二 §4/§11 |
| FR-502 | `DivergenceRecord` 落盘（`runs/<id>/divergences/`）、`routine.divergence` 事件、`resolution` 回填 | P0 | S1–S5 通过；原子写；脱敏 | 规格二 §5 |
| FR-503 | `seed_context` 注入（原目标 + 已完成步骤 + 现场帧 + 变量 + `divergence_id` + `experience_hints`） | P0 | 不重复 `log_user_input`；T7/T8 通过；**已实现**：`RoutineRunner` 构造 `seed_context` 时调用 `build_experience_hints()`（≤ 2 条 `failure_lesson`/`success_playbook`、带 id 与置信度、脱敏、≤ 600 字符）并落盘 `routine.divergence/v1`、回填 `resolution` | 规格一 §10.2；规格二 §5.4；规格三 §7.1 |
| FR-504 | `RevisionProposal`（diff 白名单、风险 low/medium/high、禁止规则） | P0 | **已实现**（`routines/revision.py`）：S8/S9/S10 通过；不自动改 verified；`test_routine_revision.py` | 规格二 §7.2/§7.3 |
| FR-505 | 版本升版门禁：lint → dry-run → 回归套件 → 人审 → 试跑 → verified；回滚生成新版本号 | P0 | **已实现**（`routines/revision.py` + `routine proposal/rollback` CLI）：S11/S12 通过；`revisions.jsonl` 审计 | 规格二 §7.4/§7.5 |
| FR-506 | `RegressionCase`（fixture / golden_trace / live）与 `routine test/verify`、覆盖率要求、结果 JSON、退出码 | P0 | **已实现**（`routines/regression.py` + `cli_routine.py`）：S13/S14 通过；`test_routine_regression.py` / `test_routine_cli.py` | 规格二 §8 |
| FR-507 | `FailureInjectionRule` 注入框架（默认关闭、10 注入点、可复现 seed） | P1 | **已实现**（`routines/inject.py`）：S6/S7/S15 通过；`test_routine_failure_injection.py` | 规格二 §6 |
| FR-508 | quarantine（连续失败 3 次或 fallback 率 ≥80%）与恢复、回滚 | P1 | **已实现**（`revision.record_run_outcome` + runner 自动隔离 + `routine quarantine`）：S11/S12 通过 | 规格二 §7.6 |

### MOD-6 经验记忆（规格三）

| ID | 需求 | 优先级 | 验收摘要 | 详情 |
| :--- | :--- | :---: | :--- | :--- |
| FR-601 | 经验卡片 `routine.experience/v1`（5 类 kind）与存储上限/TTL/脱敏/原子写 | P0 | E3/E4/E14/E16 通过；E16 并发写入集成测试已补齐（`tests/test_experience_concurrency_e16.py`） | 规格三 §4/§5 |
| FR-602 | 终态异步提炼（规则必跑 + 可选 LLM 降级）；噪声/取消/无动作过滤 | P0 | E1/E2/E5/E6 通过；**规则版与 LLM 提炼降级已实现**（`agent/experience_extractor.py`；`extract="hybrid"|"llm"` 一次低思考调用 + 严格 JSON 校验 + 一次重试，失败/超时降级规则卡；`llm_calls`/`tokens` 入审计） | 规格三 §5 |
| FR-603 | 零 LLM 检索（归一化/别名/scope/评分；**按目标平台取应用词表（`target`）**；候选窗口 Top 4 = 3 注入位 + 1 溢出候选）与首步注入（≤3 条、≤600 字符；末行超预算截断为 `…（已截断）`，放不下或预算已满的低分卡片整条丢弃并记账；不改 system prompt、不进回放） | P1 | E7–E9、E17、E19 通过 | 规格三 §6.3 / §6.5 / §7.2 / §13 |
| FR-604 | 反馈回写、置信度公式、合并去重、升级 routine 候选、`asr_alias` | P1 | E10–E13 通过；**反馈回写（成功涨分 / 同失败码记矛盾 / 两次矛盾自动退役）、合并去重、promotion 经验侧（`success_streak` + 24h 静默期 + 步骤一致度 ≥ 0.70 → `promoted_to_routine` + `routine.candidate/v1` 草稿 + `experience.promoted`）与 RoutineCompiler 消费候选（`routines/compiler.py`）已实现**；`asr_alias` 已接入 Router（`runtime._routine_aliases()`，`tests/test_routine_asr_alias.py`） | 规格三 §5.4/§8 |
| FR-605 | `experience` CLI：已实现 `list / search / show / add / edit / feedback / stats / doctor / forget(delete) / prune / export / import`（`--json`/`--dry-run`/退出码 0–3/错误三要素）；`prune` 默认预览、`import` 冲突需 `--merge` | P1 | E14、E15、E18、E20、E21 通过 | 规格三 §10 |

### MOD-7 后台运行与调度（PRD-10）

| ID | 需求 | 优先级 | 验收摘要 | 详情 |
| :--- | :--- | :---: | :--- | :--- |
| FR-701 | 独立 daemon 进程（`skydive-agent daemon run/start/stop/restart/status`），单实例 pid/flock | P1 | **已实现**（`daemon/` + `cli_daemon.py`）：重复启动被拒；优雅退出；`tests/test_daemon.py` | PRD-10 §7 FR-B01 |
| FR-702 | 本机 Control API（127.0.0.1:8791，Bearer token 0600） | P1 | **已实现**：无 token 401；非 loopback 绑定需显式开关 | PRD-10 FR-B02 |
| FR-703 | 作业模型与生命周期（queued/leased/running/succeeded/failed/cancelled/expired/deferred）、幂等键、优先级 | P1 | **已实现**：状态迁移测试全过；重复提交幂等 | PRD-10 FR-B03 |
| FR-704 | SQLite 状态库（jobs/schedules/leases/heartbeats/events），WAL，迁移、保留与归档 | P1 | **已实现**（`daemon/store.py`）：重启数据不丢；schema_version 迁移与损坏恢复 | PRD-10 FR-B04 |
| FR-705 | 串行 GUI Worker + `desktop_lock` 独占；交互优先；陈旧租约回收 | P1 | **已实现**（`daemon/locks.py` + `Daemon._start_next_job`）：两个作业不并发操作桌面；交互可暂停队列 | PRD-10 FR-B05 |
| FR-706 | 触发器：手动（CLI/API）、interval/cron、`watch` 常驻规则（仅空闲触发、cooldown） | P1 | **已实现**（`daemon/scheduler.py` + `Daemon._fire_schedules`）：到点触发；忙时按策略 defer/skip；不抢先台 | PRD-10 FR-B06 |
| FR-707 | 调度策略：misfire（skip/run_once）、重叠策略、时区/DST、jitter、暂停/恢复、队列上限 | P1 | **已实现**：休眠/关机后恢复行为明确 | PRD-10 FR-B07 |
| FR-708 | 前台交互让位与抢占（用户说话/操作 → 延后；Esc/新输入 → 取消；锁屏 → defer） | P1 | **已实现**：不打断用户；后台作业可恢复/重新排队（`user_activity`/`preempt`） | PRD-10 FR-B08 |
| FR-709 | 崩溃恢复：孤儿作业标记（默认 fail_no_retry，可选 requeue），不盲目重放 GUI | P1 | **已实现**（`Daemon.recover`）：kill -9 后重启状态正确 | PRD-10 FR-B09 |
| FR-710 | 通知（系统通知/Webhook；限流去重）与可观测（daemon.jsonl、job 日志、/healthz、metrics） | P2 | **已实现**（`daemon/notify.py` + `/healthz` + `/v1/daemon/metrics`） | PRD-10 FR-B10/B11 |
| FR-711 | 资源治理（队列上限、单作业超时、每日上限、静默时段、电池策略、存储配额） | P2 | **已实现**：队列上限/每日上限/静默时段/保留清理；超限拒绝并给出原因 | PRD-10 FR-B12 |
| FR-712 | 自启动集成（launchd / systemd user / Windows 启动项或计划任务）的安装/卸载命令 | P2 | **已实现**（`daemon install-service/uninstall-service`）：生成/删除服务文件；卸载不动数据目录（除非显式 `--purge-data --yes`） | PRD-10 FR-B14 |

### MOD-8 维护脚本接口（PRD-20）

| ID | 需求 | 优先级 | 验收摘要 | 详情 |
| :--- | :--- | :---: | :--- | :--- |
| FR-801 | 统一 CLI 命令组：`daemon / job / schedule / routine / divergence / experience / doctor / status / backup / restore / migrate / audit / secrets / diagnostics / completion` | P1 | **已实现**（`cli.py` + `cli_routine.py` + `cli_daemon.py` + `cli_maintenance.py`）：`--help` 完整、示例齐全 | PRD-20 §7 |
| FR-802 | 全局输出契约：标准化 `--json` 信封、稳定退出码 0–7、错误 = 位置+原因+怎么改 | P1 | **已实现**：脚本可判；错误模板可测试 | PRD-20 §8 |
| FR-803 | 安全默认：只读命令零副作用；破坏性命令 `--dry-run` 默认/`--yes`；secret 不进 argv；不与 daemon 双写 | P1 | **已实现**：锁冲突 423/退出码 3；secret 回显 `***` | PRD-20 §11 |
| FR-804 | `doctor / status` 自检与状态总览 | P1 | **已实现**（`cli_maintenance.py`）：输出问题严重级 + 修复建议；`--json` | PRD-20 FR-M03/M04 |
| FR-805 | `routine` 管理子命令（draft/compile/lint/list/show/run/verify/test/proposal/revisions/rollback/quarantine/export/import） | P1 | **已实现**（`cli_routine.py`）：与规格一/二/三 CLI 对齐 | PRD-20 FR-M05 |
| FR-806 | `divergence` / `experience` / `job` / `schedule` 管理 | P1 | **已实现**：分页/过滤/`--json`；经验维护回环 Admin API `/v1/experiences*` + 流程/分叉 API 已提供 | PRD-20 FR-M06–M08 |
| FR-807 | `backup / restore`（bundle 含 routines/experiences/proposals/audit/state.db；manifest+校验和；恢复前预览） | P1 | **已实现**（`cli_maintenance.py`）：备份→清空→恢复一致；dry-run 可用；恢复前自动备份 | PRD-20 FR-M10 |
| FR-808 | `migrate`（schema 升级；自动备份；失败回滚） | P2 | **已实现**：旧版本数据升级成功；错误给修复提示 | PRD-20 FR-M11 |
| FR-809 | `audit` 查询/导出/链哈希校验 | P2 | **已实现**：按时间/类型/actor 过滤；导出 jsonl/csv；哈希链篡改可检出 | PRD-20 FR-M12 |
| FR-810 | `secrets`（引用的 keychain/环境变量管理，值仅 stdin/keychain，不落盘） | P1 | **已实现**：值不出现在输出/日志/审计；`secrets check` 校验引用可达性 | PRD-20 FR-M13 |
| FR-811 | `diagnostics collect` 脱敏诊断包（版本/配置/doctor/日志/状态，默认不含截图） | P2 | **已实现**：金丝雀脱敏；默认不含截图/文本；`--include-*` 显式追加 | PRD-20 FR-M15 |
| FR-812 | 本机 Admin HTTP API（与 CLI 同 service 层，`/v1`，Bearer token，错误信封一致） | P1 | **已实现**：`:8790` 交互服务新增 `/v1/routines*`、`/v1/divergences*` 回环接口；daemon `:8791` Bearer token 控制面 | PRD-20 §9 |

### MOD-9 安全与治理（横切）

| ID | 需求 | 优先级 | 验收摘要 | 详情 |
| :--- | :--- | :---: | :--- | :--- |
| FR-901 | 凭据不入脚本/日志/经验/seed_context：`secret: true` 引用 keychain，`***` 脱敏，lint 拒绝明文 | P0 | 金丝雀测试全链路不出现 | 规格一 §10.3；规格二 §5.4；规格三 §5.5 |
| FR-902 | 破坏性步骤确认门禁（与 `parser._DESTRUCTIVE_PARTIAL_RE` 同源）与 `allow_destructive_auto=false` 默认 | P0 | 未确认时 `POLICY_BLOCKED`，不调 LLM | 规格一 §9；规格二 §4 |
| FR-903 | 仅最终输入触发；`voice_partial` 不触发流程；`verified` 才自动命中；连续失败/回归失败自动 quarantine | P0 | 用例 T1/T2/S11 | 规格一 §7；规格二 §7.6 |
| FR-904 | 数据面：`exclude_apps`、图片/events 保留期与清理、不把截图副本写入经验/提案 | P1 | 保留/清理测试通过；隐私应用无记录 | 规格三 §5.5；PRD-20 FR-M14 |
| FR-905 | 本机服务安全：loopback 默认、token 0600、目录 0700、文件锁防双写 | P1 | 无凭据请求 401；双写被拒 | PRD-10 FR-B13；PRD-20 §11 |
| FR-906 | 审计：`events.jsonl` + `revisions.jsonl` + `experience_events.jsonl` + `daemon.jsonl` 可查询/导出/链校验 | P2 | `audit export/verify` 通过 | PRD-20 FR-M12 |
| FR-907 | 本地/私有化模型选项与「数据不出网」说明；云端 VLM 显式提示 | P1 | 配置可切换本地端点；文档说明清晰 | 现有 `docs/local-model.zh-CN.md` |
| FR-908 | 屏幕 prompt injection 防护：安全判断放在工具调用层；敏感动作允许列表/确认；不把屏幕文本当指令 | P1 | 注入用例（伪造指令页面）不越权 | 调研评估 §9；规格一 §7/§9 |

---

## 8. 非功能需求总表（NFR）

| ID | 类别 | 要求 | 目标/阈值 | 验证方式 |
| :--- | :--- | :--- | :--- | :--- |
| NFR-01 | 性能 | 经验检索（500 条内） | ≤10 ms；候选 Top 4 装配、首步注入 ≤3 条且 ≤600 字符 | 基准脚本 + E7 |
| NFR-02 | 性能 | 0-LLM 回放本步定位 | 第 0 层几 ms–几十 ms；ROI 20–100 ms；整窗/全屏 100–400 ms（量级，需实测） | 真机 benchmark |
| NFR-03 | 性能 | daemon 作业提交/状态查询 | 提交 API P95 <200 ms；状态查询 <50 ms | PRD-10 测试 |
| NFR-04 | 可靠性 | 状态不丢、不双写 | SQLite WAL + 原子写 + 文件锁；重启恢复 | 崩溃/并发测试 |
| NFR-05 | 可靠性 | 幂等 | 相同 `idempotency_key` 重复提交只产生一个作业；取消/删除幂等 | PRD-10 §13 |
| NFR-06 | 安全 | 默认不暴露网络 | 仅 127.0.0.1；非 loopback 需显式；token 0600 | 安全测试 |
| NFR-07 | 隐私 | 不存密码/剪贴板/冗余截图 | 金丝雀全链路不出现；保留期可配 | E9/FR-901 |
| NFR-08 | 可观测 | 结构化事件 + 日志 + doctor | 每次任务可追踪到步骤/版本/耗时/结果 | 验收用例 + 演练 |
| NFR-09 | 可维护 | 配置/schema 版本化与迁移 | 升级不丢数据；失败可回滚 | PRD-20 FR-M11 |
| NFR-10 | 兼容性 | 平台与模型 | macOS 14+、Windows 10/11、Linux、Android（执行器已有）；Python 3.11+；任意 OpenAI 兼容视觉 LLM/ASR | 平台回归（按阶段） |
| NFR-11 | 可用性 | CLI 友好性 | `--help` 分组可读；错误三要素；TTY 颜色可关；非交互默认不提问 | PRD-20 §8 |
| NFR-12 | 可测试 | 离线可重复 | fixture 用例不触 OS/网络；注入规则可复现（固定 seed） | `routine test` 全绿 |
| NFR-13 | 兼容 | 不破坏现有行为 | 未命中 RoutineRouter 时与原 LLM 路径一致；`SHARED_SYSTEM_PROMPT` 字节不变 | 既有 pytest + hash 检查 |
| NFR-14 | 成本 | LLM 调用有界 | 回放 0 次；兜底 ≤1 次/任务；经验提炼异步且可关闭 | events 统计 + 配置 |

---

## 9. 里程碑与发布计划

| 阶段 | 范围（对应 FR） | 交付物 | 出口标准 |
| :---: | :--- | :--- | :--- |
| **P0 · 基线与骨架** | FR-104、FR-201 schema、FR-601/602 规则版经验、PRD-20 的 CLI 骨架（FR-801/802/803/804 只读部分） | 语料补录 10–20 条多步 GUI 轨迹 + 基线报告；`routines/state.py/schema.py/lint`；`experience` 规则台账；`doctor/status` | 基线可复现；噪声/取消入库=0；lint/doctor 可运行 |
| **P1 · 回放 MVP** | FR-102/103、FR-301–305、FR-401、FR-701–709、FR-805/806、FR-901–903 | `serve` 接 Router+Runner（显式命令触发 + 坐标无关动词 + ⓪ AX/窗口）；daemon + jobs/schedules（手动/cron/watch）；状态机抢占守卫与 memory | 3 条真实流程 0-LLM 回放成功；T1–T6/T10/T13 通过；daemon 作业重启不丢、不并发抢桌面 |
| **P2 · 自愈闭环** | FR-202、FR-402–405、FR-501–508、FR-603–605、FR-710–711、FR-807–812 | 编译器 + 三级定位 OCR + Divergence/Revision/Regression/Injection + 经验混合提炼与首步注入；`verify/test/backup/restore/audit/secrets/diagnostics`；通知与资源治理 | 失败→兜底→提案→人审→回归→升版全链路演示；S1–S16/E1–E16/B/M 用例通过；回归全绿 |
| **P3 · 治理与规模化** | FR-204、FR-405 跨平台、FR-712、FR-908 强化、可选多云/外接 | 自启动服务安装；Win/Android 定位器；quarantine 自动降级与告警；MCP/API 外接企业编排；指标仪表盘 | 跨平台至少 1 条流程通过；审计可导出；外部编排器可经 API 调度并回收结果 |

> 阶段可并行：P0 的语料/基线 + 规则版经验可与 P1 的 daemon 骨架并行；但 P2 的编译器/回归依赖 P1 的回放与事件。

---

## 10. 依赖、假设与风险

**依赖**
- D1 OCR 引擎（macOS Vision via `pyobjc-framework-Vision`，或 onnxruntime 轻量模型；Windows WinRT OCR；Android `uiautomator dump`）——需新增依赖或适配层。
- D2 平台辅助功能/屏幕录制权限（macOS 辅助功能 + 录屏；Windows UI 权限；Android ADB）。
- D3 视觉 LLM 与可选本地模型端点（已有 OpenAI 兼容抽象与本地服务脚本）。
- D4 系统自启动机制（launchd / systemd user / Windows 启动项）。

**假设**
- A1 使用者在自己的桌面会话内运行（非无头服务器）；锁屏/休眠期间不执行 GUI 作业。
- A2 单机单用户为主；团队/企业治理通过外接平台或后续 P3。
- A3 现有 `events.jsonl` 格式可向后兼容扩展（新增事件 kind 与字段，不改已有字段语义）。
- A4 LLM 兜底质量取决于所选 VLM；本地小模型场景下兜底成功率可能较低。

**主要风险**（详见调研评估 §9 与各 PRD）
- R1 探索期误操作 → 可逆优先、`--dry-run`、破坏性确认、沙箱/测试账号。
- R2 屏幕内容 prompt injection → 工具调用层约束、允许列表、敏感动作确认，不把页面文本当指令。
- R3 attended 权限继承与隐私 → 专用低权限账号、`exclude_apps`、本地模型选项、脱敏。
- R4 后台 GUI 作业打扰用户 / 锁屏失败 → 空闲检测、defer/让位、锁屏检测、通知。
- R5 规格多、实现易漏（抢占/记忆/回滚/回归夹具）→ 规格中的测试编号作为 DoD；失败注入常规化。
- R6 数据口径误用（调研统计为二手转引）→ 立项前回溯原始报告；以试点自有基线为准。
- R7 过度承诺“替代 RPA” → 对外口径保持“个人桌面级混合自动化”。

**开放问题（OQ）**

| 编号 | 问题 | 影响 | 待定 |
| :---: | :--- | :--- | :--- |
| OQ-01 | daemon 与 `serve` 的关系：v1 独立进程（本 PRD 假设）还是合并为 `serve --with-daemon`？ | 进程模型/锁/部署 | 建议独立进程，通过 lock+API 协作 |
| OQ-02 | 后台作业在用户空闲多久后启动？（默认 30 s？） | 体验与按时率 | P1 前配置化并实测 |
| OQ-03 | 失败自动重试边界：`ACTION_ERROR` 是否允许同一任务重试 1 次？ | 重复动作风险 | 默认不自动重试 GUI 动作 |
| OQ-04 | 经验提炼默认 `hybrid` 是否与本地小模型兼容？ | 成本/质量 | P0 先 `rules`，P1 实测再定默认 |
| OQ-05 | 回归用例 fixture 的获取方式（录制帧 + OCR 夹具半自动生成工具？） | P2 工作量 | P1 后设计小工具 |
| OQ-06 | `exclude_apps` 默认名单是否内置常见密码管理器/银行？ | 隐私默认值 | 建议提供空默认 + 文档建议 |
| OQ-07 | Windows/Linux 自启动与定位器实现排期 | P3 范围 | P2 后评估 |
| OQ-08 | 经验/修订数据是否允许跨设备同步？ | 隐私/架构 | v1 明确不做 |

---

## 11. 术语表

| 术语 | 含义 |
| :--- | :--- |
| ActionCommand | 两条车道唯一交汇点：`{verb, args, raw}`，由 `executor.execute` 执行 |
| 车道 A / 车道 B | LLM 探索路径 / RPA 流程脚本回放路径 |
| Routine | 一份声明式流程脚本 `routines/<id>.yaml` |
| RoutineRouter / Runner / Locator / Compiler / Store | 路由 / 回放执行器 / 三级定位漏斗 / 离线编译器 / 脚本存储（`routines/matcher.py` / `runner.py` / `locators.py` / `compiler.py` / `store.py`；OCR/AX/窗口列表 provider 需注入） |
| DivergenceRecord | 分叉点记录（失败现场结构化记录，`routine.divergence/v1`） |
| RevisionProposal | 修订提案（diff + 风险 + 证据 + 门禁结果） |
| RegressionCase | 回归用例（fixture / golden_trace / live） |
| Experience（经验卡片） | 跨会话可复用经验（成功要点/失败教训/ASR 别名/环境/偏好） |
| seed_context | 兜底移交时注入 `_run_goal` 的上下文（目标/已完成步骤/现场帧/变量/divergence_id/experience_hints） |
| daemon / job / schedule | 后台服务进程 / 后台作业 / 调度规则（PRD-10） |
| desktop_lock | 跨进程桌面独占锁：同一时刻只有一个执行者操作 GUI |
| Admin API | 本机管理 HTTP 接口（PRD-20 §9）；`:8790` 提供回环校验的 `/v1/experiences*`、`/v1/routines*`、`/v1/divergences*`；daemon `:8791` 提供 Bearer token 控制面（`/healthz`、`/v1/daemon/*`、`/v1/jobs*`、`/v1/schedules*`、`/v1/routines`） |

---

## 12. 变更记录

| 版本 | 日期 | 变更 |
| :---: | :---: | :--- |
| v1.10 | 2027-01-01 | 补齐 routines 失败注入/修订/回归执行器（`errors/divergence/revision/inject/regression`）与 `routine`/`divergence` CLI；落地 PRD-10 后台 daemon（`daemon/`：状态库/调度/锁/通知/控制 API/恢复/CLI）与 PRD-20 维护接口（`cli_maintenance.py`：doctor/status/schema/backup/restore/migrate/audit/secrets/cache/diagnostics/notify/completion）及 `scripts/ops/` 运维脚本库 + runbook；`asr_alias` 接入 Router；补齐 E16 并发写入集成测试；全量测试通过 |
| v1.9 | 2026-12-31 | 新增**上游同步能力**（个人派生版本专用）：`scripts/upstream_sync.py` 九个子命令（`doctor/init/check/fetch/log/merge/push/pr/sync`）+ `.github/workflows/upstream-sync.yml` 每日定时同步 + `docs/upstream-sync.zh-CN.md`；同步上游 65 个提交并解决 `reflector.py` 冲突（以上游重写的反思解析器为基线，保留本仓库"字典型 `next_action_plan` 拍平"能力）；同步 PR #2 合并后本地全量 778 passed / 7 skipped |
| v1.0 | 2026-12-22 | 首版总览：整合已有 3 份规格 + 调研评估 + 2 个 HTML 解释页；新增 PRD-10 后台运行、PRD-20 维护脚本接口，形成 FR（总览 64 条；PRD-10 另含 14 条 FR-B、PRD-20 另含 20 条 FR-M）/NFR（14 条）总表与 P0–P3 里程碑 |
| v1.1 | 2026-12-22 | 同步经验注入装配规则（规格三 v0.2）：检索候选窗口由 **Top 3 改为 Top 4**（3 个注入位 + 1 条溢出候选），补写「末行截断 `…（已截断）」与「整条丢弃低分卡片」分支、记账字段与验收 E17；更新 S4、FR-603、NFR-01 与文档地图（规格三 17 条验收） |
| v1.8 | 2026-12-29 | routines 核心包落地：`state/schema/lint/matcher/compiler/runner/locators/store`；`store.py` 提供无 PyYAML 的 YAML 子集读写、`.history/` 归档、`revisions.jsonl`、`script_sha256` 规范化、状态机与凭据落盘拒绝；同步 FR-203/FR-503/FR-604、术语表与通用约定（本地 598 passed / 2 skipped，routines 111 passed，模拟 Linux 宿主 routines 111 passed） |
| v1.7 | 2026-12-27 | 补齐 `seed_context.experience_hints` 经验侧 helper：`build_experience_hints()`（≤ 2 条相关 `failure_lesson`/`success_playbook`，带 `失败×N/成功×N`、置信度、id，脱敏，≤ 600 字符，截断/跳过规则）（规格三 v0.13，E22）；FR-503 同步；RoutineRunner 接入已在 routines 包落地 |
| v1.6 | 2026-12-27 | 补齐经验 promotion 经验侧：`stats.success_streak`、24h 静默期、步骤一致度 ≥ 0.70、`promoted_to_routine` + `<experience dir>/candidates/<id>.json`（`routine.candidate/v1` draft，不自动 verified）+ `experience.promoted` 事件与审计（规格三 v0.12，E12 ✅）；FR-604 同步 |
| v1.5 | 2026-12-27 | 补齐经验维护入口：CLI `experience prune / export / import`（`prune` 默认只预览、`--apply` 退役/淘汰；`export --anonymize`；`import` 按匹配键合并、冲突退出码 3），规格三 v0.8 验收 E14/E21；FR-605 同步 |
| v1.4 | 2026-12-26 | 补齐经验维护入口：CLI `experience search / show / add / feedback / stats / doctor` 与 Admin API `POST /v1/experiences/{id}/feedback`（规格三 v0.7、验收 E20）；FR-605 同步 |
| v1.3 | 2026-12-26 | 同步经验记忆的平台化范围线索与上游 v0.2.1 集成点：`target` 贯穿检索（按目标平台取应用词表、卡片平台与目标平台比对；CLI `--target` / Admin API `?target=`），规格新增 §6.5「与上游 v0.2.1 的集成点」与验收 E19（规格三 v0.6） |
| v1.2 | 2026-12-22 | 同步经验记忆维护入口（规格三 v0.3）：`experience list/edit/forget(delete)` 与仅回环 Admin API `GET/PATCH/DELETE /v1/experiences`（同 service、dry-run、`.bak` + 审计 + 文件锁）；更新文档地图、FR-605、FR-806、术语表与规格三验收 E15/E18 |
