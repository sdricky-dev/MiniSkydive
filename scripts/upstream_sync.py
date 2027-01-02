#!/usr/bin/env python3
"""上游版本同步工具：把 upstream 的更新及时、可控地合并进本仓库。

背景
----
本仓库是上游 ``MiG-NJU/MiniSkydive`` 的个人派生版本，不向上游提交 PR。
真正需要的能力不是"向外提 PR"，而是"**把上游的新提交及时合并进来**"，
并且在合并失败时给出足够清楚的下一步，而不是留下一堆冲突标记。

能力一览
--------
============  ============================================================
子命令         作用
============  ============================================================
``doctor``    自检：git / 远程配置 / gh 登录态 / 工作区 / 分支保护 / 落后情况
``init``      幂等配置 ``upstream`` 远程（并锁死它的 push 目标）
``check``     对比：落后多少提交、待合并提交清单、**无工作区改动的冲突预判**
``report``    把 ``check --json`` 的结果渲染成 GitHub Summary 用的 Markdown（CI 写 job summary 用）
``fetch``     拉取上游
``merge``     本地合并（默认落到 ``sync/upstream`` 分支，``--direct`` 直接落目标分支）
``push``      推送到 origin（拒绝推 upstream；``--force`` 用 ``--force-with-lease``）
``pr``        创建/更新同步 PR（用 ``gh``；缺失时给出等价手动命令）
``log``       列出上游尚未合并的提交
``sync``      一键：fetch → 预判 → 合并 → 测试门禁 → 推送 → 开 PR
============  ============================================================

设计要点
--------
* **绝不向 upstream 推送**：所有推送都会校验远程身份，upstream 永远只读。
* **冲突预判先行**：合并前用 ``git merge-tree --write-tree`` 在不改动工作区的
  前提下算出冲突文件，冲突时给出逐文件处理指引，并以退出码 3 表示"需人工处理"。
* **测试门禁**：``--run-tests`` 在推送前跑本地测试，失败立即中止，不污染远端。
* **一切可演练**：``--dry-run`` 只报告不动手；``--json`` 输出结构化信封便于脚本化。
* **可解释输出**：每一步都说明"正在做什么、为什么这么做、失败后怎么继续"。

退出码
------
=====  ==========================================================
``0``  成功
``1``  执行失败（网络、git 错误等）
``2``  用法错误（参数不合法）
``3``  需要人工处理（冲突 / 脏工作区 / 测试失败 / 需要确认）
=====  ==========================================================

示例
----
::

    python3 scripts/upstream_sync.py doctor
    python3 scripts/upstream_sync.py check --limit 20
    python3 scripts/upstream_sync.py sync --run-tests
    python3 scripts/upstream_sync.py sync --direct --yes
    python3 scripts/upstream_sync.py check --json > check.json
    python3 scripts/upstream_sync.py report --input check.json
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Optional, Sequence

SCRIPT_SCHEMA = "skydive.sync/v1"
DEFAULT_UPSTREAM = "MiG-NJU/MiniSkydive"
DEFAULT_UPSTREAM_BRANCH = "main"
DEFAULT_TARGET_BRANCH = "main"
DEFAULT_SYNC_BRANCH = "sync/upstream"
EXIT_OK = 0
EXIT_FAIL = 1
EXIT_USAGE = 2
EXIT_NEEDS_HUMAN = 3

# 网络操作超时（秒）：无人值守场景下不能让 fetch 无限挂死。
FETCH_TIMEOUT_S = 120.0

# 全局参数的默认值：在解析完成后补齐。
# （不能直接用 parser.set_defaults —— parents= 共享的 action 对象会被连带改写默认值，
#   导致写在子命令之前的参数被子解析器的默认值覆盖。）
GLOBAL_DEFAULTS: dict = {
    "upstream": DEFAULT_UPSTREAM,
    "upstream_remote": "upstream",
    "upstream_branch": DEFAULT_UPSTREAM_BRANCH,
    "target_branch": DEFAULT_TARGET_BRANCH,
    "sync_branch": DEFAULT_SYNC_BRANCH,
    "repo_path": None,
    "limit": 0,
    "json": False,
    "color": "auto",
    "no_color": False,
    "dry_run": False,
    "yes": False,
    "no_fetch": False,
}

_ANSI = {
    "reset": "\033[0m",
    "bold": "\033[1m",
    "dim": "\033[2m",
    "red": "\033[31m",
    "green": "\033[32m",
    "yellow": "\033[33m",
    "cyan": "\033[36m",
}


class Palette:
    """极简 ANSI 调色板；``enabled=False`` 时全部退化为原文。"""

    def __init__(self, enabled: bool) -> None:
        self.enabled = enabled

    def paint(self, text: str, *styles: str) -> str:
        if not self.enabled or not text:
            return text
        prefix = "".join(_ANSI.get(style, "") for style in styles)
        return f"{prefix}{text}{_ANSI['reset']}" if prefix else text

    def bold(self, text: str) -> str:
        return self.paint(text, "bold")

    def dim(self, text: str) -> str:
        return self.paint(text, "dim")

    def cyan(self, text: str) -> str:
        return self.paint(text, "cyan")

    def green(self, text: str) -> str:
        return self.paint(text, "green")

    def yellow(self, text: str) -> str:
        return self.paint(text, "yellow")

    def red(self, text: str) -> str:
        return self.paint(text, "bold", "red")


class SyncError(Exception):
    """带三要素（原因 / 位置 / 怎么改）的同步失败。"""

    EXIT_CODES = {
        "USAGE_ERROR": EXIT_USAGE,
        "EXECUTION_FAILED": EXIT_FAIL,
        "CONFLICT": EXIT_NEEDS_HUMAN,
        "NEEDS_CONFIRM": EXIT_NEEDS_HUMAN,
        "DIRTY_WORKTREE": EXIT_NEEDS_HUMAN,
        "TEST_FAILED": EXIT_NEEDS_HUMAN,
        "PROTECTED_BRANCH": EXIT_NEEDS_HUMAN,
        "STALE_TARGET": EXIT_NEEDS_HUMAN,
        "NOT_FOUND": EXIT_FAIL,
        "LOCKED": EXIT_NEEDS_HUMAN,
    }

    def __init__(
        self,
        code: str,
        message: str,
        *,
        field: Optional[str] = None,
        hint: Optional[str] = None,
        path: Optional[str] = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.field = field
        self.hint = hint
        self.path = path

    @property
    def exit_code(self) -> int:
        return self.EXIT_CODES.get(self.code, EXIT_FAIL)

    def to_dict(self) -> dict:
        return {
            "code": self.code,
            "message": self.message,
            "field": self.field,
            "hint": self.hint,
            "path": self.path,
        }


# ---------------------------------------------------------------------------
# git helpers
# ---------------------------------------------------------------------------


class Git:
    """对 git 命令的薄封装：统一错误信息、区分「需要人工处理」与「执行失败」。"""

    def __init__(self, cwd: Optional[Path] = None) -> None:
        self.cwd = cwd or Path.cwd()

    def run(
        self,
        args: Sequence[str],
        *,
        check: bool = True,
        stdin: Optional[str] = None,
        timeout: Optional[float] = None,
    ) -> subprocess.CompletedProcess:
        cmd = ["git", *args]
        try:
            proc = subprocess.run(
                list(cmd),
                cwd=str(self.cwd),
                capture_output=True,
                text=True,
                input=stdin,
                check=False,
                timeout=timeout,
            )
        except FileNotFoundError as exc:  # pragma: no cover - 环境问题
            raise SyncError(
                "EXECUTION_FAILED",
                "找不到 git 可执行文件",
                hint="确认已安装 Git 并把 git 加入 PATH",
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise SyncError(
                "EXECUTION_FAILED",
                f"git {' '.join(args)} 超时（超过 {int(timeout or 0)} 秒）",
                field="timeout",
                hint=(
                    "网络无响应或远端无响应。可用 `git config --global http.lowSpeedLimit 1000 "
                    "http.lowSpeedTime 60` 加快失败；稍后重试，或先在本地手动执行 "
                    f"`git {' '.join(args)}` 观察卡在哪一步"
                ),
            ) from exc
        if check and proc.returncode != 0:
            raise SyncError(
                "EXECUTION_FAILED",
                f"git {' '.join(args)} 执行失败（退出码 {proc.returncode}）",
                hint=(proc.stderr or proc.stdout or "").strip()[:800]
                or "先用 `git status` 查看工作区状态，再用 `git log --oneline -5` 确认仓库是否正常",
            )
        return proc

    def out(self, args: Sequence[str], *, check: bool = True) -> str:
        return self.run(args, check=check).stdout.strip()

    def ok(self, args: Sequence[str]) -> bool:
        return self.run(args, check=False).returncode == 0

    def lines(self, args: Sequence[str], *, check: bool = True) -> list:
        text = self.out(args, check=check)
        return [line for line in text.splitlines() if line.strip()] if text else []


# ---------------------------------------------------------------------------
# 上下文
# ---------------------------------------------------------------------------


class SyncContext:
    """一次同步任务的全部参数与派生信息。"""

    def __init__(self, args: argparse.Namespace, palette: Palette) -> None:
        self.args = args
        self.palette = palette
        self.git = Git(Path(args.repo_path) if getattr(args, "repo_path", None) else None)
        self.dry_run = bool(getattr(args, "dry_run", False))

    # -- 远程 ---------------------------------------------------------------

    def remotes(self) -> dict:
        result: dict = {}
        for line in self.git.lines(["remote", "-v"]):
            parts = line.split()
            if len(parts) < 3:
                continue
            name = parts[0]
            entry = result.setdefault(name, {"fetch": None, "push": None})
            entry["fetch" if parts[2] == "(fetch)" else "push"] = parts[1]
        return result

    def remote_url(self, name: str) -> Optional[str]:
        return self.remotes().get(name, {}).get("fetch")

    def require_remote(self, name: str, *, purpose: str) -> str:
        url = self.remote_url(name)
        if not url:
            raise SyncError(
                "NOT_FOUND",
                f"远程 `{name}` 不存在",
                field=name,
                hint=(
                    f"运行 `python3 scripts/upstream_sync.py init --upstream {self.args.upstream}` "
                    f"来配置它；`{name}` 用于{purpose}"
                ),
            )
        return url

    def origin_owner_repo(self) -> str:
        url = self.require_remote("origin", purpose="推送目标")
        return _owner_repo_from_url(url)

    def upstream_ref(self) -> str:
        """上游分支的本地引用名，形如 ``upstream/main``。"""
        name = self.args.upstream_remote
        self.require_remote(name, purpose="拉取上游更新")
        return f"{name}/{self.args.upstream_branch}"

    def assert_not_upstream_push(self, remote: str) -> None:
        """安全闸：任何推送都不得指向 upstream。"""
        if remote == self.args.upstream_remote:
            raise SyncError(
                "USAGE_ERROR",
                f"拒绝向 `{remote}` 推送",
                field="remote",
                hint="上游仓库只读；请把改动推到 origin（自己的仓库）",
            )

    # -- 分支与工作区 -------------------------------------------------------

    def current_branch(self) -> str:
        proc = self.git.run(["rev-parse", "--abbrev-ref", "HEAD"], check=False)
        name = proc.stdout.strip()
        if proc.returncode == 0 and name and name != "HEAD":
            return name
        # 仓库还没有任何提交（unborn HEAD）：改用符号引用取分支名。
        fallback = self.git.out(["symbolic-ref", "--short", "HEAD"], check=False)
        return fallback or "(未命名分支)"

    def worktree_dirty(self) -> bool:
        return bool(self.git.lines(["status", "--porcelain"]))

    def ensure_clean_worktree(self) -> None:
        if not self.worktree_dirty():
            return
        if self.args.allow_dirty:
            return
        changed = self.git.lines(["status", "--porcelain"])[:10]
        raise SyncError(
            "DIRTY_WORKTREE",
            "工作区存在未提交改动，合并前需要先处理干净",
            path=str(self.git.cwd),
            hint=(
                "处理方式：git stash（临时收起）/ git commit（提交）/ git checkout -- <file>（丢弃）；"
                "确认无误后加 --allow-dirty 强制继续。"
                f" 当前改动：{'; '.join(changed)}"
            ),
        )

    def branch_exists(self, name: str) -> bool:
        return self.git.ok(["rev-parse", "--verify", "--quiet", f"refs/heads/{name}"])

    def rev(self, ref: str) -> Optional[str]:
        proc = self.git.run(["rev-parse", "--verify", "--quiet", ref], check=False)
        value = proc.stdout.strip()
        return value or None


def _owner_repo_from_url(url: str) -> str:
    """从 git 远程 URL 里抽出 ``owner/repo``（兼容 SSH、HTTP 与 Windows 本地路径）。"""
    text = url.strip().replace("\\", "/")
    if text.endswith(".git"):
        text = text[: -len(".git")]
    if text.startswith("git@"):
        text = text.split(":", 1)[-1]
    else:
        text = text.split("://", 1)[-1]
        if "/" in text and "@" in text.split("/", 1)[0]:
            text = text.split("@", 1)[-1]
    parts = [part for part in text.split("/") if part]
    if len(parts) >= 2:
        return "/".join(parts[-2:])
    return text


# ---------------------------------------------------------------------------
# 锁
# ---------------------------------------------------------------------------


class RepoLock:
    """基于 ``.git/upstream-sync.lock`` 的互斥锁，避免两个同步任务同时改仓库。"""

    STALE_AFTER_S = 1800.0

    def __init__(self, git: Git, timeout_s: float = 30.0) -> None:
        self.git = git
        self.timeout_s = timeout_s
        self.path = git.cwd / ".git" / "upstream-sync.lock"
        self._fd: Optional[int] = None

    def __enter__(self) -> "RepoLock":
        deadline = time.time() + self.timeout_s
        while True:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self._fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o644)
                os.write(self._fd, str(os.getpid()).encode("ascii"))
                return self
            except FileExistsError:
                holder = self._holder_pid()
                if holder is not None and not _pid_alive(holder):
                    # 上一次进程已退出：属于陈旧锁，接管并继续。
                    try:
                        self.path.unlink()
                    except OSError:
                        pass
                    continue
                if holder is None and self._older_than_seconds(self.STALE_AFTER_S):
                    # 锁里没有可用的 pid（进程异常退出）：按时间判断是否陈旧。
                    try:
                        self.path.unlink()
                    except OSError:
                        pass
                    continue
                if time.time() >= deadline:
                    raise SyncError(
                        "LOCKED",
                        f"另一个同步任务正在运行（锁文件 {self.path}）",
                        path=str(self.path),
                        hint=(
                            f"等待当前任务结束；若确认没有任务在跑，可删除锁文件后重试。"
                            f" 当前持锁 pid：{holder if holder else '未知'}"
                        ),
                    )
                time.sleep(0.5)

    def __exit__(self, *exc_info: Any) -> None:
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
        try:
            self.path.unlink(missing_ok=True)
        except OSError:
            pass

    def _holder_pid(self) -> Optional[int]:
        try:
            raw = self.path.read_text(encoding="utf-8").strip()
        except OSError:
            return None
        try:
            return int(raw)
        except ValueError:
            return None

    def _older_than_seconds(self, seconds: float) -> bool:
        try:
            age = time.time() - self.path.stat().st_mtime
        except OSError:
            return False
        return age > seconds


def _pid_alive(pid: int) -> bool:
    """判断进程是否还活着。

    注意：Windows 上 ``os.kill(pid, 0)`` 会真的终止进程（CPython 在 Windows 用
    TerminateProcess 实现 os.kill），必须走 ctypes 查询句柄，否则会误杀持锁进程。
    """
    if os.name == "nt":  # pragma: no cover - 仅在 Windows 生效
        try:
            import ctypes

            handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, int(pid))
            if not handle:
                return False
            ctypes.windll.kernel32.CloseHandle(handle)
            return True
        except Exception:
            return True  # 查不到就保守认为活着，避免误接管锁
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True
    return True


# ---------------------------------------------------------------------------
# 核心：状态与冲突预判
# ---------------------------------------------------------------------------


def fetch_upstream(ctx: SyncContext) -> dict:
    """拉取上游分支，返回拉取信息。

    注意：即使在 ``--dry-run`` 下也会执行 fetch——它只更新远程跟踪引用，
    不改动工作区与任何分支，但能保证报告里的落后数据是新鲜的。

    失败时用 HTTP/1.1 重试一次：部分网络链路下 HTTP/2 会出现 framing error，
    换协议即可稳定下载，避免一次网络抖动把整个同步流程打断。
    """
    remote = ctx.args.upstream_remote
    branch = ctx.args.upstream_branch
    ctx.require_remote(remote, purpose="拉取上游更新")
    proc = ctx.git.run(["fetch", remote, branch], check=False, timeout=FETCH_TIMEOUT_S)
    if proc.returncode != 0:
        retry = ctx.git.run(
            ["-c", "http.version=HTTP/1.1", "fetch", remote, branch],
            check=False,
            timeout=FETCH_TIMEOUT_S,
        )
        if retry.returncode == 0:
            return {"fetched": True, "remote": remote, "branch": branch, "retry": "http/1.1"}
        raise SyncError(
            "EXECUTION_FAILED",
            f"拉取上游 `{remote}/{branch}` 失败",
            hint=(
                (proc.stderr or proc.stdout or "").strip()[:600]
                or "检查网络连通性；若为浅克隆，先执行 `git fetch --unshallow`"
            ),
        )
    return {"fetched": True, "remote": remote, "branch": branch}


def fetch_origin(ctx: SyncContext) -> dict:
    """拉取 origin（尽力而为：失败不阻断主流程）。"""
    if not ctx.remote_url("origin"):
        return {"fetched": False, "reason": "no_origin_remote"}
    proc = ctx.git.run(["fetch", "origin"], check=False, timeout=FETCH_TIMEOUT_S)
    return {"fetched": proc.returncode == 0, "reason": None if proc.returncode == 0 else "fetch_failed"}


def ahead_behind(ctx: SyncContext, target: str, upstream: str) -> tuple:
    """返回 (目标分支领先数, 上游领先数)。"""
    text = ctx.git.out(["rev-list", "--left-right", "--count", f"{target}...{upstream}"], check=False)
    parts = text.split()
    if len(parts) != 2:
        return (0, 0)
    return (int(parts[0]), int(parts[1]))


def upstream_commits(ctx: SyncContext, target: str, upstream: str, limit: int = 0) -> list:
    args = ["log", "--no-merges", "--pretty=format:%h%x09%an%x09%s", f"{target}..{upstream}"]
    if limit > 0:
        args = ["log", "--no-merges", f"-{limit}", "--pretty=format:%h%x09%an%x09%s", f"{target}..{upstream}"]
    rows = []
    for line in ctx.git.lines(args, check=False):
        parts = line.split("\t")
        while len(parts) < 3:
            parts.append("")
        rows.append({"sha": parts[0], "author": parts[1], "subject": parts[2]})
    return rows


def changed_files(ctx: SyncContext, target: str, upstream: str) -> list:
    return ctx.git.lines(["diff", "--name-only", f"{target}...{upstream}"], check=False)


def detect_conflicts(ctx: SyncContext, ours: str, theirs: str) -> list:
    """用 ``git merge-tree`` 在不改动工作区的前提下算出冲突文件列表。"""
    proc = ctx.git.run(
        ["merge-tree", "--write-tree", "--name-only", ours, theirs],
        check=False,
    )
    if proc.returncode == 0:
        return []
    output = proc.stdout
    paths: list = []
    for line in output.splitlines()[1:]:
        stripped = line.strip()
        if not stripped:
            break
        if stripped.startswith("Auto-merging") or stripped.startswith("CONFLICT"):
            break
        paths.append(stripped)
    if not paths:
        for line in output.splitlines():
            match = re.search(r"CONFLICT \([^)]*\): .*? in (.+)$", line.strip())
            if match:
                paths.append(match.group(1).strip())
    return paths


def collect_state(ctx: SyncContext, *, do_fetch: bool = True) -> dict:
    """汇总当前同步状态：落后提交、待合并清单、变更文件、冲突预判。"""
    upstream_ref = ctx.upstream_ref()
    target = ctx.args.target_branch
    if do_fetch:
        fetch_upstream(ctx)
        fetch_origin(ctx)
    if not ctx.branch_exists(target):
        local_ref = ctx.git.out(["rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{target}"], check=False)
        if not local_ref:
            raise SyncError(
                "NOT_FOUND",
                f"目标分支 `{target}` 既不在本地也不在 origin",
                field="target-branch",
                hint=f"确认分支名是否正确：`git branch -a`；必要时用 --target-branch 指定",
            )
    ahead, behind = ahead_behind(ctx, target, upstream_ref)
    commits = upstream_commits(ctx, target, upstream_ref, limit=ctx.args.limit)
    files = changed_files(ctx, target, upstream_ref)
    conflicts = detect_conflicts(ctx, target, upstream_ref) if behind else []
    local_behind_origin = 0
    origin_ref = f"origin/{target}"
    if ctx.rev(origin_ref):
        local_behind_origin = ahead_behind(ctx, target, origin_ref)[1]
    return {
        "target_branch": target,
        "upstream_remote": ctx.args.upstream_remote,
        "upstream_branch": ctx.args.upstream_branch,
        "upstream_ref": upstream_ref,
        "upstream_head": ctx.rev(upstream_ref),
        "target_head": ctx.rev(target),
        "origin_head": ctx.rev(origin_ref),
        "local_behind_origin": local_behind_origin,
        "ahead": ahead,
        "behind": behind,
        "up_to_date": behind == 0,
        "pending_commits": commits,
        "pending_commit_count": behind,
        "changed_files": files,
        "changed_file_count": len(files),
        "conflicts": conflicts,
        "has_conflicts": bool(conflicts),
    }


def state_summary_lines(ctx: SyncContext, state: dict) -> list:
    palette = ctx.palette
    lines = [
        f"目标分支：{palette.cyan(state['target_branch'])}"
        f" · 上游：{palette.cyan(state['upstream_ref'])}",
    ]
    if state.get("local_behind_origin"):
        lines.append(
            palette.yellow(
                f"! 本地 {state['target_branch']} 落后 origin/{state['target_branch']} "
                f"{state['local_behind_origin']} 个提交，请先 `git pull --ff-only` 再同步"
            )
        )
    if state["up_to_date"]:
        lines.append(palette.green(f"✓ 已是最新：本地已包含上游全部 {state['ahead']} 个本地提交"))
        return lines
    verb = "落后" if state["behind"] else ""
    lines.append(
        f"上游领先：{palette.yellow(str(state['behind']))} 个提交"
        f" · 本地领先：{palette.green(str(state['ahead']))} 个提交"
        + (f"（{verb}）" if verb else "")
    )
    lines.append(f"涉及文件：{state['changed_file_count']} 个")
    if state["has_conflicts"]:
        lines.append(palette.red(f"⚠ 预判冲突 {len(state['conflicts'])} 个文件："))
        for path in state["conflicts"]:
            lines.append(f"    · {path}")
    else:
        lines.append(palette.green("✓ 冲突预判：可自动合并"))
    if state["pending_commits"]:
        lines.append(palette.dim("待合并提交（最近若干条）："))
        for item in state["pending_commits"][:12]:
            lines.append(f"    {palette.dim(item['sha'])} {item['subject']}")
        if len(state["pending_commits"]) > 12:
            lines.append(palette.dim(f"    …… 共 {len(state['pending_commits'])} 条"))
    return lines


# ---------------------------------------------------------------------------
# 子命令实现
# ---------------------------------------------------------------------------


def cmd_doctor(ctx: SyncContext) -> dict:
    """自检：把"能不能同步"的前置条件逐条查清并给出修复建议。"""
    palette = ctx.palette
    checks: list = []

    def add(check_id: str, status: str, message: str, hint: str = "") -> None:
        checks.append({"id": check_id, "status": status, "message": message, "hint": hint})

    git_version = ctx.git.run(["--version"], check=False).stdout.strip()
    add(
        "git",
        "ok" if git_version else "error",
        git_version or "无法执行 git",
        "" if git_version else "安装 Git 后重试",
    )

    remotes = ctx.remotes()
    origin_url = remotes.get("origin", {}).get("fetch")
    add(
        "origin_remote",
        "ok" if origin_url else "error",
        f"origin → {origin_url}" if origin_url else "缺少 origin 远程",
        "" if origin_url else "运行 `git remote add origin <你的仓库地址>`",
    )
    upstream_url = remotes.get(ctx.args.upstream_remote, {}).get("fetch")
    expected = f"https://github.com/{ctx.args.upstream}.git"
    upstream_ok = bool(upstream_url) and _owner_repo_from_url(upstream_url or "") == ctx.args.upstream
    add(
        "upstream_remote",
        "ok" if upstream_ok else "error",
        f"{ctx.args.upstream_remote} → {upstream_url}" if upstream_url else f"缺少 {ctx.args.upstream_remote} 远程",
        ""
        if upstream_ok
        else f"运行 `python3 scripts/upstream_sync.py init --upstream {ctx.args.upstream}` 自动配置",
    )
    upstream_push = remotes.get(ctx.args.upstream_remote, {}).get("push")
    push_is_readonly = not upstream_push or _owner_repo_from_url(upstream_push) != ctx.args.upstream
    add(
        "upstream_push_guard",
        "ok" if push_is_readonly else "warn",
        f"{ctx.args.upstream_remote} 的 push 目标：{upstream_push or '（未设置）'}",
        ""
        if push_is_readonly
        else "建议把 upstream 的 push URL 指向自己，避免误推上游",
    )

    gh_version = _which("gh")
    if gh_version:
        auth = subprocess.run(
            ["gh", "auth", "status"],
            capture_output=True,
            text=True,
            check=False,
        )
        authed = auth.returncode == 0
        add(
            "gh_cli",
            "ok" if authed else "warn",
            f"{gh_version} · 已登录" if authed else f"{gh_version} · 未登录",
            "" if authed else "运行 `gh auth login` 后才能自动创建/更新同步 PR",
        )
    else:
        add("gh_cli", "warn", "未安装 gh", "安装 gh 后 `pr` 子命令可直接创建同步 PR")

    dirty = ctx.worktree_dirty()
    add(
        "worktree",
        "warn" if dirty else "ok",
        "工作区有未提交改动" if dirty else "工作区干净",
        "合并前先 stash / commit" if dirty else "",
    )

    branch = ctx.current_branch()
    add("current_branch", "ok", f"当前分支：{branch}", "")

    if upstream_ok:
        try:
            state = collect_state(ctx, do_fetch=not ctx.dry_run)
        except SyncError as exc:
            add("upstream_state", "error", exc.message, exc.hint or "")
            add("conflict_precheck", "warn", "未能获取上游状态，跳过冲突预判", exc.hint or "")
            state = None
        if state:
            if state["up_to_date"]:
                add("upstream_state", "ok", "已包含上游全部提交，无需同步")
            else:
                add(
                    "upstream_state",
                    "warn",
                    f"落后上游 {state['behind']} 个提交，涉及 {state['changed_file_count']} 个文件",
                    "运行 `python3 scripts/upstream_sync.py sync` 开始同步",
                )
            add(
                "conflict_precheck",
                "error" if state["has_conflicts"] else "ok",
                (
                    f"预判冲突：{', '.join(state['conflicts'])}"
                    if state["has_conflicts"]
                    else "无冲突，可自动合并"
                ),
                "手动解决冲突后重新运行 `sync`" if state["has_conflicts"] else "",
            )
    else:
        # 上游远程缺失时也要给出这两个条目，保证检查项集合稳定（便于脚本化断言）。
        add(
            "upstream_state",
            "warn",
            f"未配置 `{ctx.args.upstream_remote}` 远程，无法判断落后情况",
            f"运行 `python3 scripts/upstream_sync.py init --upstream {ctx.args.upstream}` 自动配置",
        )
        add("conflict_precheck", "warn", "未配置上游远程，跳过冲突预判", "先执行 `init` 再运行 `check`")
        state = None

    errors = len([item for item in checks if item["status"] == "error"])
    warnings = len([item for item in checks if item["status"] == "warn"])
    return {
        "checks": checks,
        "summary": {"errors": errors, "warnings": warnings, "ok": len(checks) - errors - warnings},
        "passed": errors == 0,
        "state": state,
    }


def cmd_init(ctx: SyncContext) -> dict:
    """幂等配置 upstream 远程，并默认锁死其 push 目标。"""
    url = f"https://github.com/{ctx.args.upstream}.git"
    remotes = ctx.remotes()
    current = remotes.get(ctx.args.upstream_remote, {}).get("fetch")
    changed: list = []
    if not current:
        if ctx.dry_run:
            changed.append(f"将新增远程 {ctx.args.upstream_remote} → {url}")
        else:
            ctx.git.run(["remote", "add", ctx.args.upstream_remote, url])
            changed.append(f"已新增远程 {ctx.args.upstream_remote} → {url}")
    elif _owner_repo_from_url(current) != ctx.args.upstream:
        raise SyncError(
            "CONFLICT",
            f"远程 `{ctx.args.upstream_remote}` 指向 {current}，与期望的 {ctx.args.upstream} 不一致",
            field="upstream",
            hint=(
                f"确认无误后执行 `git remote set-url {ctx.args.upstream_remote} {url}`；"
                "若该远程另有用途，可改用 --upstream-remote 指定其他名字"
            ),
        )
    else:
        changed.append(f"远程 {ctx.args.upstream_remote} 已存在：{current}")

    push_url = remotes.get(ctx.args.upstream_remote, {}).get("push")
    lock_push = getattr(ctx.args, "lock_upstream_push", True)
    if lock_push:
        target_push = ctx.remote_url("origin") or url
        if push_url != target_push:
            if ctx.dry_run:
                changed.append(f"将设置 {ctx.args.upstream_remote} 的 push URL → {target_push}")
            else:
                ctx.git.run(["remote", "set-url", "--push", ctx.args.upstream_remote, target_push])
                changed.append(f"已设置 {ctx.args.upstream_remote} 的 push URL → {target_push}（防止误推上游）")

    return {"upstream": ctx.args.upstream, "remote": ctx.args.upstream_remote, "changes": changed}


def cmd_check(ctx: SyncContext) -> dict:
    return collect_state(ctx, do_fetch=not ctx.args.no_fetch)


def cmd_fetch(ctx: SyncContext) -> dict:
    return fetch_upstream(ctx)


def cmd_log(ctx: SyncContext) -> dict:
    upstream_ref = ctx.upstream_ref()
    target = ctx.args.target_branch
    fetch_upstream(ctx)
    commits = upstream_commits(ctx, target, upstream_ref, limit=ctx.args.limit)
    ahead, behind = ahead_behind(ctx, target, upstream_ref)
    return {"commits": commits, "count": len(commits), "behind": behind, "ahead": ahead}


def cmd_merge(ctx: SyncContext) -> dict:
    """本地合并上游。默认落在同步分支上，``--direct`` 直接落到目标分支。"""
    palette = ctx.palette
    ctx.ensure_clean_worktree()
    upstream_ref = ctx.upstream_ref()
    target = ctx.args.target_branch
    destination = target if ctx.args.direct else ctx.args.sync_branch

    if not ctx.args.no_fetch:
        fetch_upstream(ctx)
        fetch_origin(ctx)
    origin_ref = f"origin/{target}"
    if ctx.rev(origin_ref):
        stale = ahead_behind(ctx, target, origin_ref)[1]
        if stale:
            raise SyncError(
                "STALE_TARGET",
                f"本地 `{target}` 落后 `origin/{target}` {stale} 个提交",
                field="target-branch",
                hint=(
                    f"先同步本地分支再合并上游：git checkout {target} && git pull --ff-only\n"
                    "（用本地旧基线合并上游会制造不必要的冲突）"
                ),
            )
    ahead, behind = ahead_behind(ctx, target, upstream_ref)
    if behind == 0:
        return {
            "merged": False,
            "reason": "already_up_to_date",
            "message": f"目标分支已包含上游全部提交，无需合并",
            "target_branch": target,
            "destination": destination,
        }

    conflicts = detect_conflicts(ctx, target, upstream_ref)
    if conflicts:
        raise SyncError(
            "CONFLICT",
            f"合并上游会产生 {len(conflicts)} 个冲突文件，已中止（工作区未被改动）",
            field="merge",
            hint=_conflict_hint(conflicts, target, upstream_ref),
        )

    base_branch = target if ctx.args.direct else ctx.args.sync_branch
    steps: list = []
    if ctx.dry_run:
        steps.append(f"[演练] 将把 {upstream_ref} 合并进 {base_branch}")
        steps.append("[演练] 冲突预判通过，不会产生冲突")
        return {
            "merged": False,
            "dry_run": True,
            "destination": base_branch,
            "behind": behind,
            "ahead": ahead,
            "steps": steps,
        }

    if not ctx.branch_exists(base_branch):
        ctx.git.run(["branch", base_branch, target])
        steps.append(f"已从 {target} 创建分支 {base_branch}")
    elif not ctx.args.direct:
        # 同步分支是「一次性脚手架」：每次都从目标分支重建，保证可重复执行且不残留旧合并。
        ctx.git.run(["checkout", base_branch])
        ctx.git.run(["reset", "--hard", target])
        steps.append(f"已把 {base_branch} 重置到 {target}（保证同步可重复执行）")
    elif ctx.args.reset_branch:
        ctx.git.run(["checkout", base_branch])
        ctx.git.run(["reset", "--hard", target])
        steps.append(f"已把 {base_branch} 重置到 {target}")

    ctx.git.run(["checkout", base_branch])
    merge_msg = (
        f"Merge upstream/{ctx.args.upstream_branch} into {base_branch} "
        f"({ctx.args.upstream}, {behind} commits)"
    )
    proc = ctx.git.run(["merge", "--no-ff", "--no-edit", "-m", merge_msg, upstream_ref], check=False)
    if proc.returncode != 0:
        ctx.git.run(["merge", "--abort"], check=False)
        raise SyncError(
            "CONFLICT",
            "合并过程中出现冲突，已自动 abort，工作区回到合并前状态",
            field="merge",
            hint=_conflict_hint(conflicts, target, upstream_ref)
            or "执行 `git status` 查看残留状态，必要时 `git merge --abort` 后重试",
        )
    steps.append(f"已合并 {behind} 个上游提交到 {base_branch}")
    return {
        "merged": True,
        "destination": base_branch,
        "behind": behind,
        "ahead": ahead,
        "steps": steps,
        "merge_commit": ctx.git.out(["rev-parse", "HEAD"], check=False),
    }


def cmd_push(ctx: SyncContext, *, force: Optional[bool] = None) -> dict:
    """把当前分支推送到 origin（永不推 upstream）。

    ``force`` 默认取子命令的 ``--force``；``sync`` 复用它推送一次性的同步分支时
    会显式传入 True（用 ``--force-with-lease`` 保护，避免覆盖别人的提交）。
    """
    remote = getattr(ctx.args, "remote", "origin")
    ctx.assert_not_upstream_push(remote)
    branch = getattr(ctx.args, "branch", None) or ctx.current_branch()
    force_push = getattr(ctx.args, "force", False) if force is None else force
    if ctx.dry_run:
        return {
            "pushed": False,
            "dry_run": True,
            "remote": remote,
            "branch": branch,
            "message": f"[演练] 将把 {branch} 推送到 {remote}",
        }
    args = ["push", remote, f"HEAD:refs/heads/{branch}"]
    if force_push:
        args.insert(2, "--force-with-lease")
    proc = ctx.git.run(args, check=False)
    if proc.returncode != 0:
        raise SyncError(
            "EXECUTION_FAILED",
            f"推送到 {remote}/{branch} 失败",
            hint=(
                (proc.stderr or proc.stdout or "").strip()[:600]
                or "确认远端权限与分支保护设置；必要时用 --force（使用 --force-with-lease 保护）"
            ),
        )
    return {
        "pushed": True,
        "remote": remote,
        "branch": branch,
        "remote_head": ctx.git.out(["rev-parse", f"refs/remotes/{remote}/{branch}"], check=False),
    }


def cmd_pr(ctx: SyncContext) -> dict:
    """创建或更新同步 PR（需要 gh CLI 登录）。"""
    if not _which("gh"):
        raise SyncError(
            "EXECUTION_FAILED",
            "未安装 gh，无法自动创建 PR",
            hint=(
                "安装 gh 并 `gh auth login`；或手动执行：\n"
                f"  gh pr create --repo {ctx.origin_owner_repo()} "
                f"--base {ctx.args.target_branch} --head {ctx.args.sync_branch} --title '<标题>' --body '<说明>'"
            ),
        )
    repo = ctx.origin_owner_repo()
    head = getattr(ctx.args, "pr_head", None) or ctx.args.sync_branch
    title = getattr(ctx.args, "title", None) or (
        f"chore(sync): merge upstream {ctx.args.upstream}/{ctx.args.upstream_branch}"
    )
    body = getattr(ctx.args, "body", None) or _default_pr_body(ctx)

    if ctx.dry_run:
        return {"created": False, "dry_run": True, "repo": repo, "head": head, "title": title, "body": body}

    existing = subprocess.run(
        ["gh", "pr", "list", "--repo", repo, "--head", head, "--state", "open", "--json", "number,url"],
        capture_output=True,
        text=True,
        check=False,
    )
    numbers = []
    if existing.returncode == 0 and existing.stdout.strip():
        try:
            numbers = [item["number"] for item in json.loads(existing.stdout)]
        except (ValueError, KeyError, TypeError):
            numbers = []

    if numbers:
        number = numbers[0]
        edit = subprocess.run(
            ["gh", "pr", "edit", str(number), "--repo", repo, "--title", title, "--body", body],
            capture_output=True,
            text=True,
            check=False,
        )
        if edit.returncode != 0:
            raise SyncError(
                "EXECUTION_FAILED",
                f"更新 PR #{number} 失败",
                hint=(edit.stderr or edit.stdout or "").strip()[:600]
                or "确认 gh 登录状态与仓库权限（需要 pull-requests:write）",
            )
        return {"created": False, "updated": True, "number": number, "repo": repo, "url": _pr_url(repo, number)}

    create = subprocess.run(
        [
            "gh",
            "pr",
            "create",
            "--repo",
            repo,
            "--base",
            ctx.args.target_branch,
            "--head",
            head,
            "--title",
            title,
            "--body",
            body,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if create.returncode != 0:
        raise SyncError(
            "EXECUTION_FAILED",
            "创建同步 PR 失败",
            hint=(create.stderr or create.stdout or "").strip()[:600]
            or "确认 gh 登录状态与仓库权限（需要 pull-requests:write）",
        )
    url = ""
    match = re.search(r"(https://\S+/pull/\d+)", create.stdout or "")
    if match:
        url = match.group(1)
    return {"created": True, "updated": False, "repo": repo, "head": head, "url": url, "title": title}


def cmd_sync(ctx: SyncContext) -> dict:
    """一键同步：fetch → 预判 → 合并 → 测试门禁 → 推送 → 开 PR。"""
    result: dict = {"steps": []}
    state = collect_state(ctx, do_fetch=not ctx.args.no_fetch)
    result["state"] = state
    if state["up_to_date"]:
        result["outcome"] = "already_up_to_date"
        result["message"] = "本地已包含上游全部提交，无需同步"
        return result

    result["steps"].append(f"落后上游 {state['behind']} 个提交，涉及 {state['changed_file_count']} 个文件")
    merge = cmd_merge(ctx)
    result["merge"] = merge
    if not merge.get("merged") and not merge.get("dry_run"):
        result["outcome"] = merge.get("reason", "skipped")
        return result

    if ctx.args.run_tests and not ctx.dry_run:
        test_result = run_test_gate(ctx)
        result["tests"] = test_result
        if not test_result["passed"]:
            raise SyncError(
                "TEST_FAILED",
                f"本地测试未通过（退出码 {test_result['returncode']}），已中止推送",
                field="tests",
                hint=(
                    "先在本地修复失败用例再重新同步：\n"
                    f"  {test_result['command']}\n"
                    "若失败与上游改动无关，可在确认后使用 --skip-tests 跳过门禁。"
                ),
            )

    branch = ctx.args.target_branch if ctx.args.direct else ctx.args.sync_branch
    # 同步分支是一次性脚手架：每次从目标分支重建后推送，用 --force-with-lease 覆盖旧分支。
    push = cmd_push(ctx, force=not ctx.args.direct)
    result["push"] = push
    result["branch"] = branch

    if not ctx.args.direct:
        result["pr"] = cmd_pr(ctx)
    if ctx.dry_run:
        result["outcome"] = "dry_run"
        result["message"] = (
            f"[演练] 将把上游 {state['behind']} 个提交同步到 {branch}"
            + ("（直接推送，未开 PR）" if ctx.args.direct else "，并创建/更新同步 PR")
        )
    else:
        result["outcome"] = "synced"
        result["message"] = (
            f"已把上游 {state['behind']} 个提交同步到 {branch}"
            + ("（直接推送，未开 PR）" if ctx.args.direct else "，并创建/更新同步 PR")
        )
    return result


def run_test_gate(ctx: SyncContext) -> dict:
    """本地测试门禁：推送前跑一遍，失败即中止。"""
    command = ctx.args.test_cmd
    env = dict(os.environ)
    proc = subprocess.run(
        command,
        cwd=str(ctx.git.cwd),
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    tail = (proc.stdout or "").strip().splitlines()[-12:]
    return {
        "passed": proc.returncode == 0,
        "returncode": proc.returncode,
        "command": " ".join(command),
        "output_tail": tail,
    }


def render_conflict_report(state: dict, *, upstream_ref: str = "upstream/main") -> str:
    """把冲突状态渲染成 GitHub Summary 用的 Markdown。

    供 CI（``.github/workflows/upstream-sync.yml``）写入 ``$GITHUB_STEP_SUMMARY``。
    单独做成可测试的纯函数，避免把逻辑埋进 YAML 里的内嵌脚本。
    """
    conflicts = list(state.get("conflicts") or [])
    behind = int(state.get("behind") or 0)
    changed = int(state.get("changed_file_count") or len(state.get("changed_files") or []))
    target = state.get("target_branch") or "main"

    lines = [
        "### ⚠ 上游合并存在冲突，需要人工处理",
        "",
        f"- 待合并提交数：**{behind}**",
        f"- 涉及文件数：**{changed}**",
        f"- 冲突文件数：**{len(conflicts)}**",
        "",
    ]
    if conflicts:
        lines.append("**冲突文件：**")
        lines.append("")
        for path in conflicts:
            lines.append(f"- `{path}`")
        lines.append("")
    lines.extend(
        [
            "**处理步骤：**",
            "",
            f"1. `git checkout -b sync/manual && git merge {upstream_ref}`",
            "2. 手动解决上述文件的冲突标记",
            f"3. 跑 `pytest -q` 后推送并开 PR 合回 `{target}`",
            "",
            "**本地复核：** `python3 scripts/upstream_sync.py doctor`",
            "",
        ]
    )
    return "\n".join(lines)


def cmd_report(ctx: SyncContext) -> dict:
    """读取 ``check --json`` 的信封，输出 GitHub Summary 用的 Markdown 报告。"""
    source = getattr(ctx.args, "input", None)
    if not source:
        raise SyncError(
            "MISSING_INPUT",
            "缺少 --input 参数（需要指向 `check --json` 产生的信封文件）",
            field="input",
            hint=(
                "用法：python3 scripts/upstream_sync.py report --input check.json\n"
                "CI 里由 upstream-sync.yml 自动传入。"
            ),
        )
    path = Path(source)
    if not path.exists():
        raise SyncError(
            "NOT_FOUND",
            f"输入文件不存在：`{path}`",
            field="input",
            hint="先生成信封：python3 scripts/upstream_sync.py check --json > check.json",
        )
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise SyncError(
            "INVALID_JSON",
            f"输入文件不是合法 JSON：`{path}`（{exc.msg}）",
            field="input",
            hint="确认它是 `check --json` 的输出，而不是被 shell 重定向截断的半截文件。",
        ) from exc
    if not isinstance(payload, dict):
        raise SyncError(
            "INVALID_PAYLOAD",
            f"输入文件的顶层结构应为对象，实际是 {type(payload).__name__}",
            field="input",
            hint="确认它是 `check --json` 的输出（形如 {\"schema\": ..., \"data\": {...}}）。",
        )

    data = payload.get("data")
    if not payload.get("ok", True):
        # 先看 ok 再看 data：失败信封的 data 本来就是 null，
        # 否则会被误报成"缺少 data 字段"，掩盖真正的失败原因。
        error = payload.get("error") or {}
        hint = error.get("hint")
        raise SyncError(
            error.get("code") or "CHECK_FAILED",
            f"输入信封记录了一次失败的检查：{error.get('message') or '未知原因'}",
            field="input",
            hint=hint or "重新运行 `python3 scripts/upstream_sync.py check --json` 获取最新状态。",
        )
    if not isinstance(data, dict):
        raise SyncError(
            "MISSING_DATA",
            "输入信封缺少 `data` 字段",
            field="input",
            hint="确认它是 `check --json` 的输出（形如 {\"schema\": ..., \"data\": {...}}）。",
        )

    markdown = render_conflict_report(data, upstream_ref=data.get("upstream_ref") or "upstream/main")
    return {"markdown": markdown, "conflicts": data.get("conflicts") or [], "behind": data.get("behind")}


def _conflict_hint(conflicts: list, target: str, upstream_ref: str) -> str:
    if not conflicts:
        return ""
    lines = ["冲突文件：" + ", ".join(conflicts)]
    lines.append("处理步骤：")
    lines.append(f"  1) git checkout -b sync/manual-{int(time.time())} {target}")
    lines.append(f"  2) git merge {upstream_ref}   # 手动解决下列文件的冲突标记")
    for path in conflicts:
        lines.append(f"     - {path}")
    lines.append("  3) 跑本地测试后 git push，再开 PR 合回目标分支")
    return "\n".join(lines)


def _default_pr_body(ctx: SyncContext) -> str:
    state = None
    try:
        state = collect_state(ctx, do_fetch=False)
    except SyncError:
        state = None
    body = [
        f"## 上游同步：{ctx.args.upstream}/{ctx.args.upstream_branch} → {ctx.args.target_branch}",
        "",
        "由 `scripts/upstream_sync.py sync` 自动生成。",
        "",
    ]
    if state:
        body.append(f"- 上游领先提交数：{state['behind']}")
        body.append(f"- 涉及文件数：{state['changed_file_count']}")
        body.append(f"- 冲突预判：{'有冲突 ' + ', '.join(state['conflicts']) if state['has_conflicts'] else '无'}")
        body.append("")
        if state["pending_commits"]:
            body.append("### 待合并提交")
            body.append("")
            for item in state["pending_commits"][:30]:
                body.append(f"- `{item['sha']}` {item['subject']}")
            body.append("")
    body.append("### 验收")
    body.append("")
    body.append("- [ ] 本地 `pytest -q` 全绿")
    body.append("- [ ] CI 四项作业通过")
    body.append("- [ ] 已确认上游改动不与本地定制冲突")
    return "\n".join(body)


def _pr_url(repo: str, number: int) -> str:
    return f"https://github.com/{repo}/pull/{number}"


def _which(name: str) -> Optional[str]:
    from shutil import which

    return which(name)


# ---------------------------------------------------------------------------
# 输出
# ---------------------------------------------------------------------------


def build_ok_envelope(command: str, data: Any, *, elapsed_ms: float) -> dict:
    return {
        "schema": SCRIPT_SCHEMA,
        "ok": True,
        "data": data,
        "meta": {
            "command": command,
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "trace_id": f"tr_{time.strftime('%Y%m%dT%H%M%S')}_{uuid.uuid4().hex[:6]}",
            "elapsed_ms": round(elapsed_ms, 2),
        },
    }


def build_error_envelope(command: str, exc: SyncError, *, elapsed_ms: float) -> dict:
    return {
        "schema": SCRIPT_SCHEMA,
        "ok": False,
        "data": None,
        "error": exc.to_dict(),
        "meta": {
            "command": command,
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "trace_id": f"tr_{time.strftime('%Y%m%dT%H%M%S')}_{uuid.uuid4().hex[:6]}",
            "elapsed_ms": round(elapsed_ms, 2),
        },
    }


def render_doctor(ctx: SyncContext, data: dict) -> list:
    palette = ctx.palette
    lines = [palette.cyan(palette.bold("上游同步自检"))]
    for item in data["checks"]:
        icon = {"ok": palette.green("✓"), "warn": palette.yellow("!"), "error": palette.red("✗")}.get(
            item["status"], "·"
        )
        lines.append(f"{icon} {item['id']}：{item['message']}")
        if item["hint"]:
            lines.append(f"    {palette.dim(item['hint'])}")
    summary = data["summary"]
    if summary["errors"]:
        lines.append(palette.red(f"自检未通过：{summary['errors']} 项错误 / {summary['warnings']} 项警告"))
    elif summary["warnings"]:
        lines.append(palette.yellow(f"自检通过，但有 {summary['warnings']} 项警告"))
    else:
        lines.append(palette.green("自检全部通过"))
    return lines


def render_check(ctx: SyncContext, data: dict) -> list:
    return state_summary_lines(ctx, data)


def render_sync(ctx: SyncContext, data: dict) -> list:
    palette = ctx.palette
    lines: list = []
    state = data.get("state")
    if state:
        lines.extend(state_summary_lines(ctx, state))
    for step in data.get("steps", []):
        lines.append(palette.dim(f"· {step}"))
    tests = data.get("tests")
    if tests:
        if tests["passed"]:
            lines.append(palette.green(f"✓ 测试门禁通过：{tests['command']}"))
        else:
            lines.append(palette.red(f"✗ 测试门禁失败：{tests['command']}（退出码 {tests['returncode']}）"))
            for line in tests.get("output_tail", []):
                lines.append(palette.dim(f"    {line}"))
    push = data.get("push")
    if push:
        if push.get("pushed"):
            lines.append(palette.green(f"✓ 已推送 {push['remote']}/{push['branch']}"))
        elif push.get("dry_run"):
            lines.append(palette.yellow(f"[演练] {push.get('message', '')}"))
    pr = data.get("pr")
    if pr:
        if pr.get("url"):
            lines.append(palette.green(f"✓ 同步 PR：{pr['url']}"))
        elif pr.get("created") is False and pr.get("dry_run"):
            lines.append(palette.yellow("[演练] 将创建同步 PR"))
    if data.get("message"):
        lines.append(palette.bold(data["message"]))
    return lines


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    # 公共参数：既可写在子命令之前，也可写在之后（子命令用 SUPPRESS 避免默认值覆盖顶层）。
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--upstream", default=argparse.SUPPRESS, help=f"上游仓库（默认 {DEFAULT_UPSTREAM}）")
    common.add_argument(
        "--upstream-remote", default=argparse.SUPPRESS, help="上游在本地的远程名（默认 upstream）"
    )
    common.add_argument(
        "--upstream-branch", default=argparse.SUPPRESS, help="上游分支（默认 main）"
    )
    common.add_argument(
        "--target-branch", default=argparse.SUPPRESS, help="本仓库目标分支（默认 main）"
    )
    common.add_argument(
        "--sync-branch", default=argparse.SUPPRESS, help="同步分支名（默认 sync/upstream）"
    )
    common.add_argument("--repo-path", default=argparse.SUPPRESS, help="仓库路径（默认当前目录）")
    common.add_argument(
        "--limit", type=int, default=argparse.SUPPRESS, help="最多列出多少条待合并提交（0 表示不限）"
    )
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="输出 JSON 信封")
    common.add_argument(
        "--color",
        choices=("auto", "always", "never"),
        default=argparse.SUPPRESS,
        help="彩色输出策略",
    )
    common.add_argument(
        "--no-color", action="store_true", default=argparse.SUPPRESS, help="禁用彩色输出"
    )
    common.add_argument(
        "--dry-run", action="store_true", default=argparse.SUPPRESS, help="只报告，不做任何改动"
    )
    common.add_argument(
        "--yes", action="store_true", default=argparse.SUPPRESS, help="跳过交互确认（用于无人值守场景）"
    )
    common.add_argument(
        "--no-fetch",
        action="store_true",
        default=argparse.SUPPRESS,
        help="跳过拉取，使用本地已有的上游引用（CI 里已预先 fetch 时用）",
    )

    parser = argparse.ArgumentParser(
        prog="upstream_sync.py",
        parents=[common],
        description="把上游仓库的更新及时合并进本仓库（个人派生版本专用同步工具）。",
        epilog=(
            "常用流程：\n"
            "  1) python3 scripts/upstream_sync.py doctor          # 先自检\n"
            "  2) python3 scripts/upstream_sync.py check           # 看落后多少、会不会冲突\n"
            "  3) python3 scripts/upstream_sync.py sync --run-tests  # 合并 + 测试 + 推送 + 开 PR\n"
            "  4) python3 scripts/upstream_sync.py sync --direct   # 直接合进目标分支并推送\n"
            "  5) python3 scripts/upstream_sync.py report --input check.json  # 生成 CI 用的冲突报告\n"
            "\n"
            "所有命令都支持 --dry-run（只报告不动手）与 --json（结构化输出）。"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.set_defaults(command=None)

    sub = parser.add_subparsers(dest="command", metavar="<子命令>")

    p_doctor = sub.add_parser(
        "doctor",
        parents=[common],
        help="自检同步前置条件",
        description="逐条检查：git、origin/upstream 远程、gh 登录态、工作区、分支保护与上游落后情况。",
        epilog="示例：python3 scripts/upstream_sync.py doctor --json",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_doctor.set_defaults(func=cmd_doctor)

    p_init = sub.add_parser(
        "init",
        parents=[common],
        help="配置 upstream 远程（幂等）",
        description="确保 upstream 远程存在且指向正确仓库，并默认锁死其 push URL 以免误推上游。",
        epilog="示例：python3 scripts/upstream_sync.py init --upstream MiG-NJU/MiniSkydive",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_init.add_argument(
        "--no-lock-upstream-push",
        dest="lock_upstream_push",
        action="store_false",
        default=argparse.SUPPRESS,
        help="不修改 upstream 的 push URL",
    )
    p_init.set_defaults(func=cmd_init)

    p_check = sub.add_parser(
        "check",
        parents=[common],
        help="对比上游落后情况并预判冲突",
        description="拉取上游后报告落后提交数、待合并清单、涉及文件，以及不改动工作区的冲突预判。",
        epilog="示例：python3 scripts/upstream_sync.py check --limit 20",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_check.set_defaults(func=cmd_check)

    p_report = sub.add_parser(
        "report",
        parents=[common],
        help="把检查结果渲染成 GitHub Summary 报告",
        description=(
            "读取 `check --json` 产生的信封，输出 GitHub-flavored Markdown 报告。\n"
            "CI（upstream-sync.yml）用它写 $GITHUB_STEP_SUMMARY；也可本地预览报告内容。"
        ),
        epilog=(
            "示例：\n"
            "  python3 scripts/upstream_sync.py check --json > check.json\n"
            "  python3 scripts/upstream_sync.py report --input check.json"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_report.add_argument(
        "--input",
        dest="input",
        default=argparse.SUPPRESS,
        help="`check --json` 输出的信封文件路径",
    )
    p_report.set_defaults(func=cmd_report)

    p_fetch = sub.add_parser(
        "fetch",
        parents=[common],
        help="拉取上游",
        description="只做 fetch，不改动任何分支。",
        epilog="示例：python3 scripts/upstream_sync.py fetch",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_fetch.set_defaults(func=cmd_fetch)

    p_log = sub.add_parser(
        "log",
        parents=[common],
        help="列出上游未合并提交",
        description="按时间顺序列出目标分支尚未包含的上游提交。",
        epilog="示例：python3 scripts/upstream_sync.py log --limit 30",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_log.set_defaults(func=cmd_log)

    p_merge = sub.add_parser(
        "merge",
        parents=[common],
        help="本地合并上游",
        description=(
            "把上游合并进同步分支（默认 sync/upstream）；--direct 则直接合并进目标分支。\n"
            "合并前会用 git merge-tree 预判冲突：检测到冲突即中止，工作区保持不变。"
        ),
        epilog=(
            "示例：\n"
            "  python3 scripts/upstream_sync.py merge --dry-run\n"
            "  python3 scripts/upstream_sync.py merge --direct --yes"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_merge.add_argument("--direct", action="store_true", help="直接合并进目标分支而不是同步分支")
    p_merge.add_argument("--reset-branch", action="store_true", help="先把同步分支重置到目标分支再合并")
    p_merge.add_argument("--allow-dirty", action="store_true", help="允许在有未提交改动的情况下继续")
    p_merge.set_defaults(func=cmd_merge)

    p_push = sub.add_parser(
        "push",
        parents=[common],
        help="推送分支到 origin",
        description="把当前分支推送到 origin；出于安全考虑拒绝推送到 upstream。",
        epilog="示例：python3 scripts/upstream_sync.py push --branch sync/upstream",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_push.add_argument("--remote", default="origin", help="推送目标远程（默认 origin）")
    p_push.add_argument("--branch", default=None, help="要推送的分支（默认当前分支）")
    p_push.add_argument("--force", action="store_true", help="强制推送（使用 --force-with-lease 保护）")
    p_push.set_defaults(func=cmd_push)

    p_pr = sub.add_parser(
        "pr",
        parents=[common],
        help="创建/更新同步 PR",
        description="用 gh 创建或更新同步 PR（正文自动包含落后提交与冲突预判结果）。",
        epilog="示例：python3 scripts/upstream_sync.py pr --pr-head sync/upstream",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_pr.add_argument("--pr-head", default=None, help="PR 的 head 分支（默认同步分支）")
    p_pr.add_argument("--title", default=None, help="PR 标题")
    p_pr.add_argument("--body", default=None, help="PR 正文")
    p_pr.set_defaults(func=cmd_pr)

    p_sync = sub.add_parser(
        "sync",
        parents=[common],
        help="一键同步（fetch → 合并 → 测试 → 推送 → PR）",
        description=(
            "完整同步流程。默认合并到同步分支并开 PR；--direct 则直接合并进目标分支并推送。\n"
            "检测到冲突会立刻中止并给出逐文件处理指引。"
        ),
        epilog=(
            "示例：\n"
            "  python3 scripts/upstream_sync.py sync --run-tests\n"
            "  python3 scripts/upstream_sync.py sync --direct --yes\n"
            "  python3 scripts/upstream_sync.py sync --dry-run"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_sync.add_argument("--direct", action="store_true", help="直接合并进目标分支并推送（不开 PR）")
    p_sync.add_argument("--allow-dirty", action="store_true", help="允许在有未提交改动的情况下继续")
    p_sync.add_argument("--reset-branch", action="store_true", help="先把同步分支重置到目标分支再合并")
    p_sync.add_argument("--run-tests", action="store_true", help="推送前跑本地测试门禁")
    p_sync.add_argument(
        "--skip-tests",
        dest="run_tests",
        action="store_false",
        help="跳过测试门禁（确认失败与本次同步无关时使用）",
    )
    p_sync.add_argument(
        "--test-cmd",
        default=None,
        help="测试门禁命令（默认 .venv/bin/python -m pytest -q，跨平台回退 python3 -m pytest -q）",
    )
    p_sync.set_defaults(func=cmd_sync)

    return parser


def _default_test_cmd(ctx: SyncContext) -> list:
    if ctx.args.test_cmd:
        return ctx.args.test_cmd.split()
    venv_python = ctx.git.cwd / ".venv" / "bin" / "python"
    if venv_python.exists():
        return [str(venv_python), "-m", "pytest", "-q"]
    return [sys.executable, "-m", "pytest", "-q"]


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    for key, value in GLOBAL_DEFAULTS.items():
        if not hasattr(args, key):
            setattr(args, key, value)
    if not getattr(args, "command", None):
        parser.print_help()
        return EXIT_USAGE

    color_enabled = _resolve_color(args)
    palette = Palette(color_enabled)
    ctx = SyncContext(args, palette)
    if getattr(args, "command", "") == "sync" and not getattr(args, "test_cmd", None):
        args.test_cmd = " ".join(_default_test_cmd(ctx))

    started = time.perf_counter()
    command = args.command
    if command == "report":
        # report 只读本地信封文件，不需要仓库互斥锁，也不参与彩色渲染：
        # 输出要原样重定向进 $GITHUB_STEP_SUMMARY，多余的 ANSI 序列会污染报告。
        try:
            data = cmd_report(ctx)
        except SyncError as exc:
            if args.json:
                elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
                print(
                    json.dumps(
                        build_error_envelope(command, exc, elapsed_ms=elapsed_ms),
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            else:
                print(palette.red(f"✗ {exc.code}：{exc.message}"), file=sys.stderr)
                if exc.field:
                    print(palette.dim(f"  位置：{exc.field}"), file=sys.stderr)
                if exc.hint:
                    print(palette.yellow(f"  怎么改：{exc.hint}"), file=sys.stderr)
            return exc.exit_code
        elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
        if args.json:
            print(
                json.dumps(
                    build_ok_envelope(command, data, elapsed_ms=elapsed_ms),
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            sys.stdout.write(data["markdown"])
        return EXIT_OK

    try:
        with RepoLock(ctx.git, timeout_s=getattr(args, "lock_timeout", 30.0)):
            data = args.func(ctx)
    except SyncError as exc:
        elapsed = (time.perf_counter() - started) * 1000
        if args.json:
            print(json.dumps(build_error_envelope(command, exc, elapsed_ms=elapsed), ensure_ascii=False, indent=2))
        else:
            print(palette.red(f"✗ {exc.code}：{exc.message}"), file=sys.stderr)
            if exc.field:
                print(palette.dim(f"  位置：{exc.field}"), file=sys.stderr)
            if exc.hint:
                print(palette.yellow(f"  怎么改：{exc.hint}"), file=sys.stderr)
        return exc.exit_code
    except KeyboardInterrupt:  # pragma: no cover - 交互中断
        print(palette.yellow("已中断"), file=sys.stderr)
        return EXIT_FAIL

    elapsed = (time.perf_counter() - started) * 1000
    if args.json:
        print(json.dumps(build_ok_envelope(command, data, elapsed_ms=elapsed), ensure_ascii=False, indent=2))
        return EXIT_OK

    if command == "doctor":
        lines = render_doctor(ctx, data)
    elif command == "check":
        lines = render_check(ctx, data)
    elif command == "sync":
        lines = render_sync(ctx, data)
    else:
        lines = [palette.green(f"✓ {command} 完成")]
        for key, value in data.items():
            if isinstance(value, (str, int, float, bool)):
                lines.append(f"  {key}：{value}")
            elif isinstance(value, list) and value and isinstance(value[0], dict):
                lines.append(f"  {key}：{len(value)} 条")
    for line in lines:
        print(line)
    return EXIT_OK


def _resolve_color(args: argparse.Namespace) -> bool:
    if getattr(args, "no_color", False):
        return False
    mode = getattr(args, "color", "auto")
    if mode == "always":
        return True
    if mode == "never":
        return False
    return sys.stdout.isatty()


if __name__ == "__main__":
    raise SystemExit(main())
