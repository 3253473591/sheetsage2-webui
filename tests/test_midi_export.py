"""小节线对齐 MIDI 导出 + 弱起拍号反推的单测。"""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import mido
import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "src"))

from sheetsage2_webui import midi_export, svp, timeline  # noqa: E402

PROJECT = {
    "ppq": 1920,
    "duration_seconds": 4.5,
    "timeline": {
        "measures": [
            {"index": 0, "start": 0.0, "end": 0.25, "tick_start": 0, "tick_end": 960,
             "numerator": 1, "denominator": 8, "bpm": 120.0, "is_pickup": True},
            {"index": 1, "start": 0.25, "end": 2.25, "tick_start": 960, "tick_end": 8640,
             "numerator": 4, "denominator": 4, "bpm": 120.0, "is_pickup": False},
            {"index": 2, "start": 2.25, "end": 3.9643, "tick_start": 8640, "tick_end": 16320,
             "numerator": 4, "denominator": 4, "bpm": 140.0, "is_pickup": False},
        ],
    },
    "tracks": [
        {"id": "vocal", "notes": [
            {"tick": 480, "dur": 480, "pitch": 62, "lyric": "la"},   # 弱起内（SV/MIDI tick 120..240）
            {"tick": 960, "dur": 960, "pitch": 65, "lyric": "ba"},   # 第 1 完整小节强拍（tick 240..480）
        ]},
        {"id": "instrumental", "notes": [
            {"tick": 960, "dur": 1920, "pitch": 48},
        ]},
    ],
}


@pytest.fixture()
def out_dir(tmp_path: Path) -> Path:
    (tmp_path / "project.json").write_text(json.dumps(PROJECT, ensure_ascii=False), encoding="utf-8")
    return tmp_path


def test_guess_meter_handles_quarter_and_other_pickups():
    assert timeline._guess_meter(0.25) == (1, 4)
    assert timeline._guess_meter(0.625) == (5, 8)
    assert timeline._guess_meter(3 / 16) == (3, 16)


def test_effective_measure_meter_repairs_legacy_quarter_pickup():
    legacy = {"tick_start": 0, "tick_end": 1920, "numerator": 4, "denominator": 4, "is_pickup": True}
    assert svp.effective_measure_meter(legacy) == (1, 4)


def test_build_midi_writes_pickup_time_signatures_and_tempo_map(out_dir: Path):
    payload, stats = midi_export.build_midi(out_dir, parts=("vocal", "instrumental"))
    assert stats["notes"] == 3
    assert stats["ppq"] == 480
    assert stats["meter_points"] == 2
    assert stats["tempo_points"] == 2

    mid = mido.MidiFile(file=io.BytesIO(payload))
    assert mid.ticks_per_beat == 480
    assert len(mid.tracks) == 3  # Tempo + Vocal + Instrumental

    # 校验 Conductor 轨的绝对 tick：0 处 1/8 + 120 BPM，240 处 4/4，2160 处 140 BPM
    abs_t = 0
    meters, tempos = [], []
    for msg in mid.tracks[0]:
        abs_t += msg.time
        if msg.type == "time_signature":
            meters.append((abs_t, msg.numerator, msg.denominator))
        elif msg.type == "set_tempo":
            tempos.append((abs_t, round(mido.tempo2bpm(msg.tempo), 2)))
    assert meters == [(0, 1, 8), (240, 4, 4)]
    assert tempos == [(0, 120.0), (2160, 140.0)]

    # 校验人声轨音符绝对 tick：弱起音在 120..240，强拍音精确落在 240..480（第 1 完整小节拍头）
    abs_t = 0
    note_ons = []
    for msg in mid.tracks[1]:
        abs_t += msg.time
        if msg.type == "note_on" and msg.velocity > 0:
            note_ons.append((abs_t, msg.note))
    assert note_ons == [(120, 62), (240, 65)]


def test_build_midi_constant_mode_locks_single_tempo(out_dir: Path):
    payload, stats = midi_export.build_midi(
        out_dir, parts=("vocal",), tempo_mode="constant", manual_bpm=100.0,
    )
    assert stats["tempo_points"] == 1
    mid = mido.MidiFile(file=io.BytesIO(payload))
    tempos = [round(mido.tempo2bpm(m.tempo), 2) for m in mid.tracks[0] if m.type == "set_tempo"]
    assert tempos == [100.0]


def test_constant_mode_aligns_phase_and_snaps_to_32nd_grid(tmp_path: Path):
    """手输 BPM 导出：即使第 1 小节有抖动，也能按全曲强拍中位数对齐相位并 100% 吸附到 32 分网格（60 SV tick）。"""
    # 模拟《光芒》：第 1 小节慢了 0.06s，后面 5 个小节稳定在 120 BPM（2.0s/小节）
    measures = [
        {"index": 0, "start": 0.0, "end": 0.25, "tick_start": 0, "tick_end": 960,
         "numerator": 1, "denominator": 8, "bpm": 120.0, "is_pickup": True},
        {"index": 1, "start": 0.25, "end": 2.31, "tick_start": 960, "tick_end": 8640,
         "numerator": 4, "denominator": 4, "bpm": 116.5, "is_pickup": False},
    ]
    for idx in range(2, 7):
        start = 2.31 + (idx - 2) * 2.0
        measures.append({
            "index": idx, "start": start, "end": start + 2.0,
            "tick_start": 960 + (idx - 1) * 7680, "tick_end": 960 + idx * 7680,
            "numerator": 4, "denominator": 4, "bpm": 120.0, "is_pickup": False,
        })
    proj = {
        "ppq": 1920,
        "duration_seconds": 12.5,
        "timeline": {"measures": measures},
        "tracks": [
            {"id": "vocal", "notes": [
                {"tick": 8640, "dur": 480, "pitch": 62},     # bar 2 beat 1（原始 2.31s）
                {"tick": 9120, "dur": 480, "pitch": 64},     # bar 2 beat 1.25
                {"tick": 9600, "dur": 1920, "pitch": 65},    # bar 2 beat 1.5
            ]},
        ],
    }
    (tmp_path / "project.json").write_text(json.dumps(proj), encoding="utf-8")

    payload, _ = midi_export.build_midi(tmp_path, parts=("vocal",), tempo_mode="constant", manual_bpm=120.0)
    mid = mido.MidiFile(file=io.BytesIO(payload))
    abs_t = 0
    onsets = []
    for msg in mid.tracks[1]:
        abs_t += msg.time
        if msg.type == "note_on" and msg.velocity > 0:
            onsets.append(abs_t)
    # 全部落到 32 分网格（60 SV tick）上，且首音准确落在 bar 2 拍头（240 + 1920 = 2160）
    assert all(t % svp.CONSTANT_SNAP_SV_TICKS == 0 for t in onsets)
    assert onsets == [2160, 2280, 2400]


def test_midi_cache_key_varies_with_options():
    k1 = midi_export.midi_cache_key(("vocal",), rev=1)
    k2 = midi_export.midi_cache_key(("vocal", "chords"), rev=1)
    k3 = midi_export.midi_cache_key(("vocal",), rev=2)
    k4 = midi_export.midi_cache_key(("vocal",), rev=1, bpm_scale=2.0)
    assert len({k1, k2, k3, k4}) == 4
