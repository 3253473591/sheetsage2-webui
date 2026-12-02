r"""`asr` 模块里不依赖模型的那些逻辑（区间划分）。

    .\.venv\Scripts\python.exe -m pytest tests -q
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "src"))

from sheetsage2_webui.asr import (  # noqa: E402
    AlignedChar,
    AsrConfig,
    AsrEngine,
    JaAlignerMissing,
    Section,
    asr_load_kwargs,
    interpolate_degenerate,
    parsed_sections,
    sections_from_lab,
    widen_to_vocals,
)


def lab(*rows) -> str:
    return "".join("\t".join(str(x) for x in row) + "\n" for row in rows)


def test_merges_adjacent_sections_with_the_same_label():
    text = lab((0.0, 10.0, "verse"), (10.0, 20.0, "verse"), (20.0, 30.0, "chorus"))
    sections = sections_from_lab(text, max_seconds=100.0, min_seconds=1.0)
    assert len(sections) == 1                      # 全部能塞进 100s，于是并成一段
    assert sections[0].start == 0.0 and sections[0].end == 30.0


def test_labels_are_translated_to_chinese_and_merged():
    """模型的标签是按乐句给的（`verse verse`），合并 + 翻译之后才是"一段主歌"。"""
    text = lab((0.0, 10.0, "verse"), (10.0, 20.0, "verse"), (20.0, 30.0, "chorus"),
               (30.0, 40.0, "chorus"), (40.0, 50.0, "interlude"))
    merged = parsed_sections(text)
    assert [(row.label, row.start, row.end) for row in merged] == \
        [("主歌", 0.0, 20.0), ("副歌", 20.0, 40.0), ("间奏", 40.0, 50.0)]


def test_same_label_apart_stays_apart():
    """只并"连着"的：副歌—主歌—副歌 还是三段。"""
    text = lab((0.0, 10.0, "chorus"), (10.0, 20.0, "verse"), (20.0, 30.0, "chorus"))
    assert [row.label for row in parsed_sections(text)] == ["副歌", "主歌", "副歌"]


def test_skip_instrumental_drops_intro_interlude_outro():
    text = lab((0.0, 10.0, "intro"), (10.0, 30.0, "verse"), (30.0, 45.0, "interlude"),
               (45.0, 70.0, "chorus"), (70.0, 80.0, "outro"))
    every = sections_from_lab(text, max_seconds=100.0, min_seconds=1.0)
    assert [s.label for s in every] == [None]              # 打包混在一起 -> 标签清空
    skipped = sections_from_lab(text, max_seconds=100.0, min_seconds=1.0,
                                skip_instrumental=True)
    # 只剩唱段：10-45s 与 45-70s 连着，打包成一段
    assert len(skipped) == 1
    assert (skipped[0].start, skipped[0].end) == (10.0, 70.0)


def test_skip_instrumental_returns_nothing_when_all_instrumental():
    """整首都是器乐段时不猜、不硬跑——返回空，由调用方决定（runner 会回退到全部段落）。"""
    text = lab((0.0, 10.0, "intro"), (10.0, 20.0, "interlude"), (20.0, 30.0, "outro"))
    assert sections_from_lab(text, max_seconds=100.0, min_seconds=1.0,
                             skip_instrumental=True) == []
    assert len(sections_from_lab(text, max_seconds=100.0, min_seconds=1.0)) == 1


def test_packs_short_sections_up_to_the_limit():
    text = lab(*[(i * 10.0, (i + 1) * 10.0, "verse") for i in range(10)])
    sections = sections_from_lab(text, max_seconds=45.0, min_seconds=1.0)
    assert all(s.seconds <= 45.0 for s in sections)
    # 10 个 10s 的段，上限 45s -> 至少 3 段
    assert len(sections) >= 3
    assert sections[0].start == 0.0
    assert sections[-1].end == 100.0


def test_splits_a_section_longer_than_the_limit():
    sections = sections_from_lab(lab((0.0, 300.0, "verse")), max_seconds=90.0,
                                 min_seconds=1.0)
    assert len(sections) >= 4
    assert all(s.seconds <= 90.0 + 1e-6 for s in sections)
    assert sections[0].start == pytest.approx(0.0)
    assert sections[-1].end == pytest.approx(300.0)


def test_section_labels_survive_and_get_cleared_on_mixed_packs():
    text = lab((0.0, 10.0, "chorus"), (10.0, 20.0, "verse"))
    sections = sections_from_lab(text, max_seconds=100.0, min_seconds=1.0)
    assert sections[0].label is None               # 混合段不再声称自己是某一种

    solo = sections_from_lab(lab((0.0, 10.0, "chorus")), max_seconds=100.0,
                             min_seconds=1.0)
    assert solo[0].label == "副歌"


def test_garbage_and_empty_input_is_safe():
    assert sections_from_lab("") == []
    assert sections_from_lab("not a lab\n") == []
    assert sections_from_lab(lab((5.0, 5.0, "x"))) == []      # 零长度丢掉
    assert sections_from_lab(lab((10.0, 5.0, "x"))) == []     # 倒过来也丢掉


def test_space_separated_lab_is_accepted():
    sections = sections_from_lab("0.0 10.0 verse\n", max_seconds=100.0, min_seconds=1.0)
    assert len(sections) == 1
    assert sections[0].label == "主歌"


def test_unknown_labels_are_kept_as_is():
    """认不出来的标签原样保留——别乱猜成"主歌"。"""
    assert sections_from_lab("0.0 10.0 weirdname\n", max_seconds=100.0,
                             min_seconds=1.0)[0].label == "weirdname"


def test_unsorted_input_is_sorted():
    text = lab((10.0, 20.0, "b"), (0.0, 10.0, "a"))
    sections = sections_from_lab(text, max_seconds=100.0, min_seconds=1.0)
    assert sections[0].start == 0.0
    assert sections[-1].end == 20.0


def test_section_seconds_property():
    assert Section(2.0, 5.5, "x").seconds == pytest.approx(3.5)


# --------------------------------------------------------------------- 零长度字插值
def chars(*rows) -> list[AlignedChar]:
    return [AlignedChar(text, start, end) for text, start, end in rows]


def test_interpolate_spreads_a_zero_run_across_the_gap():
    """连续两个零长度字，均分在前一个字的 end 和后一个字的 start 之间。"""
    rows = chars(("a", 0.0, 1.0), ("b", 1.0, 1.0), ("c", 2.0, 2.0), ("d", 3.0, 4.0))
    fixed, repaired = interpolate_degenerate(rows)
    assert repaired == 2
    assert [(c.start, c.end) for c in fixed] == [(0.0, 1.0), (1.0, 2.0), (2.0, 3.0),
                                                 (3.0, 4.0)]
    # 入参不被改写
    assert (rows[1].start, rows[1].end) == (1.0, 1.0)


def test_interpolate_leaves_measured_chars_alone():
    rows = chars(("a", 0.0, 0.7), ("b", 1.2, 1.9))
    fixed, repaired = interpolate_degenerate(rows)
    assert repaired == 0
    assert [(c.start, c.end) for c in fixed] == [(0.0, 0.7), (1.2, 1.9)]


def test_interpolate_caps_one_char_in_a_huge_gap():
    """35 秒的空档通常是一段间奏，不是一个字拖了 35 秒——锚在左边按上限排。"""
    rows = chars(("a", 0.0, 1.0), ("b", 1.0, 1.0), ("c", 40.0, 41.0))
    fixed, _ = interpolate_degenerate(rows)
    assert fixed[1].start == pytest.approx(1.0)
    assert fixed[1].end == pytest.approx(1.0 + 1.5)


def test_interpolate_stays_monotonic_and_never_overlaps():
    rows = chars(("a", 0.0, 1.0), *[(str(i), 1.0, 1.0) for i in range(6)],
                 ("z", 30.0, 31.0))
    fixed, repaired = interpolate_degenerate(rows, max_char_seconds=0.5)
    assert repaired == 6
    for previous, current in zip(fixed, fixed[1:]):
        assert current.start >= previous.end - 1e-9
    assert all(current.end > current.start for current in fixed)


def test_interpolate_handles_an_all_degenerate_track():
    rows = chars(("a", 5.0, 5.0), ("b", 5.0, 5.0))
    fixed, repaired = interpolate_degenerate(rows)
    assert repaired == 2 and all(c.end > c.start for c in fixed)


def test_interpolate_handles_a_run_at_the_very_end():
    rows = chars(("a", 0.0, 1.0), ("b", 2.0, 2.0))
    fixed, _ = interpolate_degenerate(rows)
    assert fixed[1].start == pytest.approx(1.0)
    assert fixed[1].end == pytest.approx(2.5)          # 没有右边的字就按上限顺排


# --------------------------------------------------------------------- 边界让人声
def test_widen_moves_an_open_boundary_out_to_the_vocal_phrase():
    """前奏边界切在人声里：往外挪到这一句的起点。"""
    sections = [Section(23.87, 105.0)]
    vocals = [(22.49, 23.62), (23.90, 24.20), (104.9, 105.4)]
    widened = widen_to_vocals(sections, vocals)
    assert widened[0].start == pytest.approx(22.49)
    assert widened[0].end == pytest.approx(105.4)


def test_widen_keeps_boundaries_between_two_kept_sections():
    """相邻切片之间的边界切在里面不丢音频，不许动。"""
    sections = [Section(23.87, 60.0), Section(60.0, 100.0)]
    vocals = [(22.49, 23.62), (30.0, 59.5), (59.9, 90.0)]
    widened = widen_to_vocals(sections, vocals)
    assert widened[0].start == pytest.approx(22.49)     # 只有全曲最前面那侧敞口
    assert (widened[0].end, widened[1].start) == (60.0, 60.0)


def test_widen_respects_the_maximum_extension():
    sections = [Section(100.0, 120.0)]
    vocals = [(80.0, 101.0)]
    widened = widen_to_vocals(sections, vocals, max_extend=12.0)
    assert widened[0].start == pytest.approx(88.0)


def test_widen_splits_the_gap_when_both_sides_reach_it():
    """两侧都往同一段间奏里挪会撞上：在原来的边界中间对半分。"""
    sections = [Section(0.0, 50.0), Section(60.0, 100.0)]
    vocals = [(50.5, 59.5)]
    widened = widen_to_vocals(sections, vocals)
    assert widened[0].end == pytest.approx(55.0)
    assert widened[1].start == pytest.approx(55.0)


def test_widen_is_a_no_op_without_vocals():
    sections = [Section(0.0, 10.0)]
    assert widen_to_vocals(sections, []) == sections


# --------------------------------------------------------------------- TIFA 后端
def test_slice_limit_shrinks_for_tifa():
    """TIFA 上下文约 1 分钟，90s 的默认切片要压到 50s。"""
    qwen = AsrConfig(asr_model="m", max_slice_seconds=90.0, aligner="qwen")
    tifa = AsrConfig(asr_model="m", max_slice_seconds=90.0, aligner="tifa")
    assert qwen.slice_limit == 90.0
    assert tifa.slice_limit == 50.0
    assert tifa.uses_tifa and not qwen.uses_tifa
    # 本来就更短的切片不被放大
    assert AsrConfig(asr_model="m", max_slice_seconds=30.0,
                     aligner="tifa").slice_limit == 30.0


def test_tifa_language_mapping_falls_back_to_chinese():
    from sheetsage2_webui.tifa_align import MAX_ALIGN_SECONDS, guess_language, tifa_language

    assert MAX_ALIGN_SECONDS == 50.0
    assert tifa_language("Chinese") == "zh"
    assert tifa_language("Japanese") == "ja"
    assert tifa_language("Cantonese") == "zh"   # yue 覆盖太差，默认走中文 G2P
    assert tifa_language("English") == "en"
    # TIFA 1.0 没有韩语：映射成 `ko`，由路由层转 Qwen 对齐器。
    # （以前这里返回 "zh"，韩文会被中文 G2P 处理，一个时间戳都出不来）
    assert tifa_language("Korean") == "ko"
    assert tifa_language(None) == "zh"
    # 文字兜底：假名 -> ja，拉丁为主 -> en，其余 -> zh
    assert guess_language("君が僕の心臓じゃない") == "ja"
    assert guess_language("사랑해요 그대") == "ko"
    assert guess_language("The Wellerman came across the sea") == "en"
    assert guess_language("阳光在身上流转") == "zh"


def test_mixed_latin_word_in_a_chinese_song_gets_syllable_onsets():
    """中文歌里夹的英文词也要切音节（`parts` 只在整首英文时才给，是旧的门槛）。

    TIFA 的 `language=[zh, en]` 让拉丁词走英文 G2P，phones 层里就是 ARPAbet；
    汉字词是拼音（`ao`/`en`/`er` 与 ARPAbet 撞名），只能按词面判断，一律不切。
    """
    from sheetsage2_webui.tifa_align import syllable_onsets, word_syllable_onsets

    phones = [(0.0, 0.1, "b"), (0.1, 0.2, "ax"), (0.2, 0.3, "n"),
              (0.3, 0.4, "t"), (0.4, 0.5, "uw")]
    # 最大开头原则：两个元音之间只有一个辅音组时，最后一个辅音归后一个音节
    assert syllable_onsets(phones, 0.0, 0.5) == (0.3,)

    assert word_syllable_onsets(phones, "captain", 0.0, 0.5,
                                language="zh") == (0.3,)
    assert word_syllable_onsets(phones, "captain", 0.0, 0.5,
                                language="en") == (0.3,)

    pinyin = [(0.0, 0.1, "h"), (0.1, 0.2, "ao"), (0.2, 0.3, "x"),
              (0.3, 0.4, "iao")]
    assert word_syllable_onsets(pinyin, "好", 0.0, 0.4, language="zh") == ()


def test_parse_text_grid_skips_silence_and_zero_width():
    from sheetsage2_webui.tifa_align import parse_text_grid

    text = (
        'File type = "ooTextFile"\n'
        'item [1]:\n\tclass = "IntervalTier"\n\tname = "texts"\n'
        '\tintervals: size = 4\n'
        '\t\tintervals [1]:\n\t\t\txmin = 0.0\n\t\t\txmax = 0.5\n\t\t\ttext = "SP"\n'
        '\t\tintervals [2]:\n\t\t\txmin = 0.5\n\t\t\txmax = 0.9\n\t\t\ttext = "流"\n'
        '\t\tintervals [3]:\n\t\t\txmin = 0.9\n\t\t\txmax = 0.9\n\t\t\ttext = "转"\n'
        '\t\tintervals [4]:\n\t\t\txmin = 0.9\n\t\t\txmax = 1.3\n\t\t\ttext = "等"\n'
        'item [2]:\n\tclass = "IntervalTier"\n\tname = "phones"\n'
    )
    import tempfile

    with tempfile.NamedTemporaryFile("w", suffix=".TextGrid", delete=False,
                                     encoding="utf-8") as handle:
        handle.write(text)
        path = Path(handle.name)
    try:
        assert parse_text_grid(path) == [("流", 0.5, 0.9), ("等", 0.9, 1.3)]
    finally:
        path.unlink(missing_ok=True)


def test_vendored_tifa_sources_are_present():
    """vendored 的是 MIT 推理子集；模型权重不在这里（另放 models/TIFA-1.0）。"""
    vendor = PROJECT_ROOT / "src" / "sheetsage2_webui" / "vendor" / "tifa"
    assert (vendor / "LICENSE").is_file()
    assert (vendor / "inference" / "api.py").is_file()
    assert "MIT License" in (vendor / "LICENSE").read_text(encoding="utf-8")


def test_tifa_is_the_default_aligner():
    from sheetsage2_webui.asr import AsrConfig as Config

    assert Config(asr_model="m").aligner == "tifa"


def test_missing_tifa_weights_reports_and_falls_back():
    """缺权重不该让整条链路失败——返回 (False, 原因)，调用方退回 Qwen。"""
    from sheetsage2_webui.asr import AsrEngine

    engine = AsrEngine(AsrConfig(asr_model="m", aligner="tifa",
                                 tifa_model="D:/nope/model.pt"))
    ready, reason = engine._tifa_ready()
    assert ready is False
    assert "TIFA" in reason and "Qwen" in reason


def test_english_words_keep_our_text_not_tifa_lowercase():
    """TIFA 的 G2P 会 lowercase，英文词要用我们自己的写法。"""
    from sheetsage2_webui.asr import AsrEngine

    spans = [("the", 0.0, 0.3), ("wellerman", 0.3, 0.9)]
    assert AsrEngine._labels_for("The Wellerman", spans, "en") == ["The", "Wellerman"]
    # 数量对不上就退回 TIFA 给的字面
    assert AsrEngine._labels_for("The Wellerman", spans[:1], "en") == []
    # 中文按字切
    zh = [("流", 0.0, 0.3), ("转", 0.3, 0.6)]
    assert AsrEngine._labels_for("流转", zh, "zh") == ["流", "转"]


# --------------------------------------------------------------------- 加载参数

def test_load_kwargs_without_offload_puts_everything_on_the_device():
    config = AsrConfig(asr_model="m", aligner_model="a", device="cuda:0")
    kwargs = asr_load_kwargs(config, "bf16")
    assert kwargs["device_map"] == "cuda:0"
    assert "max_memory" not in kwargs
    assert kwargs["forced_aligner"] == "a"
    assert kwargs["forced_aligner_kwargs"]["device_map"] == "cuda:0"
    assert kwargs["max_inference_batch_size"] == 1


def test_load_kwargs_with_a_vram_budget_offloads_to_ram():
    """给了预算就走 accelerate 的 auto + max_memory：放不下的层留内存里。"""
    config = AsrConfig(asr_model="m", aligner_model="a", device="cuda:0",
                       max_vram="3GiB", max_ram="64GiB")
    kwargs = asr_load_kwargs(config, "bf16")
    assert kwargs["device_map"] == "auto"
    assert kwargs["max_memory"] == {0: "3GiB", "cpu": "64GiB"}
    # 对齐器是**另一个** from_pretrained，它得拿同一份预算，否则照样全塞进卡里
    assert kwargs["forced_aligner_kwargs"]["device_map"] == "auto"
    assert kwargs["forced_aligner_kwargs"]["max_memory"] == {0: "3GiB", "cpu": "64GiB"}


def test_load_kwargs_without_an_aligner_stays_clean():
    kwargs = asr_load_kwargs(AsrConfig(asr_model="m"), "bf16")
    assert "forced_aligner" not in kwargs and "forced_aligner_kwargs" not in kwargs

    offloaded = asr_load_kwargs(AsrConfig(asr_model="m", max_vram="2GiB"), "bf16")
    assert offloaded["max_memory"] == {0: "2GiB", "cpu": "96GiB"}     # 默认给内存留 96GiB


def test_load_kwargs_on_cpu_skips_gpu_offload_budget():
    """落到 CPU 时不能带 `max_memory={0: ...}`，否则没卡机器照样在 accelerate 里炸。"""
    config = AsrConfig(asr_model="m", aligner_model="a", device="cuda:0", max_vram="2GiB")
    kwargs = asr_load_kwargs(config, "fp32", device="cpu")
    assert kwargs["device_map"] == "cpu"
    assert "max_memory" not in kwargs
    assert kwargs["forced_aligner_kwargs"]["device_map"] == "cpu"
    assert "max_memory" not in kwargs["forced_aligner_kwargs"]


def test_tifa_precision_uses_fp32_on_cpu():
    engine = AsrEngine(AsrConfig(asr_model="m", device="cpu"))
    assert engine._tifa_precision() == "32-true"


# ------------------------------------------------- 日语：没有对齐器就停下来
def test_qwen_aligner_ready_needs_config_json(tmp_path):
    engine = AsrEngine.__new__(AsrEngine)          # 不 load，只测这一个判断
    engine.config = AsrConfig(asr_model=tmp_path, aligner_model=tmp_path / "missing")
    assert engine._qwen_aligner_ready() is False

    (tmp_path / "yes").mkdir()
    (tmp_path / "yes" / "config.json").write_text("{}", encoding="utf-8")
    engine.config.aligner_model = tmp_path / "yes"
    assert engine._qwen_aligner_ready() is True

    engine.config.aligner_model = None
    assert engine._qwen_aligner_ready() is False


def test_chars_from_stamps_are_moved_onto_the_song_timeline():
    class Stamp:
        def __init__(self, text, start, end):
            self.text, self.start_time, self.end_time = text, start, end

    chars = AsrEngine._chars_from_stamps([Stamp("こ", 0.2, 0.8)], 30.0)
    assert [(c.text, round(c.start, 2), round(c.end, 2)) for c in chars] == [
        ("こ", 30.2, 30.8)]


def test_ja_without_the_aligner_maps_to_an_actionable_error():
    """日语 + 没装对齐器：给一张说清"去 02_models.bat 选 2"的错误卡。"""
    from sheetsage2_webui.webui.errors import describe

    error = describe(JaAlignerMissing("识别出来是日语，但没装日语对齐器"))
    assert error.code == "E_JA_ALIGNER"
    assert "02_models" in error.action

def test_read_lrc_strips_speaker_prefix(tmp_path):
    """LRC 行内的 `男：/合：` 不能当歌词挂在音符上。"""
    from sheetsage2_webui.asr import read_lrc

    path = tmp_path / "x.lrc"
    path.write_text("[00:07.95]男：One two three\n[00:10.00]合：一起唱\n",
                    encoding="utf-8")
    text = read_lrc(path)
    assert "男：" not in text and "合：" not in text
    assert "One two three" in text and "一起唱" in text

def _no_unidic(monkeypatch, tmp_path):
    monkeypatch.setenv("SHEETSAGE_UNIDIC_DIR", str(tmp_path / "no-such-unidic"))


def test_pick_align_mode_routes_korean_default_tifa_and_optional_qwen(tmp_path, monkeypatch):
    _no_unidic(monkeypatch, tmp_path)
    """韩文默认走 TIFA（纯 Python korean-en），仅显式选 ko_aligner='qwen' 时走 Qwen。"""
    from sheetsage2_webui.asr import AsrEngine

    assert AsrEngine._pick_align_mode("사랑해요") == "tifa"
    assert AsrEngine._pick_align_mode("사랑해요", ko_aligner="qwen") == "ko"
    assert AsrEngine._pick_align_mode("君が僕") == "ja"
    assert AsrEngine._pick_align_mode("你好世界") == "tifa"

def test_lrc_mode_korean_qwen_requires_qwen_aligner_when_explicitly_selected():
    """显式选择 ko_aligner='qwen' 但未装 Qwen 对齐器时应报错提示。"""
    from sheetsage2_webui.asr import (AsrConfig, AsrEngine, JaAlignerMissing,
                                      LyricLine, Section)

    engine = AsrEngine(AsrConfig(asr_model="x", aligner_model=None, language="Korean",
                                 ko_aligner="qwen"))
    try:
        engine._transcribe_with_lrc(Path("x.wav"), [Section(0.0, 10.0)],
                                    [LyricLine(0.0, "사랑해")], language="Korean")
    except JaAlignerMissing as exc:
        assert "韩语" in str(exc)
    else:
        raise AssertionError("韩语显式选 Qwen 且缺模型时应抛 JaAlignerMissing")


def test_korean_en_converter_decomposes_hangul_with_liaison_and_nasalization():
    """纯 Python korean-en 插件：连音（음악 -> 으 막）、鼻音化（있는 -> 인는）与 7 收音映射。"""
    from sheetsage2_webui.vendor.tifa.plugins.g2p.korean_en import (
        KoreanEnConverter, decompose_hangul_run,
    )

    assert decompose_hangul_run("음악") == [("음", "ㅇ", "ㅡ", ""), ("악", "ㅁ", "ㅏ", "k")]
    assert decompose_hangul_run("있는") == [("있", "ㅇ", "ㅣ", "n"), ("는", "ㄴ", "ㅡ", "n")]
    conv = KoreanEnConverter()
    words = conv.convert("사랑해")
    assert [w.text for w in words] == ["사", "랑", "해"]
    assert words[0].readings[0].paths[0][0].phonemes == ["s", "aa"]
    assert words[1].readings[0].paths[0][0].phonemes == ["l", "aa", "ng"]
    assert words[2].readings[0].paths[0][0].phonemes == ["hh", "eh"]


def test_guess_language_detects_six_european_languages_and_euro_en_plugin():
    """自动语种判定：西里尔俄语 100% 独立，德/法/意/西/葡通过特征字符+高频词与英语区分。"""
    from sheetsage2_webui.tifa_align import guess_language
    from sheetsage2_webui.vendor.tifa.plugins.g2p.euro_en import g2p_fr_variants, g2p_ru

    assert guess_language("Базовый минимум и всё хорошо") == "ru"
    assert guess_language("Der Jäger der Zeit ist nicht für dich") == "de"
    assert guess_language("Je suis dans la nuit sans toi c'est tout") == "fr"
    assert guess_language("Siamo chi siamo non per questo tutto") == "it"
    assert guess_language("Para tu amor tengo todo mi corazón") == "es"
    assert guess_language("Não sei o que você faz com tudo isso") == "pt"
    assert guess_language("Never gonna give you up and let you down") == "en"
    # 法语词尾不带重音的 -e 产出「静音 / 唱出 ax」双路径
    fr_vars = g2p_fr_variants("chante")
    assert len(fr_vars) == 2 and fr_vars[1][-1] == "ax"
    assert "aa" in g2p_ru("мама")

def test_explode_cjk_items_splits_hangul_words():
    """Qwen 对齐器对韩语给词级时间戳，必须拆成音节（否则 69% 的字没时间）。"""
    from types import SimpleNamespace
    from sheetsage2_webui.asr import AsrEngine

    items = [SimpleNamespace(text="사랑해", start_time=1.0, end_time=2.5),
             SimpleNamespace(text="love", start_time=3.0, end_time=3.5)]
    out = AsrEngine._explode_cjk_items(items)
    assert [text for text, _s, _e in out] == ["사", "랑", "해", "love"]
    assert out[0][1] == 1.0 and abs(out[2][2] - 2.5) < 1e-9
    assert out[3] == ("love", 3.0, 3.5)


# --------------------------------------------------------------- LRC 走哪套对齐
def test_lrc_aligner_kind_picks_tifa_for_chinese_and_english(tmp_path):
    """中/英/粤的 LRC 走 TIFA（独立小模型），**不必加载 6.3G 的识别模型**。"""
    engine = AsrEngine(AsrConfig(asr_model=tmp_path))
    assert engine.lrc_aligner_kind("晚风停在旧站台", "Chinese") == "tifa"
    assert engine.lrc_aligner_kind("The wind stops here", "English") == "tifa"


def test_lrc_aligner_kind_picks_qwen_for_japanese_and_korean(tmp_path, monkeypatch):
    """没有 UniDic 时：日/韩走 Qwen 对齐器；本地具备 UniDic + fugashi 时日语走 TIFA 声学逐拍对齐。"""
    import importlib.util

    engine = AsrEngine(AsrConfig(asr_model=tmp_path))
    monkeypatch.setenv("SHEETSAGE_UNIDIC_DIR", str(tmp_path / "no-such"))
    assert engine.lrc_aligner_kind("君が僕の心臓じゃないせいで", None) == "qwen"
    # 用户显式指定日语时也要走对齐器（哪怕字面是汉字）
    assert engine.lrc_aligner_kind("晚风停在旧站台", "Japanese") == "qwen"
    # 韩语默认走 TIFA（korean-en），仅显式选 ko_aligner="qwen" 时走 Qwen
    assert engine.lrc_aligner_kind("사랑해요", "Korean") == "tifa"
    ko_qwen = AsrEngine(AsrConfig(asr_model=tmp_path, ko_aligner="qwen"))
    assert ko_qwen.lrc_aligner_kind("사랑해요", "Korean") == "qwen"

    dicdir = tmp_path / "unidic"
    dicdir.mkdir()
    (dicdir / "sys.dic").write_bytes(b"x")
    monkeypatch.setenv("SHEETSAGE_UNIDIC_DIR", str(dicdir))
    expected = "tifa" if importlib.util.find_spec("fugashi") is not None else "qwen"
    assert engine.lrc_aligner_kind("君が僕の心臓じゃないせいで", None) == expected
    assert engine.lrc_aligner_kind("君が僕の心臓じゃないせいで", "Japanese") == expected

def test_read_lrc_decodes_html_entities(tmp_path):
    """韩文 LRC 常把整行存成 &#45432; 这种数字实体，不解码会变成一串数字挂到音符上。"""
    from sheetsage2_webui.asr import read_lrc

    path = tmp_path / "k.lrc"
    path.write_text("[00:10.00]&#45432;&#48124;&#51648; @ SM LVYIN Studio\n",
                    encoding="utf-8")
    text = read_lrc(path)
    assert "노민지 @ SM LVYIN Studio" in text
    assert "&#" not in text

def test_unidic_dir_detection_and_ja_routing(tmp_path, monkeypatch):
    """有本地 UniDic 且装了 fugashi 时：日语走 TIFA 声学逐拍对齐；否则走 Qwen。"""
    import importlib.util
    from sheetsage2_webui import tifa_align
    from sheetsage2_webui.asr import AsrConfig, AsrEngine

    monkeypatch.setenv("SHEETSAGE_UNIDIC_DIR", str(tmp_path / "no-such"))
    assert tifa_align.unidic_dir() is None
    assert tifa_align.ja_g2p_available() is False

    dicdir = tmp_path / "unidic"
    dicdir.mkdir()
    (dicdir / "sys.dic").write_bytes(b"x")
    (dicdir / "mecabrc").write_text("", encoding="utf-8")
    monkeypatch.setenv("SHEETSAGE_UNIDIC_DIR", str(dicdir))

    assert tifa_align.unidic_dir() == dicdir
    has_fugashi = importlib.util.find_spec("fugashi") is not None
    assert tifa_align.ja_g2p_available() is has_fugashi
    engine = AsrEngine(AsrConfig(asr_model="x", aligner="tifa", language="Japanese"))
    assert engine._lrc_route("こんにちは", "Japanese")[0] == ("tifa" if has_fugashi else "qwen")
    assert AsrEngine._pick_align_mode("こんにちは") == ("tifa" if has_fugashi else "ja")


def test_unidic_dir_falls_back_to_unidic_lite_and_sanitizes_jp_punct(monkeypatch):
    """未配置 models/unidic 时自动回退到 unidic-lite；全角括弧「」会被清洗避免 TIFA 跳过整行。"""
    import importlib.util
    from sheetsage2_webui import tifa_align

    monkeypatch.delenv("SHEETSAGE_UNIDIC_DIR", raising=False)
    if importlib.util.find_spec("unidic_lite") is not None:
        found = tifa_align.unidic_dir()
        assert found is not None and (found / "sys.dic").is_file()
    assert tifa_align._sanitize_tifa_text("「好きなものを」don't stop！") == "好きなものを don't stop"


def test_extract_alignment_ja_uses_acoustic_mora_groups_and_skips_sokuon():
    """日语模式直接按 TIFA group_scripts 取真实声学逐拍平假名，跳过促音 cl，保住混唱英文词。"""
    import numpy as np
    from sheetsage2_webui.tifa_align import extract_alignment_from_result

    # 模拟「億劫 kiss」：o [0,2], cl [2,3], k [3,4] u [4,7], kiss [7,10]
    sim = np.full((10, 7), 0.7, dtype=np.float32)
    result = {
        "spans": np.array([[0, 2], [2, 3], [3, 4], [4, 7], [7, 8], [8, 9], [9, 10]]),
        "words": np.array([1, 1, 1, 1, 2, 2, 2]),
        "groups": np.array([1, 2, 3, 3, 4, 4, 4]),
        "phonemes": ["ja/o", "ja/cl", "ja/k", "ja/u", "en/k", "en/ih", "en/s"],
        "group_scripts": ["o", "cl", "ku", "kiss"],
        "texts": ["億劫", "kiss"],
        "spectrogram": np.zeros((10, 80), dtype=np.float32),
        "similarity": sim,
    }
    words, _phones = extract_alignment_from_result(
        result, timestep=0.1, skip_handling="preserve", language="ja"
    )
    assert [w[0] for w in words] == ["お", "く", "kiss"]
    assert (words[0][1], words[0][2]) == pytest.approx((0.0, 0.2))
    assert (words[1][1], words[1][2]) == pytest.approx((0.3, 0.7))
    assert (words[2][1], words[2][2]) == pytest.approx((0.7, 1.0))
    # 日语模式 _labels_for 不应用原汉字覆盖 TIFA 声学假名
    assert AsrEngine._labels_for("目を見", words, "ja") == []


def test_tifa_ja_expand_items_preserves_latin_words():
    """TIFA 在 ja 模式下遇到混唱英文词，不能按字母切碎或交给 fugashi 拼成假名。"""
    from sheetsage2_webui.tifa_align import TifaAligner

    aligner = TifaAligner(language="ja")
    words = [("kiss", 1.0, 1.4, 0.6), ("baby", 1.4, 2.0, 0.7)]
    phones = [
        (1.0, 1.1, "en/k"), (1.1, 1.25, "en/ih"), (1.25, 1.4, "en/s"),
        (1.4, 1.5, "en/b"), (1.5, 1.7, "en/ey"), (1.7, 1.8, "en/b"), (1.8, 2.0, "en/iy"),
    ]
    expanded = aligner._expand_items(words, phones)
    assert [row[0] for row in expanded] == ["kiss", "baby"]
    assert expanded[0][3] == ()
    assert expanded[1][3] == (1.7,)
    assert expanded[1][4] == 0.7

def test_split_mora_handles_small_kana_and_sokuon():
    """日语的モーラ切分：小写假名并到前一拍，っ/ん/ー 各自一拍。"""
    from sheetsage2_webui.tifa_align import split_mora

    assert split_mora("かたれ") == ["か", "た", "れ"]
    assert split_mora("きょう") == ["きょ", "う"]
    assert split_mora("がっこう") == ["が", "っ", "こ", "う"]
    assert split_mora("しんぶん") == ["し", "ん", "ぶ", "ん"]
    assert split_mora("コーヒー") == ["コ", "ー", "ヒ", "ー"]


def test_extract_alignment_from_result_preserves_skipped_and_confidence():
    """内存提取 TIFA 结果：保留被跳过的零宽词（confidence=0）并算出正常词的帧相似度置信度。"""
    import numpy as np
    from sheetsage2_webui.tifa_align import extract_alignment_from_result

    # 10 帧 (timestep=0.1s -> 1.0s), 3 个音素分属 3 个词，其中第 2 个词被跳过 (span [3,3])
    sim = np.zeros((10, 3), dtype=np.float32)
    sim[0:3, 0] = 0.8
    sim[5:9, 2] = 0.6
    result = {
        "spans": np.array([[0, 3], [3, 3], [5, 9]]),
        "words": np.array([1, 2, 3]),
        "groups": np.array([1, 2, 3]),
        "phonemes": ["zh/l", "zh/zh", "zh/d"],
        "texts": ["流", "转", "等"],
        "spectrogram": np.zeros((10, 80), dtype=np.float32),
        "similarity": sim,
    }
    words, phones = extract_alignment_from_result(result, timestep=0.1, skip_handling="preserve")
    assert [w[0] for w in words] == ["流", "转", "等"]
    assert words[0][3] == pytest.approx(0.8, abs=1e-3)
    assert words[1][3] == pytest.approx(0.0, abs=1e-3)      # 零宽跳过词置信度为 0，不再丢字
    assert words[2][3] == pytest.approx(0.6, abs=1e-3)
    assert len(phones) == 3


def test_is_pure_latin_text():
    from sheetsage2_webui.asr import _is_pure_latin_text

    assert _is_pure_latin_text("Kiss me ma baby") is True
    assert _is_pure_latin_text("One spot it's hot") is True
    assert _is_pure_latin_text("사랑해요 그대") is False
    assert _is_pure_latin_text("굿밤해 baby 굿밤해") is False
    assert _is_pure_latin_text("你好 hello") is False
    assert _is_pure_latin_text("こんにちは baby") is False
    assert _is_pure_latin_text("123 !?") is False


def test_korean_lrc_routes_pure_english_lines_to_tifa_before_qwen(tmp_path, monkeypatch):
    """韩英混唱 LRC：纯英文行先走 TIFA（en）拿 parts/置信度，释放后再加载 Qwen 对齐韩语行，并按行序合并。"""
    from types import SimpleNamespace
    from sheetsage2_webui.asr import AsrConfig, AsrEngine, LyricLine

    events: list[str] = []

    class FakeTifa:
        def __init__(self, model=None, language="en", precision="16-mixed"):
            self.language = language
            events.append(f"tifa_init:{language}")

        def align_many(self, items):
            events.append(f"tifa_align:{len(items)}")
            out = []
            for _clip, text in items:
                if "fallback" in text:
                    out.append([])
                else:
                    # 模拟英文双音节词返回 parts + confidence
                    out.append([("baby", 0.2, 0.8, (0.5,), 0.72)])
            return out

        def release(self):
            events.append("tifa_release")

    class FakeAligner:
        def align(self, clip, text, langs):
            events.append(f"qwen_align:{langs[0]}:{text}")
            item = SimpleNamespace(text=text, start_time=0.1, end_time=0.7)
            return [SimpleNamespace(items=[item])]

    monkeypatch.setattr("sheetsage2_webui.tifa_align.TifaAligner", FakeTifa)

    engine = AsrEngine(AsrConfig(asr_model="m", aligner_model="a", aligner="tifa"))
    monkeypatch.setattr(engine, "_tifa_ready", lambda: (True, ""))
    monkeypatch.setattr(engine, "_qwen_aligner_ready", lambda: True)
    monkeypatch.setattr(
        engine, "_extract",
        lambda audio, sec, target, tifa=False: (target.write_bytes(b"w"), target)[1],
    )

    def fake_load():
        events.append("qwen_load")
        engine._model = SimpleNamespace(forced_aligner=FakeAligner())
        return engine

    monkeypatch.setattr(engine, "load", fake_load)

    lines = [
        LyricLine(1.0, "사랑해"),
        LyricLine(3.0, "Baby"),
        LyricLine(5.0, "굿밤해 baby"),
        LyricLine(7.0, "fallback line"),
    ]
    run = engine._align_lines_with_qwen_aligner(
        tmp_path / "song.mp3", lines, language="Korean", workdir=tmp_path / "work"
    )
    # TIFA 必须在 Qwen load 之前执行并释放，防止双模型同驻显存
    assert events.index("tifa_align:2") < events.index("tifa_release") < events.index("qwen_load")
    # 顺序保持：韩语拆字 -> 英文 TIFA（含 parts/conf） -> 混唱 Qwen -> TIFA 空返回自动兜底 Qwen
    texts = [c.text for c in run.chars]
    assert texts[:3] == ["사", "랑", "해"]
    assert texts[3] == "Baby"
    assert len(run.chars[3].parts) == 1
    assert run.chars[3].confidence == pytest.approx(0.72)
    assert any("fallback" in t for t in texts[4:])


def test_asr_auto_mode_handles_english_intro_then_korean_slice(tmp_path, monkeypatch):
    """自动语种 ASR 遇到英文开头 + 韩文中段的 K-POP，纯英文段走 TIFA，韩文段走 Qwen，不再丢韩文。"""
    from types import SimpleNamespace
    from sheetsage2_webui.asr import AlignedChar, AsrConfig, AsrEngine, Section

    tifa_calls: list[tuple[str, str]] = []

    class FakeModel:
        def __init__(self):
            self.i = 0

        def transcribe(self, audio, language=None, return_time_stamps=False, max_new_tokens=None):
            payloads = [
                ("Never stop", [SimpleNamespace(text="Never", start_time=0.1, end_time=0.5)]),
                ("사랑해", [SimpleNamespace(text="사랑해", start_time=0.1, end_time=0.7)]),
                ("Baby come on", [SimpleNamespace(text="Baby", start_time=0.1, end_time=0.6)]),
            ]
            txt, stamps = payloads[self.i]
            self.i += 1
            return [SimpleNamespace(text=txt, language="Korean", time_stamps=stamps)]

    engine = AsrEngine(AsrConfig(asr_model="m", aligner_model="a", aligner="tifa", ko_aligner="qwen"))
    engine._model = FakeModel()
    monkeypatch.setattr(engine, "_tifa_ready", lambda: (True, ""))
    monkeypatch.setattr(engine, "_qwen_aligner_ready", lambda: True)
    monkeypatch.setattr(
        engine, "_extract",
        lambda audio, sec, target, tifa=False: (target.write_bytes(b"w"), target)[1],
    )

    def fake_tifa(pending, run, requested, language=None):
        _clip, txt, off = pending[0]
        tifa_calls.append((txt, str(language)))
        return [AlignedChar(txt.split()[0], off + 0.1, off + 0.4, (off + 0.25,), 0.8)]

    monkeypatch.setattr(engine, "_align_with_tifa", fake_tifa)

    secs = [Section(0.0, 5.0), Section(5.0, 10.0), Section(10.0, 15.0)]
    run = engine.transcribe_sections(tmp_path / "a.mp3", secs, language=None, workdir=tmp_path / "w")
    assert tifa_calls == [("Never stop", "en"), ("Baby come on", "en")]
    assert [c.text for c in run.chars] == ["Never", "사", "랑", "해", "Baby"]
    assert run.chars[0].parts and run.chars[-1].parts


def test_transcribe_sections_skips_redundant_qwen_aligner_and_batches_tifa(tmp_path, monkeypatch):
    """装了 Qwen 对齐器但中/英文全走 TIFA 时，不跑冗余 Qwen 对齐，且 TIFA 批处理合批调用。"""
    from types import SimpleNamespace
    from sheetsage2_webui.asr import AlignedChar, AsrConfig, AsrEngine, Section

    aligner_calls: list[tuple[str, list[str]]] = []
    tifa_batches: list[list[str]] = []
    time_stamp_flags: list[bool] = []

    class FakeAligner:
        def align(self, audio, text, langs):
            aligner_calls.append((text, list(langs)))
            return [[SimpleNamespace(text=text, start_time=0.1, end_time=0.5)]]

    class FakeModel:
        forced_aligner = FakeAligner()

        def __init__(self):
            self.i = 0

        def transcribe(self, audio, language=None, return_time_stamps=False, max_new_tokens=None):
            time_stamp_flags.append(bool(return_time_stamps))
            texts = ["第一句", "第二句", "第三句"]
            txt = texts[self.i]
            self.i += 1
            return [SimpleNamespace(text=txt, language="Chinese", time_stamps=None)]

    engine = AsrEngine(AsrConfig(asr_model="m", aligner_model="a", aligner="tifa"))
    engine._model = FakeModel()
    monkeypatch.setattr(engine, "_tifa_ready", lambda: (True, ""))
    monkeypatch.setattr(
        engine, "_extract",
        lambda audio, sec, target, tifa=False: (target.write_bytes(b"w"), target)[1],
    )

    def fake_tifa(pending, run, requested, language=None):
        tifa_batches.append([txt for _clip, txt, _off in pending])
        return [AlignedChar(txt[0], off + 0.1, off + 0.4) for _clip, txt, off in pending]

    monkeypatch.setattr(engine, "_align_with_tifa", fake_tifa)

    secs = [Section(0.0, 5.0), Section(5.0, 10.0), Section(10.0, 15.0)]
    run = engine.transcribe_sections(tmp_path / "a.mp3", secs, language=None, workdir=tmp_path / "w")
    assert time_stamp_flags == [False, False, False]
    assert aligner_calls == []
    assert tifa_batches == [["第一句", "第二句", "第三句"]]
    assert [c.text for c in run.chars] == ["第", "第", "第"]


def test_transcribe_sections_korean_mixed_calls_qwen_on_demand_and_english_to_tifa(tmp_path, monkeypatch):
    """韩英混唱带真实 forced_aligner 时：仅韩语段按需调 forced_aligner，纯英文段走 TIFA。"""
    from types import SimpleNamespace
    from sheetsage2_webui.asr import AlignedChar, AsrConfig, AsrEngine, Section

    aligner_calls: list[tuple[str, list[str]]] = []
    tifa_calls: list[tuple[str, str]] = []

    class FakeAligner:
        def align(self, audio, text, langs):
            aligner_calls.append((text, list(langs)))
            return [[SimpleNamespace(text=text, start_time=0.1, end_time=0.7)]]

    class FakeModel:
        forced_aligner = FakeAligner()

        def __init__(self):
            self.i = 0

        def transcribe(self, audio, language=None, return_time_stamps=False, max_new_tokens=None):
            assert return_time_stamps is False
            texts = ["사랑해", "Baby come on"]
            txt = texts[self.i]
            self.i += 1
            return [SimpleNamespace(text=txt, language="Korean", time_stamps=None)]

    engine = AsrEngine(AsrConfig(asr_model="m", aligner_model="a", aligner="tifa", ko_aligner="qwen"))
    engine._model = FakeModel()
    monkeypatch.setattr(engine, "_tifa_ready", lambda: (True, ""))
    monkeypatch.setattr(engine, "_qwen_aligner_ready", lambda: True)
    monkeypatch.setattr(
        engine, "_extract",
        lambda audio, sec, target, tifa=False: (target.write_bytes(b"w"), target)[1],
    )

    def fake_tifa(pending, run, requested, language=None):
        _clip, txt, off = pending[0]
        tifa_calls.append((txt, str(language)))
        return [AlignedChar("Baby", off + 0.1, off + 0.4, (off + 0.25,), 0.85)]

    monkeypatch.setattr(engine, "_align_with_tifa", fake_tifa)

    secs = [Section(0.0, 5.0), Section(5.0, 10.0)]
    run = engine.transcribe_sections(tmp_path / "a.mp3", secs, language="Korean", workdir=tmp_path / "w")
    assert aligner_calls == [("사랑해", ["Korean"])]
    assert tifa_calls == [("Baby come on", "en")]
    assert [c.text for c in run.chars] == ["사", "랑", "해", "Baby"]


def test_tifa_ja_context_kana_and_nbest_cap(tmp_path):
    """日语 TIFA：整句上下文转假名避免脱离语境的音读/连浊/ワスレレ，且保留混唱英文词。"""
    from types import SimpleNamespace
    from sheetsage2_webui.tifa_align import TifaAligner, ja_g2p_available

    if not ja_g2p_available():
        pytest.skip("unidic/fugashi not installed")

    aligner = TifaAligner(tmp_path / "model.pt", language="ja")
    aligner._g2p = SimpleNamespace(
        converters=[SimpleNamespace(id="japanese-mecab", kwargs={"nbest": 32})]
    )
    aligner._apply_unidic()
    assert aligner._g2p.converters[0].kwargs["nbest"] == 1

    # 脱离语境会误读为 ワスレレ / ビ / チュ / セ / ブツ / メ / イチツ 的词，整句上下文必须读准
    out = aligner._ja_context_kana("泣いて大抵忘れられるよ 花一つ あの日から僕の中に 赤と青が出会う時 脈を打つ君の命 baby")
    assert "ワスレラレル" in out
    assert "ワスレレ" not in out
    assert "ハナヒトツ" in out
    assert "アノヒ" in out
    assert "ナカニ" in out
    assert "アオガ" in out
    assert "デアウトキ" in out
    assert "ウツキミノイノチ" in out
    assert out.endswith("baby")
