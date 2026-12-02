"""Pure-Python European languages -> English ARPAbet (`en/`) approximate G2P converters for TIFA.

Covers German (`de`), French (`fr`), Italian (`it`), Spanish (`es`), Portuguese (`pt`),
and Russian (`ru`) with zero external dependencies, emitting phonemes strictly inside
TIFA 1.0's `en/` vocabulary so every word gets 10ms Viterbi boundaries and internal
syllable `parts` for SynthV `+`/`-` continuation markers.
"""
from __future__ import annotations

import re
import unicodedata

from g2pflow.converters.base import Converter, G2PGroup, G2PReading, G2PWord
from g2pflow.registry import converter

_WORD_LATIN_RE = re.compile(r"[A-Za-zÀ-ÖØ-öø-ÿŒœ]+(?:['\u2019-][A-Za-zÀ-ÖØ-öø-ÿŒœ]+)*")
_WORD_CYRILLIC_RE = re.compile(r"[А-Яа-яЁё]+(?:-[А-Яа-яЁё]+)*")


def _strip_diacritics(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn")


def g2p_es(word: str) -> list[str]:
    w = word.lower().replace("'", "").replace("\u2019", "").replace("-", "")
    ph: list[str] = []
    i, n = 0, len(w)
    while i < n:
        c2 = w[i:i + 2]
        c = w[i]
        if c2 == "ch":
            ph.append("ch"); i += 2; continue
        if c2 == "ll":
            ph.append("y"); i += 2; continue
        if c2 == "rr":
            ph.append("r"); i += 2; continue
        if c2 == "qu" and i + 2 < n and _strip_diacritics(w[i + 2]) in "ei":
            ph.append("k"); i += 2; continue
        if c2 == "gu" and i + 2 < n and _strip_diacritics(w[i + 2]) in "ei":
            ph.append("g"); i += 2; continue
        if c2 == "gü":
            ph.extend(["g", "w"]); i += 2; continue
        nxt = _strip_diacritics(w[i + 1]) if i + 1 < n else ""
        base = _strip_diacritics(c)
        if c == "ñ":
            ph.extend(["n", "y"])
        elif base == "h":
            pass
        elif base == "c":
            ph.append("s" if nxt in "ei" else "k")
        elif base == "g":
            ph.append("hh" if nxt in "ei" else "g")
        elif base == "j":
            ph.append("hh")
        elif base == "z":
            ph.append("s")
        elif base == "v":
            ph.append("b")
        elif base == "x":
            ph.extend(["k", "s"])
        elif base == "y":
            ph.append("iy" if (i == n - 1 or nxt not in "aeiou") else "y")
        elif base in "aeiou":
            ph.append({"a": "aa", "e": "eh", "i": "iy", "o": "ow", "u": "uw"}[base])
        elif base in "bdfklmnprstw":
            ph.append(base)
        i += 1
    return ph or ["aa"]


def g2p_it(word: str) -> list[str]:
    w = word.lower().replace("'", "").replace("\u2019", "").replace("-", "")
    ph: list[str] = []
    i, n = 0, len(w)
    while i < n:
        c3 = w[i:i + 3]
        c2 = w[i:i + 2]
        c = w[i]
        if c3 == "gli":
            ph.extend(["l", "y", "iy"] if i + 3 == n else ["l", "y"]); i += 3; continue
        if c2 == "gn":
            ph.extend(["n", "y"]); i += 2; continue
        if c2 == "sc" and i + 2 < n and _strip_diacritics(w[i + 2]) in "ei":
            ph.append("sh"); i += 2; continue
        if c2 == "ch" and i + 2 < n and _strip_diacritics(w[i + 2]) in "ei":
            ph.append("k"); i += 2; continue
        if c2 == "gh" and i + 2 < n and _strip_diacritics(w[i + 2]) in "ei":
            ph.append("g"); i += 2; continue
        if c2 == "ci" and i + 2 < n and _strip_diacritics(w[i + 2]) in "aou":
            ph.append("ch"); i += 2; continue
        if c2 == "gi" and i + 2 < n and _strip_diacritics(w[i + 2]) in "aou":
            ph.append("jh"); i += 2; continue
        if c2 == "qu":
            ph.extend(["k", "w"]); i += 2; continue
        if c2 == "zz":
            ph.extend(["t", "s"]); i += 2; continue
        nxt = _strip_diacritics(w[i + 1]) if i + 1 < n else ""
        base = _strip_diacritics(c)
        if base == "h":
            pass
        elif base == "c":
            ph.append("ch" if nxt in "ei" else "k")
        elif base == "g":
            ph.append("jh" if nxt in "ei" else "g")
        elif base == "z":
            ph.extend(["t", "s"])
        elif base in "aeiou":
            ph.append({"a": "aa", "e": "eh", "i": "iy", "o": "ow", "u": "uw"}[base])
        elif base in "bdfklmnprstvw":
            if not (ph and ph[-1] == base):
                ph.append(base)
        i += 1
    return ph or ["aa"]


def g2p_de(word: str) -> list[str]:
    w = word.lower().replace("'", "").replace("\u2019", "").replace("-", "")
    ph: list[str] = []
    i, n = 0, len(w)
    while i < n:
        c4 = w[i:i + 4]
        c3 = w[i:i + 3]
        c2 = w[i:i + 2]
        c = w[i]
        if c4 == "tsch":
            ph.append("ch"); i += 4; continue
        if c3 == "sch":
            ph.append("sh"); i += 3; continue
        if c2 in ("ei", "ai"):
            ph.append("ay"); i += 2; continue
        if c2 in ("eu", "äu"):
            ph.append("oy"); i += 2; continue
        if c2 == "au":
            ph.append("aw"); i += 2; continue
        if c2 == "ie":
            ph.append("iy"); i += 2; continue
        if c2 == "ch":
            prev = w[i - 1] if i > 0 else ""
            ph.append("k" if prev in "aou" else "hh"); i += 2; continue
        if c2 == "ck":
            ph.append("k"); i += 2; continue
        if c2 == "ng":
            ph.append("ng"); i += 2; continue
        if c2 == "ph":
            ph.append("f"); i += 2; continue
        if c2 == "th":
            ph.append("t"); i += 2; continue
        if c2 == "tz":
            ph.extend(["t", "s"]); i += 2; continue
        if c2 == "qu":
            ph.extend(["k", "v"]); i += 2; continue
        if i == 0 and c2 in ("sp", "st"):
            ph.extend(["sh", c2[1]]); i += 2; continue
        nxt = w[i + 1] if i + 1 < n else ""
        if c == "ä":
            ph.append("eh")
        elif c == "ö":
            ph.append("er")
        elif c == "ü":
            ph.append("uw")
        elif c == "ß":
            ph.append("s")
        elif c == "h":
            if i == 0 or (i > 0 and w[i - 1] not in "aeiouäöü"):
                ph.append("hh")
        elif c == "j":
            ph.append("y")
        elif c == "v":
            ph.append("f")
        elif c == "w":
            ph.append("v")
        elif c == "z":
            ph.extend(["t", "s"])
        elif c == "c":
            ph.append("k")
        elif c == "x":
            ph.extend(["k", "s"])
        elif c == "y":
            ph.append("iy")
        elif c == "s":
            ph.append("z" if nxt in "aeiouäöü" else "s")
        elif c in "aeiou":
            ph.append({"a": "aa", "e": "eh", "i": "ih", "o": "ow", "u": "uw"}[c])
        elif c in "bdfgklmnprt":
            if not (ph and ph[-1] == c):
                ph.append(c)
        i += 1
    return ph or ["aa"]


def g2p_pt(word: str) -> list[str]:
    w = word.lower().replace("'", "").replace("\u2019", "").replace("-", "")
    ph: list[str] = []
    i, n = 0, len(w)
    while i < n:
        c2 = w[i:i + 2]
        c = w[i]
        if c2 == "lh":
            ph.extend(["l", "y"]); i += 2; continue
        if c2 == "nh":
            ph.extend(["n", "y"]); i += 2; continue
        if c2 == "ch":
            ph.append("sh"); i += 2; continue
        if c2 == "rr":
            ph.append("hh"); i += 2; continue
        if c2 == "ss":
            ph.append("s"); i += 2; continue
        if c2 == "qu" and i + 2 < n and _strip_diacritics(w[i + 2]) in "ei":
            ph.append("k"); i += 2; continue
        if c2 == "gu" and i + 2 < n and _strip_diacritics(w[i + 2]) in "ei":
            ph.append("g"); i += 2; continue
        if c2 == "ão":
            ph.extend(["aw", "n"]); i += 2; continue
        if c2 == "õe":
            ph.extend(["oy", "n"]); i += 2; continue
        if c2 == "ãe":
            ph.extend(["ay", "n"]); i += 2; continue
        nxt = _strip_diacritics(w[i + 1]) if i + 1 < n else ""
        prev = _strip_diacritics(w[i - 1]) if i > 0 else ""
        base = _strip_diacritics(c)
        if c == "ç":
            ph.append("s")
        elif c == "ã":
            ph.extend(["aa", "n"])
        elif c == "õ":
            ph.extend(["ow", "n"])
        elif base == "h":
            pass
        elif base == "c":
            ph.append("s" if nxt in "ei" else "k")
        elif base == "g":
            ph.append("zh" if nxt in "ei" else "g")
        elif base == "j":
            ph.append("zh")
        elif base == "x":
            ph.append("sh")
        elif base == "r":
            ph.append("hh" if i == 0 else "r")
        elif base == "s":
            ph.append("z" if (prev in "aeiou" and nxt in "aeiou") else "s")
        elif base == "l":
            ph.append("w" if (i == n - 1 or nxt not in "aeiou") else "l")
        elif base in "aeiou":
            ph.append({"a": "aa", "e": "eh", "i": "iy", "o": "ow", "u": "uw"}[base])
        elif base in "bdfkmnptvwz":
            ph.append(base)
        elif base == "y":
            ph.append("iy")
        i += 1
    return ph or ["aa"]


def g2p_fr_variants(word: str) -> list[list[str]]:
    """法语：对词尾不带重音的 `-e`（长度 > 2）提供「静音 / 唱出 ax」双路径，让 TIFA 声学自选。"""
    w = word.lower().replace("'", "").replace("\u2019", "").replace("-", "").replace("œ", "oe")

    def _convert_inner(src: str) -> list[str]:
        ph: list[str] = []
        i, n = 0, len(src)
        while i < n:
            c4 = src[i:i + 4]
            c3 = src[i:i + 3]
            c2 = src[i:i + 2]
            c = src[i]
            if c4 == "tion":
                ph.extend(["s", "y", "ow", "n"]); i += 4; continue
            if c3 == "eau":
                ph.append("ow"); i += 3; continue
            if c3 in ("ain", "ein") and (i + 3 == n or _strip_diacritics(src[i + 3]) not in "aeiouy"):
                ph.extend(["eh", "n"]); i += 3; continue
            if c3 == "ill":
                ph.append("y"); i += 3; continue
            if c2 == "au":
                ph.append("ow"); i += 2; continue
            if c2 == "ou":
                ph.append("uw"); i += 2; continue
            if c2 == "oi":
                ph.extend(["w", "aa"]); i += 2; continue
            if c2 in ("ai", "ei"):
                ph.append("eh"); i += 2; continue
            if c2 in ("eu", "oe"):
                ph.append("er"); i += 2; continue
            if c2 == "ch":
                ph.append("sh"); i += 2; continue
            if c2 == "gn":
                ph.extend(["n", "y"]); i += 2; continue
            if c2 == "ph":
                ph.append("f"); i += 2; continue
            if c2 == "qu":
                ph.append("k"); i += 2; continue
            if c2 == "gu" and i + 2 < n and _strip_diacritics(src[i + 2]) in "eiy":
                ph.append("g"); i += 2; continue
            after2 = _strip_diacritics(src[i + 2]) if i + 2 < n else ""
            if c2 in ("an", "am", "en", "em") and (i + 2 == n or after2 not in "aeiouynm"):
                ph.extend(["aa", "n"]); i += 2; continue
            if c2 in ("in", "im", "yn", "ym") and (i + 2 == n or after2 not in "aeiouynm"):
                ph.extend(["eh", "n"]); i += 2; continue
            if c2 in ("on", "om") and (i + 2 == n or after2 not in "aeiouynm"):
                ph.extend(["ow", "n"]); i += 2; continue
            if c2 in ("un", "um") and (i + 2 == n or after2 not in "aeiouynm"):
                ph.extend(["ah", "n"]); i += 2; continue
            nxt = _strip_diacritics(src[i + 1]) if i + 1 < n else ""
            prev = _strip_diacritics(src[i - 1]) if i > 0 else ""
            base = _strip_diacritics(c)
            if i == n - 1 and n > 2 and base in "stdxzp":
                i += 1; continue
            if c == "ç":
                ph.append("s")
            elif base == "h":
                pass
            elif base == "j":
                ph.append("zh")
            elif base == "c":
                ph.append("s" if nxt in "eiy" else "k")
            elif base == "g":
                ph.append("zh" if nxt in "eiy" else "g")
            elif base == "s":
                ph.append("z" if (prev in "aeiouy" and nxt in "aeiouy") else "s")
            elif base == "x":
                ph.extend(["k", "s"])
            elif base in "aeiouy":
                ph.append({"a": "aa", "e": "eh", "i": "iy", "o": "ow", "u": "uw", "y": "iy"}[base])
            elif base in "bdfklmnprtvwz":
                if not (ph and ph[-1] == base):
                    ph.append(base)
            i += 1
        return ph or ["aa"]

    if len(w) > 2 and w.endswith("e") and not w.endswith(("ée", "ie", "ue", "oe")):
        stem = _convert_inner(w[:-1])
        sung = stem + ["ax"]
        return [stem, sung] if stem != sung else [stem]
    return [_convert_inner(w)]


_RU_MAP: dict[str, tuple[str, ...]] = {
    "а": ("aa",), "б": ("b",), "в": ("v",), "г": ("g",), "д": ("d",),
    "е": ("y", "eh"), "ё": ("y", "ow"), "ж": ("zh",), "з": ("z",), "и": ("iy",),
    "й": ("y",), "к": ("k",), "л": ("l",), "м": ("m",), "н": ("n",),
    "о": ("ow",), "п": ("p",), "р": ("r",), "с": ("s",), "т": ("t",),
    "у": ("uw",), "ф": ("f",), "х": ("hh",), "ц": ("t", "s"), "ч": ("ch",),
    "ш": ("sh",), "щ": ("sh",), "ъ": (), "ы": ("uh",), "ь": (),
    "э": ("eh",), "ю": ("y", "uw"), "я": ("y", "aa"),
}


def g2p_ru(word: str) -> list[str]:
    w = word.lower()
    ph: list[str] = []
    for i, c in enumerate(w):
        if c in ("е", "ё", "ю", "я") and i > 0 and w[i - 1] not in "аеёиоуыэюяъь-":
            ph.append(_RU_MAP[c][-1])
        else:
            ph.extend(_RU_MAP.get(c, ()))
    return ph or ["aa"]


def _register_euro(lang_code: str, fn, *, multi: bool = False, cyrillic: bool = False) -> None:
    regex = _WORD_CYRILLIC_RE if cyrillic else _WORD_LATIN_RE

    @converter(id=f"euro-{lang_code}", language="en")
    class _EuroConverter(Converter):
        def find(self, text: str) -> tuple[int, int] | None:
            m = regex.search(text)
            return (m.start(), m.end()) if m else None

        def _convert(self, text: str) -> list[G2PWord]:
            out: list[G2PWord] = []
            for m in regex.finditer(text):
                tok = m.group(0)
                variants = fn(tok) if multi else [fn(tok)]
                readings = [G2PReading(paths=[[G2PGroup(script=tok, phonemes=list(p))]]) for p in variants]
                out.append(G2PWord(text=tok, readings=readings))
            return out


_register_euro("de", g2p_de)
_register_euro("fr", g2p_fr_variants, multi=True)
_register_euro("it", g2p_it)
_register_euro("es", g2p_es)
_register_euro("pt", g2p_pt)
_register_euro("ru", g2p_ru, cyrillic=True)
