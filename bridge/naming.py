"""按 OCR 文本生成有意义的图片文件名。"""

from __future__ import annotations

import re
import unicodedata

# 文件名非法字符，以及除空白外的控制字符（\t\n\v\f\r 交由空白压缩处理）
_INVALID_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x08\x0e-\x1f\x7f]')
_WHITESPACE = re.compile(r"\s+")

# 文件名中允许保留的分隔符
_KEEP_SYMBOLS = "-_"

_FALLBACK_SLUG = "图片"


def _clean_text(text: str) -> str:
    """去控制字符、压缩空白，并把标点等无意义字符转为空格。"""
    text = unicodedata.normalize("NFKC", text or "")
    text = _INVALID_CHARS.sub("", text)

    chars: list[str] = []
    for char in text:
        if char.isalnum() or char.isspace() or char in _KEEP_SYMBOLS:
            chars.append(char)
        else:
            # 标点、符号等转为空格，避免英文单词粘连
            chars.append(" ")

    return _WHITESPACE.sub(" ", "".join(chars)).strip()


def _normalize_ext(ext: str) -> str:
    """确保扩展名以点开头。"""
    ext = (ext or "").strip()
    if not ext:
        return ""
    return ext if ext.startswith(".") else f".{ext}"


def make_photo_name(
    ocr_text: str,
    shot_date: str,
    ext: str = ".jpg",
    max_len: int = 40,
) -> str:
    """由 OCR 文本生成 `"{shot_date}_{slug}{ext}"`。

    - 去掉文件名非法字符、控制字符，压缩空白
    - 只保留中英文、数字、空格与 `-` `_`，避免其他标点进入文件名
    - slug 为空时回退为 `"图片"`
    - `max_len` 限制 slug 长度（按字符计）
    """
    slug = _clean_text(ocr_text)
    if max_len > 0:
        slug = slug[:max_len]
    slug = slug.strip(" -_")
    if not slug:
        slug = _FALLBACK_SLUG

    return f"{shot_date}_{slug}{_normalize_ext(ext)}"
