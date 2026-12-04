"""下载器：断点续传 + sha256 校验 + **一行刷新的进度**。只用标准库。

为什么坚持标准库：它要在**环境还没建起来**的时候跑——内测者双击 `00_start.bat` 的那一刻，
机器上只有包里那份便携 Python，`requests`/`tqdm` 都还不存在。所以这里自己写：

- `download()`：要下 1.8 GB 的 torch，断线/关机后重跑必须能**续上**（HTTP Range + `.part`）；
- 每个文件下完都要过 **sha256**，对不上就删掉重来（清单里的 sha256 来自镜像站/ModelScope）；
- **进度要让人看见**：内测者的第一反应是"是不是卡住了"，所以
  - 进度行给 百分比 / 已下 / 总量 / 速度 / 剩余秒数；
  - **校验 sha256 也报进度**（1.8 GB 的轮子要算好几秒，没输出就像死了）；
  - **连不上/中途断流**会主动喊一声（默认 20 s 没有数据就提示，别干等）；
  - 输出被重定向（不是终端）时改成每 5% 打一行，免得日志里塞满 `\\r`。
"""

from __future__ import annotations

import collections
import concurrent.futures
import hashlib
import http.client
import json
import math
import os
import queue
import shutil
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, TextIO

CHUNK = 1 << 20                      # 1 MiB（sha256 哈希分块）
READ_CHUNK = 64 << 10                # 64 KiB（网络读块：及时感知尾段掉速/卡死，不攒满 1 MiB 才刷新）
USER_AGENT = "sheetsage2-webui-V2.1.0"
DEFAULT_TIMEOUT = 30
RETRIES = 5                          # 连续无进展的最大重试次数
MAX_RESUMES = 40                     # 单文件自动断点续传上限（每次有进展不消耗 RETRIES）
#: 多久没收到数据就喊一声（秒）。
STALL_SECONDS = 20.0
#: 多久彻底没收到数据就强行断开当前连接并自动续传（秒）。
HARD_STALL_SECONDS = 35.0
#: 尾段掉速保护：连续 LOW_SPEED_SECONDS 秒瞬时速度低于 LOW_SPEED_LIMIT（B/s）即断开重连。
LOW_SPEED_LIMIT = 16 * 1024          # 16 KiB/s
LOW_SPEED_SECONDS = 25.0
#: IDM 式多线程分片并发下载参数（仅大文件且服务器支持 HTTP Range 时启用）。
MULTI_MIN_BYTES = 32 * 1024 * 1024   # >= 32 MiB 启用多线程分片
MULTI_WORKERS = 6                    # 并发连接数（兼顾拉满带宽与避免 CDN 429 限流）
MULTI_SEGMENT_SIZE = 32 * 1024 * 1024  # 单片上限 32 MiB（小片动态调度，杜绝 99% 单尾拖慢）


class _StallError(OSError):
    """连接卡死或尾段掉速过慢——主动断开并走 HTTP Range 续传。"""


class _RangeUnsupportedError(Exception):
    """服务器不支持分片 Range，回退单连接下载。"""


def human_bytes(value: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if abs(value) < 1024 or unit == "GB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{value:.1f} GB"


def human_seconds(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m{seconds % 60:02d}s"
    return f"{seconds // 3600}h{(seconds % 3600) // 60:02d}m"


class Progress:
    """一行刷新的进度：`标签: 42.1%  767.9 MB/1.7 GB  9.8 MB/s  剩 1m35s`。

    - 终端里用 `\\r` 原地刷新（**不会**刷屏）；
    - 输出被重定向时改打整行（每 5% 一次），日志照样看得懂；
    - `message()` 用来插一句普通提示，插完进度行会重新画。
    """

    def __init__(self, label: str, *, stream: TextIO | None = None,
                 extra: str = "", clock=time.monotonic) -> None:
        self.label = label
        self.extra = extra
        self.stream = stream if stream is not None else sys.stdout
        self.tty = bool(getattr(self.stream, "isatty", lambda: False)())
        self.clock = clock                       # 注入时钟，方便测试节流
        self.started = self.clock()
        self._last_draw = 0.0
        self._last_bucket = -1
        self._dirty = False                      # 当前行上有内容
        self._last_done = 0
        self._samples: collections.deque[tuple[float, int]] = collections.deque()
        self._window_seconds = 5.0

    # ---------------------------------------------------------------- 画
    def update(self, done: int, total: int | None = None, *, extra: str | None = None) -> None:
        now = self.clock()
        if done < self._last_done:               # 复用同一进度条（如下完切到 sha256 校验）
            self._samples.clear()
            self.started = now
            self._last_draw = 0.0
            self._last_bucket = -1
        self._last_done = done

        is_complete = bool(total and done >= total)
        if not is_complete and now - self._last_draw < 0.2:
            return
        self._last_draw = now
        self._samples.append((now, done))
        while len(self._samples) > 2 and now - self._samples[0][0] > self._window_seconds:
            self._samples.popleft()
        if len(self._samples) >= 2 and (now - self._samples[0][0]) >= 0.2:
            dt = now - self._samples[0][0]
            speed = max(0.0, (done - self._samples[0][1]) / dt)
        else:
            elapsed = max(1e-6, now - self.started)
            speed = done / elapsed
        text = self._line(done, total, speed, extra if extra is not None else self.extra)
        if self.tty:
            self.stream.write("\r" + text.ljust(110))
            self.stream.flush()
            self._dirty = True
            return

        bucket = int(done / total * 20) if total else 0      # 非终端：每 5% 一行
        if is_complete or bucket != self._last_bucket:
            self._last_bucket = bucket
            self.stream.write("    " + text + "\n")
            self.stream.flush()

    def _line(self, done: int, total: int | None, speed: float, extra: str) -> str:
        if total:
            percent = min(100.0, done / total * 100)
            remaining = max(0, total - done)
            eta = human_seconds(remaining / speed) if speed > 1 else "?"
            text = (f"{self.label}: {percent:5.1f}%  {human_bytes(done)}/{human_bytes(total)}"
                    f"  {human_bytes(speed)}/s  剩 {eta}")
        else:
            text = f"{self.label}: {human_bytes(done)}  {human_bytes(speed)}/s"
        return f"{text}  {extra}".rstrip()

    # ---------------------------------------------------------------- 说话
    def message(self, text: str) -> None:
        """插一句普通信息（先把进度行清干净）。"""
        self._clear()
        self.stream.write(text + "\n")
        self.stream.flush()

    def finish(self, text: str | None = None) -> None:
        elapsed = human_seconds(self.clock() - self.started)
        self._clear()
        self.stream.write(f"    {text or (self.label + ' 完成')}（用了 {elapsed}）\n")
        self.stream.flush()

    def _clear(self) -> None:
        if self._dirty and self.tty:
            self.stream.write("\r" + " " * 110 + "\r")
            self.stream.flush()
        self._dirty = False

    def __enter__(self) -> "Progress":
        return self

    def __exit__(self, *exc: object) -> None:
        self._clear()


class _StallWatcher(threading.Thread):
    """下载中途"没动静"先喊一声，超过硬超时就主动断流触发 Range 续传。"""

    def __init__(self, progress: Progress | None, *, timeout: float = STALL_SECONDS,
                 abort_timeout: float | None = None,
                 on_abort: Callable[[], None] | None = None) -> None:
        super().__init__(daemon=True)
        self.progress = progress
        self.timeout = timeout
        self.abort_timeout = abort_timeout
        self.on_abort = on_abort
        self._touched = time.monotonic()
        self._stop_event = threading.Event()
        self._warned = False
        self.aborted = False

    def touch(self) -> None:
        self._touched = time.monotonic()
        self._warned = False

    def run(self) -> None:
        poll = min(1.0, max(0.05, self.timeout / 4))
        while not self._stop_event.wait(poll):
            idle = time.monotonic() - self._touched
            if idle >= self.timeout and not self._warned:
                self._warned = True
                if self.progress is not None:
                    if self.on_abort is not None and self.abort_timeout is not None:
                        self.progress.message(
                            f"      …已经 {int(idle)} 秒没收到数据了（网络卡住？），"
                            f"若仍无响应将自动断开重连并接着下…")
                    else:
                        self.progress.message(
                            f"      …已经 {int(idle)} 秒没收到数据了（网络卡住？）。别急着关："
                            f"Ctrl+C 之后重跑同一条命令，已经下完的部分会接着下。")
            if (self.on_abort is not None and self.abort_timeout is not None
                    and idle >= self.abort_timeout and not self.aborted):
                self.aborted = True
                try:
                    self.on_abort()
                except Exception:                    # noqa: BLE001
                    pass
                return

    def stop(self) -> None:
        self._stop_event.set()


def _abort_response(response: object) -> None:
    """强行关掉卡住的底层 socket，让阻塞中的 `response.read()` 立刻退出。"""
    fp = getattr(response, "fp", None)
    raw = getattr(fp, "raw", None)
    sock = getattr(raw, "_sock", None)
    if sock is not None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass
    try:
        close = getattr(response, "close", None)
        if close is not None:
            close()
    except Exception:                                # noqa: BLE001
        pass


def sha256_of(path: Path, *, progress: Progress | None = None) -> str:
    """算文件的 sha256；给了进度条就报进度（大轮子要算好几秒）。"""
    digest = hashlib.sha256()
    total = path.stat().st_size
    done = 0
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(CHUNK), b""):
            digest.update(block)
            done += len(block)
            if progress is not None and total:
                progress.update(done, total, extra="校验中")
    return digest.hexdigest()


def fetch_json(url: str, *, timeout: int = DEFAULT_TIMEOUT) -> dict:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def _probe_range(url: str, *, expected_size: int | None = None) -> tuple[bool, int | None]:
    """用 `Range: bytes=0-0` 探测服务器是否支持分片下载并返回总字节数。"""
    request = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, "Range": "bytes=0-0"}
    )
    try:
        with urllib.request.urlopen(request, timeout=DEFAULT_TIMEOUT) as response:
            if response.status != 206:
                return False, None
            content_range = response.headers.get("Content-Range") or ""
            # 形如 "bytes 0-0/2867409626"
            if not content_range.startswith("bytes 0-0/") or "/" not in content_range:
                return False, None
            total_str = content_range.rsplit("/", 1)[1].strip()
            if not total_str.isdigit():
                return False, None
            total = int(total_str)
            if expected_size is not None and total != expected_size:
                return False, None
            return True, total
    except (urllib.error.URLError, http.client.HTTPException,
            socket.timeout, ConnectionError, OSError):
        return False, None


def _build_segments(total: int, *, workers: int, segment_size: int) -> list[list[int]]:
    """把总长度切分成若干 `[start, end, cursor]` 闭区间分片。"""
    # 目标：既能让所有线程都有活干，又控制单块不超过 segment_size 避免单尾拖慢
    min_chunk = min(segment_size, max(1, math.ceil(total / max(1, workers * 4))))
    step = max(min_chunk, min(segment_size, math.ceil(total / max(1, workers * 2))))
    segments: list[list[int]] = []
    pos = 0
    while pos < total:
        end = min(total - 1, pos + step - 1)
        segments.append([pos, end, pos])
        pos = end + 1
    return segments


def _save_segments(meta: Path, *, url: str, total: int, segments: list[list[int]]) -> None:
    tmp = meta.with_name(meta.name + ".tmp")
    payload = json.dumps({"url": url, "size": total, "segments": segments}, separators=(",", ":"))
    tmp.write_text(payload, encoding="utf-8")
    os.replace(tmp, meta)


def _load_or_init_segments(
    part: Path, meta: Path, *, url: str, total: int, workers: int, segment_size: int
) -> tuple[list[list[int]], bool]:
    """加载已有分片进度，或预分配 `.part` 并初始化新分片表。返回 `(segments, resumed)`。"""
    if meta.is_file() and part.is_file() and part.stat().st_size == total:
        try:
            data = json.loads(meta.read_text(encoding="utf-8"))
            segs = data.get("segments")
            if (data.get("size") == total and isinstance(segs, list) and segs
                    and all(isinstance(s, list) and len(s) == 3 for s in segs)):
                return [[int(s[0]), int(s[1]), int(s[2])] for s in segs], True
        except (OSError, ValueError, TypeError):
            pass

    meta.unlink(missing_ok=True)
    with open(part, "wb") as handle:
        handle.truncate(total)
    segments = _build_segments(total, workers=workers, segment_size=segment_size)
    _save_segments(meta, url=url, total=total, segments=segments)
    return segments, False


def _download_segmented(
    url: str,
    part: Path,
    meta: Path,
    target: Path,
    *,
    total: int,
    sha256: str | None,
    label: str,
    extra: str,
    max_retries: int,
    progress: bool,
) -> Path:
    """IDM 式多线程分片并发下载：多连接动态领片 + 每片独立低速/卡死重连 + 断点持久化。"""
    workers = max(1, MULTI_WORKERS)
    seg_size = max(READ_CHUNK, MULTI_SEGMENT_SIZE)
    verify_failures = 0

    while True:
        segments, resumed = _load_or_init_segments(
            part, meta, url=url, total=total, workers=workers, segment_size=seg_size
        )
        pending = [idx for idx, (start, end, cur) in enumerate(segments) if cur <= end]
        done_bytes = sum(max(0, min(cur, end + 1) - start) for start, end, cur in segments)

        bar = Progress(label, extra=extra) if progress else None
        if bar is not None:
            if resumed and done_bytes > 0:
                bar.message(
                    f"      {label}: 多线程断点续传（{workers} 线程，从 {human_bytes(done_bytes)} 接着下）"
                )
            else:
                bar.message(
                    f"      {label}: 多线程分片下载（{workers} 线程，{len(segments)} 片 · {url.split('/')[2]}）"
                )
            bar.update(done_bytes, total)

        if pending:
            work_q: queue.Queue[int] = queue.Queue()
            for idx in pending:
                work_q.put(idx)

            lock = threading.Lock()
            cancel = threading.Event()
            # worker_id -> [response, last_rx_monotonic, aborted_flag]
            active: dict[int, list[object]] = {}
            last_save = [time.monotonic()]
            last_global_rx = [time.monotonic()]
            warned_global = [False]

            def _maybe_save(force: bool = False) -> None:
                now = time.monotonic()
                if force or now - last_save[0] >= 1.0:
                    last_save[0] = now
                    try:
                        _save_segments(meta, url=url, total=total, segments=segments)
                    except OSError:
                        pass

            def _watchdog() -> None:
                poll = min(1.0, max(0.05, STALL_SECONDS / 4))
                while not cancel.wait(poll):
                    now = time.monotonic()
                    to_abort: list[object] = []
                    with lock:
                        global_idle = now - last_global_rx[0]
                        if global_idle >= STALL_SECONDS and not warned_global[0]:
                            warned_global[0] = True
                            if bar is not None:
                                bar.message(
                                    f"      …已经 {int(global_idle)} 秒没收到数据了（网络卡住？），"
                                    f"正在自动断开慢连接并接着下…"
                                )
                        for state in active.values():
                            resp, rx_at, aborted = state
                            if (resp is not None and not aborted
                                    and now - float(rx_at) >= HARD_STALL_SECONDS):
                                state[2] = True
                                to_abort.append(resp)
                    for resp in to_abort:
                        _abort_response(resp)

            watchdog_thread = threading.Thread(target=_watchdog, daemon=True)
            watchdog_thread.start()

            def _download_segment(worker_id: int, seg_idx: int) -> None:
                nonlocal done_bytes
                no_progress = 0
                seg_resumes = 0
                while not cancel.is_set():
                    start, end, cursor = segments[seg_idx]
                    if cursor > end:
                        return
                    before = cursor
                    state: list[object] = [None, time.monotonic(), False]
                    with lock:
                        active[worker_id] = state

                    headers = {
                        "User-Agent": USER_AGENT,
                        "Range": f"bytes={cursor}-{end}",
                    }
                    request = urllib.request.Request(url, headers=headers)
                    try:
                        with urllib.request.urlopen(request, timeout=DEFAULT_TIMEOUT) as response:
                            with lock:
                                state[0] = response
                                state[1] = time.monotonic()
                            if response.status != 206:
                                raise _RangeUnsupportedError(f"期望 206，收到 {response.status}")
                            content_range = response.headers.get("Content-Range") or ""
                            if not content_range.startswith(f"bytes {cursor}-"):
                                raise _RangeUnsupportedError(f"异常 Content-Range: {content_range}")

                            read_fn = getattr(response, "read1", None) or response.read
                            speed_window: collections.deque[tuple[float, int]] = collections.deque()
                            low_speed_since: float | None = None

                            with open(part, "r+b") as handle:
                                handle.seek(cursor)
                                try:
                                    while not cancel.is_set() and cursor <= end:
                                        want = min(READ_CHUNK, end - cursor + 1)
                                        block = read_fn(want)
                                        if not block:
                                            if state[2]:
                                                raise _StallError(
                                                    f"分片 {seg_idx + 1} 超过 {int(HARD_STALL_SECONDS)} 秒无数据"
                                                )
                                            if cursor <= end:
                                                raise http.client.IncompleteRead(b"", end - cursor + 1)
                                            break
                                        handle.write(block)
                                        got = len(block)
                                        cursor += got
                                        now = time.monotonic()
                                        with lock:
                                            segments[seg_idx][2] = cursor
                                            done_bytes += got
                                            state[1] = now
                                            last_global_rx[0] = now
                                            warned_global[0] = False
                                            if bar is not None:
                                                bar.update(done_bytes, total)
                                            _maybe_save()

                                        if (LOW_SPEED_LIMIT > 0 and LOW_SPEED_SECONDS > 0
                                                and cursor <= end):
                                            speed_window.append((now, cursor))
                                            while (len(speed_window) > 2
                                                   and now - speed_window[0][0] > 10.0):
                                                speed_window.popleft()
                                            span = now - speed_window[0][0]
                                            if span >= 5.0:
                                                recent = (cursor - speed_window[0][1]) / span
                                                if recent < LOW_SPEED_LIMIT:
                                                    if low_speed_since is None:
                                                        low_speed_since = (
                                                            speed_window[0][0]
                                                            if span >= LOW_SPEED_SECONDS
                                                            else now
                                                        )
                                                    if now - low_speed_since >= LOW_SPEED_SECONDS:
                                                        raise _StallError(
                                                            f"分片 {seg_idx + 1} 掉速至 {human_bytes(recent)}/s"
                                                        )
                                                else:
                                                    low_speed_since = None
                                except (OSError, ValueError) as exc:
                                    if state[2]:
                                        raise _StallError(
                                            f"分片 {seg_idx + 1} 超过 {int(HARD_STALL_SECONDS)} 秒无数据"
                                        ) from exc
                                    raise
                        with lock:
                            _maybe_save(force=True)
                        return
                    except _RangeUnsupportedError:
                        cancel.set()
                        raise
                    except (urllib.error.URLError, http.client.HTTPException,
                            socket.timeout, ConnectionError, OSError) as exc:
                        if cancel.is_set():
                            return
                        with lock:
                            _maybe_save(force=True)
                        seg_resumes += 1
                        if cursor > before:
                            no_progress = 0
                        else:
                            no_progress += 1
                        if no_progress >= max_retries or seg_resumes > MAX_RESUMES:
                            cancel.set()
                            raise
                        time.sleep(min(4.0, 0.5 + no_progress * 1.0))
                    finally:
                        with lock:
                            active.pop(worker_id, None)

            def _worker(worker_id: int) -> None:
                while not cancel.is_set():
                    try:
                        seg_idx = work_q.get_nowait()
                    except queue.Empty:
                        return
                    _download_segment(worker_id, seg_idx)

            try:
                with concurrent.futures.ThreadPoolExecutor(
                    max_workers=min(workers, len(pending))
                ) as pool:
                    futures = [pool.submit(_worker, wid) for wid in range(min(workers, len(pending)))]
                    for fut in concurrent.futures.as_completed(futures):
                        fut.result()
            except KeyboardInterrupt:
                cancel.set()
                with lock:
                    resps = [s[0] for s in active.values() if s[0] is not None]
                    _maybe_save(force=True)
                for resp in resps:
                    _abort_response(resp)
                raise
            except Exception:
                cancel.set()
                with lock:
                    resps = [s[0] for s in active.values() if s[0] is not None]
                    _maybe_save(force=True)
                for resp in resps:
                    _abort_response(resp)
                raise
            finally:
                cancel.set()
                watchdog_thread.join(timeout=2.0)

        ok, why = _verify(part, sha256, total, progress=progress, label=label, on_progress=bar)
        if ok:
            os.replace(part, target)
            meta.unlink(missing_ok=True)
            if bar is not None:
                bar.finish(f"{label} 完成（{human_bytes(target.stat().st_size)}）")
            return target

        verify_failures += 1
        if progress:
            print(f"    {label}: 校验不过（{why}），整份重下")
        part.unlink(missing_ok=True)
        meta.unlink(missing_ok=True)
        if verify_failures >= max_retries:
            raise RuntimeError(f"{label}: 试了 {max_retries} 次都没下成功")


def download(url: str, target: str | Path, *, sha256: str | None = None,
             size: int | None = None, label: str | None = None,
             extra: str = "", retries: int | None = None, progress: bool = True) -> Path:
    """把 `url` 下到 `target`（可续传），返回路径；已存在且校验通过就直接用。"""
    target = Path(target)
    label = label or target.name
    max_retries = RETRIES if retries is None else retries
    target.parent.mkdir(parents=True, exist_ok=True)

    if target.is_file():
        ok, why = _verify(target, sha256, size, progress=progress, label=label)
        if ok:
            if progress:
                print(f"    {label}: 已存在（{human_bytes(target.stat().st_size)}），跳过")
            return target
        if progress:
            print(f"    {label}: 已有文件不对（{why}），重新下")

    part = target.with_name(target.name + ".part")
    meta = part.with_name(part.name + ".json")

    # 大文件且服务器支持 HTTP Range 时，走 IDM 式多线程分片并发下载；
    # 若本地已有旧版单连接 `.part`（无 `.part.json`），则保留旧进度走单连接续完。
    has_legacy_part = part.is_file() and not meta.is_file() and part.stat().st_size > 0
    if MULTI_WORKERS > 1 and not has_legacy_part and (
        meta.is_file() or (size is not None and size >= MULTI_MIN_BYTES)
    ):
        seg_total: int | None = size
        can_multi = False
        if meta.is_file():
            try:
                meta_size = int(json.loads(meta.read_text(encoding="utf-8")).get("size") or 0)
                if meta_size > 0 and (size is None or meta_size == size):
                    seg_total = meta_size
                    can_multi = True
            except (OSError, ValueError, TypeError):
                meta.unlink(missing_ok=True)
        if not can_multi and seg_total is not None and seg_total >= MULTI_MIN_BYTES:
            can_multi, probed_total = _probe_range(url, expected_size=seg_total)
            if can_multi and probed_total is not None:
                seg_total = probed_total
        if can_multi and seg_total is not None:
            try:
                return _download_segmented(
                    url, part, meta, target,
                    total=seg_total, sha256=sha256, label=label,
                    extra=extra, max_retries=max_retries, progress=progress,
                )
            except _RangeUnsupportedError:
                # 极少数节点探测通过但分片请求拒绝 206：清理分片元数据并无缝回退单连接
                part.unlink(missing_ok=True)
                meta.unlink(missing_ok=True)

    no_progress_failures = 0
    resumes = 0
    while True:
        before = part.stat().st_size if part.is_file() else 0
        # 已下满整份（例如上次在 rename 前中断），直接校验，避免发 Range 触发 HTTP 416
        if not meta.is_file() and size and before == size:
            ok, why = _verify(part, sha256, size, progress=progress, label=label)
            if ok:
                os.replace(part, target)
                if progress:
                    print(f"    {label} 完成（{human_bytes(target.stat().st_size)}）")
                return target
            no_progress_failures += 1
            if progress:
                print(f"    {label}: 已有缓存校验不过（{why}），整份重下")
            part.unlink(missing_ok=True)
            if no_progress_failures >= max_retries:
                raise RuntimeError(f"{label}: 试了 {max_retries} 次都没下成功")
            before = 0
        elif size and before > size:
            part.unlink(missing_ok=True)
            before = 0

        bar = Progress(label, extra=extra) if progress else None
        active_response: list[object] = []

        def _abort_active() -> None:
            for resp in list(active_response):
                _abort_response(resp)

        watcher = _StallWatcher(
            bar,
            timeout=STALL_SECONDS,
            abort_timeout=HARD_STALL_SECONDS,
            on_abort=_abort_active,
        )
        watcher.start()
        try:
            _download_once(url, part, target, size=size, bar=bar,
                           watcher=watcher, response_holder=active_response)
        except (urllib.error.URLError, http.client.HTTPException,
                socket.timeout, ConnectionError, OSError) as exc:
            watcher.stop()
            if isinstance(exc, urllib.error.HTTPError) and exc.code == 416:
                part.unlink(missing_ok=True)
            after = part.stat().st_size if part.is_file() else 0
            made_progress = after > before
            resumes += 1
            if made_progress:
                no_progress_failures = 0
            else:
                no_progress_failures += 1
            if no_progress_failures >= max_retries or resumes > MAX_RESUMES:
                raise
            if progress:
                reason = str(exc) if isinstance(exc, _StallError) else type(exc).__name__
                print(f"\n    {label}: 断了/掉速（{reason}），自动重连续传"
                      f"（第 {resumes} 次，已下 {human_bytes(after)}）")
            time.sleep(min(6, 1 + no_progress_failures * 2))
            continue
        finally:
            watcher.stop()

        ok, why = _verify(part, sha256, size, progress=progress, label=label,
                          on_progress=bar)
        if ok:
            os.replace(part, target)
            if bar is not None:
                bar.finish(f"{label} 完成（{human_bytes(target.stat().st_size)}）")
            return target

        no_progress_failures += 1
        if progress:
            print(f"    {label}: 校验不过（{why}），整份重下")
        part.unlink(missing_ok=True)
        if no_progress_failures >= max_retries:
            raise RuntimeError(f"{label}: 试了 {max_retries} 次都没下成功")


def _download_once(url: str, part: Path, target: Path, *, size: int | None,
                   bar: Progress | None, watcher: _StallWatcher | None,
                   response_holder: list[object] | None = None) -> None:
    offset = part.stat().st_size if part.is_file() else 0
    headers = {"User-Agent": USER_AGENT}
    if offset:
        headers["Range"] = f"bytes={offset}-"
    if bar is not None and offset:
        bar.message(f"      {bar.label}: 从 {human_bytes(offset)} 接着下")
    elif bar is not None:
        bar.message(f"      {bar.label}: 连接中…（{url.split('/')[2]}）")

    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=DEFAULT_TIMEOUT) as response:
        if response_holder is not None:
            response_holder.append(response)
        if watcher is not None:
            watcher.touch()
        if response.status != 206:                  # 服务器没认 Range -> 从头下
            offset = 0
        if offset:
            content_range = response.headers.get("Content-Range") or ""
            if not content_range.startswith(f"bytes {offset}-"):
                offset = 0                          # 从别的位置续的，不可靠，重来
        total = size
        if not total:
            length = response.headers.get("Content-Length")
            total = (int(length) + offset) if length else None
        mode = "ab" if offset else "wb"
        done = offset
        read_fn = getattr(response, "read1", None) or response.read
        speed_window: collections.deque[tuple[float, int]] = collections.deque()
        low_speed_since: float | None = None
        with open(part, mode) as handle:
            if bar is not None:
                bar.update(done, total)
            try:
                while True:
                    block = read_fn(READ_CHUNK)
                    if not block:
                        if watcher is not None and watcher.aborted:
                            raise _StallError(f"超过 {int(HARD_STALL_SECONDS)} 秒未收到数据")
                        break
                    handle.write(block)
                    done += len(block)
                    now = time.monotonic()
                    if watcher is not None:
                        watcher.touch()
                    if bar is not None:
                        bar.update(done, total)

                    # 尾段掉速保护：单连接长传在 99% 被 CDN 限速到几 KB/s 时，主动断开换新连接续传
                    if LOW_SPEED_LIMIT > 0 and LOW_SPEED_SECONDS > 0 and (not total or done < total):
                        speed_window.append((now, done))
                        while len(speed_window) > 2 and now - speed_window[0][0] > 10.0:
                            speed_window.popleft()
                        span = now - speed_window[0][0]
                        if span >= 5.0:
                            recent_speed = (done - speed_window[0][1]) / span
                            if recent_speed < LOW_SPEED_LIMIT:
                                if low_speed_since is None:
                                    low_speed_since = speed_window[0][0] if span >= LOW_SPEED_SECONDS else now
                                if now - low_speed_since >= LOW_SPEED_SECONDS:
                                    raise _StallError(
                                        f"速度持续低于 {human_bytes(LOW_SPEED_LIMIT)}/s"
                                        f"（当前 {human_bytes(recent_speed)}/s）"
                                    )
                            else:
                                low_speed_since = None
            except (OSError, ValueError) as exc:
                if watcher is not None and watcher.aborted:
                    raise _StallError(f"超过 {int(HARD_STALL_SECONDS)} 秒未收到数据") from exc
                raise


def _verify(path: Path, sha256: str | None, size: int | None, *,
            progress: bool = True, label: str = "", on_progress: Progress | None = None
            ) -> tuple[bool, str]:
    if not path.is_file():
        return False, "文件不存在"
    actual = path.stat().st_size
    if size and actual != size:
        return False, f"大小 {human_bytes(actual)} != {human_bytes(size)}"
    if sha256:
        bar = on_progress
        if bar is not None:
            bar.message(f"      {label or path.name}: 下完，正在校验 sha256…"
                        f"（几百 MB 要几秒，没动静是正常的）")
            digest = sha256_of(path, progress=bar)
        else:
            bar = Progress(f"{label or path.name} 校验 sha256") if progress else None
            digest = sha256_of(path, progress=bar)
            if bar is not None:
                bar.finish()
        if digest.lower() != sha256.lower():
            return False, f"sha256 {digest[:12]}… != {sha256[:12]}…"
    return True, "ok"


def free_space(path: Path) -> int:
    """可用磁盘空间（字节）；路径不存在就往上看。"""
    probe = path
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    return shutil.disk_usage(probe).free


@dataclass
class Plan:
    """一次下载计划：给内测者先看一眼要下多少。"""

    items: list[tuple[str, str, int]]        # (label, url, bytes)

    @property
    def total_bytes(self) -> int:
        return sum(item[2] for item in self.items)
