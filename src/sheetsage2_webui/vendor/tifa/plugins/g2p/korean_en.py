"""Pure-Python Korean Hangul -> English ARPAbet (`en/`) approximate G2P converter for TIFA.

TIFA 1.0 ships acoustic embeddings for `zh` / `yue` / `ja` / `en` (no native `ko`).
Because Hangul syllables (U+AC00..U+D7A3) decompose algorithmically into
Initial + Vowel + Final (받침) and ARPAbet (`en/`) covers all 7 Korean codas
(`k, n, t, l, m, p, ng`), mapping decomposed Hangul (with basic liaison and
nasalization) into `en/` phonemes yields 10ms Viterbi alignment with zero
external dependencies while keeping original Hangul characters as word labels
and letting K-POP English words pass through to the native `en` LSTM converter.
"""
from __future__ import annotations

from g2pflow.converters.base import Converter, G2PGroup, G2PReading, G2PWord
from g2pflow.converters.text import find_run
from g2pflow.registry import converter

_INITIALS = (
    "ㄱ", "ㄲ", "ㄴ", "ㄷ", "ㄸ", "ㄹ", "ㅁ", "ㅂ", "ㅃ", "ㅅ",
    "ㅆ", "ㅇ", "ㅈ", "ㅉ", "ㅊ", "ㅋ", "ㅌ", "ㅍ", "ㅎ",
)
_VOWELS = (
    "ㅏ", "ㅐ", "ㅑ", "ㅒ", "ㅓ", "ㅔ", "ㅕ", "ㅖ", "ㅗ", "ㅘ",
    "ㅙ", "ㅚ", "ㅛ", "ㅜ", "ㅝ", "ㅞ", "ㅟ", "ㅠ", "ㅡ", "ㅢ", "ㅣ",
)
_FINALS = (
    "", "ㄱ", "ㄲ", "ㄳ", "ㄴ", "ㄵ", "ㄶ", "ㄷ", "ㄹ", "ㄺ",
    "ㄻ", "ㄼ", "ㄽ", "ㄾ", "ㄿ", "ㅀ", "ㅁ", "ㅂ", "ㅄ", "ㅅ",
    "ㅆ", "ㅇ", "ㅈ", "ㅊ", "ㅋ", "ㅌ", "ㅍ", "ㅎ",
)

# 复合收音连音到下一字零声母 ㅇ 时的拆分：(前字保留, 移到后字声母)
_LIAISON_SPLIT: dict[str, tuple[str, str]] = {
    "ㄳ": ("ㄱ", "ㅅ"), "ㄵ": ("ㄴ", "ㅈ"), "ㄶ": ("ㄴ", "ㅇ"),
    "ㄺ": ("ㄹ", "ㄱ"), "ㄻ": ("ㄹ", "ㅁ"), "ㄼ": ("ㄹ", "ㅂ"),
    "ㄽ": ("ㄹ", "ㅅ"), "ㄾ": ("ㄹ", "ㅌ"), "ㄿ": ("ㄹ", "ㅍ"),
    "ㅀ": ("ㄹ", "ㅇ"), "ㅄ": ("ㅂ", "ㅅ"),
}

# 韩语 7 个收音代表音（받침 대표음）
_CODA_NEUTRAL: dict[str, str] = {
    "": "",
    "ㄱ": "k", "ㄲ": "k", "ㅋ": "k", "ㄳ": "k", "ㄺ": "k",
    "ㄴ": "n", "ㄵ": "n", "ㄶ": "n",
    "ㄷ": "t", "ㅅ": "t", "ㅆ": "t", "ㅈ": "t", "ㅊ": "t", "ㅌ": "t", "ㅎ": "t",
    "ㄹ": "l", "ㄼ": "l", "ㄽ": "l", "ㄾ": "l", "ㅀ": "l",
    "ㅁ": "m", "ㄻ": "m",
    "ㅂ": "p", "ㅍ": "p", "ㅄ": "p", "ㄿ": "p",
    "ㅇ": "ng",
}

_EN_INI: dict[str, tuple[str, ...]] = {
    "ㄱ": ("g",), "ㄲ": ("k",), "ㄴ": ("n",), "ㄷ": ("d",), "ㄸ": ("t",),
    "ㄹ": ("l",), "ㅁ": ("m",), "ㅂ": ("b",), "ㅃ": ("p",), "ㅅ": ("s",),
    "ㅆ": ("s",), "ㅇ": (), "ㅈ": ("jh",), "ㅉ": ("ch",), "ㅊ": ("ch",),
    "ㅋ": ("k",), "ㅌ": ("t",), "ㅍ": ("p",), "ㅎ": ("hh",),
}
_EN_VOW: dict[str, tuple[str, ...]] = {
    "ㅏ": ("aa",), "ㅐ": ("eh",), "ㅑ": ("y", "aa"), "ㅒ": ("y", "eh"),
    "ㅓ": ("ah",), "ㅔ": ("eh",), "ㅕ": ("y", "ah"), "ㅖ": ("y", "eh"),
    "ㅗ": ("ow",), "ㅘ": ("w", "aa"), "ㅙ": ("w", "eh"), "ㅚ": ("w", "eh"),
    "ㅛ": ("y", "ow"), "ㅜ": ("uw",), "ㅝ": ("w", "ah"), "ㅞ": ("w", "eh"),
    "ㅟ": ("w", "iy"), "ㅠ": ("y", "uw"), "ㅡ": ("uh",), "ㅢ": ("uh", "iy"),
    "ㅣ": ("iy",),
}
_EN_CODA: dict[str, tuple[str, ...]] = {
    "": (), "k": ("k",), "n": ("n",), "t": ("t",), "l": ("l",),
    "m": ("m",), "p": ("p",), "ng": ("ng",),
}
_PALATAL_VOWELS = frozenset({"ㅣ", "ㅑ", "ㅕ", "ㅛ", "ㅠ", "ㅒ", "ㅖ", "ㅟ"})


def is_hangul_syllable(ch: str) -> bool:
    return "\uAC00" <= ch <= "\uD7A3"


def decompose_hangul_run(text: str) -> list[tuple[str, str, str, str]]:
    """把连续韩文谚文拆成 `[(原字, 初声, 中声, 终声代表音)]`，含基础连音与鼻音化。"""
    raw: list[list[str]] = []
    for ch in text:
        code = ord(ch) - 0xAC00
        ini = _INITIALS[code // 588]
        vow = _VOWELS[(code % 588) // 28]
        fin = _FINALS[code % 28]
        raw.append([ch, ini, vow, fin])

    # 1) 连音（연음）：前字收音（非 ㅇ/ㅎ）遇后字零声母 ㅇ 时移作后字声母
    for i in range(len(raw) - 1):
        fin = raw[i][3]
        nxt_ini = raw[i + 1][1]
        if fin and fin not in ("ㅇ", "ㅎ") and nxt_ini == "ㅇ":
            if fin in _LIAISON_SPLIT:
                keep, move = _LIAISON_SPLIT[fin]
                raw[i][3] = keep
                raw[i + 1][1] = move
            else:
                raw[i][3] = ""
                raw[i + 1][1] = fin

    # 2) 收音代表音化 + 基础鼻音化（k/t/p + ㄴ/ㅁ -> ng/n/m）
    codas = [_CODA_NEUTRAL.get(row[3], "") for row in raw]
    for i in range(len(raw) - 1):
        if raw[i + 1][1] in ("ㄴ", "ㅁ"):
            if codas[i] == "k":
                codas[i] = "ng"
            elif codas[i] == "t":
                codas[i] = "n"
            elif codas[i] == "p":
                codas[i] = "m"
    return [(row[0], row[1], row[2], coda) for row, coda in zip(raw, codas)]


@converter(id="korean-en", language="en")
class KoreanEnConverter(Converter):
    """Map Hangul syllables to approximate ARPAbet (`en/`) phoneme sequences."""

    def find(self, text: str) -> tuple[int, int] | None:
        return find_run(text, is_hangul_syllable)

    def _convert(self, text: str) -> list[G2PWord]:
        words: list[G2PWord] = []
        for ch, ini, vow, coda in decompose_hangul_run(text):
            ini_ph = ("sh",) if (ini in ("ㅅ", "ㅆ") and vow in _PALATAL_VOWELS) else _EN_INI[ini]
            phones = list(ini_ph) + list(_EN_VOW[vow]) + list(_EN_CODA[coda])
            words.append(
                G2PWord(
                    text=ch,
                    readings=[G2PReading(paths=[[G2PGroup(script=ch, phonemes=phones)]])],
                )
            )
        return words
