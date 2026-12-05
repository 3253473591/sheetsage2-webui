"""GAME (Generative Adaptive MIDI Extractor) ONNX 推理封装。

用于从人声干声（或任意单声道音频）提取高精度、非网格量化的旋律音符序列，
保留三连音、十六分连音与自然演唱切分。
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

import numpy as np
import onnxruntime as ort

from .bootstrap import PROJECT_ROOT

DEFAULT_GAME_MODEL_DIR = PROJECT_ROOT / "models" / "GAME-1.0.3-small-onnx"


@dataclass(frozen=True)
class GameNote:
    """GAME 提取的单条音符（秒级连续时间 + 连续/整数 MIDI 音高）。"""

    start: float
    end: float
    pitch_float: float
    pitch: int

    @property
    def duration(self) -> float:
        return max(0.0, self.end - self.start)


@dataclass
class GameExtractResult:
    """一次 GAME 提取的完整结果与统计。"""

    notes: list[GameNote]
    duration_seconds: float
    elapsed_seconds: float
    chunks: int
    language: str | None
    model_dir: str

    def to_lab_text(self) -> str:
        lines = [f"{n.start:.4f}\t{n.end:.4f}\t{n.pitch}" for n in self.notes]
        return "\n".join(lines) + ("\n" if lines else "")


def _is_game_dir(p: Path) -> bool:
    return p.is_dir() and (p / "config.json").is_file() and (p / "encoder.onnx").is_file()


def available_game_models() -> dict[str, Path]:
    """扫描 `models/` 下所有可用的 GAME ONNX 目录（含子目录，如 medium/small/large）。"""
    found: dict[str, Path] = {}
    models_root = PROJECT_ROOT / "models"
    if not models_root.is_dir():
        return found
    for child in sorted(models_root.iterdir()):
        if not child.is_dir() or not child.name.upper().startswith("GAME"):
            continue
        if _is_game_dir(child):
            found[child.name] = child
        for sub in sorted(child.iterdir()):
            if _is_game_dir(sub):
                found[f"{child.name}/{sub.name}"] = sub
    return found


def resolve_game_model_dir(model_dir: str | Path | None = None, tier: str | None = None) -> Path:
    """定位 GAME ONNX 模型目录（可指定 `tier='small'|'medium'|'large'`，默认优先 medium）。"""
    if model_dir is not None:
        p = Path(model_dir)
        if _is_game_dir(p):
            return p
        raise FileNotFoundError(f"GAME 模型目录无效或缺少文件: {p}")

    avail = available_game_models()
    if tier:
        t = tier.strip().lower()
        for name, path in avail.items():
            if t in name.lower():
                return path
    for preferred in ("medium", "small", "large"):
        for name, path in avail.items():
            if preferred in name.lower():
                return path
    if avail:
        return next(iter(avail.values()))
    if _is_game_dir(DEFAULT_GAME_MODEL_DIR):
        return DEFAULT_GAME_MODEL_DIR
    raise FileNotFoundError(f"未找到 GAME ONNX 模型目录（预期位于 {PROJECT_ROOT / 'models'}）")


def load_mono_audio(audio_path: str | Path, target_sr: int = 44100) -> np.ndarray:
    """加载音频并转为单声道 float32（目标采样率默认 44100 Hz）。"""
    path = Path(audio_path)
    if not path.is_file():
        raise FileNotFoundError(f"音频文件不存在: {path}")

    wav: np.ndarray | None = None
    sr: int = 0
    try:
        import soundfile as sf

        data, sr = sf.read(str(path), dtype="float32", always_2d=False)
        if data.ndim > 1:
            data = data.mean(axis=1)
        wav = np.asarray(data, dtype=np.float32)
    except Exception:
        wav = None

    if wav is None:
        import librosa

        wav, sr = librosa.load(str(path), sr=target_sr, mono=True)
        return np.asarray(wav, dtype=np.float32)

    if sr != target_sr:
        import librosa

        wav = librosa.resample(wav, orig_sr=sr, target_sr=target_sr)
    return np.asarray(wav, dtype=np.float32)


def find_silence_split_points(
    wav: np.ndarray,
    sr: int,
    *,
    min_chunk_s: float = 12.0,
    target_chunk_s: float = 18.0,
    max_chunk_s: float = 25.0,
) -> list[int]:
    """在静音谷值处切分长音频，避免把演唱中的音符从中间切断。"""
    n_samples = len(wav)
    if n_samples <= int(max_chunk_s * sr):
        return [0, n_samples]

    hop = max(1, int(0.02 * sr))  # 20ms 帧
    n_frames = n_samples // hop
    if n_frames <= 0:
        return [0, n_samples]

    trimmed = wav[: n_frames * hop].reshape(n_frames, hop)
    rms = np.sqrt(np.mean(trimmed * trimmed, axis=1) + 1e-12)

    splits = [0]
    cur = 0
    min_samp = int(min_chunk_s * sr)
    max_samp = int(max_chunk_s * sr)
    target_samp = int(target_chunk_s * sr)

    while n_samples - cur > max_samp:
        lo_frame = max(0, (cur + min_samp) // hop)
        hi_frame = min(n_frames - 1, (cur + max_samp) // hop)
        if hi_frame <= lo_frame:
            nxt = min(n_samples, cur + target_samp)
        else:
            window_rms = rms[lo_frame : hi_frame + 1]
            # 优先选静音阈值以下且最靠近 target_chunk_s 的帧，否则选窗口内最小能量帧
            target_frame = (cur + target_samp) // hop - lo_frame
            quiet_idx = np.where(window_rms < 0.01)[0]
            if len(quiet_idx) > 0:
                best_rel = int(quiet_idx[np.argmin(np.abs(quiet_idx - target_frame))])
            else:
                best_rel = int(np.argmin(window_rms))
            nxt = (lo_frame + best_rel) * hop
        if nxt <= cur:
            nxt = min(n_samples, cur + target_samp)
        splits.append(nxt)
        cur = nxt

    if splits[-1] < n_samples:
        splits.append(n_samples)
    return splits


def default_providers() -> list[str]:
    """优先使用 CUDAExecutionProvider（自动复用 torch 的 CUDA/cuDNN DLL），不可用时退回 CPU。"""
    avail = ort.get_available_providers()
    if "CUDAExecutionProvider" in avail:
        try:
            import torch  # noqa: F401 — 确保 torch/lib 里的 cublas64_12/cudnn64_9 已加载
        except Exception:
            pass
        return ["CUDAExecutionProvider", "CPUExecutionProvider"]
    return ["CPUExecutionProvider"]


class GameExtractor:
    """GAME ONNX 推理器（优先 CUDA，自动回退 CPU，支持静音谷值切块）。"""

    def __init__(
        self,
        model_dir: str | Path | None = None,
        providers: Sequence[str] | None = None,
    ) -> None:
        self.model_dir = resolve_game_model_dir(model_dir)
        self.config: dict[str, Any] = json.loads(
            (self.model_dir / "config.json").read_text(encoding="utf-8")
        )
        self.samplerate = int(self.config.get("samplerate", 44100))
        self.timestep = float(self.config.get("timestep", 0.01))
        self.languages: dict[str, int] = {
            str(k).lower(): int(v) for k, v in (self.config.get("languages") or {}).items()
        }

        prov = list(providers) if providers else default_providers()
        opts = ort.SessionOptions()
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        opts.log_severity_level = 3

        self._enc = ort.InferenceSession(str(self.model_dir / "encoder.onnx"), opts, providers=prov)
        self._seg = ort.InferenceSession(str(self.model_dir / "segmenter.onnx"), opts, providers=prov)
        self._bd2dur = ort.InferenceSession(str(self.model_dir / "bd2dur.onnx"), opts, providers=prov)
        self._est = ort.InferenceSession(str(self.model_dir / "estimator.onnx"), opts, providers=prov)
        self.active_providers = self._enc.get_providers()

    def language_id(self, language: str | None) -> int:
        if not language:
            return 0
        key = language.strip().lower()
        aliases = {
            "cmn": "zh",
            "mandarin": "zh",
            "chinese": "zh",
            "english": "en",
            "japanese": "ja",
            "jp": "ja",
            "cantonese": "yue",
        }
        key = aliases.get(key, key)
        return self.languages.get(key, 0)

    def _infer_chunk(
        self,
        wav_chunk: np.ndarray,
        *,
        lang_id: int,
        nsteps: int,
        t0: float,
        seg_threshold: float,
        est_threshold: float,
        radius: int,
    ) -> list[tuple[float, float, float]]:
        """对单个音频切片运行 encoder -> segmenter(D3PM) -> bd2dur -> estimator。"""
        dur_sec = float(len(wav_chunk) / self.samplerate)
        if dur_sec < 0.05:
            return []

        x_seg, x_est, mask_t = self._enc.run(
            None,
            {
                "waveform": wav_chunk[None, :].astype(np.float32, copy=False),
                "duration": np.array([dur_sec], dtype=np.float32),
            },
        )
        bsz, n_frames, _ = x_seg.shape
        lang_arr = np.array([lang_id], dtype=np.int64)
        known = np.zeros((bsz, n_frames), dtype=bool)
        prev = np.zeros((bsz, n_frames), dtype=bool)
        thresh_seg = np.array(seg_threshold, dtype=np.float32)
        radius_arr = np.array(radius, dtype=np.int64)

        ts = np.linspace(float(t0), 1.0, max(1, int(nsteps)), endpoint=False)
        for tv in ts:
            (bd,) = self._seg.run(
                None,
                {
                    "x_seg": x_seg,
                    "language": lang_arr,
                    "known_boundaries": known,
                    "prev_boundaries": prev,
                    "t": np.array([tv], dtype=np.float32),
                    "maskT": mask_t,
                    "threshold": thresh_seg,
                    "radius": radius_arr,
                },
            )
            prev = bd

        durations, mask_n = self._bd2dur.run(None, {"boundaries": prev, "maskT": mask_t})
        presence, scores = self._est.run(
            None,
            {
                "x_est": x_est,
                "boundaries": prev,
                "maskT": mask_t,
                "maskN": mask_n,
                "threshold": np.array(est_threshold, dtype=np.float32),
            },
        )

        valid_n = mask_n[0]
        durs = durations[0][valid_n]
        pres = presence[0][valid_n]
        sc = scores[0][valid_n]

        raw_notes: list[tuple[float, float, float]] = []
        t_cur = 0.0
        for d, is_voiced, pitch_f in zip(durs, pres, sc):
            d_val = float(d)
            if is_voiced and d_val >= 0.03 and np.isfinite(pitch_f):
                raw_notes.append((t_cur, t_cur + d_val, float(pitch_f)))
            t_cur += d_val
        return raw_notes

    def extract(
        self,
        audio_path: str | Path,
        *,
        language: str | None = None,
        nsteps: int = 8,
        t0: float = 0.0,
        seg_threshold: float = 0.2,
        est_threshold: float = 0.5,
        radius: int = 2,
    ) -> GameExtractResult:
        """从音频文件提取人声旋律音符。"""
        t_start = time.perf_counter()
        wav = load_mono_audio(audio_path, target_sr=self.samplerate)
        total_dur = len(wav) / self.samplerate
        lang_id = self.language_id(language)

        splits = find_silence_split_points(wav, self.samplerate)
        all_notes: list[GameNote] = []

        for idx in range(len(splits) - 1):
            s0, s1 = splits[idx], splits[idx + 1]
            offset_sec = s0 / self.samplerate
            chunk = wav[s0:s1]
            chunk_notes = self._infer_chunk(
                chunk,
                lang_id=lang_id,
                nsteps=nsteps,
                t0=t0,
                seg_threshold=seg_threshold,
                est_threshold=est_threshold,
                radius=radius,
            )
            for st, ed, pf in chunk_notes:
                midi_int = max(0, min(127, int(round(pf))))
                all_notes.append(
                    GameNote(
                        start=round(offset_sec + st, 4),
                        end=round(offset_sec + ed, 4),
                        pitch_float=round(pf, 3),
                        pitch=midi_int,
                    )
                )

        elapsed = time.perf_counter() - t_start
        return GameExtractResult(
            notes=all_notes,
            duration_seconds=total_dur,
            elapsed_seconds=elapsed,
            chunks=len(splits) - 1,
            language=language,
            model_dir=str(self.model_dir),
        )


def filter_notes_by_vocal_sections(
    notes: Sequence[GameNote],
    structure_rows: Sequence[Sequence[str]],
) -> list[GameNote]:
    """用 SheetSage2 的 `structure.lab` 过滤非唱段（前奏/间奏/尾奏）中的混音误触发。

    若段落表为空或全为器乐段（防模型误判整首为间奏），则原样返回。
    """
    if not notes or not structure_rows:
        return list(notes)

    from .sections import is_instrumental, merge_consecutive

    raw_spans: list[tuple[float, float, str]] = []
    for row in structure_rows:
        if len(row) < 3:
            continue
        try:
            st, ed = float(row[0]), float(row[1])
        except ValueError:
            continue
        if ed > st:
            raw_spans.append((st, ed, str(row[2])))
    if not raw_spans:
        return list(notes)

    spans = merge_consecutive(raw_spans)
    inst_spans = [(st, ed) for st, ed, lbl in spans if is_instrumental(lbl)]
    vocal_spans = [(st, ed) for st, ed, lbl in spans if not is_instrumental(lbl)]
    if not inst_spans or not vocal_spans:
        return list(notes)

    kept: list[GameNote] = []
    for n in notes:
        mid = 0.5 * (n.start + n.end)
        if any(st <= mid <= ed for st, ed in inst_spans):
            continue
        kept.append(n)
    return kept


def calibrate_octave_from_reference(
    notes: Sequence[dict[str, Any]],
    reference_pitches: Sequence[int],
) -> tuple[list[dict[str, Any]], int]:
    """用参考音高序列（如 GAME 提取的真实八度）校准另一组音符的整体八度偏差。

    返回 `(校准后的音符列表, 平移半音数 shift)`；`shift` 必为 12 的整数倍。
    """
    if not notes or not reference_pitches:
        return [dict(n) for n in notes], 0

    src_pitches = sorted(int(n["pitch"]) for n in notes if "pitch" in n)
    ref_pitches = sorted(int(p) for p in reference_pitches)
    if not src_pitches or not ref_pitches:
        return [dict(n) for n in notes], 0

    src_med = src_pitches[len(src_pitches) // 2]
    ref_med = ref_pitches[len(ref_pitches) // 2]
    diff = ref_med - src_med
    octaves = int(round(diff / 12.0))
    shift = octaves * 12
    # 仅在明显差了整八度且残差 <= 5 半音、平移后仍在人声合理音域 [36, 96] 时才修正
    if shift == 0 or abs(diff - shift) > 5:
        return [dict(n) for n in notes], 0
    if not (36 <= src_med + shift <= 96):
        return [dict(n) for n in notes], 0

    out: list[dict[str, Any]] = []
    for n in notes:
        item = dict(n)
        item["pitch"] = max(0, min(127, int(item["pitch"]) + shift))
        out.append(item)
    return out, shift


def write_notes_midi(notes: Sequence[GameNote], out_path: str | Path, tempo_bpm: float = 120.0) -> Path:
    """将提取的音符写出为标准 MIDI 文件，方便直接试听或拖进 DAW / SynthV。"""
    import mido

    mid = mido.MidiFile(ticks_per_beat=480)
    track = mido.MidiTrack()
    mid.tracks.append(track)
    track.append(mido.MetaMessage("track_name", name="GAME Vocal", time=0))
    track.append(mido.MetaMessage("set_tempo", tempo=mido.bpm2tempo(tempo_bpm), time=0))

    sec_to_tick = lambda s: max(0, int(round(s * (tempo_bpm / 60.0) * 480)))
    events: list[tuple[int, int, int, int]] = []  # (tick, order, pitch, vel)
    for n in notes:
        t_on = sec_to_tick(n.start)
        t_off = max(t_on + 1, sec_to_tick(n.end))
        events.append((t_on, 1, n.pitch, 90))
        events.append((t_off, 0, n.pitch, 0))
    events.sort(key=lambda x: (x[0], x[1]))

    last_tick = 0
    for tick, order, pitch, vel in events:
        delta = max(0, tick - last_tick)
        msg_type = "note_on" if vel > 0 else "note_off"
        track.append(mido.Message(msg_type, note=pitch, velocity=vel, time=delta))
        last_tick = tick
    track.append(mido.MetaMessage("end_of_track", time=0))

    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    mid.save(str(out))
    return out
