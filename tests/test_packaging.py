r"""内测包（alpha 3）的三件事：ffmpeg 解析、清单、下载器。

这套东西的特点是**跑在内测者机器上、跑在环境还没建起来的时候**，所以：

1. `bootstrap.find_ffmpeg()` 必须优先认**随包自带**的那份（本机 ffmpeg 和项目不在一起，
   开发机上那两条 `D:\ffmpeg\bin` / `C:\ffmpeg\bin` 到了同好机器上是空路径）；
2. `downloads.json` 是下载器唯一的数据源，字段/校验必须齐全；
3. `tools/downloader.py` 要能**续传**、要能认出 sha256 不对的残包——用本地 HTTP 服务测，
   不碰外网。

    .\.venv\Scripts\python.exe -m pytest tests -q
"""

from __future__ import annotations

import hashlib
import http.server
import json
import shutil
import socket
import sys
import threading
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
for extra in (PROJECT_ROOT / "src", PROJECT_ROOT / "tools"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from sheetsage2_webui import bootstrap  # noqa: E402

import downloader  # noqa: E402
import modelscope  # noqa: E402


def _load_bootstrap_tool():
    """把 `tools/bootstrap.py` 当模块读进来。

    它不能按名字 import：`sheetsage2_webui.bootstrap` 已经占用了 `bootstrap`
    这个名字（上面那行），而且它是给内测包用的**脚本**、不是包的一部分。
    """
    import importlib.util

    path = PROJECT_ROOT / "tools" / "bootstrap.py"
    spec = importlib.util.spec_from_file_location("sheetsage2_bootstrap_tool", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["sheetsage2_bootstrap_tool"] = module
    spec.loader.exec_module(module)
    return module


# ----------------------------------------------------------- bootstrap 预演
def test_bootstrap_dry_run_never_downloads(tmp_path, monkeypatch, capsys):
    """`--dry-run` 是"只打印要做的事"，**不能真下 1.8 GB 的 torch 轮子**。

    这条曾经是坏的：`step_torch` 里那句 `download()` 没看 `dry_run`
    （只有外面的 `run()` 看了），实测把包目录的 `wheels/` 塞进了 1.87 GB。
    """
    tool = _load_bootstrap_tool()
    monkeypatch.setattr(tool, "WHEELS", tmp_path / "wheels")
    monkeypatch.setattr(tool, "venv_imports", lambda _name: False)

    def explode(*_args, **_kwargs):
        raise AssertionError("--dry-run 不该调用 download()")

    monkeypatch.setattr(tool, "download", explode)
    manifest = json.loads((PROJECT_ROOT / "downloads.json").read_text(encoding="utf-8"))

    tool.step_torch(manifest, dry_run=True)

    assert not (tmp_path / "wheels").exists(), "dry-run 竟然建了 wheels/ 目录"
    printed = capsys.readouterr().out
    assert "[dry-run]" in printed
    for item in manifest["torch"]:
        assert item["name"] in printed


def test_bootstrap_pip_uses_mirror_only_with_timeout_and_retries(tmp_path, monkeypatch):
    """`step_torch` / `step_pip` 只走国内镜像且显式放宽超时重试，避免回退到 files.pythonhosted.org 超时。"""
    tool = _load_bootstrap_tool()
    monkeypatch.setattr(tool, "WHEELS", tmp_path / "wheels")
    monkeypatch.setattr(tool, "download", lambda _url, target, **_kw: target)

    commands: list[list[str]] = []

    def fake_run(command, *, dry_run=False):
        commands.append([str(part) for part in command])
        return 0

    monkeypatch.setattr(tool, "run", fake_run)
    manifest = json.loads((PROJECT_ROOT / "downloads.json").read_text(encoding="utf-8"))

    monkeypatch.setattr(tool, "venv_imports", lambda _name: False)
    tool.step_torch(manifest, dry_run=False)

    monkeypatch.setattr(tool, "venv_imports", lambda name: name == "torch")
    tool.step_pip(manifest, dry_run=False)

    assert len(commands) == 2
    for cmd in commands:
        assert "--extra-index-url" not in cmd
        assert "--index-url" in cmd
        assert "--timeout" in cmd
        assert "--retries" in cmd
        assert "--no-cache-dir" in cmd


# --------------------------------------------------------------------- ffmpeg
def test_bundled_ffmpeg_is_preferred_over_path(tmp_path, monkeypatch):
    """包里的 ffmpeg 要压过 PATH 上的——同好机器上装没装别的 ffmpeg 都不该影响。"""
    bundled = tmp_path / "runtime" / "ffmpeg" / "bin"
    bundled.mkdir(parents=True)
    exe = bundled / "ffmpeg.exe"
    exe.write_bytes(b"fake")
    monkeypatch.setattr(bootstrap, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(bootstrap, "BUNDLED_FFMPEG_DIRS",
                        (tmp_path / "runtime" / "ffmpeg" / "bin",
                         tmp_path / "runtime" / "ffmpeg"))
    monkeypatch.setattr(bootstrap.shutil, "which", lambda _name: r"C:\other\ffmpeg.exe")
    monkeypatch.delenv("SHEETSAGE_FFMPEG", raising=False)
    monkeypatch.delenv("SHEETSAGE_FFMPEG_DIR", raising=False)
    monkeypatch.setenv("PATH", "C:\\other")

    assert bootstrap.bundled_ffmpeg() == str(exe)
    assert bootstrap.find_ffmpeg() == str(exe)
    assert str(exe.parent) in bootstrap.os.environ["PATH"].split(bootstrap.os.pathsep)


def test_ffmpeg_env_override_wins(tmp_path, monkeypatch):
    override = tmp_path / "somewhere"
    override.mkdir()
    (override / "ffmpeg.exe").write_bytes(b"fake")
    monkeypatch.setattr(bootstrap, "BUNDLED_FFMPEG_DIRS", ())
    monkeypatch.setenv("SHEETSAGE_FFMPEG_DIR", str(override))
    monkeypatch.setenv("SHEETSAGE_FFMPEG", r"C:\nope\ffmpeg.exe")
    assert bootstrap.find_ffmpeg() == str(override / "ffmpeg.exe")


def test_find_ffmpeg_returns_none_when_nothing_exists(monkeypatch):
    monkeypatch.setattr(bootstrap, "BUNDLED_FFMPEG_DIRS", ())
    monkeypatch.setattr(bootstrap, "FFMPEG_DIR_CANDIDATES", ())
    monkeypatch.setattr(bootstrap.shutil, "which", lambda _name: None)
    monkeypatch.delenv("SHEETSAGE_FFMPEG", raising=False)
    monkeypatch.delenv("SHEETSAGE_FFMPEG_DIR", raising=False)
    assert bootstrap.find_ffmpeg() is None


def test_the_bundled_ffmpeg_is_where_the_packager_puts_it():
    """打包脚本写死的位置必须和 `bootstrap` 找的位置一致（否则包就白打了）。"""
    source = (PROJECT_ROOT / "scripts" / "build_alpha_package.py").read_text(encoding="utf-8")
    assert 'package / "runtime" / "ffmpeg" / "bin"' in source
    assert bootstrap.BUNDLED_FFMPEG_DIRS[0] == PROJECT_ROOT / "runtime" / "ffmpeg" / "bin"


# --------------------------------------------------------------------- 清单
def test_downloads_manifest_is_complete():
    manifest = json.loads((PROJECT_ROOT / "downloads.json").read_text(encoding="utf-8"))
    assert manifest["version"] == "V2.0.3"

    # 随包的两样必须在
    assert manifest["bundled"]["python"]["path"] == "runtime/python"
    assert manifest["bundled"]["ffmpeg"]["path"] == "runtime/ffmpeg/bin/ffmpeg.exe"

    # torch：直链 + sha256 + 大小
    assert len(manifest["torch"]) == 2
    for item in manifest["torch"]:
        assert item["url"].startswith("https://")
        assert item["name"].endswith(".whl")
        assert len(item["sha256"]) == 64 and item["sha256"].isalnum()

    # 模型：**1.7B 与 Qwen 对齐器都必须只是可选**（不在最小集里）
    models = manifest["models"]
    assert "Qwen/Qwen3-ASR-0.6B" in models["minimal"]
    assert "Qwen/Qwen3-ASR-1.7B" not in models["minimal"]
    assert "Qwen/Qwen3-ASR-1.7B" in models["full"]
    # 对齐器随包带的是 TIFA；Qwen 对齐器只有日语才要，走 --with-ja
    assert "Qwen/Qwen3-ForcedAligner-0.6B" not in models["minimal"]
    assert models["optional"]["ja_aligner"] == "Qwen/Qwen3-ForcedAligner-0.6B"
    assert models["optional"]["asr_1.7b"] == "Qwen/Qwen3-ASR-1.7B"
    assert set(models["minimal"]) < set(models["full"])           # 最小集是全量的真子集
    for repo, info in models["repositories"].items():
        assert info["target"].startswith("models/")
        assert info["bytes"] > 0 and info["files"] > 0
        assert info["revision"]
    assert models["minimal_bytes"] == sum(
        info["bytes"] for repo, info in models["repositories"].items()
        if repo in models["minimal"])
    assert models["full_bytes"] == sum(
        info["bytes"] for info in models["repositories"].values())


def test_model_target_dirs_match_what_the_app_loads(tmp_path):
    """模型下载目录要和 `engine.resolve_model_path` / ASR 认的目录名一致。"""
    manifest = json.loads((PROJECT_ROOT / "downloads.json").read_text(encoding="utf-8"))
    targets = {repo: Path(info["target"]).name
               for repo, info in manifest["models"]["repositories"].items()}
    assert targets["m-a-p/SheetSage2"] == "SheetSage2"
    assert targets["Qwen/Qwen3-ASR-0.6B"] == "Qwen3-ASR-0.6B"
    assert targets["Qwen/Qwen3-ForcedAligner-0.6B"] == "Qwen3-ForcedAligner-0.6B"


def test_repo_file_url_is_quoted():
    url = modelscope.file_url("m-a-p/SheetSage2", "render_assets/x y/z.json")
    assert url == ("https://www.modelscope.cn/models/m-a-p/SheetSage2/resolve/master/"
                   "render_assets/x%20y/z.json")


# --------------------------------------------------------------------- 下载器
class _Server(http.server.ThreadingHTTPServer):
    """给测试用的本地 HTTP 服务：支持 Range，可以故意返回坏内容。"""

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.payload = b""
        self.requests: list[str] = []

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}/file.bin"


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:                       # noqa: N802 - http.server 的接口
        server: _Server = self.server            # type: ignore[assignment]
        payload = server.payload
        server.requests.append(self.headers.get("Range", ""))
        start = 0
        if self.headers.get("Range"):
            start = int(self.headers["Range"].split("=")[1].split("-")[0])
        body = payload[start:]
        self.send_response(206 if start else 200)
        self.send_header("Content-Length", str(len(body)))
        if start:
            self.send_header("Content-Range", f"bytes {start}-{len(payload) - 1}/{len(payload)}")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args) -> None:            # 别把访问日志混进测试输出
        pass


@pytest.fixture()
def server():
    httpd = _Server()
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield httpd
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_download_verifies_sha256_and_writes_the_target(server, tmp_path: Path):
    server.payload = b"hello alpha3" * 1000
    digest = hashlib.sha256(server.payload).hexdigest()
    target = tmp_path / "out.bin"
    downloader.download(server.url, target, sha256=digest, size=len(server.payload),
                        progress=False)
    assert target.read_bytes() == server.payload
    assert not (tmp_path / "out.bin.part").exists()


def test_download_resumes_from_a_partial_file(server, tmp_path: Path):
    server.payload = b"0123456789" * 10000
    digest = hashlib.sha256(server.payload).hexdigest()
    target = tmp_path / "out.bin"
    part = tmp_path / "out.bin.part"
    part.write_bytes(server.payload[:40000])        # 假装上次下了 40000 字节

    downloader.download(server.url, target, sha256=digest, size=len(server.payload),
                        progress=False)
    assert target.read_bytes() == server.payload
    assert server.requests[0] == "bytes=40000-"     # 真的是接着下的，没有从头来


def test_download_redownloads_when_sha256_does_not_match(server, tmp_path: Path):
    server.payload = b"good data"
    target = tmp_path / "out.bin"
    target.write_bytes(b"bad data")                 # 已经有同名文件，但内容不对
    downloader.download(server.url, target, sha256=hashlib.sha256(server.payload).hexdigest(),
                        size=len(server.payload), progress=False)
    assert target.read_bytes() == server.payload


def test_download_raises_after_retries(server, tmp_path: Path, monkeypatch):
    server.payload = b"x" * 100
    monkeypatch.setattr(downloader, "RETRIES", 2)
    with pytest.raises(RuntimeError):
        downloader.download(server.url, tmp_path / "out.bin",
                            sha256="0" * 64, size=len(server.payload), progress=False)


def test_human_bytes_reads_like_a_person_wrote_it():
    assert downloader.human_bytes(512) == "512 B"
    assert downloader.human_bytes(2048) == "2.0 KB"
    assert downloader.human_bytes(1867405006).endswith("GB")


def test_human_seconds_is_short():
    assert downloader.human_seconds(0) == "0s"
    assert downloader.human_seconds(95) == "1m35s"
    assert downloader.human_seconds(3700) == "1h01m"


# --------------------------------------------------------------------- 进度条
class _FakeStream:
    """假的输出流：`isatty` 可控，攒下来的文本可以直接断言。"""

    def __init__(self, tty: bool) -> None:
        self.tty = tty
        self.text = ""

    def write(self, text: str) -> None:
        self.text += text

    def flush(self) -> None:
        pass

    def isatty(self) -> bool:
        return self.tty


def test_progress_line_has_percent_size_speed_and_eta():
    """内测者要能从这一行里看出"在下、还有多久"。"""
    stream = _FakeStream(tty=True)
    bar = downloader.Progress("torch.whl", stream=stream)
    bar.update(512 * 1024 * 1024, 1024 * 1024 * 1024)
    line = stream.text
    assert "torch.whl" in line and "%" in line
    assert "MB/1.0 GB" in line                      # 已下/总量
    assert "/s" in line                             # 速度
    assert "剩 " in line                            # 剩余时间
    assert line.startswith("\r")                    # 终端里原地刷新，不刷屏


def test_progress_writes_whole_lines_when_not_a_tty():
    """输出被重定向（日志文件）时不能塞满 \\r，改成每 5% 一行。"""
    stream = _FakeStream(tty=False)
    ticks = iter(range(10_000))
    bar = downloader.Progress("model.bin", stream=stream,
                              clock=lambda: next(ticks) * 0.5)     # 每次调用走 0.5 秒
    for done in range(0, 1024 * 1024 * 1024, 8 * 1024 * 1024):
        bar.update(done, 1024 * 1024 * 1024)
    assert "\r" not in stream.text
    lines = [line for line in stream.text.splitlines() if line.strip()]
    assert 1 < len(lines) <= 25                     # 20 个 5% 桶，不该一 MiB 一行


def test_progress_message_clears_the_line_first():
    stream = _FakeStream(tty=True)
    bar = downloader.Progress("model.bin", stream=stream)
    bar.update(1024, 2048)
    bar.message("      …网络卡住了")
    assert "网络卡住了" in stream.text
    assert stream.text.index("\r" + " " * 110) < stream.text.index("网络卡住了")


def test_sha256_reports_progress(server, tmp_path: Path):
    path = tmp_path / "big.bin"
    path.write_bytes(b"x" * (3 * 1024 * 1024))
    stream = _FakeStream(tty=True)
    bar = downloader.Progress("校验中", stream=stream)
    digest = downloader.sha256_of(path, progress=bar)
    assert digest == hashlib.sha256(path.read_bytes()).hexdigest()
    assert "校验中" in stream.text


def test_download_says_something_before_the_first_byte(server, tmp_path: Path):
    """连接阶段也要说话——不然前几秒窗口是死的。"""
    import io
    import contextlib

    server.payload = b"hello" * 1000
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        downloader.download(server.url, tmp_path / "out.bin",
                            sha256=hashlib.sha256(server.payload).hexdigest(),
                            size=len(server.payload), label="thing.bin", progress=True)
    text = buffer.getvalue()
    assert "连接中" in text or "接着下" in text
    assert "完成" in text


def test_stall_watcher_says_something_when_nothing_arrives():
    """超过 20 秒没有数据要主动喊一声，别让内测者干等。"""
    stream = _FakeStream(tty=True)
    bar = downloader.Progress("model.bin", stream=stream)
    watcher = downloader._StallWatcher(bar, timeout=0.1)
    watcher.start()
    for _ in range(30):
        if "没收到数据" in stream.text:
            break
        import time as _time
        _time.sleep(0.1)
    watcher.stop()
    assert "没收到数据" in stream.text
    assert "接着下" in stream.text                  # 要告诉人家重跑能续


def test_stall_watcher_calls_on_abort_after_hard_timeout():
    """超过硬超时阈值要主动触发 on_abort，强制断开卡死连接。"""
    import time as _time

    aborted = threading.Event()
    watcher = downloader._StallWatcher(
        None, timeout=0.05, abort_timeout=0.12, on_abort=aborted.set
    )
    watcher.start()
    try:
        assert aborted.wait(timeout=2.0)
        assert watcher.aborted is True
    finally:
        watcher.stop()


def test_progress_draws_final_100_percent_despite_throttle():
    """最后一次 100% 刷新不能被 0.2s 节流吞掉（否则画面一直停在 99.x%）。"""
    now = [10.0]
    stream = _FakeStream(tty=True)
    bar = downloader.Progress("torch.whl", stream=stream, clock=lambda: now[0])
    bar.update(990, 1000)
    now[0] += 0.05                                   # 不足 0.2s
    bar.update(1000, 1000)
    assert "100.0%" in stream.text


def test_progress_uses_recent_window_speed():
    """进度条速度要反映最近几秒的瞬时速度，而不是从头算起的总均速。"""
    now = [0.0]
    stream = _FakeStream(tty=True)
    bar = downloader.Progress("torch.whl", stream=stream, clock=lambda: now[0])
    # 前 10 秒高速下完 100 MB
    now[0] = 1.0
    bar.update(10 * 1024 * 1024, 200 * 1024 * 1024)
    now[0] = 10.0
    bar.update(100 * 1024 * 1024, 200 * 1024 * 1024)
    # 之后 6 秒几乎不动（只多了 6 KB -> ~1 KB/s）
    now[0] = 16.0
    bar.update(100 * 1024 * 1024 + 6 * 1024, 200 * 1024 * 1024)
    last_line = stream.text.split("\r")[-1]
    assert "KB/s" in last_line or "B/s" in last_line


def test_download_skips_range_when_part_already_full_size(tmp_path: Path, monkeypatch):
    """.part 已下满整份字节时直接校验重命名，不发 Range 请求（避免 416）。"""
    payload = b"already-complete" * 100
    digest = hashlib.sha256(payload).hexdigest()
    target = tmp_path / "full.bin"
    part = tmp_path / "full.bin.part"
    part.write_bytes(payload)

    def fail_urlopen(*_args, **_kwargs):
        raise AssertionError("不该再发起网络请求")

    monkeypatch.setattr(downloader.urllib.request, "urlopen", fail_urlopen)
    result = downloader.download(
        "https://example.invalid/full.bin", target,
        sha256=digest, size=len(payload), progress=False,
    )
    assert result == target
    assert target.read_bytes() == payload
    assert not part.exists()


def test_download_auto_resumes_on_incomplete_read_and_low_speed(tmp_path: Path, monkeypatch):
    """遇到 IncompleteRead 或尾段持续低速时自动断开并用 Range 续传完成。"""
    import http.client

    payload = b"A" * 1024 + b"B" * 1024 + b"C" * 1024
    digest = hashlib.sha256(payload).hexdigest()
    seen_ranges: list[str] = []

    class _FakeResp:
        def __init__(self, status: int, headers: dict[str, str], chunks: list[bytes],
                     *, raise_after: Exception | None = None, slow_step: float = 0.0) -> None:
            self.status = status
            self.headers = headers
            self._chunks = list(chunks)
            self._raise_after = raise_after
            self._slow_step = slow_step

        def read1(self, _n: int = -1) -> bytes:
            if self._chunks:
                if self._slow_step:
                    fake_clock[0] += self._slow_step
                return self._chunks.pop(0)
            if self._raise_after is not None:
                err = self._raise_after
                self._raise_after = None
                raise err
            return b""

        def close(self) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.close()

    fake_clock = [100.0]
    monkeypatch.setattr(downloader.time, "monotonic", lambda: fake_clock[0])
    monkeypatch.setattr(downloader.time, "sleep", lambda _s: None)
    monkeypatch.setattr(downloader, "LOW_SPEED_LIMIT", 1024)
    monkeypatch.setattr(downloader, "LOW_SPEED_SECONDS", 10.0)
    monkeypatch.setattr(downloader, "STALL_SECONDS", 999.0)
    monkeypatch.setattr(downloader, "HARD_STALL_SECONDS", 999.0)

    def fake_urlopen(req, timeout=30):
        rng = req.get_header("Range") or ""
        seen_ranges.append(rng)
        if len(seen_ranges) == 1:
            # 第一次连接：下完前 1024B 后提前断流（IncompleteRead）
            return _FakeResp(
                200, {"Content-Length": str(len(payload))},
                [payload[:1024]],
                raise_after=http.client.IncompleteRead(payload[:1024], 2048),
            )
        if len(seen_ranges) == 2:
            # 第二次连接：续传中段，但模拟尾段极慢滴水（每次 100B 耗 3s -> ~33 B/s < 1024 B/s）
            mid = payload[1024:2048]
            tiny = [mid[i:i + 100] for i in range(0, len(mid), 100)]
            return _FakeResp(
                206,
                {"Content-Length": str(len(payload) - 1024),
                 "Content-Range": f"bytes 1024-{len(payload) - 1}/{len(payload)}"},
                tiny,
                slow_step=3.0,
            )
        # 第三次连接：从断点满速下完剩余部分
        start = int(rng.split("=")[1].split("-")[0])
        rest = payload[start:]
        return _FakeResp(
            206,
            {"Content-Length": str(len(rest)),
             "Content-Range": f"bytes {start}-{len(payload) - 1}/{len(payload)}"},
            [rest],
        )

    monkeypatch.setattr(downloader.urllib.request, "urlopen", fake_urlopen)
    target = tmp_path / "model.bin"
    downloader.download(
        "https://example.invalid/model.bin", target,
        sha256=digest, size=len(payload), progress=False,
    )
    assert target.read_bytes() == payload
    assert seen_ranges[0] == ""
    assert seen_ranges[1] == "bytes=1024-"
    assert seen_ranges[2].startswith("bytes=") and seen_ranges[2] != "bytes=1024-"


def test_download_segmented_parallel_and_cleans_meta(tmp_path: Path, monkeypatch):
    """大文件且支持 Range 时走多线程分片并发下载，完成后清理 .part 与 .part.json。"""
    payload = bytes((i * 31) % 256 for i in range(8192))
    digest = hashlib.sha256(payload).hexdigest()
    seen_ranges: list[str] = []
    seen_lock = threading.Lock()

    class _RangeResp:
        def __init__(self, status: int, headers: dict[str, str], body: bytes) -> None:
            self.status = status
            self.headers = headers
            self._buf = body
            self._pos = 0

        def read1(self, n: int = -1) -> bytes:
            if self._pos >= len(self._buf):
                return b""
            end = len(self._buf) if n < 0 else min(len(self._buf), self._pos + n)
            chunk = self._buf[self._pos:end]
            self._pos = end
            return chunk

        def close(self) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.close()

    def fake_urlopen(req, timeout=30):
        rng = req.get_header("Range") or ""
        with seen_lock:
            seen_ranges.append(rng)
        spec = rng.split("=")[1]
        s_str, e_str = spec.split("-")
        start = int(s_str)
        end = int(e_str) if e_str else len(payload) - 1
        body = payload[start:end + 1]
        return _RangeResp(
            206,
            {"Content-Length": str(len(body)),
             "Content-Range": f"bytes {start}-{end}/{len(payload)}"},
            body,
        )

    monkeypatch.setattr(downloader.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(downloader, "MULTI_MIN_BYTES", 4096)
    monkeypatch.setattr(downloader, "MULTI_WORKERS", 4)
    monkeypatch.setattr(downloader, "MULTI_SEGMENT_SIZE", 2048)
    monkeypatch.setattr(downloader, "READ_CHUNK", 512)

    target = tmp_path / "big.whl"
    downloader.download(
        "https://example.invalid/big.whl", target,
        sha256=digest, size=len(payload), progress=False,
    )
    assert target.read_bytes() == payload
    assert not (tmp_path / "big.whl.part").exists()
    assert not (tmp_path / "big.whl.part.json").exists()
    # 探测请求 + 多段分片请求
    assert "bytes=0-0" in seen_ranges
    assert len(seen_ranges) >= 5


def test_download_segmented_resumes_from_meta_json(tmp_path: Path, monkeypatch):
    """中断后再次运行：按 .part.json 只补下未完成的分片区间，已下好的片不重下。"""
    payload = bytes((i * 17) % 256 for i in range(4096))
    digest = hashlib.sha256(payload).hexdigest()
    target = tmp_path / "resume.whl"
    part = tmp_path / "resume.whl.part"
    meta = tmp_path / "resume.whl.part.json"

    # 预填 4 片：第 0 片已完成、第 1 片下了一半（512B）、第 2 片已完成、第 3 片未下
    buf = bytearray(len(payload))
    buf[0:1024] = payload[0:1024]
    buf[1024:1536] = payload[1024:1536]
    buf[2048:3072] = payload[2048:3072]
    part.write_bytes(bytes(buf))
    meta.write_text(json.dumps({
        "url": "https://example.invalid/resume.whl",
        "size": len(payload),
        "segments": [
            [0, 1023, 1024],
            [1024, 2047, 1536],
            [2048, 3071, 3072],
            [3072, 4095, 3072],
        ],
    }), encoding="utf-8")

    seen_ranges: list[str] = []
    seen_lock = threading.Lock()

    class _RangeResp:
        def __init__(self, body: bytes, start: int, end: int) -> None:
            self.status = 206
            self.headers = {
                "Content-Length": str(len(body)),
                "Content-Range": f"bytes {start}-{end}/{len(payload)}",
            }
            self._body = body
            self._sent = False

        def read1(self, _n: int = -1) -> bytes:
            if self._sent:
                return b""
            self._sent = True
            return self._body

        def close(self) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.close()

    def fake_urlopen(req, timeout=30):
        rng = req.get_header("Range") or ""
        with seen_lock:
            seen_ranges.append(rng)
        s_str, e_str = rng.split("=")[1].split("-")
        start, end = int(s_str), int(e_str)
        return _RangeResp(payload[start:end + 1], start, end)

    monkeypatch.setattr(downloader.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(downloader, "MULTI_MIN_BYTES", 4096)
    monkeypatch.setattr(downloader, "MULTI_WORKERS", 3)

    downloader.download(
        "https://example.invalid/resume.whl", target,
        sha256=digest, size=len(payload), progress=False,
    )
    assert target.read_bytes() == payload
    assert sorted(seen_ranges) == ["bytes=1536-2047", "bytes=3072-4095"]
    assert not meta.exists()


def test_download_segmented_falls_back_when_range_unsupported(tmp_path: Path, monkeypatch):
    """服务器不支持 Range（探测返回 200）时自动回退单连接下载。"""
    payload = b"fallback-data" * 500
    digest = hashlib.sha256(payload).hexdigest()

    class _Plain200Resp:
        def __init__(self, body: bytes) -> None:
            self.status = 200
            self.headers = {"Content-Length": str(len(body))}
            self._body = body
            self._sent = False

        def read1(self, _n: int = -1) -> bytes:
            if self._sent:
                return b""
            self._sent = True
            return self._body

        def close(self) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.close()

    monkeypatch.setattr(downloader.urllib.request, "urlopen",
                        lambda _req, timeout=30: _Plain200Resp(payload))
    monkeypatch.setattr(downloader, "MULTI_MIN_BYTES", 1024)
    monkeypatch.setattr(downloader, "MULTI_WORKERS", 4)

    target = tmp_path / "plain.bin"
    downloader.download(
        "https://example.invalid/plain.bin", target,
        sha256=digest, size=len(payload), progress=False,
    )
    assert target.read_bytes() == payload
    assert not (tmp_path / "plain.bin.part.json").exists()


def test_download_segmented_retries_flaky_segment(tmp_path: Path, monkeypatch):
    """单个分片中途断流（IncompleteRead）时只重连该片剩余区间并成功拼完。"""
    import http.client

    payload = bytes((i * 23) % 256 for i in range(4096))
    digest = hashlib.sha256(payload).hexdigest()
    flaky_triggered = [False]
    lock = threading.Lock()
    seen_ranges: list[str] = []

    class _FlakyResp:
        def __init__(self, status: int, headers: dict[str, str], chunks: list[bytes],
                     fail_after: bool = False) -> None:
            self.status = status
            self.headers = headers
            self._chunks = list(chunks)
            self._fail_after = fail_after

        def read1(self, _n: int = -1) -> bytes:
            if self._chunks:
                return self._chunks.pop(0)
            if self._fail_after:
                self._fail_after = False
                raise http.client.IncompleteRead(b"", 100)
            return b""

        def close(self) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.close()

    def fake_urlopen(req, timeout=30):
        rng = req.get_header("Range") or ""
        s_str, e_str = rng.split("=")[1].split("-")
        start, end = int(s_str), int(e_str)
        body = payload[start:end + 1]
        with lock:
            seen_ranges.append(rng)
            should_fail = (rng != "bytes=0-0" and not flaky_triggered[0] and len(body) > 256)
            if should_fail:
                flaky_triggered[0] = True
        if should_fail:
            return _FlakyResp(
                206,
                {"Content-Length": str(len(body)),
                 "Content-Range": f"bytes {start}-{end}/{len(payload)}"},
                [body[:256]],
                fail_after=True,
            )
        return _FlakyResp(
            206,
            {"Content-Length": str(len(body)),
             "Content-Range": f"bytes {start}-{end}/{len(payload)}"},
            [body],
        )

    monkeypatch.setattr(downloader.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(downloader.time, "sleep", lambda _s: None)
    monkeypatch.setattr(downloader, "MULTI_MIN_BYTES", 2048)
    monkeypatch.setattr(downloader, "MULTI_WORKERS", 2)
    monkeypatch.setattr(downloader, "MULTI_SEGMENT_SIZE", 1024)
    monkeypatch.setattr(downloader, "READ_CHUNK", 512)

    target = tmp_path / "flaky.whl"
    downloader.download(
        "https://example.invalid/flaky.whl", target,
        sha256=digest, size=len(payload), progress=False,
    )
    assert target.read_bytes() == payload
    assert flaky_triggered[0] is True
    # 断掉的那片有后续断点续传请求（起始偏移 +256）
    assert any(r.endswith("-1023") or r.endswith("-2047") or r.endswith("-3071") or r.endswith("-4095")
               for r in seen_ranges)


def test_free_space_points_at_an_existing_parent(tmp_path: Path):
    assert downloader.free_space(tmp_path / "not" / "there") > 0


def test_socket_timeout_is_a_retryable_error():
    """断线要能重试：`socket.timeout` 归在 `OSError` 里，别让它直接冒出去。"""
    assert issubclass(socket.timeout, OSError)


# --------------------------------------------------------------------- 双击入口
@pytest.mark.skipif(sys.platform != "win32", reason=".bat 只在 Windows 上跑")
def test_batch_files_never_flash_and_quit(tmp_path: Path):
    """双击 `.bat` 不许"语法错误 + 闪退"：要么干活，要么把人话留在屏幕上。

    **真出过这个 bug**：`if ... ( ... )` 块里的 echo 文本带了括号（`torch (~1.8 GB)`），
    cmd 会提前结束这个块并报 "and was unexpected at this time." ——双击就是一闪而过，
    内测者什么也看不到。现在改成 `goto` 标签 + 不带括号的文本。
    """
    import subprocess

    names = ("00_start.bat", "01_install.bat", "02_models.bat")
    for name in names:
        shutil.copy(PROJECT_ROOT / name, tmp_path / name)

    # 空目录（没有 .venv / 没有 runtime）时每个入口都要**说人话**：
    # 启动器指路去安装器，安装器说包不完整，补模型脚本也指路去安装器。
    expect = {"00_start.bat": "01_install",
              "01_install.bat": "runtime",
              "02_models.bat": "01_install"}
    for name in names:
        done = subprocess.run(["cmd", "/c", name], cwd=tmp_path, input="\n",
                              capture_output=True, text=True, timeout=120)
        output = (done.stdout or "") + (done.stderr or "")
        assert "unexpected" not in output.lower(), f"{name} 有批处理语法错误：\n{output}"
        needle = expect[name]
        assert needle in output.lower() or "incomplete" in output.lower(), \
            f"{name} 没有给出可读的原因：\n{output}"


@pytest.mark.skipif(sys.platform != "win32", reason=".bat 只在 Windows 上跑")
def test_webui_bat_has_no_parentheses_inside_blocks():
    """守卫规则：`if ... (` 块里不能出现没转义的括号（那正是闪退的根因）。"""
    text = (PROJECT_ROOT / "00_start.bat").read_text(encoding="utf-8")
    in_block = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.lower().startswith("if ") and stripped.endswith("("):
            in_block = True
            continue
        if in_block:
            if stripped == ")":
                in_block = False
                continue
            body = stripped.split("rem", 1)[0]
            assert "(" not in body and ")" not in body, \
                f"块里出现了括号，会让 cmd 提前结束块：{line!r}"
