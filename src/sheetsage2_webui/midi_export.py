"""小节线对齐的 MIDI 导出：从 `project.json` 生成带真实拍号、速度表与弱起小节的 `.mid`。

为什么要单独导出，而不是直接发 SheetSage2 原始的 `melody*.mid`：
上游 `exports_sheetsage2.py` 写出的 MIDI 硬编码 120 BPM、4/4 拍、无速度表也无强拍对齐，
拖进 DAW / SynthV 时每 2 秒切一小节，小节线与实际音乐完全脱节。

这里复用 `svp.py` 同一套时间轴、拍号、速度覆盖与弱起小节逻辑（PPQ = 480，对应项目
1920 ÷ 4），写入标准的 `time_signature` 与 `set_tempo` 元事件，使导出的 `.mid` 在
SynthV / Cubase / FL Studio / Ableton 等软件里小节线、强弱拍与变速严格对齐。
"""

from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
from typing import Any, Mapping, Sequence

import mido

from .svp import (
    DEFAULT_PARTS,
    SVP_PARTS,
    _collapsed_measure_tempos,
    _make_tick_mapper,
    _segmented_tempos,
    _timeline,
    _track,
    chord_notes,
    effective_measure_meter,
    load_project,
    normalize_tempo_override,
    to_sv_tick,
)

#: 导出 MIDI 的 PPQ（与 SVP / 常见 DAW 一致，1920 ÷ 4 精确整除）。
MIDI_PPQ = 480
#: 编码逻辑版本：改动算法时 +1，使旧缓存自动失效。
#: 2 = 锁定恒速（手输 BPM）按全曲强拍中位数对齐相位并吸附到 32 分音符网格。
MIDI_EXPORT_REVISION = 2

_PART_TRACK_INFO: dict[str, tuple[str, int]] = {
    "vocal": ("Vocal", 0),
    "instrumental": ("Instrumental", 1),
    "chords": ("Chords", 2),
}


def _meter_events(
    timeline_block: Mapping[str, Any],
    *,
    scale_our_tick: Any,
) -> list[tuple[int, int, int]]:
    """提取 `(midi_tick, numerator, denominator)` 拍号变化点列表（含弱起小节）。"""
    measures = timeline_block.get("measures") or []
    if not measures:
        return [(0, 4, 4)]

    out: list[tuple[int, int, int]] = []
    last: tuple[int, int] | None = None
    for index, row in enumerate(measures):
        default = (1, 8) if index == 0 and bool(row.get("is_pickup")) else (4, 4)
        numerator, denominator = effective_measure_meter(row, default=default)
        # MIDI time_signature 分母必须是 2 的幂（mido 校验）
        if denominator <= 0 or (denominator & (denominator - 1)) != 0:
            denominator = 4
        numerator = max(1, min(255, numerator))
        if (numerator, denominator) == last:
            continue
        raw_tick = float(row.get("tick_start") or 0)
        midi_tick = 0 if index == 0 else max(0, to_sv_tick(scale_our_tick(raw_tick)))
        if out and out[-1][0] == midi_tick:
            out[-1] = (midi_tick, numerator, denominator)
        else:
            out.append((midi_tick, numerator, denominator))
        last = (numerator, denominator)
    return out or [(0, 4, 4)]


def _tempo_events(
    timeline_block: Mapping[str, Any],
    *,
    tempo_mode: str = "auto",
    bpm_scale: float = 1.0,
    manual_bpm: float | None = None,
    scale_our_tick: Any = None,
) -> list[tuple[int, float]]:
    """提取 `(midi_tick, bpm)` 速度变化点列表，与 `svp._tempo_list` 口径一致。"""
    measures = timeline_block.get("measures") or []
    tempo_map = timeline_block.get("tempo_map") or []

    if tempo_mode == "constant" and manual_bpm is not None:
        return [(0, round(float(manual_bpm), 4))]

    def map_pos(our_tick: float) -> int:
        if scale_our_tick is not None:
            return max(0, to_sv_tick(scale_our_tick(our_tick)))
        return max(0, to_sv_tick(our_tick))

    if tempo_mode == "segmented":
        pairs = _segmented_tempos(timeline_block)
    elif len(tempo_map) == 1:
        first = tempo_map[0]
        bpm = float(first.get("bpm") or 0.0)
        if bpm > 0:
            pairs = [(0, round(bpm, 4))]
        else:
            pairs = _collapsed_measure_tempos(measures)
    else:
        pairs = _collapsed_measure_tempos(measures)

    out: list[tuple[int, float]] = []
    seen: set[int] = set()
    for idx, (tick, bpm) in enumerate(pairs):
        pos = 0 if idx == 0 else map_pos(tick)
        if pos in seen:
            continue
        seen.add(pos)
        out.append((pos, round(bpm * bpm_scale, 4)))
    return out or [(0, 120.0)]


def _events_to_track(name: str, events: list[tuple[int, int, mido.Message | mido.MetaMessage]]) -> mido.MidiTrack:
    """把 `(abs_tick, order, msg)` 列表按绝对时间排序并写成增量时间的 MidiTrack。"""
    track = mido.MidiTrack()
    track.append(mido.MetaMessage("track_name", name=name, time=0))
    events.sort(key=lambda item: (item[0], item[1]))
    cursor = 0
    for abs_tick, _order, msg in events:
        tick = max(cursor, int(abs_tick))
        track.append(msg.copy(time=tick - cursor))
        cursor = tick
    track.append(mido.MetaMessage("end_of_track", time=0))
    return track


def _conductor_track(
    meters: Sequence[tuple[int, int, int]],
    tempos: Sequence[tuple[int, float]],
) -> mido.MidiTrack:
    events: list[tuple[int, int, mido.Message | mido.MetaMessage]] = []
    for tick, numerator, denominator in meters:
        events.append((
            tick, 0,
            mido.MetaMessage("time_signature", numerator=numerator, denominator=denominator),
        ))
    for tick, bpm in tempos:
        events.append((
            tick, 1,
            mido.MetaMessage("set_tempo", tempo=max(1, int(round(mido.bpm2tempo(bpm))))),
        ))
    return _events_to_track("Tempo", events)


def _note_track(
    name: str,
    channel: int,
    notes: Sequence[tuple[int, int, int, str]],
    *,
    velocity: int = 100,
) -> mido.MidiTrack:
    """构建单轨 MIDI：`notes` 为 `(start_tick, end_tick, pitch, lyric)` 列表。"""
    events: list[tuple[int, int, mido.Message | mido.MetaMessage]] = [
        (0, 0, mido.Message("program_change", channel=channel, program=0)),
    ]
    for start, end, pitch, lyric in notes:
        if end <= start:
            continue
        p = max(0, min(127, int(pitch)))
        # order: note_off(1) < lyrics(2) < note_on(3)，同 tick 衔接时先关前音再开后音
        if lyric:
            # mido 写标准 MIDI lyrics 需要 latin-1 可编码或用 utf-8 字节；仅写 ASCII/可安全编码文本
            try:
                lyric.encode("latin-1")
                events.append((start, 2, mido.MetaMessage("lyrics", text=lyric)))
            except UnicodeEncodeError:
                pass
        events.append((start, 3, mido.Message("note_on", channel=channel, note=p, velocity=velocity)))
        events.append((end, 1, mido.Message("note_off", channel=channel, note=p, velocity=0)))
    return _events_to_track(name, events)


def build_midi(
    out_dir: str | Path,
    *,
    parts: Sequence[str] = DEFAULT_PARTS,
    tempo_mode: str = "auto",
    bpm_scale: float = 1.0,
    manual_bpm: float | None = None,
) -> tuple[bytes, dict[str, Any]]:
    """从工程目录编一份小节线对齐的 `.mid`，返回 `(文件字节, 统计)`。"""
    override = normalize_tempo_override(
        tempo_mode=tempo_mode, bpm_scale=bpm_scale, manual_bpm=manual_bpm,
    )
    out_dir = Path(out_dir)
    project = load_project(out_dir)
    timeline = _timeline(project)
    timeline_block = project.get("timeline") or {}

    note_window, sec_to_sv_tick, scale_our_tick = _make_tick_mapper(
        timeline_block,
        timeline,
        tempo_mode=override["tempo_mode"],
        bpm_scale=override["bpm_scale"],
        manual_bpm=override["manual_bpm"],
    )

    wanted = [key for key in SVP_PARTS if key in set(parts)]
    meters = _meter_events(timeline_block, scale_our_tick=scale_our_tick)
    tempos = _tempo_events(
        timeline_block,
        tempo_mode=override["tempo_mode"],
        bpm_scale=override["bpm_scale"],
        manual_bpm=override["manual_bpm"],
        scale_our_tick=scale_our_tick,
    )

    mid = mido.MidiFile(type=1, ticks_per_beat=MIDI_PPQ)
    mid.tracks.append(_conductor_track(meters, tempos))

    stats: dict[str, Any] = {
        "parts": wanted,
        "tracks": [],
        "notes": 0,
        "ppq": MIDI_PPQ,
        "tempo_mode": override["tempo_mode"],
        "bpm_scale": override["bpm_scale"],
        "manual_bpm": override["manual_bpm"],
        "tempo_points": len(tempos),
        "meter_points": len(meters),
    }

    for key in wanted:
        track_name, channel = _PART_TRACK_INFO[key]
        rows: list[tuple[int, int, int, str]] = []
        if key in ("vocal", "instrumental"):
            for raw in _track(project, key):
                start, end = note_window(raw)
                if end <= start:
                    continue
                lyric = str(raw.get("lyric") or "").strip() if key == "vocal" else ""
                rows.append((start, end, int(raw.get("pitch") or 60), lyric))
        elif key == "chords":
            for raw in chord_notes(out_dir):
                s0 = float(raw.get("start") or 0.0)
                s1 = float(raw.get("end") or 0.0)
                start, end = sec_to_sv_tick(s0), sec_to_sv_tick(s1)
                if end <= start:
                    continue
                rows.append((start, end, int(raw.get("pitch") or 60), ""))
        if not rows:
            continue
        velocity = 64 if key == "chords" else 100
        mid.tracks.append(_note_track(track_name, channel, rows, velocity=velocity))
        stats["tracks"].append({"key": key, "title": track_name, "notes": len(rows)})
        stats["notes"] += len(rows)

    if stats["notes"] == 0:
        raise ValueError("选中的内容里没有音符，导不出 MIDI")

    buf = io.BytesIO()
    mid.save(file=buf)
    payload = buf.getvalue()
    stats["bytes"] = len(payload)
    return payload, stats


def midi_cache_key(
    parts: Sequence[str],
    rev: int = 0,
    *,
    tempo_mode: str = "auto",
    bpm_scale: float = 1.0,
    manual_bpm: float | None = None,
) -> str:
    override = normalize_tempo_override(
        tempo_mode=tempo_mode, bpm_scale=bpm_scale, manual_bpm=manual_bpm,
    )
    raw = json.dumps({
        "kind": "midi",
        "parts": list(parts),
        "rev": MIDI_EXPORT_REVISION,
        "artifacts_rev": int(rev),
        "tempo_mode": override["tempo_mode"],
        "bpm_scale": override["bpm_scale"],
        "manual_bpm": override["manual_bpm"],
    }, ensure_ascii=False, sort_keys=True)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def midi_export_path(job_root: Path, key: str) -> Path:
    target = Path(job_root) / "export"
    target.mkdir(parents=True, exist_ok=True)
    return target / f"{key}.mid"
