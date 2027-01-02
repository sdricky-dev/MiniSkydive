# 上游同步指南（个人派生版本）

> 适用仓库：`sdricky-dev/MiniSkydive`（上游 `MiG-NJU/MiniSkydive` 的个人派生版本）
> 目标：**不向上游提 PR**，只保留「及时把上游更新合并进来」的能力。

---

## 1. 为什么要做这件事

本仓库是上游的派生版本，本地有专属定制（经验记忆、routines 等）。上游仍在活跃迭代
（音频性能、Windows 启动器、反思容错等），如果不定期合并，本地定制就会逐渐与上游脱节，
最终每次同步都要处理大量冲突。

因此本仓库需要的不是"向外贡献"，而是三条稳定的能力：

1. **看得见**：随时知道落后上游多少、会不会冲突。
2. **合得进**：一条命令完成 fetch → 合并 → 测试 → 推送 → 开 PR。
3. **兜得住**：合并冲突不吞掉、不半途而废，明确告诉人该做什么。

工具入口：`scripts/upstream_sync.py`；定时任务：`.github/workflows/upstream-sync.yml`。

---

## 2. 快速开始

```bash
# 1) 自检：git / 远程 / gh 登录态 / 工作区 / 分支保护 / 落后情况
python3 scripts/upstream_sync.py doctor

# 2) 看差距：落后多少提交、涉及哪些文件、会不会冲突
python3 scripts/upstream_sync.py check

# 3) 同步：合并到 sync/upstream 分支 → 跑本地测试 → 推送 → 开同步 PR
python3 scripts/upstream_sync.py sync --run-tests

# 4) 直接合进 main 并推送（自用仓库最省事的方式）
python3 scripts/upstream_sync.py sync --direct --yes
```

所有命令都支持：

| 参数 | 作用 |
| :--- | :--- |
| `--json` | 输出结构化信封（`skydive.sync/v1`），便于脚本化与二次加工 |
| `--dry-run` | 只报告、不动手；合并前可先演练（仍会 fetch 以保证数据新鲜，但不改工作区与分支） |
| `--color=auto\|always\|never` / `--no-color` | 控制彩色输出（默认跟随终端） |
| `--limit N` | 限制列出的待合并提交条数 |
| `--yes` | 跳过交互确认（无人值守场景） |
| `--no-fetch` | 跳过 fetch，直接使用本地已有的上游引用（CI 已预先 fetch 时用；`check` / `sync` / `merge` 均支持） |

公共参数放在子命令前后都可以，例如 `... --json doctor` 与 `... doctor --json` 等价。

---

## 3. 子命令参考

| 子命令 | 作用 | 关键参数 |
| :--- | :--- | :--- |
| `doctor` | 逐项自检同步前置条件并给出修复建议 | — |
| `init` | 幂等配置 `upstream` 远程，并锁死其 push URL | `--no-lock-upstream-push` |
| `check` | 报告落后提交、待合并清单、涉及文件、**冲突预判** | `--no-fetch` |
| `report` | 把 `check --json` 的结果渲染成 GitHub Summary 用的 Markdown | `--input` |
| `fetch` | 只拉取，不改分支 | — |
| `log` | 列出尚未合并的上游提交 | `--limit` |
| `merge` | 本地合并（默认落到 `sync/upstream`） | `--direct` `--reset-branch` `--allow-dirty` |
| `push` | 推送到 origin（**拒绝推 upstream**） | `--remote` `--branch` `--force`（用 `--force-with-lease`） |
| `pr` | 创建/更新同步 PR（需 `gh` 已登录） | `--pr-head` `--title` `--body` |
| `sync` | 一键：fetch → 预判 → 合并 → 测试 → 推送 → PR | `--direct` `--run-tests` `--skip-tests` `--test-cmd` `--no-fetch` |

退出码：

| 码 | 含义 |
| :---: | :--- |
| `0` | 成功 |
| `1` | 执行失败（网络、git 错误等） |
| `2` | 用法错误（参数不合法，例如试图推向 upstream） |
| `3` | 需要人工处理（冲突 / 脏工作区 / 测试失败 / 本地分支落后 origin） |

---

## 4. 关键设计

### 4.1 冲突预判先行

合并前用 `git merge-tree --write-tree` 在**不改动工作区**的前提下算出冲突文件：

```bash
$ python3 scripts/upstream_sync.py check
目标分支：main · 上游：upstream/main
上游领先：65 个提交 · 本地领先：28 个提交（落后）
涉及文件：59 个
⚠ 预判冲突 1 个文件：
    · src/skydive_agent/agent/reflector.py
```

检测到冲突时，合并会**直接中止**（退出码 3），并给出逐文件处理指引；工作区保持原样，
不会留下半截冲突标记。

### 4.2 绝不推向 upstream

所有推送都会校验目标远程身份，`upstream` 只读。`init` 还会把 `upstream` 的 push URL
指向自己的仓库，从源头杜绝误推。

### 4.3 测试门禁

`sync --run-tests` 会在推送前跑本地测试（默认 `.venv/bin/python -m pytest -q`，
可用 `--test-cmd` 覆盖）。测试失败即中止推送，远端不会被污染。

确认失败与本次同步无关时，可显式 `--skip-tests` 跳过。

### 4.4 并发保护

同步过程使用 `.git/upstream-sync.lock` 互斥锁；上一次进程异常退出留下的陈旧锁会被
自动接管（进程已退出，或锁内无可读 pid 且已超过 30 分钟），活跃锁则以退出码 3 提示持锁 pid。

### 4.5 网络韧性

- `git fetch` 带 120 秒超时：网络无响应时不会无限挂死（无人值守场景尤其重要）。
- 首次 fetch 失败会**自动用 HTTP/1.1 重试一次**——部分链路上 HTTP/2 会偶发
  `Error in the HTTP2 framing layer`，换协议即可稳定下载。

### 4.6 本地分支必须新于 origin

若本地 `main` 落后 `origin/main`，合并会被拒绝（退出码 3）——用旧基线合并上游只会
制造无谓冲突。先 `git pull --ff-only` 再同步。

---

## 5. 定时同步（GitHub Actions）

`.github/workflows/upstream-sync.yml` 每天 03:23 UTC 运行：

1. 配置 `upstream` 远程并拉取；
2. 跑 `check` 得到落后提交数与冲突预判；
3. **无冲突且处于 sync 模式**：合并到 `sync/upstream` → 推送 → 开同步 PR（PR 的 CI 会做完整验证）；
4. **有冲突**：用 `report --input check.json` 把冲突文件与处理步骤写进 Job Summary 并让作业失败，等待人工处理。

冲突报告由 `report` 子命令生成而不是内嵌在 workflow 里的 heredoc：报告逻辑因此可以单元测试，
workflow 的每个 `run` 块也有 `bash -n` 语法护栏，避免再出现「脚本解析失败 → 报告根本没写进
Job Summary → CI 只留下一句语法错误」的情况。

模式判定是**显式**的（作业级 `SYNC_MODE`）：`github.event_name == 'schedule'` 一律按 `sync` 处理
（定时触发的 `inputs.mode` 为空，不能依赖隐式比较）；手动触发则按 `mode` 输入，`check` 只报告
（落后且无冲突时在 Summary 里提示如何触发同步），`sync` 才会合并并开 PR。

手动触发：`Actions → Upstream Sync → Run workflow`，`mode` 可选 `check`（只报告）或 `sync`。

> 同步 PR 的 CI 就是本仓库的常规 CI（四项作业 + macOS），因此合并前的完整验证由 CI 承担，
> 定时任务自身不再重复跑 pytest。

---

## 6. 手工合并冲突的标准流程

```bash
git checkout -b sync/manual
git merge upstream/main
# 手动解决冲突文件（编辑器里删掉 <<<<<<< / ======= / >>>>>>> 标记）
python3 -m pytest -q          # 必须全绿
git push origin sync/manual
# 然后开 PR 合回 main
```

若冲突集中在少数文件，可先单独查看双方改动：

```bash
git diff $(git merge-base main upstream/main)..main -- <文件>        # 本地侧
git diff $(git merge-base main upstream/main)..upstream/main -- <文件>  # 上游侧
```

---

## 7. 常见问题

**Q：`gh` 不可用，`pr` 子命令怎么办？**
工具会给出等价的手动命令（`gh pr create --base main --head sync/upstream ...`）。
没有 `gh` 时可以用 `sync --direct` 直接合并推送到 `main`。

**Q：怎么只看不改？**
`check` 与 `merge --dry-run` 都是只读的；`sync --dry-run` 会完整演练整个流程。

**Q：上游改了和我本地定制冲突的同一个文件怎么办？**
先看双方改动（见 §6），通常的取舍是"以上游实现为基线，把本地独有的行为补回去"。
本地独有的行为一般都有对应回归测试，合并后跑 `pytest -q` 即可确认。

**Q：会不会把我的本地定制覆盖掉？**
不会。合并是标准 git merge，本地提交始终保留；工具不会执行任何 reset 到远端的操作
（`merge --reset-branch` 只重置「同步分支」这个一次性脚手架分支）。

---

## 8. 相关文档

- `docs/prd-00-overview.zh-CN.md` — 总览与里程碑
- `docs/routine-experience-memory.zh-CN.md` — 经验记忆规格
- `docs/routine-replay-state-machine.zh-CN.md` — 流程回放状态机
