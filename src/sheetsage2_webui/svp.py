"""SVP 导出：把 tick 域工程编成 Synthesizer V Studio 工程（`.svp`）。

**为什么用 LibreSVIP 而不是自己写 `.svp`**：见 `docs/SVP导出调研.md`。
这个模块只负责"我们的 `project.json` → libresvip 的通用模型 → `.svp`"这一段，
`.svp` 的 JSON 结构、版本差异、phont 表这些都不归我们管。

三组内容（下载时勾选，默认**只勾人声**）：

| key | 来源 | 轨数 |
|---|---|---|
| `vocal` | `project.json` 的 `tracks[vocal]`，带填词的 `lyric` | 1 |
| `instrumental` | `project.json` 的 `tracks[instrumental]`（没有歌词 → 用默认音节） | 1 |
| `chords` | `chords.mid` 的和弦音；**SVP 一轨只能有一个音**，按同时发声拆开 | N（实测 4） |

**时间轴的三个坑（都实测过，别改坏）**：

1. **tick 分辨率**：我们 `PPQ=1920`，LibreSVIP 基准 `TICKS_IN_BEAT=480` → 全部 **÷4**。
   量化网格是一拍的 1/96（20 tick）→ 5，整除，没有精度损失。
2. **`time_signature_list[0]` 是"前置小节（bar 0）"**：`synthv_generator` 里
   `first_bar_tick = time_signature_list[0].bar_length()`，导出时拍号整体 −1 小节、
   速度整体 −first_bar_tick。我们的第一小节常常是**弱起**，正好当这个 bar 0；
   它自己的那个 tempo 会被丢掉（可接受：一小节太短，估出来的 BPM 本来就不稳）。
   实测《光芒》86 小节 / 324 个音：**音符位置逐一相等**，变速除弱起那一个外全部保住。
3. **拍号只写变化点**：`time.meter` 是"从这里开始生效"，逐小节抄进去会让 SynthV 每个小节
   都标一次拍号。见 `_meter_list()`。
4. **速度同理**：`time.tempo` 也是"从这里开始生效"。恒速曲写**一条**（逐小节那张精确表是
   同一个速度加网格抖动），变速曲保留逐小节的变化点。见 `_tempo_list()`。

libresvip 是**可选依赖**（`pip install -e .[svp]`），所以这里**延迟 import**：
没装的时候 WebUI 其余功能照常，只在导出时报一句人话。
"""

from __future__ import annotations

import hashlib
import json
import statistics
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from .timeline import Timeline, WHOLE_TICKS, _guess_meter, from_stored_measures

#: 我们能导出的三组内容（顺序就是界面上勾选框的顺序）。
SVP_PARTS: tuple[str, ...] = ("vocal", "instrumental", "chords")
#: 默认只勾人声。
DEFAULT_PARTS: tuple[str, ...] = ("vocal",)
#: 目标 SVP 版本（最兼容：1.9 及以下）。见 `docs/SVP导出调研.md` §1.5。
SVP_VERSION = "1.9"
#: 编码逻辑的版本：只要 `.svp` 的内容算法变了就 +1，用来让 `export/` 里的老缓存失效。
#: 2 = 拍号只写变化点（之前是逐小节抄，SynthV 会在每个小节上面都标一次拍号）。
#: 3 = 速度：恒速曲只写一条，变速曲折叠相同的相邻点（之前同样逐小节抄）。
#: 4 = 音符换算改成"起点/终点各自换算 + 同轨不叠音"（之前分开 round 会叠 1 tick）。
#: 7 = 修复弱起小节错位：前置虚拟 bar 0 给 libresvip 消费，保留真实弱起小节为 SV bar 1，
#:     避免 libresvip 丢弃 bar 0 却不平移音符导致强弱拍整体错位。
#: 8 = 锁定恒速（手输 BPM）导出时按全曲强拍中位数对齐相位，并吸附到 32 分音符网格（60 SV tick）。
EXPORT_REVISION = 8
#: 锁定恒速（手输 BPM）重排后的网格吸附步长（SV/MIDI 域 480 PPQ 下，60 tick = 32 分音符 = 1/8 拍）。
CONSTANT_SNAP_SV_TICKS = 60
#: libresvip `SynthVGenerator` 会跳过 `time_signature_list[0]` 并把所有速度点前移
#: `first_bar_tick`，但**不会**平移音符。前置一个 4/4 虚拟 bar 0（1920 SV tick），
#: 让 libresvip 消费这个虚拟小节，我们的真实小节（含弱起）和音符就能逐 tick 对齐。
LIBRESVIP_PREROLL_TICKS = 1920
#: 折叠速度点时，"两个 BPM 算同一个速度"的相对容差（1%，压过网格抖动且安全低于《巴拉莱卡》2.5% 真实变速）。
TEMPO_MERGE_TOLERANCE = 0.01
#: 导出速度模式：auto（默认，恒速1条/变速逐小节折叠）、segmented（按段落合并）、constant（锁定单一恒速）。
TEMPO_MODES: tuple[str, ...] = ("auto", "segmented", "constant")
#: 手动恒速允许的合法 BPM 范围（防手滑输 960 或 0）。
BPM_MIN = 30.0
BPM_MAX = 300.0
#: 允许的全局倍率（不破坏变速结构）。
BPM_SCALES: tuple[float, ...] = (0.5, 1.0, 2.0)
#: 判定"疑似半速"的参考阈值（如《巴拉莱卡》57.5 → 115）。
HALFTIME_BPM_THRESHOLD = 70.0
PART_LABELS: dict[str, str] = {
    "vocal": "人声轨",
    "instrumental": "乐器轨",
    "chords": "和弦轨",
}

#: 我们 PPQ 与 libresvip 基准的比（1920 / 480）。
PPQ_SCALE = 4

#: 没歌词的音符用什么音节占位（SVP 的每个音都要求一个音节/字）。
#: **只在没得延音时才用**——见 `_note_objects` 与 `CONTINUATION_MAX_GAP`。
#: 取值和 libresvip 的 `DEFAULT_*_LYRIC` 对齐。
FILLER_LYRIC: dict[str, str] = {
    "Chinese": "啦", "Cantonese": "啦",
    "Japanese": "ラ",
}
FILLER_DEFAULT = "la"

#: 没分到字的音，与前面那个音之间还允许算**同一个字的延音**的最大间隙（SV 域 tick）。
#:
#: 依据是 `samples/对齐/` 那对 SVP：人工修过的工程里 55 个延音标记
#: **全部与前一个音无缝相接**，而且**全文一个占位音节都没有**——
#: 人工的做法是"没字就当上一个字的延音，从不发明一个『啦』"。
#: 我们没分到字的音 57 个里有 54 个是无缝的，说明它们本来就是同一个字的延续，
#: 只是逐字时间戳没给到那里（SheetSage2 多扒 / 少扒音符时尤其明显）。
#:
#: 取**半个四分音符**（SV 域一拍 480 tick）：剩下那几个卡在 16 分 / 8 分休止后面
#: （实测 240 tick），比这更长的休止（半拍以上）多是一句的开头，那里没有字可续，
#: 只能退回占位音节。注意这只改**唱什么字**，音符起点 / 时值一个都不动，
#: 所以那个休止不会被吃掉。
CONTINUATION_MAX_GAP = 240

#: 我们的语言名 -> libresvip 的 `LanguageOption`（声库语言的默认值）。
LANGUAGE_TO_SV: dict[str, str] = {
    "Chinese": "mandarin", "Cantonese": "cantonese", "Japanese": "japanese",
    "English": "english", "Korean": "korean", "Spanish": "spanish",
    "German": "german", "French": "french", "Portuguese": "portuguese",
}


class SvpUnavailable(RuntimeError):
    """没装 libresvip（可选依赖）。API 把它翻成 501 + 安装提示。"""


def _require_libresvip() -> Any:
    try:
        from libresvip.model.base import (  # noqa: PLC0415
            Note, Project, SingingTrack, SongTempo, TimeSignature,
        )
        from libresvip.plugins.svp.options import (  # noqa: PLC0415
            LanguageOption, SVProjectVersionCompatibility, VibratoOption,
        )
        from libresvip.plugins.svp.synthv_studio_converter import (  # noqa: PLC0415
            SynthVStudioConverter,
        )
    except ImportError as exc:                       # pragma: no cover - 依赖是否装
        raise SvpUnavailable(
            "导出 SVP 需要 libresvip：`pip install -e .[svp]`（或 `pip install libresvip`）"
        ) from exc
    return {
        "Note": Note, "Project": Project, "SingingTrack": SingingTrack,
        "SongTempo": SongTempo, "TimeSignature": TimeSignature,
        "LanguageOption": LanguageOption,
        "SVProjectVersionCompatibility": SVProjectVersionCompatibility,
        "VibratoOption": VibratoOption,
        "SynthVStudioConverter": SynthVStudioConverter,
    }


# --------------------------------------------------------------------- 读工程
def load_project(out_dir: Path) -> dict[str, Any]:
    path = Path(out_dir) / "project.json"
    if not path.is_file():
        raise FileNotFoundError("还没有 project.json")
    return json.loads(path.read_text(encoding="utf-8"))


def _timeline(project: Mapping[str, Any]) -> Timeline:
    measures = (project.get("timeline") or {}).get("measures") or []
    if not measures:
        raise ValueError("工程里没有小节表，无法换算时间")
    return from_stored_measures(measures)


def _track(project: Mapping[str, Any], track_id: str) -> list[dict[str, Any]]:
    for track in project.get("tracks") or []:
        if track.get("id") == track_id:
            return list(track.get("notes") or [])
    return []


def to_sv_tick(our_tick: float) -> int:
    """我们的 tick（PPQ 1920）→ libresvip 的 tick（480）。"""
    return round(float(our_tick) / PPQ_SCALE)


# --------------------------------------------------------------------- 速度覆盖与摘要
def normalize_tempo_override(
    *,
    tempo_mode: str = "auto",
    bpm_scale: float = 1.0,
    manual_bpm: float | None = None,
) -> dict[str, Any]:
    """校验并规整速度覆盖参数，确保缓存键与导出逻辑口径一致。"""
    mode = str(tempo_mode or "auto").strip().lower()
    if mode not in TEMPO_MODES:
        raise ValueError(f"未知的速度模式 {tempo_mode!r}；可选 {list(TEMPO_MODES)}")

    try:
        scale_val = float(bpm_scale if bpm_scale is not None else 1.0)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"非法的速度倍率 {bpm_scale!r}") from exc
    matched_scale = next((s for s in BPM_SCALES if abs(scale_val - s) < 1e-6), None)
    if matched_scale is None:
        raise ValueError(f"不支持的速度倍率 {bpm_scale}；可选 {list(BPM_SCALES)}")

    bpm_val: float | None = None
    if mode == "constant":
        if manual_bpm is None:
            raise ValueError("锁定恒速模式需要提供 manual_bpm")
        try:
            bpm_val = round(float(manual_bpm), 3)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"非法的 BPM 值 {manual_bpm!r}") from exc
        if not (BPM_MIN <= bpm_val <= BPM_MAX):
            raise ValueError(f"BPM 必须在 {int(BPM_MIN)}–{int(BPM_MAX)} 之间（收到 {bpm_val}）")
        # 锁定恒速模式下 manual_bpm 本身就是最终目标速度，不再叠加 bpm_scale
        matched_scale = 1.0

    return {
        "tempo_mode": mode,
        "bpm_scale": matched_scale,
        "manual_bpm": bpm_val,
    }


def _collapsed_measure_tempos(measures: Sequence[Mapping[str, Any]]) -> list[tuple[int, float]]:
    """逐小节速度表折叠相邻近似点，返回 `[(our_tick, bpm), ...]`。"""
    out: list[tuple[int, float]] = []
    seen: set[int] = set()
    last: float | None = None
    for row in measures:
        bpm = row.get("bpm")
        if not bpm:
            continue
        tick = int(row.get("tick_start") or 0)
        if tick in seen:
            continue
        seen.add(tick)
        value = float(bpm)
        if last is not None and abs(value - last) <= TEMPO_MERGE_TOLERANCE * last:
            continue
        out.append((tick, round(value, 4)))
        last = value
    return out


def _segmented_tempos(timeline_block: Mapping[str, Any]) -> list[tuple[int, float]]:
    """按段落 `tempo_map` 提取速度点，返回 `[(our_tick, bpm), ...]`。"""
    tempo_map = timeline_block.get("tempo_map") or []
    out: list[tuple[int, float]] = []
    seen: set[int] = set()
    last: float | None = None
    for entry in tempo_map:
        bpm = float(entry.get("bpm") or 0.0)
        if bpm <= 0:
            continue
        tick = int(entry.get("tick") or 0)
        if tick in seen:
            continue
        seen.add(tick)
        if last is not None and abs(bpm - last) <= TEMPO_MERGE_TOLERANCE * last:
            continue
        out.append((tick, round(bpm, 4)))
        last = bpm
    if not out:
        return _collapsed_measure_tempos(timeline_block.get("measures") or [])
    return out


def tempo_info(project: Mapping[str, Any]) -> dict[str, Any]:
    """供导出弹窗与批量打包使用的速度摘要信息。"""
    timeline_block = project.get("timeline") or {}
    measures = timeline_block.get("measures") or []
    tempo_map = timeline_block.get("tempo_map") or []
    duration = float(project.get("duration_seconds") or 0.0)
    if duration <= 0 and measures:
        duration = float(measures[-1].get("end") or 0.0)

    segments: list[dict[str, Any]] = []
    for index, entry in enumerate(tempo_map):
        bpm = float(entry.get("bpm") or 0.0)
        if bpm <= 0:
            continue
        start_sec = float(entry.get("start_seconds") or 0.0)
        next_start = (
            float(tempo_map[index + 1].get("start_seconds") or duration)
            if index + 1 < len(tempo_map) else duration
        )
        segments.append({
            "start_seconds": round(start_sec, 3),
            "end_seconds": round(max(start_sec, next_start), 3),
            "bpm": round(bpm, 3),
            "beats": int(entry.get("beats") or 0),
        })

    if not segments and measures:
        collapsed = _collapsed_measure_tempos(measures)
        if collapsed:
            segments.append({
                "start_seconds": 0.0,
                "end_seconds": round(duration, 3),
                "bpm": round(collapsed[0][1], 3),
                "beats": 0,
            })

    bpms = [seg["bpm"] for seg in segments]
    constant = len(segments) <= 1
    primary_bpm: float | None = None
    if segments:
        # 优先取拍数最多（或时长最长）的主段速度作为基准
        dominant = max(
            segments,
            key=lambda s: (s["beats"], s["end_seconds"] - s["start_seconds"]),
        )
        primary_bpm = dominant["bpm"]

    min_bpm = min(bpms) if bpms else None
    max_bpm = max(bpms) if bpms else None
    exact_points = 1 if len(tempo_map) == 1 else len(_collapsed_measure_tempos(measures))
    segmented_points = len(_segmented_tempos(timeline_block))

    halftime_hint: float | None = None
    if primary_bpm is not None and primary_bpm < HALFTIME_BPM_THRESHOLD:
        halftime_hint = round(primary_bpm * 2.0, 2)

    # 若识别结果存在微幅抖动（非单点，但全曲速度跨度 <= 3%），给出取整恒速建议
    suggested_constant: float | None = None
    if primary_bpm is not None:
        if constant:
            rounded = float(round(primary_bpm))
            if abs(primary_bpm - rounded) >= 0.05:
                suggested_constant = rounded
        elif min_bpm and max_bpm and (max_bpm - min_bpm) / primary_bpm <= 0.03:
            suggested_constant = float(round(primary_bpm))

    return {
        "constant": constant,
        "bpm": primary_bpm,
        "min_bpm": min_bpm,
        "max_bpm": max_bpm,
        "segments": segments,
        "exact_points": exact_points,
        "segmented_points": segmented_points,
        "halftime_hint": halftime_hint,
        "suggested_constant": suggested_constant,
    }


def _first_bar_anchor(measures: Sequence[Mapping[str, Any]]) -> tuple[int, float]:
    """返回 `(bar1_tick, bar1_sec)`：弱起之后的第 1 小节起点（无弱起则为第 0 小节起点）。"""
    if not measures:
        return 0, 0.0
    first = measures[0]
    if len(measures) > 1 and bool(first.get("is_pickup")):
        second = measures[1]
        return int(second.get("tick_start") or first.get("tick_end") or 0), float(second.get("start") or first.get("end") or 0.0)
    return int(first.get("tick_start") or 0), float(first.get("start") or 0.0)


def _synth_tick_to_sec(tick: float, measures: Sequence[Mapping[str, Any]], ppq: int = 1920) -> float:
    """当小节表缺少 `start`/`end` 秒数（如极简测试样例）时，用 `bpm` 积分换算秒。"""
    if not measures:
        return 0.0
    cursor_sec = 0.0
    last_bpm = 120.0
    for row in measures:
        t0 = float(row.get("tick_start") or 0)
        t1 = float(row.get("tick_end") or t0)
        bpm = float(row.get("bpm") or last_bpm)
        if bpm <= 0:
            bpm = last_bpm
        last_bpm = bpm
        span_ticks = t1 - t0
        if span_ticks <= 0:
            continue
        if tick <= t1:
            return cursor_sec + (tick - t0) / ppq * (60.0 / bpm)
        cursor_sec += span_ticks / ppq * (60.0 / bpm)
    last_end = float(measures[-1].get("tick_end") or 0)
    return cursor_sec + (tick - last_end) / ppq * (60.0 / last_bpm)


def _aligned_anchor_sec(
    measures: Sequence[Mapping[str, Any]],
    anchor_sec: float,
    manual_bpm: float,
) -> float:
    """用全曲非弱起小节的强拍位置拟合 `manual_bpm` 下的中位数相位，修正单点首小节抖动。

    实测《光芒》第 1 小节模型估出 101.27 BPM（比主段 104 BPM 慢 ~60ms），若直接拿
    `measures[1].start` 当锚点，后面 327 个音符会统一偏 +51 SV tick。
    按拍长取模求中位数相位残差（`[-0.5, 0.5]` 拍），既消除整曲系统偏移，
    又自然兼容 1× / 2× 手输 BPM（不会把强拍搬错小节）。
    """
    if manual_bpm <= 0:
        return anchor_sec
    beat_sec = 60.0 / manual_bpm
    fracs: list[float] = []
    for row in measures:
        if bool(row.get("is_pickup")):
            continue
        start = row.get("start")
        if start is None:
            continue
        beats = (float(start) - anchor_sec) / beat_sec
        fracs.append(beats - round(beats))
    if len(fracs) < 4:
        return anchor_sec
    return anchor_sec + statistics.median(fracs) * beat_sec


def _snap_sv_tick(sv_tick: float, anchor_sv_tick: int, grid: int = CONSTANT_SNAP_SV_TICKS) -> int:
    """把 SV/MIDI 域浮点 tick 按锚点吸附到 `grid`（默认 60 = 32 分音符）。"""
    if grid <= 1:
        return max(0, round(sv_tick))
    rel = float(sv_tick) - anchor_sv_tick
    snapped = anchor_sv_tick + round(rel / grid) * grid
    return max(0, int(snapped))


def _make_tick_mapper(
    timeline_block: Mapping[str, Any],
    timeline: Timeline,
    *,
    tempo_mode: str = "auto",
    bpm_scale: float = 1.0,
    manual_bpm: float | None = None,
):
    """构造 `(note_window_fn, sec_to_sv_tick_fn, scale_our_tick_fn)`。

    - `auto` / `segmented` + `bpm_scale == 1.0`：原样换算（零改动）。
    - `auto` / `segmented` + `bpm_scale != 1.0`：以第 1 小节为锚点按倍率缩放 tick，
      保持 bar 1 对齐与真实音频时长不变。
    - `constant`（`manual_bpm`）：保持音符真实秒数不变，按全曲强拍中位数相位对齐后
      重新映射到 `manual_bpm` 的 tick 网格，并吸附到 32 分音符（60 SV tick）。
    """
    measures = timeline_block.get("measures") or []
    ppq = int(timeline.ppq or 1920)
    anchor_tick, anchor_sec = _first_bar_anchor(measures)
    anchor_sv_tick = to_sv_tick(anchor_tick)
    has_real_secs = any(m.seconds > 0 for m in timeline.measures)
    if not has_real_secs and measures:
        anchor_sec = _synth_tick_to_sec(anchor_tick, measures, ppq)
    elif tempo_mode == "constant" and manual_bpm is not None:
        anchor_sec = _aligned_anchor_sec(measures, anchor_sec, manual_bpm)

    def scale_our_tick(our_tick: float) -> float:
        if tempo_mode == "constant" and manual_bpm is not None:
            sec = timeline.tick_to_sec(our_tick) if has_real_secs else _synth_tick_to_sec(our_tick, measures, ppq)
            return max(0.0, anchor_tick + (sec - anchor_sec) * (manual_bpm / 60.0) * ppq)
        if abs(bpm_scale - 1.0) < 1e-9:
            return float(our_tick)
        return max(0.0, anchor_tick + (float(our_tick) - anchor_tick) * bpm_scale)

    def note_window(raw: Mapping[str, Any]) -> tuple[int, int]:
        if tempo_mode == "constant" and manual_bpm is not None:
            if raw.get("start_sec") is not None and raw.get("end_sec") is not None:
                s0, s1 = float(raw["start_sec"]), float(raw["end_sec"])
            else:
                t0 = float(raw.get("tick") or 0)
                t1 = t0 + float(raw.get("dur") or 0)
                if has_real_secs:
                    s0, s1 = timeline.tick_to_sec(t0), timeline.tick_to_sec(t1)
                else:
                    s0 = _synth_tick_to_sec(t0, measures, ppq)
                    s1 = _synth_tick_to_sec(t1, measures, ppq)
            nt0 = max(0.0, anchor_tick + (s0 - anchor_sec) * (manual_bpm / 60.0) * ppq)
            nt1 = max(0.0, anchor_tick + (s1 - anchor_sec) * (manual_bpm / 60.0) * ppq)
            st0 = _snap_sv_tick(nt0 / PPQ_SCALE, anchor_sv_tick)
            st1 = _snap_sv_tick(nt1 / PPQ_SCALE, anchor_sv_tick)
            if st1 <= st0:
                st1 = st0 + CONSTANT_SNAP_SV_TICKS
            return st0, st1
        t0 = float(raw.get("tick") or 0)
        t1 = t0 + float(raw.get("dur") or 0)
        return to_sv_tick(scale_our_tick(t0)), to_sv_tick(scale_our_tick(t1))

    def sec_to_sv_tick(sec: float) -> int:
        if tempo_mode == "constant" and manual_bpm is not None:
            nt = max(0.0, anchor_tick + (sec - anchor_sec) * (manual_bpm / 60.0) * ppq)
            return _snap_sv_tick(nt / PPQ_SCALE, anchor_sv_tick)
        return to_sv_tick(scale_our_tick(timeline.sec_to_tick(sec)))

    return note_window, sec_to_sv_tick, scale_our_tick


# --------------------------------------------------------------------- 和弦拆轨
def chord_voices(notes: Sequence[Mapping[str, Any]]) -> list[list[dict[str, Any]]]:
    """把和弦音按**同时发声**拆成一个音一轨。

    SVP 的一轨是单声部的，而 `chords.mid` 里每个和弦是 4 个同时发声的音
    （实测《光芒》125 个和弦 × 4 = 500 个音）。拆法：按起始时间分组，
    组内按音高从低到高，第 i 个音进第 i 轨——**低音永远在第 1 轨**，读起来最顺。

    同一条轨里如果前一个音还没结束下一个就来了（和弦持续到下一个和弦），
    就把前一个音截到后一个的起点，避免 SVP 里出现同轨叠音。
    """
    groups: dict[float, list[dict[str, Any]]] = {}
    for note in notes:
        groups.setdefault(round(float(note.get("start") or 0.0), 4), []).append(dict(note))
    voices: list[list[dict[str, Any]]] = []
    for start in sorted(groups):
        pitches = sorted(groups[start], key=lambda item: float(item.get("pitch") or 0))
        while len(voices) < len(pitches):
            voices.append([])
        for index, note in enumerate(pitches):
            voices[index].append(note)
    for voice in voices:
        voice.sort(key=lambda item: float(item.get("start") or 0.0))
        for earlier, later in zip(voice, voice[1:]):
            if float(earlier.get("end") or 0.0) > float(later.get("start") or 0.0):
                earlier["end"] = later["start"]
    return [voice for voice in voices if voice]


def chord_notes(out_dir: Path) -> list[dict[str, Any]]:
    """`chords.mid` → `[{start, end, pitch}]`（秒）。没有就返回空。"""
    path = Path(out_dir) / "chords.mid"
    if not path.is_file():
        return []
    import pretty_midi

    midi = pretty_midi.PrettyMIDI(str(path))
    out: list[dict[str, Any]] = []
    for instrument in midi.instruments:
        for note in instrument.notes:
            if note.end > note.start:
                out.append({"start": float(note.start), "end": float(note.end),
                            "pitch": int(note.pitch)})
    return out


# --------------------------------------------------------------------- 可勾选项
def available_parts(out_dir: Path, project: Mapping[str, Any]) -> list[dict[str, Any]]:
    """下载弹窗要显示的三行：有没有内容、多少音、会占几轨、默认勾不勾。"""
    out_dir = Path(out_dir)
    rows: list[dict[str, Any]] = []
    vocal = _track(project, "vocal")
    instrumental = _track(project, "instrumental")
    voices = chord_voices(chord_notes(out_dir))
    counts = {
        "vocal": (len(vocal), 1, sum(1 for note in vocal if note.get("lyric"))),
        "instrumental": (len(instrumental), 1, 0),
        "chords": (sum(len(voice) for voice in voices), len(voices), 0),
    }
    for key in SVP_PARTS:
        notes, tracks, with_lyric = counts[key]
        row: dict[str, Any] = {
            "key": key,
            "label": PART_LABELS[key],
            "notes": notes,
            "tracks": tracks,
            "default": key in DEFAULT_PARTS,
            "available": notes > 0,
        }
        if key == "vocal" and notes:
            row["detail"] = f"{with_lyric} 个音有歌词" if with_lyric else "还没识别歌词"
        elif key == "chords" and tracks > 1:
            row["detail"] = f"一轨只能有一个音，会拆成 {tracks} 轨"
        elif key == "instrumental" and notes:
            row["detail"] = "没有歌词，用默认音节占位"
        rows.append(row)
    return rows


# --------------------------------------------------------------------- 语言
def resolve_language(options: Mapping[str, Any], out_dir: Path) -> str:
    """工程选的语言；选的是"自动"就退回 `lyrics.json` 里模型判出来的那个。"""
    wanted = str(options.get("language") or "").strip()
    if wanted:
        return wanted
    path = Path(out_dir) / "lyrics.json"
    if path.is_file():
        try:
            used = str(json.loads(path.read_text(encoding="utf-8")).get("language_used") or "")
        except (OSError, ValueError):
            used = ""
        if used:
            return used
    return ""


def filler_lyric(language: str) -> str:
    return FILLER_LYRIC.get(language, FILLER_DEFAULT)


def sv_language(language: str) -> str:
    return LANGUAGE_TO_SV.get(language, "mandarin")


# --------------------------------------------------------------------- 编码
def effective_measure_meter(row: Mapping[str, Any], *, default: tuple[int, int] = (4, 4)) -> tuple[int, int]:
    """返回小节的有效 `(numerator, denominator)`。

    老工程里 `_COMMON_METERS` 缺 `(1, 4)` / `(5, 8)` 等常见弱起，导致 `is_pickup=True`
    且 `tick_end=1920`（1/4 拍）的小节被写成了 `4/4`。若存下来的拍号与实际 tick 跨度不符，
    直接按 `ticks / WHOLE_TICKS` 重新反推，老工程无需重跑扒谱即可正确导出。
    """
    numerator = int(row.get("numerator") or default[0])
    denominator = int(row.get("denominator") or default[1])
    if bool(row.get("is_pickup")):
        t0 = row.get("tick_start")
        t1 = row.get("tick_end")
        if t0 is not None and t1 is not None:
            span = int(t1) - int(t0)
            expected = round((numerator / denominator) * WHOLE_TICKS) if denominator > 0 else 0
            if span > 0 and abs(span - expected) > 1:
                guessed = _guess_meter(span / WHOLE_TICKS)
                if guessed is not None:
                    return guessed
    return numerator, denominator


def _meter_list(timeline_block: Mapping[str, Any], api: Mapping[str, Any], *,
                bpm_scale: float = 1.0, tempo_mode: str = "auto") -> list[Any]:
    """拍号：前置一个虚拟 4/4 `bar_index=0` 给 libresvip 消费，真实小节从 `bar_index=1` 起。

    为什么必须前置虚拟 bar 0：
    `libresvip.plugins.svp.synthv_generator.SynthVGenerator` 会用 `skip_beat_list(..., 1)`
    直接丢掉 `time_signature_list[0]` 并把其余 `bar_index` 整体 −1，同时把速度表前移
    `first_bar_tick`，但 `generate_note` **不会**平移音符。此前把弱起小节放在 `bar_index=0`
    导致弱起小节被吃掉、全曲所有音符相对小节线右移整个弱起长度（弱拍起音落到强拍）。
    前置虚拟 4/4（1920 SV tick）后，真实弱起小节落在 SV `index=0`（第 1 小节），
    主拍号落在 SV `index=1`（第 2 小节），小节线与音符逐 tick 对齐。

    **只写变化点，不是每个小节一条。** SVP 的 `time.meter` 是"从这里开始用这个拍号"，
    一直生效到下一条为止，所以整首 4/4 只需要一条。
    """
    measures = timeline_block.get("measures") or []
    TimeSignature = api["TimeSignature"]
    first = measures[0]
    first_num, first_den = effective_measure_meter(first, default=(1, 8))
    # bar_index=0：虚拟 4/4 前置小节（1920 SV tick），会被 SynthVGenerator.skip_beat_list 消费掉
    meters = [
        TimeSignature(bar_index=0, numerator=4, denominator=4),
        TimeSignature(bar_index=1, numerator=first_num, denominator=first_den),
    ]
    last = (first_num, first_den)
    for index, row in enumerate(measures[1:], start=1):
        numerator, denominator = effective_measure_meter(row, default=(4, 4))
        if (numerator, denominator) == last:            # 和上一条一样 -> 不是变化点
            continue
        # 若在 auto/segmented 下做了整体倍速/半速，bar 1 之后的转拍号小节号同步缩放
        if tempo_mode != "constant" and abs(bpm_scale - 1.0) > 1e-6 and index > 1:
            sv_bar_idx = max(1, 1 + round((index - 1) * bpm_scale))
        else:
            sv_bar_idx = index
        # +1 偏移：对应前置虚拟 bar 0，skip_beat_list 后还原为 sv_bar_idx
        bar_idx = sv_bar_idx + 1
        if meters and meters[-1].bar_index == bar_idx:
            meters[-1] = TimeSignature(bar_index=bar_idx,
                                       numerator=numerator, denominator=denominator)
        else:
            meters.append(TimeSignature(bar_index=bar_idx,
                                        numerator=numerator, denominator=denominator))
        last = (numerator, denominator)
    return meters


def _tempo_list(
    timeline_block: Mapping[str, Any],
    api: Mapping[str, Any],
    *,
    tempo_mode: str = "auto",
    bpm_scale: float = 1.0,
    manual_bpm: float | None = None,
    scale_our_tick: Any = None,
) -> list[Any]:
    """速度：位置用我们的 tick ÷4，再加 `LIBRESVIP_PREROLL_TICKS`（1920）补偿虚拟 bar 0。

    - `auto`（默认）：恒速曲只写一条；变速曲保留逐小节精确表并折叠相邻近似点。
    - `segmented`：按段落 `tempo_map` 写入（《巴拉莱卡》10→2 点、《皮囊》109→3 点）。
    - `constant`：强制全曲单一恒定速度 `manual_bpm`（音符已在上游按秒重排）。
    - `bpm_scale`（`0.5` / `1.0` / `2.0`）：在 `auto` / `segmented` 下整体缩放 BPM 与位置。
    """
    SongTempo = api["SongTempo"]
    measures = timeline_block.get("measures") or []
    tempo_map = timeline_block.get("tempo_map") or []

    if tempo_mode == "constant" and manual_bpm is not None:
        return [SongTempo(position=LIBRESVIP_PREROLL_TICKS, bpm=round(float(manual_bpm), 4))]

    def map_pos(our_tick: float) -> int:
        if scale_our_tick is not None:
            return to_sv_tick(scale_our_tick(our_tick))
        return to_sv_tick(our_tick)

    if tempo_mode == "segmented":
        pairs = _segmented_tempos(timeline_block)
    elif len(tempo_map) == 1:                          # auto + 恒速：一条到底
        first = tempo_map[0]
        bpm = float(first.get("bpm") or 0.0)
        if bpm > 0:
            pairs = [(0, round(bpm, 4))]
        else:
            pairs = _collapsed_measure_tempos(measures)
    else:
        pairs = _collapsed_measure_tempos(measures)

    out: list[Any] = []
    seen: set[int] = set()
    for idx, (tick, bpm) in enumerate(pairs):
        # 第一条速度必须落在 SV position=0（即含 preroll 的 LIBRESVIP_PREROLL_TICKS），
        # 避免弱起小节缺少速度点而落回默认 120 BPM。
        sv_pos = 0 if idx == 0 else map_pos(tick)
        pos = LIBRESVIP_PREROLL_TICKS + sv_pos
        if pos in seen:
            continue
        seen.add(pos)
        out.append(SongTempo(position=pos, bpm=round(bpm * bpm_scale, 4)))
    return out


def to_sv_window(raw: Mapping[str, Any]) -> tuple[int, int]:
    """一个音在我们 tick 域里的 `(起点, 终点)` → SV 域（**起点和终点各自换算**）。

    ⚠️ **不要**用 `to_sv_tick(tick)` + `to_sv_tick(dur)` 分开算：我们 PPQ=1920、SV 是 480，
    未量化的 tick 不是 4 的倍数，两次独立 `round()` 会让"本来正好头尾相接"的两个音在
    SV 域里叠 1 tick —— libresvip 的 `PitchSimulator` 会直接抛
    `NotesOverlappedError: Notes overlapped near bar N`（实测《旷古回响》bar 76：
    我们的 `576478+478 / 576956`，SV 域 `144120+120 = 144240` vs `144239`）。
    """
    start = to_sv_tick(raw.get("tick") or 0)
    end = to_sv_tick((raw.get("tick") or 0) + (raw.get("dur") or 0))
    return start, end


def _note_rows(
    notes: Iterable[Mapping[str, Any]],
    window_fn: Any = to_sv_window,
) -> tuple[list[tuple[int, int, Mapping]], dict]:
    """把音符排好、**保证 SV 域里一轨不叠音**，返回 `(行, 统计)`。

    规则（和和弦那条路一个道理，SVP 一轨是单声部的）：

    - 起点被上一个音的终点顶到后面 → **往后推**；
    - 终点越过下一个音的起点 → **截到下一个音的起点**；
    - 推完/截完之后没有长度了 → **丢掉**（SVP 摆不下两个同 tick 的音）。
    """
    rows: list[tuple[int, int, Mapping[str, Any]]] = []
    for raw in notes:
        start, end = window_fn(raw)
        if end <= start:
            continue
        rows.append((start, end, raw))
    rows.sort(key=lambda row: (row[0], row[1], int(row[2].get("pitch") or 0)))

    stats = {"dropped": 0, "shifted": 0, "trimmed": 0}
    out: list[tuple[int, int, Mapping[str, Any]]] = []
    cursor: int | None = None
    for index, (start, end, raw) in enumerate(rows):
        next_start = rows[index + 1][0] if index + 1 < len(rows) else None
        if cursor is not None and start < cursor:
            start = cursor
            stats["shifted"] += 1
        if next_start is not None and end > next_start:
            end = next_start
            stats["trimmed"] += 1
        if end <= start:                    # 被前后挤没了：宁可少一个音，也不能叠
            stats["dropped"] += 1
            continue
        out.append((start, end, raw))
        cursor = end
    return out, stats


def _note_objects(notes: Iterable[Mapping[str, Any]], *, language: str,
                  api: Mapping[str, Any],
                  stats: dict | None = None,
                  window_fn: Any = to_sv_window,
                  max_continuation_gap: int = CONTINUATION_MAX_GAP) -> list[Any]:
    """音符 → libresvip 的 `Note`（**顺手保证同轨不叠音**，见 `_note_rows`）。

    没分到字的音**不再一律填占位音节**，按"能不能续上一个字"分两种：

    - 与前面那个音之间没有像样的休止（间隙 ≤ `CONTINUATION_MAX_GAP`）→ 写延音 `-`。
      人工修过的工程里从来不发明音节，而占位『啦』会让声库唱出一串"啦啦啦"——
      那是导出制造的错误，不是识别出来的。**SheetSage2 多扒 / 少扒音符时主要靠这条兜。**
    - 中间隔着一个够长的休止（多半是下一句的开头，前面没有字可续）→ 只能退回占位音节。

    **占位音节自己也算锚点**：所以一句里连着几个没字的音，只有"前面真的没有字"
    的那一个会拿到占位音节，后面连续没字的都续成 `-`（而不是"啦啦啦"一串）。

    器乐轨一个字都没有：那种轨上每个音都"前面没有字"，所以照旧每个音一个占位音节，
    不会变成"整句只唱一个字"。
    """
    Note = api["Note"]
    filler = filler_lyric(language)
    rows, adjustments = _note_rows(notes, window_fn=window_fn)
    if stats is not None:
        for key, value in adjustments.items():
            stats[key] = stats.get(key, 0) + value
    # 这条轨本来有没有歌词：没有（器乐轨 / 纯和弦）就别拿占位音节当锚点
    track_has_chars = any(
        str(raw.get("lyric") or "").strip() not in ("", "-", "+")
        for _start, _end, raw in rows)
    out: list[Any] = []
    head_alive = False      # 前面有字可续，而且从它到现在没断过
    prev_end: int | None = None
    continued = filled = 0
    for start, end, raw in rows:
        lyric = str(raw.get("lyric") or "").strip()
        # 延续标记：`-` 是延长当前音节，`+` 是同一个词的**下一个音节**开始。
        # SynthV 两个都认——人工修的《The Phoenix》里就是 `lighting - +` / `running + -`
        # 混着写的。所以这里原样保留，不再把 `+` 压成 `-`。
        # （旧工程里英文的 `+` 一律表示"延长"，重跑一次歌词即可对齐新含义。）
        if head_alive and (prev_end is None or start - prev_end > max_continuation_gap):
            head_alive = False          # 链条断了：休止之后是新的开始
        if not lyric:
            if head_alive:
                lyric = "-"             # 没字可挂：当上一个字的延音
                continued += 1
            else:
                lyric = filler          # 前面没有字：只能占位
                filled += 1
                head_alive = track_has_chars    # 占位音节自己也能当锚点
        elif lyric != "-":
            head_alive = True
        out.append(Note(start_pos=start, length=end - start,
                        key_number=int(raw.get("pitch") or 60),
                        lyric=lyric))
        prev_end = end
    if stats is not None:
        stats["continued"] = continued
        stats["filler"] = filled
    return out


def _chord_note_objects(voice: Sequence[Mapping[str, Any]], timeline: Timeline, *,
                        language: str, api: Mapping[str, Any],
                        sec_to_sv_tick: Any = None) -> list[Any]:
    Note = api["Note"]
    filler = filler_lyric(language)
    out: list[Any] = []
    for raw in voice:
        s0 = float(raw.get("start") or 0.0)
        s1 = float(raw.get("end") or 0.0)
        if sec_to_sv_tick is not None:
            start, end = sec_to_sv_tick(s0), sec_to_sv_tick(s1)
        else:
            start = to_sv_tick(timeline.sec_to_tick(s0))
            end = to_sv_tick(timeline.sec_to_tick(s1))
        if end <= start:
            continue
        out.append(Note(start_pos=start, length=end - start,
                        key_number=int(raw.get("pitch") or 60), lyric=filler))
    return out


def _tempo_summary_text(tempos: Sequence[Any], tempo_override: Mapping[str, Any]) -> str:
    """生成一句话速度摘要（写进导出统计与批量 `_manifest.json`）。"""
    bpms = [round(float(t.bpm), 2) for t in tempos]
    if not bpms:
        return "—"
    if len(bpms) == 1:
        text = f"{bpms[0]:g} BPM"
    else:
        text = f"{min(bpms):g}–{max(bpms):g} BPM ({len(bpms)}点)"
    scale = float(tempo_override.get("bpm_scale") or 1.0)
    mode = str(tempo_override.get("tempo_mode") or "auto")
    tags: list[str] = []
    if mode == "constant":
        tags.append("恒速锁定")
    elif mode == "segmented":
        tags.append("按段规整")
    if abs(scale - 2.0) < 1e-6:
        tags.append("×2")
    elif abs(scale - 0.5) < 1e-6:
        tags.append("÷2")
    return f"{text} ({' · '.join(tags)})" if tags else text


def build_svp(
    out_dir: str | Path,
    *,
    parts: Sequence[str] = DEFAULT_PARTS,
    options: Mapping[str, Any] | None = None,
    version: str = "1.9",
    tempo_mode: str = "auto",
    bpm_scale: float = 1.0,
    manual_bpm: float | None = None,
) -> tuple[bytes, dict[str, Any]]:
    """编一个 `.svp`，返回 `(文件字节, 统计)`。

    `parts` 是 `SVP_PARTS` 的子集；`options` 是工程的 `job.options`
    （用里面的 `language`）。`tempo_mode` / `bpm_scale` / `manual_bpm` 控制导出速度。
    """
    api = _require_libresvip()
    override = normalize_tempo_override(
        tempo_mode=tempo_mode, bpm_scale=bpm_scale, manual_bpm=manual_bpm,
    )
    out_dir = Path(out_dir)
    project = load_project(out_dir)
    timeline = _timeline(project)
    timeline_block = project.get("timeline") or {}
    options = dict(options or {})
    language = resolve_language(options, out_dir)

    note_window, sec_to_sv_tick, scale_our_tick = _make_tick_mapper(
        timeline_block,
        timeline,
        tempo_mode=override["tempo_mode"],
        bpm_scale=override["bpm_scale"],
        manual_bpm=override["manual_bpm"],
    )
    # 休止阈值按倍率等比缩放（×2 后同样时长占两倍 tick，不应把原本连贯的延音切断）
    gap_limit = max(1, round(CONTINUATION_MAX_GAP * override["bpm_scale"]))

    wanted = [key for key in SVP_PARTS if key in set(parts)]
    tracks: list[Any] = []
    stats: dict[str, Any] = {"parts": wanted, "language": language or "自动",
                             "tracks": [], "notes": 0, "adjust": {}}
    adjust: dict[str, int] = stats["adjust"]

    if "vocal" in wanted:
        notes = _note_objects(_track(project, "vocal"), language=language, api=api,
                              stats=adjust, window_fn=note_window,
                              max_continuation_gap=gap_limit)
        if notes:
            tracks.append(api["SingingTrack"](title="人声", ai_singer_name="",
                                              note_list=notes))
            stats["tracks"].append({"key": "vocal", "title": "人声", "notes": len(notes)})
            stats["notes"] += len(notes)

    if "instrumental" in wanted:
        notes = _note_objects(_track(project, "instrumental"), language=language, api=api,
                              stats=adjust, window_fn=note_window,
                              max_continuation_gap=gap_limit)
        if notes:
            tracks.append(api["SingingTrack"](title="乐器", ai_singer_name="",
                                              note_list=notes))
            stats["tracks"].append({"key": "instrumental", "title": "乐器",
                                    "notes": len(notes)})
            stats["notes"] += len(notes)

    if "chords" in wanted:
        voices = chord_voices(chord_notes(out_dir))
        for index, voice in enumerate(voices, start=1):
            notes = _chord_note_objects(voice, timeline, language=language, api=api,
                                        sec_to_sv_tick=sec_to_sv_tick)
            if not notes:
                continue
            # 第 1 轨是低音（`chord_voices` 按音高从低到高分配）
            title = f"和弦 {index}" + ("（低音）" if index == 1 else "")
            tracks.append(api["SingingTrack"](title=title, ai_singer_name="",
                                              note_list=notes))
            stats["tracks"].append({"key": "chords", "title": title, "notes": len(notes)})
            stats["notes"] += len(notes)

    if not tracks:
        raise ValueError("选中的内容里没有音符，导不出 SVP")

    song_tempos = _tempo_list(
        timeline_block,
        api,
        tempo_mode=override["tempo_mode"],
        bpm_scale=override["bpm_scale"],
        manual_bpm=override["manual_bpm"],
        scale_our_tick=scale_our_tick,
    )
    sv_project = api["Project"](
        version="",
        song_tempo_list=song_tempos,
        time_signature_list=_meter_list(
            timeline_block, api,
            bpm_scale=override["bpm_scale"],
            tempo_mode=override["tempo_mode"],
        ),
        track_list=tracks,
    )
    language_option = api["LanguageOption"]
    compatibility = api["SVProjectVersionCompatibility"]
    vibrato = api["VibratoOption"]
    version_compatibility = {
        "1.9": compatibility.BELOW_1_9_0,
        "1.11": compatibility.BETWEEN_1_10_0_AND_1_11_2,
        "2.0": compatibility.ABOVE_2_0_0,
    }.get(str(version), compatibility.BELOW_1_9_0)

    import tempfile

    with tempfile.TemporaryDirectory(prefix="sheetsage-svp-") as work:
        target = Path(work) / "export.svp"
        api["SynthVStudioConverter"].dump(target, sv_project, {
            "version_compatibility": version_compatibility,
            "vibrato": vibrato.NONE,
            "down_sample": 20,
            "language_override": language_option(sv_language(language)),
        })
        payload = target.read_bytes()

    stats["bytes"] = len(payload)
    stats["version"] = str(version)
    stats["tempo_mode"] = override["tempo_mode"]
    stats["bpm_scale"] = override["bpm_scale"]
    stats["manual_bpm"] = override["manual_bpm"]
    stats["tempo_points"] = len(song_tempos)
    stats["tempo_summary"] = _tempo_summary_text(song_tempos, override)
    if any(adjust.values()):
        stats["warnings"] = [
            "为了让 SVP 里同一条轨不叠音，导的时候挪了/截了/丢了几个音："
            + "、".join(f"{label} {adjust[key]} 个"
                        for key, label in (("shifted", "往后推"), ("trimmed", "截短"),
                                           ("dropped", "丢弃"))
                        if adjust.get(key))
        ]
    return payload, stats


def cache_key(
    parts: Sequence[str],
    version: str,
    options: Mapping[str, Any],
    rev: int = 0,
    *,
    tempo_mode: str = "auto",
    bpm_scale: float = 1.0,
    manual_bpm: float | None = None,
) -> str:
    """同一个选择复用同一份 `.svp`（文件落在工程根目录的 `export/` 下）。

    键里带 `EXPORT_REVISION`：改了编码逻辑（比如"拍号只写变化点"）就让老缓存作废，
    不然已经导出过的工程会一直发旧文件。

    键里还带 `rev`（工程的**产物版本戳** `Job.artifacts_rev`）：重跑过扒谱/歌词之后，
    即使导出选择一模一样，也必须重新生成——不然用户拖进 SynthV 的会是上一版结果。
    """
    override = normalize_tempo_override(
        tempo_mode=tempo_mode, bpm_scale=bpm_scale, manual_bpm=manual_bpm,
    )
    raw = json.dumps({"parts": list(parts), "version": version, "rev": EXPORT_REVISION,
                      "artifacts_rev": int(rev),
                      "language": options.get("language") or "",
                      "tempo_mode": override["tempo_mode"],
                      "bpm_scale": override["bpm_scale"],
                      "manual_bpm": override["manual_bpm"]},
                     ensure_ascii=False, sort_keys=True)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def export_path(job_root: Path, key: str) -> Path:
    target = Path(job_root) / "export"
    target.mkdir(parents=True, exist_ok=True)
    return target / f"{key}.svp"
