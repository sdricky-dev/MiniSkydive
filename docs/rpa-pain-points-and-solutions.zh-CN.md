# RPA 行业痛点调研与本项目解决方案评估

> 调研/评估时间：2026-12-22  
> 评估对象：MiniSkydive（流式桌面 Agent）× RPA 流程层方案（含三份规格与经验记忆方案）  
> 方法：公开网络检索（2025–2026 中英文行业综述、厂商与安全机构博客、OWASP 等）→ 痛点清单 → 与本项目现状逐条对照 → 可行性分级 → 方案与阶段规划 → 指标与风险  
> **落地状态更新（2027-01-01）**：文中"尚未实现/待实现"为调研时点（2026-12-22）的快照；routines 回放/定位/失败注入与修订/回归执行器、`routine`/`divergence` CLI、PRD-10 后台 daemon、PRD-20 维护接口与 ops 脚本库已按规格落地，详见 `docs/prd-00-overview.zh-CN.md` v1.10。  
> **数据口径提醒**：下文统计数字多来自 2025–2026 行业博客/咨询公司转引的 Deloitte / Forrester / Gartner / EY / IDC / 艾瑞 / OWASP 数据，二手转引且口径不一，部分来自厂商内容营销（存在夸大替代方案或自家产品的动机）。它们适合判断**方向与量级**，不宜当作精确定论；引用处均附链接，关键数字建议在正式立项前找到原始报告复核。

---

## 1. 结论速览（TL;DR）

1. **传统 RPA 的根因痛点不是“点得不够快”，而是四个结构性矛盾**：① 脆性（脚本绑定坐标/选择器，界面或流程一变就坏）；② 只能吃结构化规则（例外与理解力不足）；③ 维护成本吞噬预算（多数口径为总预算的 60%–75%）；④ 凭据/治理/审计（影子 bot、共享账号、缺少问责）。
2. **行业数据很一致**：RPA 项目失败/停滞率约 30%–50%；60%–75% 的自动化预算花在维护而非新自动化；67% 的 RPA 项目在 18 个月内出现显著 bot 故障；60% 的流程存在 RPA 无法处理的例外。**纯 AI Agent 也不是万能药**：演示好看、上线后 70%–95% 失效，Gartner 预计到 2027 年超 40% 的 agentic AI 项目被取消——2026 年的共识是**混合架构**（确定性执行 + 智能体理解/兜底/编排 + 治理）。
3. **本项目（MiniSkydive + 流程层方案）在“个人桌面/团队长尾流程”这个范围里，能解决上述多数痛点的核心部分，且已把方案拆成可实现的规格**：LLM 探索一次 → 轨迹编译成声明式流程脚本 → 0-LLM 回放 → 三级定位兜底 → 失败写分叉记录 + LLM 兜底 + 修订提案 + 回归门禁 → 经验记忆提升首次成功率。**这是“个人桌面级混合自动化”的原型，不是企业级 RPA 平台的替代品。**
4. **能解决/显著缓解（★★★★，4 条）**：维护成本与修订（P3：人从重写脚本变为审阅修订）、异常与理解力不足（P4）、开发门槛与长尾不经济（P7）、纯 Agent 不可靠（P12：主路径 0-LLM 回放 + 有界兜底）。
5. **能解决但依赖规格落地（★★★，4 条）**：脆性（P1：三级定位 + 语义锚点 + 断言已设计，OCR/AX/跨平台定位器待实现）、项目失败率与规模化（P2：个人/长尾场景）、困在 UI 层（P6：优先 CLI/API/深链）、触发与单任务抢占（P8：状态机已规格化，排队/调度未做）。
6. **部分缓解（★★，4 条）**：非结构化数据（P5：本地 OCR/视觉可理解，非批量文档流水线强项）、凭据与权限（P9）、审计与合规证据（P10）、影子 RPA 治理（P11）——有 secret 槽位、事件审计、lint/状态机雏形，但缺 RBAC/不可变日志/合规认证/企业 PAM。**企业级无人值守 VM 农场、高并发事务、SOC2/ISO 27001/EU AI Act 合规包、流程挖掘与跨部门编排平台、WORM 审计与 SIEM 集成：本项目不做**，应由企业现有编排平台/安全体系承接，本项目通过 MCP/API 暴露流程，作为“桌面执行节点 + 智能体大脑”接入。
7. **实施建议**：按三份规格 + 经验记忆规格分 P0–P3 落地；**先量基线再谈提升**（现有语料 149 段里仅 14 段含真实动作、8 段有 GUI 输入，不能拿 28 条“task_completed”当成功率）；没有企业级资源投入时，不要对外宣称“替代 RPA”。

---

## 2. 互联网调研：RPA 的 12 个痛点（带证据）

| # | 痛点 | 公开数据 / 证据（均为 2025–2026 转引或行业博客） | 来源 |
| :---: | :--- | :--- | :--- |
| P1 | **脆性**：UI 改版、字段布局变化、窗口/分辨率变化即失效 | 67% 的 RPA 项目在 18 个月内出现显著 bot 故障；45% 企业每周遭遇需人工介入的 bot 故障；艾瑞口径：RPA 平均流程执行失败率 12.7%，其中 43% 源于业务流程动态变化、31% 源于规则引擎适配不足（某银行信贷表单字段改版后机器人一天告警上百次） | [NCloudX](https://www.ncloudx.ai/blog/rpa-vs-ai-agents-2026-executive-guide)、[AI Runs My Company](https://www.airunsmycompany.com/blog/rpa-vs-ai-agents)、[CSDN MCP 社区](https://mcp.csdn.net/6a32119110ee7a33f27e59cc.html) |
| P2 | **项目失败/停滞率高、难规模化** | 30%–50% 的 RPA 项目未达目标或失败/被放弃（Deloitte 2026、EY）；约 50% 的项目在流程变异超过预编脚本时停滞（Forrester）；Gartner 称近 50% 的 RPA 项目无法走出试点；Forrester 称 70% 的 RPA 项目在 50 个 bot 以内就触及经济性天花板；Deloitte 调研 63% 组织未达预期上线周期、37% 超预算 | [AI Hive](https://aihive.global/blog/ai-agent-vs-rpa)、[eCorpIT](https://ecorpit.com/replace-rpa-computer-use-agents-cost-architecture-2026)、[Webkorps](https://www.webkorps.com/blog/rpa-is-not-enough-why-intelligent-automation-is-replacing-it/)、[Superkind](https://superkind.ai/blog/rpa-vs-ai-agents)、[Mindflow](https://mindflow.io/blog/agentic-automation-vs-rpa-what-actually-changes-for-enterprise-it) |
| P3 | **维护成本吞噬预算** | 60%–75% 的自动化预算用于维护既有脚本而非新建价值（Deloitte 2026 / NCloudX）；Forrester 口径维护占 RPA 项目总成本最高 60%；有分析称许可费只占 TCO 的 25%–30%，每 $1 许可背后约 $3.41–$4.00 咨询与维护；45% 企业有每周 bot 故障 | [AI Hive](https://aihive.global/blog/ai-agent-vs-rpa)、[NCloudX](https://www.ncloudx.ai/blog/rpa-vs-ai-agents-2026-executive-guide)、[Webkorps](https://www.webkorps.com/blog/rpa-is-not-enough-why-intelligent-automation-is-replacing-it/)、[AI Runs My Company](https://www.airunsmycompany.com/blog/rpa-vs-ai-agents) |
| P4 | **例外处理差、规则覆盖窄** | 60% 的企业流程包含 RPA 无法处理的例外，真正完全适合固定规则的自动化空间只有约 5%；只有 20%–30% 的 RPA 项目被认为完全成功 | [NCloudX](https://www.ncloudx.ai/blog/rpa-vs-ai-agents-2026-executive-guide)、[AI Runs My Company](https://www.airunsmycompany.com/blog/rpa-vs-ai-agents)、[Webkorps](https://www.webkorps.com/blog/rpa-is-not-enough-why-intelligent-automation-is-replacing-it/) |
| P5 | **非结构化数据无能为力** | 约 80% 的企业数据是非结构化；邮件、扫描件、PDF 版式变化、口语指令都会让固定脚本失效，需要 OCR/NLP/LLM 预处理 | [lowtouch.ai](https://lowtouch.ai/rpa-is-dead-what-killed-it-cto-ai-agents-replacement)、[菜鸟AI/php186](https://www.cn486.com/news/4197369) |
| P6 | **困在 UI 层、弱于 API** | 屏幕抓取/选择器比 API 稳定性差一个量级；老系统无 API 才被迫用 UI 自动化；2026 共识是能用 API/CLI/工具就优先用，UI 只兜底 | [AI Runs My Company](https://www.airunsmycompany.com/blog/rpa-vs-ai-agents)、[Dev48](https://dev48.org/en/articles/rpa-vs-ai-agents-key-differences-use-cases-and-how-they-work-together) |
| P7 | **开发门槛高、长尾流程不经济** | 需求→梳理→开发→UAT 周期长，CoE 排期与单 bot 成本让中长尾流程无法立项；低代码/平民开发又催生“影子 RPA” | [来也 APA 白皮书摘要](https://www.sgpjbg.com/labelsyh/qiyeliuchengzidonghuashengji.html)、[Meets Consulting](http://meetsc.co.jp/blog/en/1_eradicating-shadow-rpa-coe-setup-and-it-general-controls_465.html) |
| P8 | **触发器僵化、多任务协同弱** | 多为定时/邮件/队列触发，不会“看到什么就做什么”；多流程需要弹性调度和中间判断时协同成本高 | [CSDN MCP 社区](https://mcp.csdn.net/6a32119110ee7a33f27e59cc.html) |
| P9 | **凭据与权限风险大** | OWASP 非人类身份 Top 10（2025）列出：不当离场、密钥泄露、过度授权、长期密钥、身份复用、人类借用 NHI；常见模式是密码写在工作流文件里、多个 bot 共享登录、bot 借用个人账号（继承全部权限、审计显示“人”在操作）、影子 bot 存明文 `.env` | [Safeguard](https://www.safeguard.sh/resources/blog/what-is-rpa-and-what-security-risks-does-it-bring)、[Safeguard（共享登录）](https://safeguard.sh/resources/blog/do-rpa-bots-need-their-own-identity-or-a-shared-login)、[NHIMG](https://nhimg.org/ai-agent-vs-rpa-bot-identity-guide)、[Techelix](https://techelix.co/blogs/secure-rpa-infrastructure-zero-trust-governance) |
| P10 | **审计与合规证据不足** | bot 操作难以追溯到版本、负责人与审批；UI 自动化产生的审计证据弱于系统级控制；EU AI Act 对高风险场景要求审计轨迹与人工监督（2026-08 起）；OWASP 2026 / NIST 要求不可变日志、零信任、高风险人工把关 | [NHIMG（RPA 身份治理）](https://nhimg.org/faq/what-do-teams-get-wrong-about-rpa-in-identity-governance)、[Signity](https://www.signitysolutions.com/blog/replace-rpa-with-ai-workflow-optimization)、[NCloudX](https://www.ncloudx.ai/blog/rpa-vs-ai-agents-2026-executive-guide) |
| P11 | **影子 RPA 与治理缺失** | 业务部门自行搭建的 bot 无清单、无 owner、无变更控制；开发者离职后无人能修，成为“业务连续性风险”；IT 无法掌握资产 | [Meets Consulting](http://meetsc.co.jp/blog/en/1_eradicating-shadow-rpa-coe-setup-and-it-general-controls_465.html)、[Layer3 Labs](https://www.layer3labs.io/governance/rpa-risks-and-governance-checklist) |
| P12 | **纯 AI Agent 替代同样不可靠** | 70%–95% 的演示级企业 AI Agent 上线真实流程后失效；76% 的 Agent 部署在头 90 天出现严重故障；多 Agent 系统 40% 在 6 个月内失败；Gartner 警告到 2027 年超 40% agentic AI 项目因成本/价值/风控被取消；另有数据称 80% 组织报告 Agent 出现越界行为 | [AISquadX](https://www.aisquadx.tech/blog/ai-automation-maintenance-guide-2026)、[Eluminous](https://eluminoustechnologies.com/blog?p=24997)、[NCloudX](https://www.ncloudx.ai/blog/rpa-vs-ai-agents-2026-executive-guide) |

**痛点之间的因果链**（看懂为什么传统 RPA 越用越贵）：

```
规则/选择器绑定 UI ──▶ 界面/流程一变就坏（P1）──▶ 大量例外靠人（P4）与维护（P3）
        │                                                │
        ▼                                                ▼
  只吃结构化（P5）──▶ 适合流程仅约 5% ──▶ 项目难规模化/失败率高（P2）
        │
        ▼
  靠共享账号/明文密钥硬撑（P9）──▶ 影子 bot、无 owner、审计弱（P10/P11）
```

---

## 3. 2026 行业共识：混合架构（不是纯 RPA，也不是纯 Agent）

- **分工公式**：**Agent = 大脑**（理解非结构化输入、规划、处理例外、编排）；**RPA/API/CLI = 手脚**（确定性执行、可回放、可审计）；**治理 = 护栏**（人审、权限、审计、回滚）。
- 代表观点：
  - “hybrid automation architecture uses RPA as the execution muscle and agentic AI as the cognitive brain”（[Dev48](https://dev48.org/en/articles/rpa-vs-ai-agents-key-differences-use-cases-and-how-they-work-together)）；
  - “two-tier stack：稳定、高量、结构化工作保留确定性 bot；异常处理、非结构化数据、多步推理交给 agent 层”（[AI Runs My Company](https://www.airunsmycompany.com/blog/rpa-vs-ai-agents)）；
  - ROI 口径：AI agents 约 8:1 vs RPA 约 2:1（Deloitte 数据转引），但 Agent 推理 token 消耗可能是 bot 的 5–30 倍，无分层则成本失控（[NCloudX](https://www.ncloudx.ai/blog/rpa-vs-ai-agents-2026-executive-guide)）；
  - 纯 Agent 的维护同样是长期成本：**上线后同样需要监控、评估、成本上限与 owner**（[AISquadX](https://www.aisquadx.tech/blog/ai-automation-maintenance-guide-2026)）。
- **对本项目的启示**：本项目的“LLM 探索一次 → 沉淀流程脚本 → 0-LLM 回放 → 失败才回 LLM → 离线修订 → 经验提示”正是把混合架构落到**个人桌面**上的实现；它同时回应 P1/P2/P3/P4/P7/P8/P12，但企业级 P9/P10/P11 的治理部分只做了雏形。

---

## 4. 本项目现状盘点（2026-12-22 核对）

| 分类 | 内容 | 依据 |
| :--- | :--- | :--- |
| **已有代码（可直接复用）** | 流式语音 + 屏幕双驱动、快/慢双模型（`agent/runtime.py`、`agent/reflector.py`）；文本指令 DSL 与解析（`actions/parser.py:222`）；确定性执行器：macOS（`executor.py:239`）、Windows（`windows_executor.py:734`）、Android（`android_executor.py:368`）、Linux（`linux_executor.py:543`）、App 端 `_SkydiveWireExecutor`（`skydive_session.py:303`）、DryRun；全量轨迹 `events.jsonl + frames/ + history.txt`（`context/history_store.py:368`）；跨重启对话摘要（`build_startup_digest`，`history_store.py:534`）；屏幕变化监听（`submit_screen_watch`，`runtime.py:795`）；MCP 工具与 SKILL/插件；本地 SenseVoice ASR；OpenAI 兼容任意 VLM/ASR（含本地模型脚本 `scripts/serve_*`） |
| **已有规格、尚未实现** | ① 回放状态机与抢占矩阵（`docs/routine-replay-state-machine.zh-CN.md`）；② 失败注入与修订格式（`docs/routine-failure-injection-revision.zh-CN.md`）；③ 经验记忆（`docs/routine-experience-memory.zh-CN.md`）；另在 `docs/rpa-explained.html` / `rpa-architecture-animated.html` 中有流程脚本 schema、三级定位漏斗、编译器/路由/回放器/Router/Locator 的完整设计 | `src/skydive_agent/` 下**没有** `routines/` 包（已核对：仅 specs） |
| **现状语料（实测）** | `runs/desktop/events.jsonl` 当前 1140 行事件、149 个任务段、28 条 `task_completed=true`；其中仅 **14 条含动作动词、8 条含 GUI 输入（click/drag/type）**，14 条是仅 `say/noop` 的噪声“成功段”（如 `Mhmm.`、`Good.`、`系。`），「打开计算器」类重复出现 7 次 | 本地统计脚本（本次核对） |
| **未覆盖（非目标/需外部）** | 企业 RBAC/SSO/PAM、服务器化无人值守 VM 农场、任务队列/并发调度/多租户、流程挖掘、WORM 审计与 SIEM、SOC2/ISO 27001/EU AI Act 合规包、企业 API 网关、原生 Windows/Android 定位器实现 | 三份规格“非目标”章节与本项目定位 |

---

## 5. 痛点 → 本项目能否解决（逐条评估）

评级说明：**★★★★ 能解决/显著缓解**（方案已成形且核心能力已有）；**★★★ 能解决但依赖规格落地**；**★★ 部分缓解**（有边界或需补齐）；**★ 基本不解决**（需外部系统/超出定位）。

| 痛点 | 本项目能否解决 | 方案与对应规格/代码 | 限制与真话 |
| :---: | :---: | :--- | :--- |
| **P1 脆性（UI 改版/分辨率变化）** | ★★★（个人桌面；定位层落地后 ★★★★） | 三级定位漏斗（⓪ AX/窗口列表 → ① ROI 参考图/模板匹配/局部 OCR → ② 整窗 OCR → ③ 全屏 OCR）；语义锚点 + 窗口相对 `rel` + patch；条件等待 + 本地断言；失败自动升级 LLM 兜底并走修订；ASR/应用别名与经验记忆 | OCR 引擎与跨平台定位器尚未实现（规格 `rpa-explained.html §06`）；自绘 UI/游戏/强动态列表仍不稳；AX 依赖平台（macOS 可用，Win/Android 待做）；模板/OCR 有误差需要置信度与重试 |
| **P2 项目失败率高/难规模化** | ★★★（长尾与个人场景） | 自然语言即需求：一次探索 → 成功轨迹**离线编译**成流程脚本（去噪、参数化、相对坐标、断言）→ 试跑确认 `verified`；经验记忆把首次成功率抬高；失败有兜底而非直接烂尾 | 没有 `routines/` 实现与真实 benchmark；现有语料不足以验收（仅 8 条 GUI 输入）；复杂跨系统流程仍要设计；企业级规模化不在定位内 |
| **P3 维护成本吞噬预算** | ★★★★（架构上对症） | ① 回放 0-LLM，成本与延迟稳定；② 失败时写 `DivergenceRecord`，离线生成 `RevisionProposal`（白名单低风险 diff，如锚点/超时/等待），人审 + lint + 回归门禁后升版；③ `RegressionCase`（fixture/golden/live）防止改一处坏一处；④ 经验记忆用反馈衰减替代“重写” | 需要建设 fixture 夹具与回归套件；仍需人审；回归用例自身要维护；对流程数成百上千的企业，缺集中治理平台 |
| **P4 例外处理差、规则覆盖窄** | ★★★★ | 大模型负责前置理解（语音/文本/界面）与例外兜底；常态路径沉淀成脚本；`seed_context` 把原目标 + 已完成步骤 + 现场截图 + 经验失败教训交给 LLM 只处理偏差；`on_failure` 按 `escalate/abort` 可配 | 兜底每步 0.8–3 s 且有 token 成本；高风险决策仍需人工确认；`POLICY_BLOCKED` 不允许兜底绕过；模型可能误判（防锚定/以当前画面为准） |
| **P5 非结构化数据** | ★★ | 语音（本地 ASR）、屏幕截图、OCR 文本、剪贴板/窗口信息都可进入模型上下文；慢规划器可 `run_bash` 调外部工具/脚本 | 不是批量文档流水线（PDF/发票/邮件批量抽取需外部 OCR/IDP 或自建）；本地 OCR 尚未接入；云端 VLM 有隐私边界，需本地模型/私有化 |
| **P6 困在 UI 层、弱于 API** | ★★★ | 方案明确“能用 CLI / URL Scheme / AppleScript / API 就不点坐标”；慢规划器已有 `run_bash`；流程脚本可含 `tool: bash` 步骤；`open_url` 等深链 | 企业系统 API 的鉴权/限流/事务/对账未做；只能做“单机可触达”的 API/CLI；仍以桌面 GUI 为主战场 |
| **P7 开发门槛高、长尾不经济** | ★★★★ | 说一句话 → 探索 → 轨迹编译脚本；经验记忆/编译让边际成本骤降；CLI `routine draft/lint/verify/run --dry-run` 降低维护门槛 | 需要 lint/审核/去重/owner 防止碎片化（否则变成个人版“影子 RPA”）；复杂分支与新应用仍靠一次探索 + 人审 |
| **P8 触发器僵化、多任务协同弱** | ★★★ | 语音终稿 + 文本/API + 正则触发 + 屏幕变化监听（`submit_screen_watch`、`_visual_diff_ratio`）+ 常驻 `watch` 规则；回放状态机与抢占矩阵（Esc/stop/最终输入/supersede 与 partial Suppress/watch Skip） | 单任务模型：无排队、无并发调度、无常驻定时队列（v1 明确不排队）；`proactive_screen_watch` 默认在 config.py 为 False（用户配置可开）；多流程协同需外部编排 |
| **P9 凭据与权限风险** | ★★（个人桌面）→ 企业仍需外部 | 跑在用户桌面会话，不额外存企业密码；`secret: true` 槽位引用 keychain、`***` 脱敏、lint 拒绝明文凭据、secret 禁走剪贴板、`type` 步骤串行；破坏性步骤确认、`verified` 才自动命中、连续失败 quarantine | 没有企业 PAM/NHI 生命周期（独立账号、短时凭据、轮换、离场回收）；**attended bot 复用用户权限**——用户能干什么 bot 就能干什么（需要最小权限桌面/专用账号/确认门禁）；屏幕内容送云端 VLM 需防数据外泄（本地模型/私有化） |
| **P10 审计与合规证据不足** | ★★ | `events.jsonl` + `frames/` + `history.txt` 全量轨迹；`routine.*` 事件；`DivergenceRecord` + `RevisionProposal` + `revisions.jsonl` + 回归结果都可追溯版本/原因/证据 | 缺不可变/WORM 日志、RBAC、审批流、审计导出、SIEM 对接；EU AI Act 高风险场景（信贷/就业/保险等）需要人工监督 + 文档化风险管理，当前不具备合规认证 |
| **P11 影子 RPA 与治理缺失** | ★★ | 规格里有：`verified/quarantined/draft` 状态机、人审门禁、版本归档、回滚、连续失败隔离、`revisions.jsonl` 审计、CLI doctor/lint、`exclude_apps` | 缺集中 inventory/CMDB、owner 字段、组织级 CoE 流程、资产看板、离场回收；个人可一句话建流程需要强 lint 与审计脚本来防“影子 routine” |
| **P12 纯 Agent 替代不可靠** | ★★★★（架构选择上） | 本项目即混合：LLM 只做一次探索/兜底/经验提炼，主路径 0-LLM 确定性回放；失败有界（`max_llm_fallbacks=1`）、注入测试可量化；不像纯 Agent 每步调模型（0.8–3 s、token 依赖、随机性） | 探索阶段仍可能误操作（需 dry-run/确认/可逆优先/沙箱）；屏幕内容可能含 prompt injection（网页/邮件里的指令）→ 必须在工具调用层做约束；仍需人审与回滚 |

**统计**：12 个痛点中，**★★★★ 4 个（P3/P4/P7/P12）、★★★ 4 个（P1/P2/P6/P8）、★★ 4 个（P5/P9/P10/P11）、★ 0 个**——结论是“**能解决个人桌面/长尾场景的核心痛点，企业级治理与规模化需要外接平台**”，不是“RPA 的全面替代”。

---

## 6. 解决方案规划（按工作流 → 对应规格章节 → 阶段）

### 6.1 五大工作流

| 工作流 | 覆盖痛点 | 核心交付 | 对应文档/章节 | 阶段 |
| :--- | :--- | :--- | :--- | :---: |
| **A. 定位与流程脚本层** | P1、P6、P7 | `routines/schema+store+compiler`；三级定位漏斗（AX/窗口 → ROI 模板/OCR → 整窗 → 全屏）；`rel`/patch 锚点；`wait_for` 条件等待与本地断言；`tool: bash` 优先 | `rpa-explained.html` §04–06；状态机规格 §13 第 11 项 | P0–P2 |
| **B. 回放状态机与并发** | P8、P10、P12 | `routine_running / routine_escalating` 状态；`_active_task` 注册与取消点；抢占矩阵（最终输入 supersede、Esc/stop cancel、partial Suppress、watch Skip）；预算（36 步 / 120 s / loop 50 / fallback 1） | `docs/routine-replay-state-machine.zh-CN.md` 全文 | P1 |
| **C. 失败自愈与修订** | P3、P4、P12 | `DivergenceRecord`（10 个失败码）；`seed_context` 注入；`RevisionProposal`（白名单 diff + 风险分级）；`RegressionCase`（fixture/golden/live）+ `routine verify` 门禁；`FailureInjectionRule`；quarantine/rollback | `docs/routine-failure-injection-revision.zh-CN.md` 全文 | P1–P2 |
| **D. 经验记忆** | P2、P4、P7 | `routine.experience/v1` 卡片（success_playbook / failure_lesson / asr_alias / env_note / preference）；终态异步提炼（规则 + 可选 LLM）；零 LLM 检索评分（候选 Top 4：3 注入位 + 1 溢出候选）；首步注入 ≤3 条且 ≤600 字符（超预算末行截断 `…（已截断）`、低分卡片整条丢弃；不改 system prompt）；反馈衰减 + 升级 routine 候选 | `docs/routine-experience-memory.zh-CN.md` 全文 | P0–P2 |
| **E. 安全与治理基线** | P9、P10、P11 | keychain 引用与 `***` 脱敏、lint 拒明文凭据/过短 trigger；确认门禁（破坏性清单与 `_DESTRUCTIVE_PARTIAL_RE` 同源）；`revisions.jsonl`/`events.jsonl` 审计导出；`exclude_apps`；本地/私有模型选项；quarantine | 失败修订规格 §10.3/§7；经验规格 §5.5/§7.5；状态机规格 §7 | P0–P2 |
| **F. 企业级外接（不做内核）** | P2/P9/P10/P11 的企业部分 | 通过 MCP/HTTP API 把 `routine` 暴露给企业编排器（如 UiPath Maestro/来也/内部调度）；由外部提供 RBAC/SSO、队列、WORM 审计、合规认证；本项目定位为“桌面执行节点 + 智能体大脑” | 状态机规格 §13 第 12 项；MCP 工具 `routine_list/run` | P3（可选） |

### 6.2 优先级排序（价值 / 成本 / 风险）

| 优先级 | 事项 | 理由 | 预估工作量 | 完成标准（出口） |
| :---: | :--- | :--- | :---: | :--- |
| **P0** | 语料补录与基线度量；规格先行（已完成 3 份规格）；**规则版经验台账**（无 LLM）；`routines/state.py + schema.py + lint` 骨架 | 没有基线无法证明 ROI；规则版经验当天可验证收益；规格已把风险前移 | 3–5 人日 | 录 10–20 条多步 GUI 轨迹；输出基线成功率/失败分布；噪声/取消入库=0 |
| **P1** | 回放 MVP：Router（显式命令触发）+ Runner + **只支持坐标无关动词 + ⓪ AX/窗口定位** + 断言 + 状态机/抢占守卫 + 事件/日志复用 + `--dry-run` | 先拿下“最稳的一类流程”，验证 0-LLM 回放、Esc 取消、partial 抑制、memory 写入 | 6–9 人日 | 3 条真实流程回放成功且 LLM 调用=0；T1–T6/T10/T13 用例通过；无并发抢占 |
| **P2** | 三级定位（接入 macOS Vision OCR 或 onnxruntime 轻量 OCR + numpy 模板匹配）+ 编译器（events.jsonl → draft）+ `DivergenceRecord`/`seed_context`/`RevisionProposal`/`RegressionCase`/失败注入 + 经验记忆混合提炼与首步注入 | 补上脆性/例外/维护/首次成功率四大痛点的闭循；形成“探索→沉淀→回放→失败→修订→经验”完整环 | 12–18 人日 | 失败→兜底→提案→回归→升版全链路一条演示通过；注入用例与回归全绿；金丝雀脱敏通过 |
| **P3** | 治理与规模化：`revisions.jsonl`/审计导出、quarantine 自动降级、`asr_alias` 进 Router、经验升级 routine 候选、MCP/API 对外暴露、角色/权限边界（至少单机多用户隔离）；跨平台定位器（Windows UIA / Android uiautomator） | 从个人工具走向团队/企业接入；补齐非功能属性 | 视范围（2–4 周+） | 审计可导出；外部编排器可经 API 调用并回收结果；跨平台至少 1 条流程通过 |

> 说明：人日为粗估（1 人熟悉代码库的前提下），未含 OCR 引擎调优与跨平台测试；建议每个阶段先用 `--dry-run` + 回归套件自证，再开真实回放。

---

## 7. 评估矩阵与总体判断

| 维度 | 评估 | 说明 |
| :--- | :--- | :--- |
| **技术可行性** | **高** | 解析器/执行器/事件流/轨迹存储/监听均在现有代码里；三份规格把状态、失败、修订、经验全部拆到字段级；唯一需要新增的外部依赖是 OCR（macOS Vision 或 onnxruntime 模型）与跨平台定位器 |
| **差异化价值** | **高（个人桌面/长尾）** | 与 RPA 工具相比：无需手写选择器、自然语言驱动、失败能自愈、能解释“为什么失败”；与纯 Agent 相比：主路径 0-LLM、确定性可回放、成本可控 |
| **对痛点的覆盖度** | **约 60%–70%（按痛点数量）** | 12 条中 4 条能解/显著缓解、4 条能解但依赖规格落地、4 条部分缓解；按“企业痛点权重”会低一些（企业失败更多卡在治理与规模化） |
| **实施风险** | **中** | ① 目前全是规格、无实现；② 现有语料不足做验收；③ OCR/跨平台定位精度需实测；④ LLM 兜底成本与非确定性；⑤ 安全（prompt injection、attended 权限继承、屏幕数据出云） |
| **ROI 判断** | **个人/小团队高，企业大项目需借力** | 个人桌面：省掉“每天重复点几十次”的时间，几乎零边际成本；企业大项目：应把本项目当“桌面自动化节点/探索层”，而不是取代编排平台与治理体系 |

**一句话定位**：**MiniSkydive 流程层 = 桌面级混合自动化（Agent 大脑 + 确定性手脚 + 经验与修订闭环）**。它解决的是“传统 RPA 在个人桌面上脆、贵、不会学”的问题；**不解决**“企业级无人值守、强合规、大规模并发”的问题——那需要外部平台与组织治理。

---

## 8. 量化指标与评测方法

### 8.1 先量基线（P0 第一件事）

现有 `events.jsonl` 的 `task_completed=true` 不能直接当成功率：
- 149 段任务、28 条标记完成，其中 **14 条是仅 `say/noop` 的噪声成功段**；真正含动作的 14 条中只有 8 条有 GUI 输入；
- 建议在 `events.jsonl` 新增结构化字段：`task.outcome {result, failure_code, actions_count, gui_actions, had_fallback, source}`；用“含 ≥1 真实动作的最终输入任务”作分母，分别统计 `completed / partial / failed / cancelled`。

### 8.2 目标指标（每项都给测量方式）

| 指标 | 定义 | 现状 | 目标（P2 后） | 测量方式 |
| :--- | :--- | :--- | :--- | :--- |
| 首次语音成功率 | 含动作任务中 `completed` 比例 | 待基线（估计低，14 条含动作里仅 8 条有 GUI） | 相对基线 +30% 以上 | events.jsonl + 新 `task.outcome` 字段 |
| 二次任务成功率 | 同 `goal_pattern` 第二次执行成功率 | 未统计 | ≥ 首次 +15pp | 经验规格 `goal_pattern` 聚合 |
| 重复失败率 | 同失败码 + 同步骤再次出现次数 | 未知（现有语料中「打开计算器」重复 7 次） | 下降 ≥50% | 经验/分叉记录按 `(goal_pattern, failure_code, step)` 聚合 |
| 0-LLM 回放占比 | 走 routine 回放完成的任务 / 总任务 | 0 | ≥ 30%（个人高频流程） | routine.completed / task 计数 |
| 兜底率 | `routine.escalated` / `routine.started` | — | ≤ 10%（稳定流程） | 事件统计 |
| 平均修复时长 | 从首次 `DivergenceRecord` 到新版本 `verified` | 人工改脚本（数小时–数天） | < 30 分钟（自动提案 + 人审 + 回归） | revisions.jsonl 时间戳 |
| 每次成功任务 LLM 调用数 | 总 LLM 调用 / 成功任务 | ≥ 2（快 + 反思） | 回放任务 0；整体下降 ≥50% | events.jsonl token/调用统计 |
| 维护负担 | 每月人工修改脚本条数 / 活跃 routine 数 | — | 下降 ≥40% | revisions.jsonl + git |
| 经验注入收益 | 注入 vs 未注入（A/B）的首次成功率差 | — | ≥ +10pp | 经验规格 `success_after_hint` + 对照实验 |

### 8.3 评测方法

- **离线回归**：`routine test/verify`（fixture/golden_trace）每次改动必跑；覆盖率要求见失败修订规格 §8.4；
- **失败注入演练**：按 `FailureInjectionRule` 注入 ⓪–③ 全层 miss、断言超时、动作报错、预算超限，验证兜底/修订/取消路径；
- **在线 A/B（小样本）**：同一组 20–30 个语音任务，在“关闭经验/开启经验”“无脚本/有脚本”间对比；记录 `task.outcome`、耗时、LLM 调用、兜底率；
- **人工体验指标**：用户是否愿意第二次重复使用、对兜底回复的满意度（1–5 分）。

---

## 9. 风险、边界与合规提醒

| 风险 | 说明 | 缓解 |
| :--- | :--- | :--- |
| **探索期误操作** | LLM 第一次可能点错/误删/误发 | 可逆优先、`--dry-run`、破坏性步骤确认、Esc 随时中断、用测试账号/沙箱演练 |
| **屏幕内容 prompt injection** | 网页/邮件/文档中的恶意文字可能诱导模型执行不该做的动作 | 安全边界放在**工具调用层**而非提示词；敏感动作白名单/二次确认；不把未验证页面文本当指令；域/应用允许列表 |
| **数据隐私** | 截图、OCR 文本、事件日志可能含敏感信息；云端 VLM 会出网 | 本地/私有化 VLM 选项（项目已支持任意 OpenAI 兼容端点）；`exclude_apps`；脱敏（secret/`redact_patterns`）；事件与经验只存引用；保留期清理 |
| **attended 权限继承** | 回放跑在用户桌面会话，用户有的权限 bot 都有 | 专用低权限桌面账号；破坏性确认；高风险应用禁止自动执行；不存企业密码 |
| **LLM 不可靠 / 经验污染** | 误判、噪声“成功段”污染经验库、模型自我强化 | 动作动词/验证准入、置信度公式、矛盾衰减与 retired、金丝雀脱敏、人工 feedback/forget |
| **工程复杂度** | 规格多、状态多、实现容易漏（抢占/记忆/回滚/回归夹具维护） | 按状态机与失败修订规格的测试用例开发；每阶段出口先用 `--dry-run` + 回归；失败注入当常规演练 |
| **合规认证** | EU AI Act 高风险场景（信贷/就业/保险等）要求审计、人工监督、文档化风险管理（2026-08 起）；SOC2/ISO 27001 需组织级控制 | 不宣称合规；不在高风险决策场景自动执行；需要时由企业合规体系承接并外接审计/审批 |
| **数据口径误用** | 本调研多为二手转引，数字之间有冲突（如失败率 30–50% vs 50%；维护 60% vs 70–75%） | 立项前回溯原始报告（Deloitte/Forrester/Gartner/EY/OWASP/艾瑞）；以试点的自有基线为准 |

---

## 10. 与现有文档的对应关系

| 痛点/工作流 | 已有文档 |
| :--- | :--- |
| 传统 RPA 八条痛点对照（精简版） | `docs/rpa-explained.html` §07「传统 RPA 痛点 与 2026 APA」 |
| 双车道架构、经验记忆摘要、回放状态机摘要 | `docs/rpa-explained.html` §02、§04 流程图、§06 三级定位漏斗、§08 细节与守卫 |
| 可动架构沙盘（5 个场景、组件卡、数据结构） | `docs/rpa-architecture-animated.html` |
| 回放状态机与抢占矩阵 | `docs/routine-replay-state-machine.zh-CN.md` |
| 失败注入、分叉记录、修订提案、回归格式 | `docs/routine-failure-injection-revision.zh-CN.md` |
| 经验记忆（记录/检索/注入/CLI） | `docs/routine-experience-memory.zh-CN.md` |

---

## 11. 参考资料（按访问顺序，均为公开网页；数据口径见文首提醒）

1. AI Hive — *AI Agent vs RPA: Why Robotic Process Automation Alone Fails Enterprise Operations*：https://aihive.global/blog/ai-agent-vs-rpa
2. Coasty — *RPA Is Dying and Your IT Team Knows It*：https://coasty.ai/blog/rpa-vs-ai-agents-2026-computer-use-20260329
3. AI Runs My Company — *RPA vs AI Agents: Is Your Automation Stack Already Obsolete?*：https://www.airunsmycompany.com/blog/rpa-vs-ai-agents
4. NCloudX — *RPA vs AI Agents in 2026: A Strategic Guide for Executives*：https://www.ncloudx.ai/blog/rpa-vs-ai-agents-2026-executive-guide
5. Webkorps — *RPA Is Not Enough: Why Intelligent Automation Is Replacing It*：https://www.webkorps.com/blog/rpa-is-not-enough-why-intelligent-automation-is-replacing-it/
6. lowtouch.ai — *RPA Is Dead. Here's What Killed It*：https://lowtouch.ai/rpa-is-dead-what-killed-it-cto-ai-agents-replacement
7. eCorpIT — *Replace brittle RPA with computer-use agents: 2026 cost and migration guide*：https://ecorpit.com/replace-rpa-computer-use-agents-cost-architecture-2026
8. AISquadX — *AI Automation Maintenance: Keep Your AI Agents Alive in 2026*：https://www.aisquadx.tech/blog/ai-automation-maintenance-guide-2026
9. Signity Solutions — *Why Enterprise Leaders Are Replacing RPA with AI Workflow Optimization*：https://www.signitysolutions.com/blog/replace-rpa-with-ai-workflow-optimization
10. Mindflow — *Agentic automation vs RPA: what actually changes for enterprise IT*：https://mindflow.io/blog/agentic-automation-vs-rpa-what-actually-changes-for-enterprise-it
11. Dev48 — *RPA vs. Agentic AI: Key Differences, Use Cases, and How They Work Together*：https://dev48.org/en/articles/rpa-vs-ai-agents-key-differences-use-cases-and-how-they-work-together
12. Superkind — *RPA vs AI Agents: What German SMEs Get Wrong About Automation*：https://superkind.ai/blog/rpa-vs-ai-agents
13. 菜鸟AI / php186 — *RPA技术高效处理纸质文档与电子邮件附件等非结构化数据*：https://www.cn486.com/news/4197369
14. CSDN MCP 技术社区 — *RPA正在失效? AI Agent正在重构企业自动化逻辑*（含艾瑞 12.7%/43%/31% 转引）：https://mcp.csdn.net/6a32119110ee7a33f27e59cc.html
15. Safeguard — *What is RPA, and what security risks does it bring?*：https://www.safeguard.sh/resources/blog/what-is-rpa-and-what-security-risks-does-it-bring
16. Safeguard — *Do RPA bots need their own identity, or can they share a login?*：https://safeguard.sh/resources/blog/do-rpa-bots-need-their-own-identity-or-a-shared-login
17. NHIMG — *AI Agents vs RPA Bots: Identity, Credentials and Governance Differences*：https://nhimg.org/ai-agent-vs-rpa-bot-identity-guide
18. NHIMG — *What do teams get wrong about RPA in identity governance?*：https://nhimg.org/faq/what-do-teams-get-wrong-about-rpa-in-identity-governance
19. Safeguard — *Attended vs unattended RPA bots: what changes for security?*：https://www.safeguard.sh/resources/blog/attended-vs-unattended-rpa-bots-what-changes-for-security
20. Techelix — *Securing the Bot: Zero-Trust Governance for Enterprise RPA*：https://techelix.co/blogs/secure-rpa-infrastructure-zero-trust-governance
21. Meets Consulting — *Key Points for Building RPA Governance: CoE to Prevent Rogue RPA*：http://meetsc.co.jp/blog/en/1_eradicating-shadow-rpa-coe-setup-and-it-general-controls_465.html
22. Layer3 Labs — *RPA Governance Checklist*：https://www.layer3labs.io/governance/rpa-risks-and-governance-checklist
23. Eluminous — *RPA vs AI: The Real Difference*（Gartner 40% agentic 项目取消转引）：https://eluminoustechnologies.com/blog?p=24997
24. 三个皮匠报告摘要 — *从 RPA 到 APA 的三阶段渐进式路径（来也白皮书）*：https://www.sgpjbg.com/labelsyh/qiyeliuchengzidonghuashengji.html
25. 三个皮匠报告摘要 — *2026 年 RPA 发展趋势 / RPA 2026 行业发展趋势*：https://www.sgpjbg.com.cn/searchtag/27464751.html · https://www.sgpjbg.com/searchtag/27459534.html
