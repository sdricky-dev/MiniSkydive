#!/usr/bin/env python3
"""HF 模型并行下载器（支持 hf-mirror 镜像、断点续传、进度与重试）。

用法:
    python3 download_hf_model.py --repo mlx-community/Qwen3-VL-8B-Instruct-4bit \
                                 --dest ~/models/Qwen3-VL-8B-Instruct-4bit

为什么用 curl 而不是 Python 的 urllib/requests:
    本机网络链路对 Python OpenSSL 的 TLS 指纹存在选择性拦截（curl 正常、
    urllib/httpx 握手被 EOF 中断），因此所有 HTTP 动作都交给 curl 执行。

特性:
  * 多文件并发 + 大文件分块并发（Range 请求），聚合带宽显著高于单连接
  * 每个分块独立落盘，失败只重试该分块；中断后重跑自动续传
  * 实时显示：分块进度 / 已下载量 / 速度 / ETA
  * 校验最终文件大小，不一致则报错并指出如何重跑
"""
from __future__ import annotations

import argparse
import concurrent.futures as futures
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

CHUNK_MB = 64
CURL = "/usr/bin/curl"


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024:
            return f"{n:.1f}{unit}" if unit != "B" else f"{int(n)}B"
        n /= 1024
    return f"{n:.1f}PB"


def curl(args: list[str], timeout: int = 120) -> subprocess.CompletedProcess:
    # 注意: 绝不能加 --compressed。CDN 会对小文件返回 gzip 编码，
    # 导致 (1) HEAD 的 Content-Length 是压缩后大小，与真实大小不符；
    #       (2) Range 请求返回的字节流被压缩污染，分片合并后文件损坏。
    return subprocess.run(
        [CURL, "-sS", *args],
        capture_output=True,
        timeout=timeout,
        check=False,
    )


def curl_with_retry(
    args: list[str],
    timeout: int = 120,
    retries: int = 6,
    ok_codes: tuple[int, ...] = (200, 206),
) -> subprocess.CompletedProcess:
    """带退避重试的 curl：镜像限流(429)或偶发 5xx 时自动重试。"""
    last: subprocess.CompletedProcess | None = None
    code = 0
    for attempt in range(1, retries + 1):
        last = curl(args, timeout=timeout)
        if last.returncode == 0:
            code = 0
            for line in last.stdout.decode("utf-8", "replace").splitlines():
                low = line.lower()
                if low.startswith("http/"):
                    parts = line.split()
                    if len(parts) > 1 and parts[1].isdigit():
                        code = int(parts[1])
            if code in ok_codes or code == 0:
                return last
        wait = min(2 ** attempt, 30)
        print(f"    · 请求异常(HTTP {code or last.returncode})，{wait}s 后重试 {attempt}/{retries - 1}", flush=True)
        time.sleep(wait)
    assert last is not None
    return last


def fetch_json(url: str, timeout: int = 30) -> dict:
    proc = curl_with_retry(["-L", "--max-time", str(timeout), url], timeout=timeout + 10)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.decode("utf-8", "replace")[:200] or "请求失败")
    return json.loads(proc.stdout.decode("utf-8", "replace"))


def file_size(url: str, timeout: int = 30) -> int:
    """取文件真实大小。

    首选 Range 探测（Content-Range 里的总数最权威）；失败再退回 HEAD。
    """
    proc = curl_with_retry(
        ["-L", "--max-time", str(timeout), "-r", "0-0", "-D", "-", "-o", "/dev/null", url],
        timeout=timeout + 10,
        ok_codes=(200, 206),
    )
    text = proc.stdout.decode("utf-8", "replace")
    for line in text.splitlines():
        low = line.lower()
        if low.startswith("content-range:") and "/" in line:
            tail = line.rsplit("/", 1)[-1].strip()
            if tail.isdigit():
                return int(tail)

    proc = curl_with_retry(["-IL", "--max-time", str(timeout), url], timeout=timeout + 10)
    size = 0
    code = 0
    for line in proc.stdout.decode("utf-8", "replace").splitlines():
        low = line.lower()
        if low.startswith("http/"):
            parts = line.split()
            if len(parts) > 1 and parts[1].isdigit():
                code = int(parts[1])
        if low.startswith("content-length:"):
            val = line.split(":", 1)[1].strip()
            if val.isdigit():
                size = int(val)
    if size <= 0 or code >= 400:
        raise RuntimeError(f"HTTP {code}, size={size}")
    return size


@dataclass
class Progress:
    """全局进度累加器（线程安全）。

    done_bytes 只统计“已完成”的分块；正在下载中的分块用 disk_probe() 补齐，
    否则进度条会长时间停在旧值上（下载其实一直在跑）。
    """

    total_bytes: int = 0
    done_bytes: int = 0
    started: float = field(default_factory=time.time)
    disk_probe: object = None
    lock: threading.Lock = field(default_factory=threading.Lock)

    def add(self, n: int) -> None:
        with self.lock:
            self.done_bytes += n

    def disk_bytes(self) -> int:
        probe = self.disk_probe
        if probe is None:
            return 0
        try:
            return int(probe())
        except Exception:
            return 0

    def render(self) -> str:
        with self.lock:
            done, total = self.done_bytes, self.total_bytes
        elapsed = max(time.time() - self.started, 0.001)
        # 已完成文件 + 当前文件的在途分块，避免进度长时间不动
        done = done + self.disk_bytes()
        speed = done / elapsed
        pct = (100.0 * done / total) if total else 0.0
        eta = (total - done) / speed if speed > 1 and total else 0.0
        return (
            f"{pct:5.1f}%  {human(done):>8} / {human(total):<8} "
            f"{human(speed):>7}/s  ETA {int(max(eta, 0) // 60):02d}:{int(max(eta, 0) % 60):02d}"
        )


def download_chunk(
    url: str, out: Path, start: int, end: int, whole_file: bool, retries: int = 8
) -> int:
    """把字节区间 [start, end] 追加到 out，返回该分块累计字节数（可续传）。

    whole_file=True 表示该分块覆盖整个文件：此时即使服务端忽略 Range
    返回 200 + 完整文件也是合法的（小文件常见），否则必须拒绝。
    """
    need = end - start + 1
    have = out.stat().st_size if out.exists() else 0
    if have > need:
        # 上一次异常退出留下的超尺寸分片（重复追加），不可信，丢弃重下
        out.unlink(missing_ok=True)
        have = 0
    if have >= need:
        return have

    tmp = out.with_suffix(out.suffix + ".tmp")
    hdr = out.with_suffix(out.suffix + ".hdr")
    for attempt in range(1, retries + 1):
        try:
            proc = curl(
                [
                    "-fL",
                    "--max-time",
                    "180",
                    "--connect-timeout",
                    "20",
                    # 兜底：服务端若忽略 Range 返回整文件，curl 会在超过分块大小时
                    # 中止（错误 63），避免临时文件膨胀到整个模型大小
                    "--max-filesize",
                    str(need),
                    "-r",
                    f"{start + have}-{end}",
                    "-o",
                    str(tmp),
                    "-D",
                    str(hdr),
                    "-w",
                    "%{http_code}",
                    url,
                ],
                timeout=200,
            )
            if proc.returncode != 0:
                raise RuntimeError(
                    proc.stderr.decode("utf-8", "replace").strip()[:160] or f"curl 退出码 {proc.returncode}"
                )
            code = proc.stdout.decode("utf-8", "replace").strip()
            got = tmp.stat().st_size if tmp.exists() else 0
            if code == "206":
                # 必须校验返回区间的起点：部分 CDN 会忽略 Range 起点却仍回 206，
                # 那样拼出来的文件字节错位（大小对、内容错），必须丢弃重来。
                want_start = start + have
                got_start = -1
                for line in hdr.read_text(errors="replace").splitlines():
                    low = line.lower()
                    if low.startswith("content-range:"):
                        # 形如 "Content-Range: bytes 33554432-33555455/5353972197"
                        parts = line.split(":", 1)[1].strip().split()
                        rng = parts[1] if len(parts) > 1 else ""
                        if "-" in rng and "/" in rng:
                            got_start = int(rng.split("-")[0])
                        break
                if got_start != want_start:
                    raise RuntimeError(
                        f"服务端返回区间起点异常（期望 {want_start}, 实际 {got_start}）"
                    )
            elif code == "200" and whole_file and start == 0 and got == need:
                # 服务端忽略 Range，直接给了整个文件——对单块小文件是正确结果
                pass
            else:
                # 服务器忽略了 Range（返回 200 整文件）会把字节流写坏，必须拒绝
                raise RuntimeError(f"期望 206 Partial Content，实际 {code}（已收 {got}B）")
            if got == 0:
                raise RuntimeError("分块返回 0 字节")
            with open(out, "ab") as dst, open(tmp, "rb") as src:
                shutil.copyfileobj(src, dst, length=1 << 20)
            tmp.unlink(missing_ok=True)
            have += got
            if have > need:
                # 追加后超过分块大小 -> 服务端给的数据范围不对，丢弃重来
                out.unlink(missing_ok=True)
                raise RuntimeError(f"分块数据越界（收到 {have}B，期望 {need}B）")
            if have >= need:
                return have
        except Exception as exc:  # noqa: BLE001 - 网络错误统一重试
            tmp.unlink(missing_ok=True)  # 清理半截临时文件，避免占满磁盘
            hdr.unlink(missing_ok=True)
            if attempt == retries:
                raise RuntimeError(f"分块 [{start}-{end}] 下载失败: {exc}") from exc
            print(
                f"    · 分块 [{start}-{end}] 失败({str(exc)[:70]})，{min(3 * attempt, 30)}s 后重试",
                flush=True,
            )
            time.sleep(min(3 * attempt, 30))
    return have


MS_BASE = "https://modelscope.cn"


def ms_file_url(repo: str, fname: str) -> str:
    return f"{MS_BASE}/api/v1/models/{repo}/repo?Revision=master&FilePath={fname}"


def ms_file_list(repo: str) -> list[tuple[str, int, str]]:
    """返回 [(文件名, 大小, sha256)]。"""
    url = f"{MS_BASE}/api/v1/models/{repo}/repo/files?Revision=master"
    data = fetch_json(url)
    files = (data.get("Data") or {}).get("Files") or []
    out: list[tuple[str, int, str]] = []
    for f in files:
        path = f.get("Path")
        if not path:
            continue
        try:
            size = int(f.get("Size") or 0)
        except (TypeError, ValueError):
            size = 0
        out.append((path, size, (f.get("Sha256") or "").lower()))
    return out


def hf_file_list(base: str, repo: str) -> list[tuple[str, int, str]]:
    """返回 [(文件名, 大小, sha256)]。"""
    meta = fetch_json(f"{base}/api/models/{repo}?blobs=true")
    out: list[tuple[str, int, str]] = []
    for s in meta.get("siblings", []):
        lfs = s.get("lfs") or {}
        try:
            size = int(lfs.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        out.append((s["rfilename"], size, (lfs.get("sha256") or "").lower()))
    return out


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 22), b""):
            h.update(block)
    return h.hexdigest()


def download_file(
    repo: str,
    fname: str,
    dest_dir: Path,
    url_for,
    workers: int,
    prog: Progress,
    expected_sha: str = "",
) -> None:
    url = url_for(fname)
    out = dest_dir / fname
    parts_dir = dest_dir / f".parts/{fname.replace('/', '_')}"
    parts_dir.mkdir(parents=True, exist_ok=True)
    out.parent.mkdir(parents=True, exist_ok=True)
    # 清理上次中断遗留的临时分片文件（它们不计入续传进度，只会占磁盘）
    for stale in parts_dir.glob("*.tmp"):
        stale.unlink(missing_ok=True)

    try:
        total = file_size(url)
    except Exception as exc:  # noqa: BLE001
        if "404" in str(exc):
            print(f"  – {fname} 不存在（镜像目录列表可能已过期，跳过）", flush=True)
            return
        print(f"  ✗ 跳过 {fname}: 无法获取大小 ({exc})", flush=True)
        return

    if out.exists() and out.stat().st_size == total:
        prog.add(total)
        print(f"  ✓ {fname} 已存在 ({human(total)})", flush=True)
        return

    chunk_size = CHUNK_MB * 1024 * 1024
    ranges: list[tuple[int, int, Path]] = []
    pos = 0
    idx = 0
    while pos < total:
        end = min(pos + chunk_size, total) - 1
        ranges.append((pos, end, parts_dir / f"chunk{idx:04d}"))
        pos = end + 1
        idx += 1

    print(f"  ↓ {fname} ({human(total)}, {len(ranges)} 块, {workers} 并发)", flush=True)

    def probe_disk() -> int:
        """统计当前文件已完成分块的落盘字节（不含 .tmp 半成品）。"""
        total_bytes = 0
        for p in parts_dir.glob("chunk*"):
            if p.suffix == ".tmp":
                continue
            try:
                total_bytes += p.stat().st_size
            except OSError:
                pass
        return total_bytes

    prog.disk_probe = probe_disk

    def run(item: tuple[int, int, Path]) -> None:
        s, e, p = item
        before = p.stat().st_size if p.exists() else 0
        got = download_chunk(url, p, s, e, whole_file=(s == 0 and e == total - 1))
        prog.add(got - before)

    tmp = out.with_suffix(out.suffix + ".tmp")
    for file_attempt in (1, 2):
        errors: list[BaseException] = []
        with futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futs = {pool.submit(run, r): r for r in ranges}
            last = 0.0
            for fut in futures.as_completed(futs):
                try:
                    fut.result()
                except BaseException as exc:  # noqa: BLE001
                    errors.append(exc)
                now = time.time()
                if now - last > 3:
                    last = now
                    print(f"      {prog.render()}", flush=True)

        if errors:
            print(f"  ✗ {fname} 未完成: {errors[0]}", flush=True)
            print("      重新执行 download 命令即可续传（已完成的分块会跳过）", flush=True)
            raise errors[0]

        with open(tmp, "wb") as dst:
            for _, _, p in ranges:
                with open(p, "rb") as src:
                    shutil.copyfileobj(src, dst, length=1 << 20)
        got = tmp.stat().st_size
        if got != total:
            tmp.unlink(missing_ok=True)
            raise RuntimeError(f"{fname} 大小校验失败: 期望 {total}, 实际 {got}")
        if expected_sha:
            print(f"  · 校验 {fname} 的 SHA-256 ...", flush=True)
            actual = sha256_of(tmp)
            if actual.lower() != expected_sha.lower():
                tmp.unlink(missing_ok=True)
                if file_attempt == 1:
                    # 分片内容错位：丢弃全部分片，整文件重来一次
                    print("  ↻ SHA-256 不匹配，丢弃全部分片并重新下载该文件 ...", flush=True)
                    shutil.rmtree(parts_dir, ignore_errors=True)
                    parts_dir.mkdir(parents=True, exist_ok=True)
                    prog.done_bytes = max(0, prog.done_bytes - total)
                    continue
                raise RuntimeError(
                    f"{fname} SHA-256 校验失败（文件损坏）\n"
                    f"      期望 {expected_sha}\n"
                    f"      实际 {actual}\n"
                    f"      请稍后重跑 download 命令（会自动重下该文件）"
                )
            print("  ✓ SHA-256 校验通过", flush=True)
        tmp.replace(out)
        shutil.rmtree(parts_dir, ignore_errors=True)
        return


def main() -> int:
    ap = argparse.ArgumentParser(description="模型并行下载器（支持 HF 镜像与 ModelScope）")
    ap.add_argument("--repo", required=True)
    ap.add_argument("--dest", required=True)
    ap.add_argument(
        "--source",
        default=os.environ.get("SKYDIVE_MODEL_SOURCE", "auto"),
        choices=["auto", "hf", "modelscope"],
        help="auto: 优先 ModelScope（国内更快），失败回退 HF 镜像",
    )
    ap.add_argument("--base", default=os.environ.get("HF_ENDPOINT", "https://hf-mirror.com"))
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--files", default="", help="逗号分隔的文件名白名单（默认全部）")
    args = ap.parse_args()

    dest = Path(args.dest).expanduser()
    dest.mkdir(parents=True, exist_ok=True)
    base = args.base.rstrip("/")

    # ---- 选择下载源 -------------------------------------------------------
    sources: list[str] = []
    if args.source in ("auto", "modelscope"):
        sources.append("modelscope")
    if args.source in ("auto", "hf"):
        sources.append("hf")
    if not sources:
        sources = ["hf"]

    file_list: list[tuple[str, int, str]] = []
    url_for = None
    source_label = ""
    for src in sources:
        try:
            if src == "modelscope":
                file_list = ms_file_list(args.repo)
                url_for = lambda f, r=args.repo: ms_file_url(r, f)  # noqa: E731
                source_label = f"ModelScope ({MS_BASE})"
            else:
                file_list = hf_file_list(base, args.repo)
                url_for = lambda f, b=base, r=args.repo: f"{b}/{r}/resolve/main/{f}"  # noqa: E731
                source_label = f"HF 镜像 ({base})"
            if file_list:
                break
        except Exception as exc:  # noqa: BLE001
            print(f"· {src} 不可用: {exc}", flush=True)
            file_list = []

    if not file_list or url_for is None:
        print(f"✗ 无法获取仓库文件列表（已尝试: {', '.join(sources)}）", file=sys.stderr)
        print("  提示: 可用 --source modelscope 或 --base https://huggingface.co 指定其它源", file=sys.stderr)
        return 1

    print(f"仓库 : {args.repo}")
    print(f"下载源: {source_label}")
    print(f"目标 : {dest}")
    print("-" * 68, flush=True)

    checksums = {name: sha for name, _size, sha in file_list if sha}
    names = [name for name, _size, _sha in file_list]
    if args.files:
        wanted = {f.strip() for f in args.files.split(",") if f.strip()}
        names = [n for n in names if n in wanted]

    prog = Progress()
    prog.total_bytes = sum(size for name, size, _sha in file_list if name in names)
    print(f"共 {len(names)} 个文件，合计约 {human(prog.total_bytes)}", flush=True)
    print("-" * 68, flush=True)

    errors = 0
    for n in names:
        try:
            download_file(args.repo, n, dest, url_for, args.workers, prog, checksums.get(n, ""))
        except Exception as exc:  # noqa: BLE001
            errors += 1
            print(f"  ✗ {n}: {exc}", flush=True)

    print("-" * 68, flush=True)
    if errors:
        print(f"✗ {errors} 个文件失败，修复后重跑可续传", file=sys.stderr)
        return 1

    # 校验权重索引：部分 mlx-community 仓库残留转换前(bf16)的 model.safetensors.index.json，
    # 它指向并不存在的分片，会让 mlx-vlm 按错误的分片名加载失败。
    # 这里核对索引引用的分片是否都在本地；缺失则删除索引，让 mlx-vlm 走 *.safetensors 全量匹配。
    index_path = dest / "model.safetensors.index.json"
    if index_path.is_file():
        try:
            weight_map = json.loads(index_path.read_text()).get("weight_map", {})
            shards = sorted(set(weight_map.values()))
            missing = [s for s in shards if not (dest / s).is_file()]
            if missing:
                index_path.unlink()
                print(f"⚠ 已删除过期索引 model.safetensors.index.json（引用了不存在的分片: {missing[:3]}）")
                print("  → mlx-vlm 将改用本地 *.safetensors 自动匹配", flush=True)
            else:
                print(f"✓ 权重索引与本地分片一致（{len(shards)} 个分片）", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"⚠ 索引校验跳过: {exc}", flush=True)

    print(f"✓ 全部完成: {prog.render()}")

    # 写完成标记：只有全部文件下载并通过 SHA-256 校验后才写，
    # 上层脚本据此判断"模型可用"，避免只下了部分文件就误判为就绪。
    try:
        (dest / ".complete").write_text(
            f"repo={args.repo}\nfiles={len(names)}\nbytes={prog.total_bytes}\n"
        )
        print(f"✓ 完成标记: {dest / '.complete'}")
    except OSError as exc:
        print(f"⚠ 无法写入完成标记: {exc}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
