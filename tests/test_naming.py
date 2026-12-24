"""图片命名：OCR 内容优先，没内容就用「项目 + 活动」兜底。"""

from bridge.core.pipeline import _fallback_name, _short_project
from bridge.naming import make_photo_name


def test_name_from_ocr_text():
    assert make_photo_name("家访记录 张三", "2026-12-03") == "2026-12-03_家访记录 张三.jpg"


def test_invalid_chars_stripped():
    assert make_photo_name('a/b:c*d?e"f<g>h|i', "2026-12-03") == "2026-12-03_abcdefghi.jpg"


def test_empty_text_falls_back_to_default_slug():
    assert make_photo_name("", "2026-12-03") == "2026-12-03_图片.jpg"


def test_max_len_truncates_slug():
    out = make_photo_name("一二三四五六七八九十", "2026-12-03", max_len=4)
    assert out == "2026-12-03_一二三四.jpg"


def test_short_project_drops_noise_words():
    assert _short_project("B社区保障资金项目") == "B社区"
    assert _short_project("A社区社区激励资金项目") == "A社区"
    # 去完为空时退回原名，别产出空标签
    assert _short_project("社区") == "社区"


def test_fallback_used_when_ocr_empty():
    """OCR 没认到字时，用「项目 + 活动」兜底，而不是无意义的「图片」。"""
    fallback = _fallback_name("B社区保障资金项目", "16-微创投公益行动-第一期")
    assert fallback == "B社区 16-微创投公益行动-第一期"
    assert make_photo_name("", "2026-12-07", fallback=fallback) == (
        "2026-12-07_B社区 16-微创投公益行动-第一期.jpg"
    )


def test_ocr_text_wins_over_fallback():
    assert make_photo_name("签到表", "2026-12-07", fallback="B社区 01-活动") == (
        "2026-12-07_签到表.jpg"
    )
