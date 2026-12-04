"""歌词识别：Qwen3-ASR + Qwen3-ForcedAligner，按 SheetSage2 的区间切片跑。

为什么要切片
------------
1. **省显存。** 实测峰值随切片长度线性增长（约 10MB/s）：30s → 3.41GB、120s → 4.08GB、
   195s → 5.09GB（模型常驻 3.18GB）。切片后一开始就把上限钉死。
2. **对齐器有长度上限。** 官方文档写"up to 5 minutes"，而样例里 `2020原唱` 是 392s。
   切片是安全路径。
3. **限制最坏延迟。** 同一套参数下有的切片 14s、有的 46s，长音频的方差会放大。

切片的边界直接用 SheetSage2 的 `structure.lab`——段落本来就是音乐上的自然切点。
段落标签会被规范化成中文，相邻同名段先合并（模型的标签是按乐句给的，`verse verse` 到处都是，
见 `sections.py`）；**前奏 / 间奏 / 尾奏一般不唱，可以整段跳过**（`skip_instrumental=True`），
既省时间也省显存。

环境要求
--------
`qwen-asr` 依赖 `transformers==4.57.6`，**和 SheetSage2 要求的版本完全一致**，
所以两个模型可以共存于同一个环境。安装：`pip install qwen-asr`。
"""

from __future__ import annotations

import html
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from .bootstrap import find_ffmpeg
from .sections import canonical_label, is_instrumental, merge_consecutive

#: 单个切片的上限。对齐器官方支持到 5 分钟，但显存和延迟都随长度线性涨，所以卡在 90s。
DEFAULT_MAX_SLICE_SECONDS = 90.0
#: 每秒音频预留的生成 token 数。给太少会截断歌词，给太多会在纯器乐段空转（实测 2048 会让
#: 一段 100s 的切片从 41s 变成 176s）。
DEFAULT_TOKENS_PER_SECOND = 12.0
#: 相邻两字之间允许的最大空白（秒）。超过就**报告**（不判定），让人核对。
#: 慢歌的长句之间本来就有 15s+ 的停顿（实测《相思》19s），所以没法用统一阈值判决。
MAX_CHAR_GAP_SECONDS = 15.0

#: 切片临时目录的前缀。正常结束会自己删；这条只用来清「上次崩掉」留下的。
ASR_WORK_PREFIX = "sheetsage-asr-"

#: 超过这个岁数的临时目录一律当垃圾（一次识别几分钟，6 小时足够宽松）。
ASR_WORK_MAX_AGE_SECONDS = 6 * 3600

_LATIN_LETTER_RE = re.compile(r"[A-Za-z]")
_NON_LATIN_SCRIPT_RE = re.compile(
    r"[\uac00-\ud7a3\u1100-\u11ff\u3130-\u318f\u4e00-\u9fff\u3040-\u30ff]"
)


def _is_pure_latin_text(text: str) -> bool:
    """该行/该段是否为纯英文（含拉丁字母，且不含韩文/汉字/假名）。

    韩英混唱（K-POP）里常有大量纯英文副歌/段落；TIFA 的英文声学对齐与 ARPAbet
    音节切分（`parts`）远准于 Qwen 韩语对齐器，拆开路由可显著提升混唱准确度。
    """
    return bool(_LATIN_LETTER_RE.search(text)) and not bool(_NON_LATIN_SCRIPT_RE.search(text))


def _prune_stale_workdirs(max_age: float = ASR_WORK_MAX_AGE_SECONDS) -> None:
    """清掉上次异常退出留下的切片目录。

    正常路径在 `transcribe_sections` 结尾就删了；这条兜住「进程被杀/异常」的情况，
    否则 %TEMP% 里会攒出一堆几十 MB 的 `sheetsage-asr-*`（本机的 %TEMP% 被指到了
    工程根目录，所以看起来像工程里的垃圾）。
    """
    root = Path(tempfile.gettempdir())
    cutoff = time.time() - max_age
    try:
        for item in root.glob(f"{ASR_WORK_PREFIX}*"):
            if item.is_dir() and item.stat().st_mtime < cutoff:
                shutil.rmtree(item, ignore_errors=True)
    except OSError:
        pass


def _max_char_gap(chars: Sequence["AlignedChar"]) -> tuple[float, int]:
    """相邻字之间的最大空白（秒）及其位置下标（空白起点）。

    返回 `(gap, index)`；`index` 是空白**之后**那个字的下标。`index == 0` 表示空白在
    第一个字之前（前奏），`index == len(chars)` 表示在最后一个字之后（尾奏）——两者都
    无害。只有夹在唱词中间的大空白才说明对齐器漏了音频。
    """
    worst, worst_at = 0.0, 0
    for index, (previous, current) in enumerate(zip(chars, chars[1:]), start=1):
        gap = current.start - previous.end
        if gap > worst:
            worst, worst_at = gap, index
    return worst, worst_at


# --------------------------------------------------------------------- LRC 歌词源
#: LRC 制作名单行的前缀（词/曲/编曲……）——不是唱词。
LRC_META_PREFIXES = ("词", "曲", "编曲", "分轨", "调教", "吉他", "电吉他", "唢呐",
                     "笛箫", "和声", "混音", "协力", "作词", "作曲", "监制", "出品",
                     "PV", "美术", "字幕")
_LRC_TIME = re.compile(r"\[(\d+):(\d+(?:\.\d+)?)\]([^\n]*)")


@dataclass
class LyricLine:
    """LRC 的一句唱词及其行首时间（秒）。"""

    start: float
    text: str


#: TIFA 语言代码 -> 我们的语言名（LRC 模式写进 lyrics.json 的 language_used 用）。
TIFA_TO_LANGUAGE = {
    "zh": "Chinese", "en": "English", "ja": "Japanese",
    "yue": "Cantonese", "ko": "Korean",
    "de": "German", "fr": "French", "it": "Italian",
    "es": "Spanish", "pt": "Portuguese", "ru": "Russian",
}


def parse_lrc(text: str) -> list[LyricLine]:
    """LRC 文本 → 唱词行。过滤三类非唱词行：

    - 演唱者标记（行尾是冒号：`苍穹：`、`星尘infinity Rap：`）；
    - 制作名单（词/曲/编曲……开头）；
    - 标题行（开头一秒内、带 ` - ` 或 `/` 的那一行，如 `将军行 - 忘川风华录/苍穹`）。
    """
    text = html.unescape(text)
    rows: list[LyricLine] = []
    for match in _LRC_TIME.finditer(text):
        when = int(match.group(1)) * 60 + float(match.group(2))
        line = match.group(3).strip()
        if not line or line.endswith("：") or line.endswith(":"):
            continue
        if line.startswith(LRC_META_PREFIXES):
            continue
        if when < 1.0 and (" - " in line or "/" in line):
            continue
        rows.append(LyricLine(when, line))
    rows.sort(key=lambda row: row.start)
    return rows


_LRC_TAG = re.compile(r"^\[[^\]]*\]")


def parse_lyric_text(text: str) -> list[LyricLine]:
    """歌词文件内容 → 行。有时间标签走 LRC 口径；纯 TXT（无时间戳）的行
    `start = -1`——没有可用的行首时间，对齐时按音符起点铺位。

    两种口径都先剥掉行首的 `[标签]`（`[ti:…]` / `[offset:0]` 这类元数据行
    塞进词序里会吃掉开头的音符配额，实测整首错位）、制作名单与演唱者标记行；
    纯 TXT 的第一行若是 `xx - xx` 形态再当标题丢掉（没有时间可判）。
    """
    if _LRC_TIME.search(text):
        return parse_lrc(text)
    rows: list[LyricLine] = []
    for raw in text.splitlines():
        line = _LRC_TAG.sub("", raw).strip()
        if not line or line.endswith(("：", ":")):
            continue
        if line.startswith(LRC_META_PREFIXES):
            continue
        rows.append(LyricLine(-1.0, line))
    if rows and (" - " in rows[0].text or "/" in rows[0].text):
        rows = rows[1:]
    return rows


#: LRC 行内的说话人前缀：`[00:07.95]男：One two three` 里的 `男：`。
#: 不剥掉会被当成歌词挂在音符上（对唱/合唱的 LRC 很常见）。
_SPEAKER_PREFIX = re.compile(
    r"^((?:\s*\[[^\]]*\])*)\s*(?:男|女|合|对唱|合唱|男声|女声|男/女)\s*[：:]\s*")


def strip_speaker_prefix(text: str) -> str:
    """去掉每行开头的 `男：/女：/合：` 这类说话人标注。"""
    # 保留行首的 `[00:07.95]` 时间戳，只删它后面的说话人标注。
    return "\n".join(_SPEAKER_PREFIX.sub(r"\1", line) for line in text.splitlines())


def _decode_entities(text: str) -> str:
    """把 LRC 里的 HTML 实体解回来。

    实测有的 LRC 资源站把整行存成 `&#45432;&#48124;&#51648; @ SM LVYIN Studio`
    这种数字实体（韩文尤其常见），不解码就会当成一串数字挂到音符上。
    """
    if "&" not in text:
        return text
    return html.unescape(text)


def read_lrc(path: str | Path, *, language: str | None = None) -> str:
    """读 LRC 文件，按候选编码试。

    - 中文圈：UTF-8 / GBK / BIG5（原行为）
    - **韩文圈：CP949 / EUC-KR** —— 韩文 LRC 常是 CP949，不试的话会被 GBK 解成
      `雮错拡鞚€` 这种乱码，整首歌词都对不上（实测 DAY BY DAY 文本一致率只有 73.5%）

    `language` 只用来决定**优先顺序**（已知是韩语就先把 CP949 排前面），
    不影响其他语言的现有行为。
    """
    raw = Path(path).read_bytes()
    korean = str(language or "").strip().lower().startswith(("korean", "ko"))
    candidates = ["utf-8-sig"]
    if korean:
        candidates += ["cp949", "euc_kr"]
    candidates += ["gbk", "big5", "shift_jis", "utf-16"]
    for enc in candidates:
        try:
            return strip_speaker_prefix(_decode_entities(raw.decode(enc)))
        except UnicodeDecodeError:
            continue
    return strip_speaker_prefix(_decode_entities(raw.decode("utf-8", errors="replace")))


@dataclass
class Section:
    """一个切片区间（秒）。"""

    start: float
    end: float
    label: str | None = None

    @property
    def seconds(self) -> float:
        return self.end - self.start

    def as_dict(self) -> dict[str, Any]:
        return dict(start=self.start, end=self.end, label=self.label,
                    seconds=round(self.seconds, 3))


@dataclass
class AlignedChar:
    """一个字（或英文词）及其时间。时间是**整首曲**的时间轴。"""

    text: str
    start: float
    end: float
    #: 英文词内部「第二、三…个音节」的起点时刻。用来决定延续标记是 `-`（延长当前
    #: 音节）还是 `+`（进下一个音节）。中日文是空的（一个字就是一个音节）。
    parts: tuple[float, ...] = ()
    #: 对齐器声学置信度（来自 TIFA `similarity` 帧相似度均值；Qwen 路径为 None）。
    confidence: float | None = None

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = dict(text=self.text, start=round(self.start, 3),
                                       end=round(self.end, 3))
        if self.parts:
            payload["parts"] = [round(value, 3) for value in self.parts]
        if self.confidence is not None:
            payload["confidence"] = round(float(self.confidence), 4)
        return payload


#: 零长度字插值：一个字最多摊多宽（秒）。空档再大也不把一个字拉成十几秒。
MAX_REPAIR_CHAR_SECONDS = 1.5

#: 切边区间的边界最多为了一段贴边的人声往外挪多少秒（避免为了一个尾音的「啊」
#: 把整段间奏都拉进识别范围）。
MAX_VOCAL_EXTEND_SECONDS = 12.0

#: 相邻两个音之间超过这么久，就算人声断了，不并成同一句。
VOCAL_PHRASE_GAP_SECONDS = 1.5


def interpolate_degenerate(chars: Sequence["AlignedChar"], *,
                           max_char_seconds: float = MAX_REPAIR_CHAR_SECONDS,
                           ) -> tuple[list["AlignedChar"], int]:
    """把对齐器给不出时间的字（`start == end`）摊到前后两个字之间的空档里。

    对齐器给零长度 = **它没测到这个字的边界**。原来的做法是把它当一个「瞬间」，
    填词时再用 ±容差去窗口里找音——等于把「不知道」编码成一个假位置。实测全语料
    17% 的字是零长度，其中不少会被贪心挂到几秒之后才开始的音上。

    这里改成：连续的一段零长度字，均分在「前一个有长度的字的 end」到「后一个有长度
    的字的 start」之间。它仍然是**估计**，但比「所有不知道的字都堆在一个时刻」更接近
    真实唱法，而且保证了单调、不重叠。

    `max_char_seconds` 是单字上限：空档远大于字数时（实测最长 35.7s 只有一个字），
    锚在左边按上限排，剩下的留作停顿——那种空档多半是间奏，不是这个字拖了 35 秒。

    **只动零长度的字**：有 start/end 的字原样保留（返回的是新列表，不改入参）。
    返回 `(新列表, 修补的字数)`。
    """
    out = [AlignedChar(char.text, char.start, char.end,
                       tuple(getattr(char, "parts", ()) or ()),
                       getattr(char, "confidence", None))
           for char in chars]
    repaired = 0
    index = 0
    while index < len(out):
        if out[index].end > out[index].start + 1e-9:
            index += 1
            continue
        first = index
        while index < len(out) and out[index].end <= out[index].start + 1e-9:
            index += 1
        count = index - first
        left = out[first - 1].end if first else None
        right = out[index].start if index < len(out) else None
        if left is None and right is None:
            # 整首都没有一个有长度的字：只能从第一个字的起点顺排
            left = out[first].start
            right = left + max_char_seconds * count
        elif left is None:
            left = right - max_char_seconds * count
        elif right is None:
            right = left + max_char_seconds * count
        if right <= left:
            # 前后两个有长度的字本身就重叠/相接（不该出现）：给一段最小的槽位
            right = left + 0.1 * count
        step = min((right - left) / count, max_char_seconds)
        for offset in range(count):
            char = out[first + offset]
            char.start = left + step * offset
            char.end = left + step * (offset + 1)
        repaired += count
    return out, repaired


def vocal_phrases(vocals: Sequence[tuple[float, float]], *,
                  max_gap: float = VOCAL_PHRASE_GAP_SECONDS) -> list[tuple[float, float]]:
    """把音符跨度并成「人声句」：间隔 ≤ `max_gap` 的算同一句。"""
    phrases: list[tuple[float, float]] = []
    for start, end in sorted((float(a), float(b)) for a, b in vocals if b > a):
        if phrases and start - phrases[-1][1] <= max_gap:
            phrases[-1] = (phrases[-1][0], max(phrases[-1][1], end))
        else:
            phrases.append((start, end))
    return phrases


def _phrase_edge(phrases: Sequence[tuple[float, float]], point: float,
                 direction: int, max_gap: float) -> float | None:
    """边界 `point` 落在人声里（或贴着人声）时，返回那一句的边缘。"""
    for start, end in phrases:
        if start - 1e-6 <= point <= end + 1e-6:
            return start if direction < 0 else end
    best: float | None = None
    for start, end in phrases:
        gap = point - end if direction < 0 else start - point
        if -1e-6 <= gap <= max_gap:
            best = start if direction < 0 else end
    return best


def widen_to_vocals(sections: Sequence["Section"],
                    vocals: Sequence[tuple[float, float]], *,
                    max_extend: float = MAX_VOCAL_EXTEND_SECONDS,
                    max_gap: float = VOCAL_PHRASE_GAP_SECONDS) -> list["Section"]:
    """切片边界不要切在人声中间。

    典型病例：《爱情转移》`structure.lab` 把 0.01–23.87s 判成前奏，而人声 22.63s
    就进来了——切片正好切在第一句「徘徊过多少橱窗」里面，前 5 个字直接没机会被识别。
    尾奏同理（最后一句的拖音被切掉）。

    规则：**只在「敞口」的那一边挪**。两个相邻切片之间的边界由两份切片共同覆盖，
    切在里面不丢音频，不用动；只有挨着被跳过的器乐段（或全曲首尾）的那一侧，
    边界切进人声才会真的丢东西。

    往外挪的距离同时受三个约束：人声句的边缘、`max_extend`、以及不与相邻切片重叠。
    """
    if not sections or not vocals:
        return list(sections)
    phrases = vocal_phrases(vocals, max_gap=max_gap)
    out = [Section(row.start, row.end, row.label) for row in sections]
    for index, row in enumerate(out):
        open_start = index == 0 or sections[index - 1].end < row.start - 1e-6
        open_end = index == len(out) - 1 or sections[index + 1].start > row.end + 1e-6
        if open_start:
            edge = _phrase_edge(phrases, row.start, -1, max_gap)
            if edge is not None:
                floor = sections[index - 1].end if index else 0.0
                row.start = max(edge, row.start - max_extend, floor)
        if open_end:
            edge = _phrase_edge(phrases, row.end, 1, max_gap)
            if edge is not None:
                ceiling = sections[index + 1].start if index + 1 < len(out) else edge
                row.end = min(edge, row.end + max_extend, max(row.end, ceiling))
    # 两侧同时往同一段间奏里挪会撞上：在那里对半分
    for index in range(len(out) - 1):
        if out[index].end > out[index + 1].start + 1e-6:
            middle = (sections[index].end + sections[index + 1].start) / 2
            out[index].end = middle
            out[index + 1].start = middle
    return [row for row in out if row.end > row.start]


#: 给界面用的语言选项。**空串 = 自动**（不给 language，让模型自己判），
#: 其余是 Qwen3-ASR 的规范语言名。加语言只改这一行。
LANGUAGE_CHOICES: tuple[tuple[str, str], ...] = (
    ("", "自动"),
    ("Chinese", "中文"),
    ("English", "英语"),
    ("Japanese", "日语"),
    ("Cantonese", "粤语"),
    ("Korean", "韩语"),
    ("Spanish", "西班牙语"),
    ("German", "德语"),
    ("Italian", "意大利语"),
    ("French", "法语"),
    ("Portuguese", "葡萄牙语"),
    ("Russian", "俄语"),
)

#: 界面上"自动"的各种写法（含 CLI 里常见的 auto）。
AUTO_LANGUAGE_ALIASES = frozenset({"", "auto", "自动", "none", "null"})


def normalize_language(value: str | None) -> str | None:
    """界面/CLI 的语言取值 -> 传给模型的参数。**返回 None 表示自动**。

    Qwen3-ASR 只在给了具体语言时才把 `language X<asr_text>` 塞进 prompt；不给就自己判
    （结果里的 `result.language` 就是它判出来的语言）。
    """
    if value is None:
        return None
    text = str(value).strip()
    if text.lower() in AUTO_LANGUAGE_ALIASES:
        return None
    # 规范成 "Chinese" 这种首字母大写的写法（cHINese / chinese 都认）
    return text[:1].upper() + text[1:].lower()


def language_choices() -> list[dict[str, str]]:
    return [{"value": value, "label": label} for value, label in LANGUAGE_CHOICES]


@dataclass
class AsrConfig:
    asr_model: str | Path
    aligner_model: str | Path | None = None
    #: 用哪个对齐器出字的时间：`"tifa"`（默认）或 `"qwen"`（和 ASR 一次调用）。
    #: 选了 tifa 但权重不在时**自动退回 qwen**，只是多一条告警——不能因为缺个可选
    #: 模型就把整条歌词链路做死。
    aligner: str = "tifa"
    #: 韩语对齐器选择：`"tifa"`（默认，纯 Python `korean-en` 映射至 ARPAbet，零外部依赖）
    #: 或 `"qwen"`（可选，使用 1.75GB Qwen3-ForcedAligner-0.6B）。
    ko_aligner: str = "tifa"
    #: TIFA 权重（`model.pt`）。只在不空、且 `aligner="tifa"` 时用。
    tifa_model: str | Path | None = None
    tifa_precision: str = "16-mixed"
    language: str | None = "Chinese"
    device: str = "auto"
    dtype: str = "bfloat16"
    max_slice_seconds: float = DEFAULT_MAX_SLICE_SECONDS
    tokens_per_second: float = DEFAULT_TOKENS_PER_SECOND
    max_new_tokens_cap: int = 1024
    #: 可选的显存预算（accelerate 的 `max_memory`，形如 `"5GiB"`）。给了就走
    #: `device_map="auto"`：放不下的层留在**内存**里，前向时临时搬上卡。
    #: 实测 1.7B：预算 3GiB -> 峰值显存 5996->5039MiB、转写 5.6->10.5s；
    #: 预算 2GiB -> 3982MiB、18.4s；识别文本逐字一致。见 `scripts/probe_asr_offload.py`。
    max_vram: str | None = None
    max_ram: str = "96GiB"

    @property
    def uses_tifa(self) -> bool:
        return str(self.aligner or "qwen").strip().lower() == "tifa"

    @property
    def slice_limit(self) -> float:
        """切片上限。TIFA 的上下文约 1 分钟，超过就不保证稳定。"""
        if self.uses_tifa:
            from .tifa_align import MAX_ALIGN_SECONDS

            return min(self.max_slice_seconds, MAX_ALIGN_SECONDS)
        return self.max_slice_seconds


def asr_load_kwargs(config: AsrConfig, dtype: Any,
                    *, device: str | None = None) -> dict[str, Any]:
    """把 `AsrConfig` 折成 `Qwen3ASRModel.from_pretrained` 的参数。

    `qwen_asr` 把不认识的关键字原样转给 `transformers.AutoModel.from_pretrained`，
    所以 accelerate 的 `device_map` / `max_memory` 可以直接用。

    注意 `max_memory` 是**每个模型各自**的上限（ASR 与对齐器是两次 `from_pretrained`）：
    预算必须小于单个模型的权重大小才会真的 offload，否则它会全部放在卡上。
    落到 CPU 时必须跳过 `max_memory={0: ...}`，否则没卡机器照样在 accelerate 里炸。
    """
    target = str(device or config.device)
    kwargs: dict[str, Any] = {"dtype": dtype, "max_inference_batch_size": 1}
    if config.max_vram and not target.startswith("cpu"):
        memory = {0: config.max_vram, "cpu": config.max_ram}
        kwargs["device_map"] = "auto"
        kwargs["max_memory"] = memory
        if config.aligner_model:
            kwargs["forced_aligner"] = str(config.aligner_model)
            kwargs["forced_aligner_kwargs"] = {"dtype": dtype, "device_map": "auto",
                                               "max_memory": memory}
        return kwargs
    kwargs["device_map"] = target
    if config.aligner_model:
        kwargs["forced_aligner"] = str(config.aligner_model)
        kwargs["forced_aligner_kwargs"] = dict(dtype=dtype, device_map=target)
    return kwargs


class JaAlignerMissing(RuntimeError):
    """日文歌，但没装日语对齐器（随包的 TIFA 1.0 没有日语 G2P）。

    这**不是**"少了可选件就降级"的那类问题：硬用 TIFA 只会产出一套没有时间的歌词，
    用户还以为自己成功了。所以直接停，并把补救办法写进错误里（`errors.py` 会翻成
    `E_JA_ALIGNER`，前端显示成一张带操作建议的错误卡）。
    """


@dataclass
class AsrRun:
    """一次歌词识别的结果与开销。"""
    text: str = ""
    chars: list[AlignedChar] = field(default_factory=list)
    language: str | None = None
    sections: list[dict[str, Any]] = field(default_factory=list)
    slices: int = 0
    elapsed_seconds: float = 0.0
    peak_gpu_mib: float = 0.0
    zero_length_chars: int = 0     # 对齐器给不出时间的字数（start == end，插值前）
    repaired_chars: int = 0        # 其中被「摊到空档里」补了位置的字数
    max_gap_seconds: float = 0.0   # 相邻字之间的最大空白（秒）
    max_gap_at: int = 0            # 最大空白在第几个字之前
    text_coverage: float = 1.0     # 拿到时间戳的字数 / 识别出的文本长度
    warnings: list[str] = field(default_factory=list)

    @property
    def zero_length_ratio(self) -> float:
        return self.zero_length_chars / len(self.chars) if self.chars else 0.0

    def as_dict(self) -> dict[str, Any]:
        return dict(text=self.text, language=self.language, slices=self.slices,
                    chars=len(self.chars), elapsed_seconds=round(self.elapsed_seconds, 2),
                    peak_gpu_mib=round(self.peak_gpu_mib, 1),
                    zero_length_chars=self.zero_length_chars,
                    repaired_chars=self.repaired_chars,
                    zero_length_ratio=round(self.zero_length_ratio, 4),
                    max_gap_seconds=round(self.max_gap_seconds, 3),
                    max_gap_at=self.max_gap_at,
                    text_coverage=round(self.text_coverage, 4),
                    sections=self.sections, warnings=self.warnings)


# --------------------------------------------------------------------- 区间
def parsed_sections(text: str) -> list[Section]:
    """`structure.lab` → 段落：标签规范化成中文，**相邻同名合并**。

    模型是按乐句给的标签（`verse verse chorus chorus`），所以"合并"这一步不是修饰而是必需：
    不合并的话一首歌会变成二三十个碎片段，卷帘上全是重复块，切片也会被切碎。
    """
    rows: list[Section] = []
    for line in (text or "").splitlines():
        parts = line.split("\t") if "\t" in line else line.split()
        if len(parts) < 2:
            continue
        try:
            start, end = float(parts[0]), float(parts[1])
        except ValueError:
            continue
        if end > start:
            rows.append(Section(start, end,
                                canonical_label(parts[2] if len(parts) > 2 else None)))
    rows.sort(key=lambda item: item.start)
    return [Section(start, end, label)
            for start, end, label in merge_consecutive(
                [(row.start, row.end, row.label) for row in rows])]


def sections_from_lab(text: str, *, max_seconds: float = DEFAULT_MAX_SLICE_SECONDS,
                      min_seconds: float = 8.0,
                      skip_instrumental: bool = False) -> list[Section]:
    """把 `structure.lab` 变成切片区间：合并同名相邻段 → （可选）跳过器乐段 → 打包 → 超长切开。

    段落边界是音乐上的自然切点，比按固定秒数硬切更不容易切在字中间。

    `skip_instrumental=True` 时先丢掉**前奏 / 间奏 / 尾奏**（一般不唱）再打包：既省时间也省
    显存。注意跳过必须在**打包之前**——打包会把不同标签的段并成一段（label 变 `None`），
    那时就再也分不出哪一段是器乐了。全是器乐段时返回空列表，由调用方决定怎么办。
    """
    rows = parsed_sections(text)
    if not rows:
        return []
    if skip_instrumental:
        rows = [row for row in rows if not is_instrumental(row.label)]
        if not rows:
            return []

    # 相邻的短段攒到一起，避免切出一堆几秒钟的碎片
    packed: list[Section] = []
    for row in rows:
        if packed and packed[-1].seconds + row.seconds <= max_seconds:
            packed[-1].end = row.end
            if packed[-1].label != row.label:
                packed[-1].label = None
        else:
            packed.append(Section(row.start, row.end, row.label))

    # 仍然超长的再按上限切开
    sliced: list[Section] = []
    for row in packed:
        if row.seconds <= max_seconds:
            sliced.append(row)
            continue
        count = int(row.seconds // max_seconds) + 1
        step = row.seconds / count
        for index in range(count):
            sliced.append(Section(row.start + index * step,
                                  min(row.end, row.start + (index + 1) * step), row.label))

    # 丢掉过短的尾巴
    return [s for s in sliced if s.seconds >= min_seconds] or sliced


# --------------------------------------------------------------------- 引擎
class AsrEngine:
    """懒加载的歌词识别引擎。用完记得 `release()` 把显存还回去。"""

    def __init__(self, config: AsrConfig) -> None:
        self.config = config
        self._model = None
        self._tifa = None
        self._workdir: Path | None = None
        self._device: str | None = None

    @property
    def loaded(self) -> bool:
        return self._model is not None

    @property
    def device(self) -> str:
        """实际跑在哪个设备上（未加载时返回配置值）。"""
        return self._device or self.config.device

    def _effective_device(self) -> str:
        if self._device is None:
            from .backend import resolve_device

            self._device = resolve_device(self.config.device)
        return self._device

    def _tifa_precision(self) -> str:
        # CPU 上不走 16-mixed（老 CPU 没有 bf16 指令，且 Lightning 会报混精告警）
        if self._effective_device().startswith("cpu"):
            return "32-true"
        return self.config.tifa_precision

    def load(self) -> "AsrEngine":
        if self._model is not None:
            return self
        import torch
        from qwen_asr import Qwen3ASRModel
        from .backend import bf16_supported

        device = self._effective_device()
        # CPU 统一走 float32（无 AVX512-BF16 的 CPU 上 bfloat16 慢且易炸）；
        # A 卡（ROCm）上 RDNA2 一类没有 bf16 指令：不支持就落 float16（显存一样省一半）。
        name = self.config.dtype
        if device.startswith("cpu"):
            name = "float32"
        elif name == "bfloat16" and not bf16_supported(torch):
            name = "float16"
        dtype = {"bfloat16": torch.bfloat16, "float16": torch.float16,
                 "float32": torch.float32}[name]
        kwargs = asr_load_kwargs(self.config, dtype, device=device)
        self._model = Qwen3ASRModel.from_pretrained(str(self.config.asr_model), **kwargs)
        return self

    def release(self) -> None:
        self._model = None
        if self._tifa is not None:
            self._tifa.release()
            self._tifa = None
        import gc

        gc.collect()
        try:
            import torch

            torch.cuda.empty_cache()
        except Exception:
            pass

    # ------------------------------------------------------------------ 切片
    def _extract(self, audio: str | Path, section: Section, target: Path, *,
                 tifa: bool = False) -> Path:
        ffmpeg = find_ffmpeg()
        if not ffmpeg:
            raise RuntimeError("找不到 ffmpeg，无法切片")
        target.parent.mkdir(parents=True, exist_ok=True)
        # TIFA 的特征是 48k / mel-80（fmax 8k），切到 16k 会先把高频削掉再插值回去
        rate = 48000 if tifa else 16000
        command = [ffmpeg, "-v", "error", "-y", "-ss", f"{section.start:.3f}",
                   "-to", f"{section.end:.3f}", "-i", str(audio),
                   "-ac", "1", "-ar", str(rate), str(target)]
        result = subprocess.run(command, capture_output=True, timeout=300, check=False)
        if result.returncode:
            raise RuntimeError(f"切片失败：{result.stderr.decode(errors='replace')[-300:]}")
        return target

    def _tifa_ready(self) -> tuple[bool, str]:
        """TIFA 权重与依赖都在不在。缺了就退回 Qwen，别让整个歌词阶段失败。"""
        from .tifa_align import default_model_path, ensure_available

        path = Path(self.config.tifa_model) if self.config.tifa_model else default_model_path()
        if not path.is_file():
            return False, (f"没找到 TIFA 权重（{path}），这次退回 Qwen 对齐器；"
                           f"要稳定得多，建议把 models/TIFA-1.0 放进来")
        try:
            ensure_available()
        except ImportError as exc:
            return False, (f"TIFA 的依赖没装全（{exc}），这次退回 Qwen 对齐器；"
                           f"装一下 `g2pflow[lstm]` 和 lightning 就能用")
        return True, ""

    @staticmethod
    def _pick_align_mode(text: str, ko_aligner: str = "tifa") -> str:
        """第一次拿到文字时定语种：
        - 日语：本机有 UniDic+fugashi 时走 TIFA 声学逐拍对齐，否则走 Qwen；
        - 韩语：默认走 TIFA（纯 Python `korean-en`），仅显式选 `ko_aligner="qwen"` 时走 Qwen；
        - 中/粤/英：默认走 TIFA。

        ASR 经常把日文歌判成 Chinese，所以**看字**（假名/谚文）而不是看它报的语言。
        """
        from .tifa_align import guess_language

        script = guess_language(text)
        if script == "ja":
            from .tifa_align import ja_g2p_available

            return "tifa" if ja_g2p_available() else "ja"
        if script == "ko":
            return "ko" if str(ko_aligner or "tifa").strip().lower() == "qwen" else "tifa"
        return "tifa"

    def _qwen_aligner_ready(self) -> bool:
        """Qwen 对齐器权重在不在。它只有日语要用，所以默认档位下通常没有。"""
        model = self.config.aligner_model
        if not model:
            return False
        path = Path(model)
        if path.exists():
            return (path / "config.json").is_file() if path.is_dir() else True
        # 不是本地路径就当作 HuggingFace 仓库 id，交给 transformers 自己判断
        return not path.is_absolute() and "/" not in str(model) and "\\" not in str(model)

    @staticmethod
    def _explode_cjk_items(stamps: Any) -> list[tuple[str, float, float]]:
        """Qwen 对齐器对 CJK/韩文给的是**词**级时间戳，按音节拆开。

        实测韩语 143 个字只回 42 项（≈3 字/词），不拆的话 69% 的字没有时间。
        拉丁词（英文）保持整词，因为挂字层对英文就是按词处理的。
        """
        out: list[tuple[str, float, float]] = []
        for item in stamps or ():
            text = str(getattr(item, "text", "") or "")
            start = float(getattr(item, "start_time", 0.0))
            end = float(getattr(item, "end_time", 0.0))
            latin = any("a" <= ch.lower() <= "z" for ch in text)
            letters = [ch for ch in text if not ch.isspace()]
            if len(letters) > 1 and not latin:
                step = (end - start) / len(letters)
                for index, char in enumerate(letters):
                    out.append((char, start + index * step, start + (index + 1) * step))
            else:
                out.append((text, start, end))
        return out

    @classmethod
    def _chars_from_stamps(cls, stamps: Any, offset: float) -> list[AlignedChar]:
        """Qwen 的 `time_stamps` -> 整首曲时间轴上的字（CJK 词会拆成音节）。"""
        return [AlignedChar(text=text, start=offset + start, end=offset + end)
                for text, start, end in cls._explode_cjk_items(stamps)]

    def _chars_from_stamped(self, stamped: Sequence[tuple[float, Any]]) -> list[AlignedChar]:
        chars: list[AlignedChar] = []
        for offset, stamps in stamped:
            chars.extend(self._chars_from_stamps(stamps, offset))
        return chars

    def _align_with_tifa(self, pending: Sequence[tuple[Path, str, float]],
                         run: AsrRun, requested: str | None,
                         language: str | None = None) -> list[AlignedChar]:
        """把这一段（现在是逐段调用）交给 TIFA，时间换回整首曲的时间轴。

        `language` 由调用方**整首曲定一次**再传进来：逐段各判一次的话，一句英文
        副歌就可能把整段当成 en，标签口径会抖。
        """
        from .tifa_align import TifaAligner, guess_language, tifa_language

        # 用户选的语言优先；但**文字**能推翻它：ASR 会把日文歌判成 Chinese，
        # 界面上的「自动」也会被 config 的默认值顶成 Chinese。假名一出现就该走 ja。
        # 逐段调用时 `language` 由外面整首定一次传进来（见 `transcribe_sections`）。
        joined = "".join(text for _clip, text, _offset in pending)
        if language is None:
            language = tifa_language(requested or "zh")
            script = guess_language(joined)
            if script != "zh" and language == "zh":
                language = script
        if self._tifa is None:
            batch_size = 2 if self.config.max_vram else 4
            self._tifa = TifaAligner(self.config.tifa_model, language=language,
                                     precision=self._tifa_precision(),
                                     batch_size=batch_size)
        else:
            self._tifa.language = language
        charsets = self._tifa.align_many([(clip, text) for clip, text, _ in pending])
        chars: list[AlignedChar] = []
        for (clip, text, offset), spans in zip(pending, charsets):
            if not spans:
                run.warnings.append(f"切片 {offset:.1f}s 起的这段对齐失败（TIFA 没给出边界）")
                continue
            labels = self._labels_for(text, spans, language)
            for index, span in enumerate(spans):
                item_text, start, end = span[0], span[1], span[2]
                parts = span[3] if len(span) > 3 else ()
                confidence = span[4] if len(span) > 4 else None
                label = labels[index] if labels else item_text
                chars.append(AlignedChar(label, offset + start, offset + end,
                                         tuple(offset + value for value in parts),
                                         confidence))
        return chars

    @staticmethod
    def _labels_for(text: str, spans: Sequence, language: str) -> list[str]:
        """用**我们自己的**文本当歌词，TIFA 只提供边界。

        TIFA 的 G2P 前置会 `lowercase` + 去标点，英文词会被改成小写；数量对不上
        （罕见：它可能把缩写拆开）时就退回它给的字面。
        日语直接保留 TIFA 声学解码出的逐拍平假名（与混唱英文词），不要用原汉字覆盖。
        """
        if str(language) in ("ja", "jpn", "ko"):
            return []
        word_lang = language in ("en", "de", "fr", "it", "es", "pt", "ru")
        units = text.split() if word_lang else list(text)
        if word_lang:
            # 识别结果里带标点（"sea,"）和孤立符号（"-" / "+"）的都要清掉：
            # 前者不该进歌词，后者会被误当成一个「词」占掉一个音。
            units = [unit for unit in units if unit not in ("-", "+", "—", "–")]
            units = [unit.strip('.,;:!?"\'()[]{}¿¡«»') for unit in units]
            units = [unit for unit in units if unit]
        return units if len(units) == len(spans) else []

    def _align_lines_with_qwen_aligner(
        self,
        audio: str | Path,
        lines: Sequence[LyricLine],
        *,
        language: str | None,
        sections: Sequence[Section] = (),
        workdir: str | Path | None = None,
    ) -> AsrRun:
        """日语/韩语 LRC：韩/日行用 Qwen 强制对齐器，纯英文行优先路由到 TIFA（`en`）。

        K-POP 等韩英混唱里纯英文句占比很高；若全走 Qwen 韩语对齐器，英文会丢失
        10ms 声学边界与多音节 `parts`，拖累整首准确度（实测 DAY BY DAY 英文精确率
        43.9% → 93.3%）。先跑 TIFA 再释放显存、最后加载 Qwen，避免两个模型同驻显存。
        """
        import tempfile as _tempfile

        name = "日语" if str(language or "").startswith("Jap") else "韩语"
        can_tifa_en = self.config.uses_tifa and self._tifa_ready()[0]

        en_indices: list[int] = []
        qwen_indices: list[int] = []
        for index, line in enumerate(lines):
            text = str(line.text or "").strip()
            if not text:
                continue
            if can_tifa_en and _is_pure_latin_text(text):
                en_indices.append(index)
            else:
                qwen_indices.append(index)

        # 先看配置里有没有对齐器，避免为了报个错还去加载模型。
        if qwen_indices and not self._qwen_aligner_ready():
            raise JaAlignerMissing(
                f"歌词 LRC 是**{name}**，但没装{name}对齐器（随包的 TIFA 不支持{name} G2P）。"
                "双击 02_models.bat，选 2（日语/韩语特供）补下模型，再重跑「识别歌词」。")

        started = time.monotonic()
        work = Path(workdir) if workdir else Path(_tempfile.mkdtemp(prefix=ASR_WORK_PREFIX))
        if workdir is None:
            _prune_stale_workdirs()
        work.mkdir(parents=True, exist_ok=True)
        self._workdir = work

        duration: float | None = None
        try:
            import soundfile as sf

            duration = float(sf.info(str(audio)).duration)
        except Exception:
            duration = None

        target_language = "Japanese" if name == "日语" else "Korean"
        run = AsrRun(text="\n".join(line.text for line in lines), language=language,
                     sections=[s.as_dict() for s in sections])
        per_line: dict[int, list[AlignedChar]] = {}

        try:
            # 1) 纯英文行：先批量走 TIFA（en），拿 10ms 边界 + 英文音节 parts + 置信度
            if en_indices:
                from .tifa_align import TifaAligner

                tifa_jobs: list[tuple[int, Path, str, float]] = []
                for index in en_indices:
                    line = lines[index]
                    text = str(line.text or "").strip()
                    line_end = (lines[index + 1].start if index + 1 < len(lines)
                                else (min(line.start + 15.0, duration)
                                      if duration is not None else line.start + 15.0))
                    clip_start = max(0.0, line.start - 0.1)
                    clip_end = max(min(line_end + 0.05, line.start + 15.0),
                                   line.start + 1.0)
                    if duration is not None:
                        clip_end = min(duration, clip_end)
                    if clip_end - clip_start < 0.3:
                        qwen_indices.append(index)
                        continue
                    clip = self._extract(audio, Section(clip_start, clip_end),
                                         work / f"en-{index:03d}.wav", tifa=True)
                    tifa_jobs.append((index, clip, text, clip_start))
                if tifa_jobs:
                    try:
                        if self._tifa is None:
                            self._tifa = TifaAligner(self.config.tifa_model,
                                                     language="en",
                                                     precision=self._tifa_precision())
                        else:
                            self._tifa.language = "en"
                        charsets = self._tifa.align_many(
                            [(clip, text) for _, clip, text, _ in tifa_jobs]
                        )
                    finally:
                        for _, clip, _, _ in tifa_jobs:
                            clip.unlink(missing_ok=True)
                    for (index, _clip, text, offset), spans in zip(tifa_jobs, charsets):
                        if not spans:
                            qwen_indices.append(index)
                            continue
                        labels = self._labels_for(text, spans, "en")
                        line_chars: list[AlignedChar] = []
                        for k, span in enumerate(spans):
                            item_text, start, end = span[0], span[1], span[2]
                            parts = span[3] if len(span) > 3 else ()
                            confidence = span[4] if len(span) > 4 else None
                            label = labels[k] if labels else item_text
                            line_chars.append(AlignedChar(
                                label, offset + start, offset + end,
                                tuple(offset + value for value in parts),
                                confidence,
                            ))
                        per_line[index] = line_chars
                # 与 Qwen 错峰占显存：释放 TIFA 再加载 Qwen，既省 4G 显存又避免推理降速
                if qwen_indices and self._tifa is not None:
                    self._tifa.release()
                    self._tifa = None

            # 2) 韩语/日语/混唱行（及 TIFA 兜底行）：走 Qwen 强制对齐器，窗口封顶 15s 防间奏漂移
            if qwen_indices:
                if not self._qwen_aligner_ready():
                    raise JaAlignerMissing(
                        f"歌词 LRC 是**{name}**，但没装{name}对齐器（随包的 TIFA 不支持{name} G2P）。"
                        "双击 02_models.bat，选 2（日语/韩语特供）补下模型，再重跑「识别歌词」。")
                self.load()
                aligner = getattr(self._model, "forced_aligner", None)
                if aligner is None:
                    raise JaAlignerMissing(
                        f"歌词 LRC 是**{name}**，但没装{name}对齐器（随包的 TIFA 不支持{name} G2P）。"
                        "双击 02_models.bat，选 2（日语/韩语特供）补下模型，再重跑「识别歌词」。")
                for index in sorted(set(qwen_indices)):
                    line = lines[index]
                    text = str(line.text or "").strip()
                    if not text:
                        continue
                    end = (lines[index + 1].start if index + 1 < len(lines)
                           else line.start + 12.0)
                    clip_start = max(0.0, line.start - 0.15)
                    clip_end = max(min(end + 0.10, line.start + 15.0),
                                   line.start + 0.5)
                    if duration is not None:
                        clip_end = min(duration, clip_end)
                    window = Section(clip_start, max(clip_start + 0.2, clip_end))
                    clip = self._extract(audio, window, work / f"l{index:03d}.wav", tifa=False)
                    try:
                        results = aligner.align(str(clip), text, [target_language])
                    except Exception as exc:              # noqa: BLE001 - 单行失败不拖垮整首
                        run.warnings.append(f"第 {index + 1} 行对齐失败：{type(exc).__name__}: {exc}")
                        results = []
                    finally:
                        clip.unlink(missing_ok=True)
                    per_line[index] = [
                        AlignedChar(item_text, window.start + start, window.start + end)
                        for item_text, start, end in self._explode_cjk_items(
                            results[0].items if results else ())
                    ]
        finally:
            if workdir is None:
                shutil.rmtree(work, ignore_errors=True)

        chars: list[AlignedChar] = []
        for index in range(len(lines)):
            chars.extend(per_line.get(index, ()))
        run.chars = chars
        run.slices = len(per_line)
        run.elapsed_seconds = time.monotonic() - started
        run.zero_length_chars = sum(1 for c in chars if c.end <= c.start + 1e-9)
        if run.zero_length_chars:
            run.chars, run.repaired_chars = interpolate_degenerate(run.chars)
        return run

    # ------------------------------------------------------------------ LRC 路由
    def _lrc_route(self, text: str, language: str | None) -> tuple[str, str]:
        """带时间戳的 LRC 该走哪套对齐：`(kind, tifa 语言码)`。

        `kind == "tifa"` 只要随包的小模型（40M）；`kind == "qwen"` 要对齐器，而它**挂在
        ASR 模型里**（`_model.forced_aligner`）——所以这个判断决定了"要不要加载 6.3G"。
        """
        from .tifa_align import guess_language, tifa_language

        wanted = normalize_language(self.config.language if language is None else language)
        sticky = tifa_language(wanted or "zh")
        script = guess_language(text or "")
        if sticky == "zh" and script != "zh":
            sticky = script
        if sticky == "ja":
            from .tifa_align import ja_g2p_available

            if ja_g2p_available():
                return "tifa", sticky          # 本机有 UniDic + fugashi：日语走 TIFA 声学逐拍对齐
        if sticky == "ko":
            if str(self.config.ko_aligner or "tifa").strip().lower() != "qwen":
                return "tifa", sticky          # 韩语默认走 TIFA（纯 Python korean-en）
            return "qwen", sticky
        return ("qwen" if sticky == "ja" else "tifa"), sticky

    def lrc_aligner_kind(self, text: str, language: str | None = None) -> str:
        """`"tifa"` / `"qwen"`：见 :meth:`_lrc_route`。

        **给 runner 用**：中/英/粤的 LRC 不必加载识别模型（批量导入时每首省一次
        6.3G 加载 + 一次卸载）；日/韩仍然要，因为对齐器在 ASR 模型里。
        """
        return self._lrc_route(text, language)[0]

    def alignment_ready(self) -> tuple[bool, str]:
        """TIFA（逐行对齐那个 40M 小模型）在不在；不在时给一句人话原因。"""
        return self._tifa_ready()

    def _transcribe_with_lrc(
        self,
        audio: str | Path,
        sections: Sequence[Section],
        lines: Sequence[LyricLine],
        *,
        language: str | None,
        progress: Any = None,
        on_slice: Any = None,
        workdir: str | Path | None = None,
    ) -> AsrRun:
        """LRC 歌词源：官方词按段落喂 TIFA 强制对齐，**不做语音识别**。

        字是官方词、时间是 TIFA 测的；没有 LRC 行的段落直接跳过（那里本来就
        不唱），识别模型与 Qwen 对齐器都不用加载。
        """
        from .tifa_align import guess_language, tifa_language

        started = time.monotonic()
        import torch

        wanted_language = (normalize_language(self.config.language)
                           if language is None else normalize_language(language))
        joined = "\n".join(line.text for line in lines)
        kind, sticky = self._lrc_route(joined, language)
        if kind == "qwen":
            # TIFA 1.0 没有日语/韩语 G2P；改用 Qwen 强制对齐器（支持 ja/ko）。
            return self._align_lines_with_qwen_aligner(
                audio, lines,
                language=wanted_language or ("Japanese" if sticky == "ja" else "Korean"),
                sections=sections, workdir=workdir)
        run = AsrRun(sections=[s.as_dict() for s in sections],
                     language=TIFA_TO_LANGUAGE.get(sticky), text=joined)
        if lines[0].start >= 0:
            run.warnings.append(f"歌词源：LRC（{len(lines)} 行），官方词逐行对齐，未做语音识别")
        else:
            run.warnings.append(
                f"歌词源：TXT（{len(lines)} 行，无时间戳）——行序按段落时长均分，"
                "行内位置是估的；想要逐行精确对齐请用带时间戳的 LRC")
        if torch.cuda.is_available():
            torch.cuda.reset_peak_memory_stats()

        ready, reason = self._tifa_ready()
        if not ready:
            raise RuntimeError("LRC 对齐需要 TIFA 但它不可用：" + reason)

        work = Path(workdir) if workdir else Path(tempfile.mkdtemp(prefix=ASR_WORK_PREFIX))
        if workdir is None:
            _prune_stale_workdirs()
        work.mkdir(parents=True, exist_ok=True)
        self._workdir = work

        # LRC 带时间戳 → **逐行对齐**：每行文本只对它自己那段时间窗的音频。
        # 行首时间是 LRC 的权威锚点（合成歌尤其准），词不可能跨行泄漏，和声/间奏
        # 也干扰不到行内的 Viterbi——整段喂的话实测会漂出半个行（行对位 70%）。
        # TXT（无时间戳）不走这里：它在调用方先跑一遍识别拿时间轴，再按字符
        # 位置替换字面（见 lyrics.retime_lines_by_chars）。
        import soundfile as sf

        duration = float(sf.info(str(audio)).duration)
        pending: list[tuple[Path, str, float]] = []
        for index, line in enumerate(lines):
            # 行窗：到下一行开头为止；行间空隙太大（桥段）就封顶 15s——
            # 拿着一行词对 30s 的伴奏，Viterbi 会漂到没词的地方去。
            line_end = (lines[index + 1].start if index + 1 < len(lines)
                        else min(line.start + 15.0, duration))
            clip_start = max(0.0, line.start - 0.1)
            clip_end = min(duration, max(min(line_end + 0.05, line.start + 15.0),
                                         line.start + 1.0))
            if clip_end - clip_start < 0.3:
                continue
            clip = work / f"lrc-{index:03d}.wav"
            self._extract(audio, Section(clip_start, clip_end), clip, tifa=True)
            pending.append((clip, line.text, clip_start))
            if progress:
                progress({"stage": "asr", "index": index + 1, "total": len(lines),
                          "start": line.start, "end": line_end})
        try:
            if progress:
                progress({"stage": "asr", "index": len(lines), "total": len(lines),
                          "start": lines[-1].start, "end": sections[-1].end if sections else 0.0})
            run.chars.extend(self._align_with_tifa(pending, run, wanted_language, sticky))
            run.slices = len(pending)
            if on_slice is not None and run.chars:
                on_slice(run, len(lines), len(lines))
        finally:
            for clip, _text, _offset in pending:
                clip.unlink(missing_ok=True)
            if workdir is None:
                shutil.rmtree(work, ignore_errors=True)

        run.elapsed_seconds = time.monotonic() - started
        if torch.cuda.is_available():
            run.peak_gpu_mib = torch.cuda.max_memory_allocated() / 1024**2
        run.zero_length_chars = sum(1 for c in run.chars if c.end <= c.start + 1e-9)
        if run.zero_length_chars:
            run.chars, run.repaired_chars = interpolate_degenerate(run.chars)
        if run.zero_length_ratio > 0.1:
            run.warnings.append(
                f"{run.zero_length_chars}/{len(run.chars)} 个字没有可用时间戳"
                f"（{run.zero_length_ratio:.0%}），已按前后空档均分补位置")
        run.max_gap_seconds, gap_at = _max_char_gap(run.chars)
        run.max_gap_at = gap_at
        text_chars = len("".join(joined.split()))
        run.text_coverage = len(run.chars) / text_chars if text_chars else 1.0
        if not run.chars:
            run.warnings.append("LRC 对齐没有拿到任何时间戳")
        return run

    def transcribe_sections(
        self,
        audio: str | Path,
        sections: Sequence[Section],
        *,
        progress: Any = None,
        on_slice: Any = None,
        language: str | None = None,
        workdir: str | Path | None = None,
        lyrics_source: str | Sequence[LyricLine] | None = None,
    ) -> AsrRun:
        """按区间逐段识别，把每段的时间戳换算回整首曲的时间轴。

        ``on_slice(run, done, total)`` 在**每段结束后**回调，拿到的是已经累积的 run。
        WebUI 用它把"已经识别出来的歌词行"实时推给界面（模型逐段出结果，用户不必等全曲）。

        ``language`` 可以按次覆盖配置里的语言；``None`` 表示**自动**（让模型自己判）。
        不传则用 `config.language`。

        ``lyrics_source``：官方歌词（LRC 文本/文件内容，或已解析的
        :class:`LyricLine` 列表）。给了就**不做语音识别**——把官方词按行喂给
        TIFA 强制对齐，拿到的字是正确的词、时间是 TIFA 测的。适用于识别文本
        靠不住的歌（文言词/合成人声/强伴奏）：实测《将军行》ASR 行相似度只有
        0.30，换官方词后字面全对。段落里没有 LRC 行的区间直接跳过（那里本来就
        不唱），识别模型完全不用加载。
        """
        if not sections:
            return AsrRun(warnings=["没有可用的区间"])
        if lyrics_source is not None:
            lines = (parse_lyric_text(lyrics_source) if isinstance(lyrics_source, str)
                     else list(lyrics_source))
            if not lines:
                return AsrRun(warnings=["LRC 里没有解析出唱词行"])
            return self._transcribe_with_lrc(audio, sections, lines, language=language,
                                             progress=progress, on_slice=on_slice,
                                             workdir=workdir)
        self.load()
        import torch

        wanted_language = (normalize_language(self.config.language)
                           if language is None else normalize_language(language))
        run = AsrRun(sections=[s.as_dict() for s in sections])
        started = time.monotonic()
        if torch.cuda.is_available():
            torch.cuda.reset_peak_memory_stats()

        work = Path(workdir) if workdir else Path(tempfile.mkdtemp(prefix=ASR_WORK_PREFIX))
        if workdir is None:
            _prune_stale_workdirs()
        work.mkdir(parents=True, exist_ok=True)
        self._workdir = work

        tifa_mode = self.config.uses_tifa
        if tifa_mode:
            ready, reason = self._tifa_ready()
            if not ready:
                # 缺可选模型不能把整条链路做死：退回 Qwen，并让用户在详情里看到原因
                run.warnings.append(reason)
                tifa_mode = False
        #: 逐段对齐：`unknown` → 还没遇到带文字的切片；`tifa` 边走边出；
        #: `ja`/`ko` 表示曲目含需走 Qwen 时间戳的切片（纯英文切片仍优先走 TIFA `en`）。
        mode = "unknown"
        # **日语/韩语专用**：
        # - 日语：本机具备 UniDic(或 unidic-lite) + fugashi 时走 TIFA 声学逐拍对齐；
        # - 韩语：默认走 TIFA（纯 Python korean-en 映射至 ARPAbet），仅显式选 ko_aligner="qwen" 时走 Qwen。
        if tifa_mode and wanted_language in ("Japanese", "Korean"):
            from .tifa_align import ja_g2p_available

            if wanted_language == "Japanese" and ja_g2p_available():
                run.warnings.append("日语：使用本地 UniDic 词典，TIFA 声学逐拍对齐")
            elif wanted_language == "Korean" and str(self.config.ko_aligner or "tifa").strip().lower() != "qwen":
                run.warnings.append("韩语：使用 TIFA 近似音素对齐（korean-en，零外部依赖）")
            else:
                name = "日语" if wanted_language == "Japanese" else "韩语"
                if not self._qwen_aligner_ready():
                    raise JaAlignerMissing(
                        f"这首歌指定为{name}且选择了 Qwen 对齐器，但本机未安装 Qwen 对齐器模型。"
                        "双击 02_models.bat，选 2 下载 Qwen 对齐器，或切回默认 TIFA 再重跑「识别歌词」。")
                mode = "ja" if wanted_language == "Japanese" else "ko"
                run.warnings.append(f"{name}：本次使用 Qwen 对齐器（纯英文段落仍走 TIFA）")
        #: 整首曲定一次的 TIFA 语种（见下面的 sticky_lang）
        sticky_lang: str | None = None
        #: TIFA 批处理队列：积攒 (clip, text, start, lang) 一起对齐，省掉每段重建 pl.Trainer 的开销。
        tifa_pending: list[tuple[Path, str, float, str]] = []
        tifa_batch = 2 if self.config.max_vram else 4
        has_inline_aligner = getattr(self._model, "forced_aligner", None) is not None

        def flush_tifa() -> None:
            if not tifa_pending:
                return
            try:
                # 正常全曲同一语言；若混唱切了语言，按当前语言分组批跑保持顺序
                start_idx = 0
                while start_idx < len(tifa_pending):
                    batch_lang = tifa_pending[start_idx][3]
                    end_idx = start_idx + 1
                    while end_idx < len(tifa_pending) and tifa_pending[end_idx][3] == batch_lang:
                        end_idx += 1
                    chunk = [(clip, text, offset)
                             for clip, text, offset, _ in tifa_pending[start_idx:end_idx]]
                    run.chars.extend(
                        self._align_with_tifa(chunk, run, wanted_language, batch_lang))
                    start_idx = end_idx
            finally:
                for clip, _text, _offset, _lang in tifa_pending:
                    clip.unlink(missing_ok=True)
                tifa_pending.clear()

        def qwen_stamps(clip: Path, text: str, align_lang: str, existing: Any) -> Any:
            if existing is not None:
                return existing
            aligner = getattr(self._model, "forced_aligner", None)
            if aligner is None or not text:
                return existing
            try:
                aligned = aligner.align(str(clip), text, [align_lang])
                return aligned[0] if isinstance(aligned, (list, tuple)) and aligned else aligned
            except Exception as exc:                  # noqa: BLE001 - 单段对齐失败不拖垮整首
                run.warnings.append(f"Qwen 对齐失败：{type(exc).__name__}: {str(exc)[:160]}")
                return None

        try:
            for index, section in enumerate(sections):
                if progress:
                    progress({"stage": "asr", "index": index + 1, "total": len(sections),
                              "start": section.start, "end": section.end})
                clip = self._extract(audio, section, work / f"slice-{index:03d}.wav",
                                     tifa=tifa_mode)
                # **跳过冗余 Qwen 对齐**：只要 TIFA 接管且当前并非已确认的 Qwen 独占曲目，
                # 就先不跑 Qwen3-ForcedAligner；真遇到日/韩片段再按需补对齐（mock 模型无
                # forced_aligner 时维持按语言预取时间戳的兼容行为）。
                want_timestamps = (
                    self.config.aligner_model is not None
                    and (
                        not tifa_mode
                        or (not has_inline_aligner and (
                            mode in ("ja", "ko")
                            or wanted_language in (None, "Japanese", "Korean")
                        ))
                    )
                )
                tokens = int(min(self.config.max_new_tokens_cap,
                                 max(64, section.seconds * self.config.tokens_per_second)))
                # 两次尝试（带/不带 max_new_tokens）都要被同一个 except 兜住：
                # 把重试写在 `except TypeError:` 里面的话，**重试自己抛的异常会逃出去**，
                # 变成整个任务的失败，而不是"这一段没识别出来"的告警。实测踩过：
                # 空切片会让第二次调用抛 RuntimeError，直接从 transcribe_sections 冒出去。
                try:
                    try:
                        results = self._model.transcribe(
                            audio=str(clip), language=wanted_language,
                            return_time_stamps=want_timestamps, max_new_tokens=tokens)
                    except TypeError:
                        # 某些版本不接受 max_new_tokens
                        results = self._model.transcribe(
                            audio=str(clip), language=wanted_language,
                            return_time_stamps=want_timestamps)
                except Exception as exc:
                    clip.unlink(missing_ok=True)
                    run.warnings.append(
                        f"切片 {section.start:.1f}-{section.end:.1f}s 识别失败："
                        f"{type(exc).__name__}: {str(exc)[:160]}")
                    continue

                result = results[0] if isinstance(results, (list, tuple)) else results
                text = (getattr(result, "text", "") or "").strip()
                run.language = run.language or getattr(result, "language", None)
                run.slices += 1
                if text:
                    run.text += text
                stamps = getattr(result, "time_stamps", None)
                if tifa_mode:
                    if text:
                        # **每段实时检查语种**：避免英文开头的韩语歌（如 K-POP）在首段把 mode
                        # 锁死成 tifa，导致后面出现的韩文段被喂给 TIFA 吞字；同时纯英文段保留 TIFA。
                        slice_mode = self._pick_align_mode(text, self.config.ko_aligner)
                        if slice_mode in ("ja", "ko"):
                            flush_tifa()            # 先把前面攒的 TIFA 段写进 chars，保证时间单调
                            mode = slice_mode
                            name = "日语" if slice_mode == "ja" else "韩语"
                            align_lang = "Japanese" if slice_mode == "ja" else "Korean"
                            if not self._qwen_aligner_ready():
                                raise JaAlignerMissing(
                                    f"识别出来是**{name}**，但没装{name}对齐器（随包的 TIFA 不支持{name}）。"
                                    "双击 02_models.bat，选 2（日语/韩语特供）补下模型，再重跑「识别歌词」。")
                            if not run.warnings or f"{name}：" not in "".join(run.warnings):
                                run.warnings.append(f"{name}：TIFA 不支持{name} G2P，这次用 Qwen 对齐器")
                            stamps = qwen_stamps(clip, text, align_lang, stamps)
                            run.chars.extend(self._chars_from_stamps(stamps, section.start))
                            clip.unlink(missing_ok=True)
                        elif mode in ("ja", "ko"):
                            if _is_pure_latin_text(text):
                                # 韩/日混唱里的纯英文段：单独走 TIFA `en`（不走 Qwen 粗对齐）；
                                # 若 TIFA 没给出边界再按需补 Qwen 兜底，保证不丢词。
                                flush_tifa()
                                en_chars = self._align_with_tifa(
                                    [(clip, text, section.start)], run, wanted_language, "en"
                                )
                                if en_chars:
                                    run.chars.extend(en_chars)
                                else:
                                    align_lang = "Japanese" if mode == "ja" else "Korean"
                                    stamps = qwen_stamps(clip, text, align_lang, stamps)
                                    run.chars.extend(self._chars_from_stamps(stamps, section.start))
                                clip.unlink(missing_ok=True)
                            else:
                                flush_tifa()
                                align_lang = "Japanese" if mode == "ja" else "Korean"
                                stamps = qwen_stamps(clip, text, align_lang, stamps)
                                run.chars.extend(self._chars_from_stamps(stamps, section.start))
                                clip.unlink(missing_ok=True)
                        else:
                            if mode == "unknown":
                                mode = slice_mode
                            if sticky_lang is None:
                                # 整首曲定一次语种，避免"一句英文把整段判成 en"
                                from .tifa_align import guess_language, tifa_language

                                asr_reported = getattr(result, "language", None)
                                sticky_lang = tifa_language(wanted_language or asr_reported or "zh")
                                script = guess_language(text)
                                if script != "zh" and sticky_lang == "zh":
                                    sticky_lang = script
                                # 拉丁欧语文本若 ASR 明确报出具体语种（German/French/…），优先采信
                                if wanted_language is None and asr_reported:
                                    rep_code = tifa_language(asr_reported, default="")
                                    if rep_code in ("de", "fr", "it", "es", "pt", "ru") and script in (
                                        "en", "de", "fr", "it", "es", "pt", "ru"
                                    ):
                                        sticky_lang = rep_code
                            tifa_pending.append((clip, text, section.start, sticky_lang))
                            if len(tifa_pending) >= tifa_batch:
                                flush_tifa()
                    else:
                        clip.unlink(missing_ok=True)
                else:
                    run.chars.extend(self._chars_from_stamps(stamps, section.start))
                    clip.unlink(missing_ok=True)
                if on_slice is not None:
                    on_slice(run, index + 1, len(sections))
            if tifa_pending:
                flush_tifa()
                if on_slice is not None:
                    on_slice(run, len(sections), len(sections))
        finally:
            for clip, _text, _offset, _lang in tifa_pending:
                clip.unlink(missing_ok=True)
            tifa_pending.clear()

        run.elapsed_seconds = time.monotonic() - started
        if torch.cuda.is_available():
            run.peak_gpu_mib = torch.cuda.max_memory_allocated() / 1024**2
        run.zero_length_chars = sum(1 for c in run.chars if c.end <= c.start + 1e-9)
        if run.zero_length_chars:
            # 对齐器给不出时间 ≠ 这个字不存在。先按前后空档把它摊开，再交给填词：
            # 填词拿到的不再是「一堆挤在同一瞬间的字」，而是单调、不重叠、有长度的时间。
            run.chars, run.repaired_chars = interpolate_degenerate(run.chars)
        if run.zero_length_ratio > 0.1:
            # 实测《光芒》有 20% 的字拿不到时间。这不影响"识别出什么词"，
            # 但会直接影响填词——这些字没有自己的边界，只能按前后空档估位置。
            run.warnings.append(
                f"{run.zero_length_chars}/{len(run.chars)} 个字没有可用时间戳"
                f"（{run.zero_length_ratio:.0%}），已按前后空档均分补位置"
                f"（这类位置是估的，不是测的）")
        # 两种对齐质量信号，都**只报告、不判定**（报告进 lyrics.json / summary）：
        #   1. 唱词中间的最大空白。前奏/间奏/长句之间本来就有空白，没法用统一阈值区分
        #      "正常停顿"和"对齐器漏了音频"——实测《相思》慢歌有 19s 的正常停顿，
        #      《皮囊》则出现 37.9s 的异常跳变（第一个字 10.4s、第二个字 48.4s）。
        #   2. 拿到时间戳的字数 / 识别出的文本长度。
        # 需要判断"这份时间戳能不能用"时，把这两个数和填词指标一起看（见
        # `scripts/check_pipeline_contract.py`）。
        run.max_gap_seconds, gap_at = _max_char_gap(run.chars)
        run.max_gap_at = gap_at
        text_chars = len("".join((run.text or "").split()))
        run.text_coverage = len(run.chars) / text_chars if text_chars else 1.0
        if run.max_gap_seconds > MAX_CHAR_GAP_SECONDS and gap_at > 1:
            run.warnings.append(
                f"唱词中间有 {run.max_gap_seconds:.1f}s 的空白（第 {gap_at + 1} 个字之前）："
                f"慢歌的长句停顿是正常的，但这么大的跳变也可能是对齐器漏了一段音频，"
                f"核对填词结果时留意")
        if not run.chars and (self.config.aligner_model or tifa_mode):
            run.warnings.append("没有拿到任何时间戳")
        if workdir is None:
            # 自己建的临时目录自己收：切片 wav 一首歌能到几十 MB，不收会在
            # %TEMP%（本机被指到了工程根目录）里堆成一片 `sheetsage-asr-*`。
            shutil.rmtree(work, ignore_errors=True)
        return run
