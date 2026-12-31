# 运维脚本与 Runbook（PRD-20 §10）

> 所有脚本位于 `scripts/ops/`，是**薄封装**：`set -euo pipefail` + 只调用 `skydive-agent ... --json` + 用 `python3` 解析信封；不直接读写内部 JSON 文件。  
> 通用环境变量：`SKYDIVE_BIN`（默认 `skydive-agent`）、`VERBOSE=1`（打印每条命令）。

## Runbook 模板

每份运维文档固定包含：**目的 / 适用版本 / 前置检查 / 步骤命令 / 期望输出 / 回滚步骤 / 相关告警与联系**。

## 脚本清单

| 脚本 | 用途 / 频率 | 核心命令序列 | 成功判据 | 失败处理 |
| :--- | :--- | :--- | :--- | :--- |
| `ops-preflight.sh` | 每次升级 / 每日巡检 | `doctor --json` → `daemon status --json` → `routine lint --all --json` → `experience doctor --json` → `audit verify --json` | 全部 `ok=true` 且无 ERROR（退出码 0） | 打印首个失败命令的 `hint`；退出非 0 |
| `ops-regression.sh` | 每次改动 / 每晚 | `routine list --status verified --json` → 逐个 `routine verify <id> --json` | 所有 `verify` 退出码 0 | 输出失败 routine；提示 `routine verify <id>` 查看门禁 |
| `ops-backup.sh` | 每日 / 每周 | `backup --out backups/miniskydive-$(date +%F).tar.gz --json`；保留最近 14 份（`KEEP` 可调） | 退出码 0；manifest 校验通过 | 保留上次备份并告警 |
| `ops-restore.sh <bundle> [--yes]` | 灾难恢复（手动） | `restore --from <file> --dry-run --json` → 人工确认 → `restore --yes --json` → `doctor --json` | 预览校验和通过；恢复后 doctor 通过 | 恢复前自动生成 `runs/backup/pre-restore-*.tar.gz` |
| `ops-upgrade.sh [--dry-run]` | 发布新版本后 | `daemon stop` → `schema` → `migrate --dry-run` → `migrate --apply --yes` → `routine lint --all` → `daemon start` → `ops-preflight.sh` | 迁移与体检通过 | 失败时用 `ops-restore.sh` 或 `migrate` 自动回滚备份 |
| `ops-prune.sh [--apply]` | 每周 | `experience prune` → `divergence prune` → `cache clear --what frames/tmp/ocr`（默认全部只预览，`--apply` 才执行） | 输出释放条数/字节；不删活跃记录 | dry-run 结果异常则中止并报告 |
| `ops-quarantine-triage.sh` | 收到隔离告警 | `routine quarantine status --json` → `routine show <id>` → `divergence list --routine <id> --since 7d` → `routine verify <id>` | 给出下一步（提修订 / 回滚 / 恢复）命令 | 无自动恢复；需人审 |
| `ops-failure-drill.sh <id> <rules.yaml>` | 每周 / 回归 | `routine run <id> --inject rules.yaml --dry-run --json` | 注入命中、计划与预期一致 | 输出期望 vs 实际（`--json` 明细） |
| `ops-diagnostics.sh [out.zip]` | 用户报障时 | `diagnostics collect --out <zip> --json` | zip 生成、金丝雀扫描通过（`canary_ok=true`） | 提示关闭 `--include-*` 再试 |
| `ops-import-export.sh [out.tar.gz]` / `--restore <bundle> [--yes]` | 迁移机器 | `backup --out ...` → 目标机 `restore --dry-run` → `restore --yes` → `doctor` | 校验和通过、机器间流程/经验/审计一致 | 校验和不符拒绝恢复 |

## 常用命令

```bash
SKYDIVE_BIN=.venv/bin/skydive-agent scripts/ops/ops-preflight.sh
SKYDIVE_BIN=.venv/bin/skydive-agent scripts/ops/ops-backup.sh
scripts/ops/ops-restore.sh backups/miniskydive-2026-12-22.tar.gz --dry-run
scripts/ops/ops-restore.sh backups/miniskydive-2026-12-22.tar.gz --yes
scripts/ops/ops-diagnostics.sh diag.zip
```

## 回滚步骤

- 恢复前：`ops-restore.sh <bundle> --dry-run` 必须校验通过；脚本会自动保留恢复前快照。
- 升级失败：`ops-upgrade.sh` 的 `migrate` 失败会自动回滚 `.bak`；必要时用 `ops-restore.sh <升级前备份> --yes`。
- 后台作业异常：`skydive-agent daemon stop` → `routine rollback <id> --to <v> --apply --yes` → `daemon start`。
