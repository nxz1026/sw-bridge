"""端侧 OCR。

使用 `rapidocr_onnxruntime` 在本地完成中英文识别，不发起任何网络请求。
模型采用懒加载：首次识别时才创建实例，之后在进程内复用。
"""

from __future__ import annotations

import threading
from typing import Any

_ENGINE: Any | None = None
_ENGINE_LOCK = threading.Lock()

# 同一行内允许的纵向偏差（相对文字框高度）
_LINE_TOLERANCE = 0.6


def _get_engine() -> Any:
    """返回进程内共享的 OCR 引擎，首次调用时创建。"""
    global _ENGINE
    if _ENGINE is None:
        with _ENGINE_LOCK:
            if _ENGINE is None:
                from rapidocr_onnxruntime import RapidOCR

                _ENGINE = RapidOCR()
    return _ENGINE


def _as_list(value: Any) -> list:
    """把 numpy 数组等序列统一转成普通 list。"""
    if value is None:
        return []
    if hasattr(value, "tolist"):
        value = value.tolist()
    return list(value)


def _normalize_box(raw_box: Any) -> list[list[float]]:
    """把识别框统一成 `[[x, y], ...]`。

    兼容 rapidocr 返回的 `(4, 2)` 数组和扁平坐标序列；异常结构返回空列表。
    """
    try:
        points = _as_list(raw_box)
        if points and not isinstance(points[0], (list, tuple)):
            if len(points) % 2 != 0:
                return []
            points = [points[i : i + 2] for i in range(0, len(points), 2)]

        normalized: list[list[float]] = []
        for point in points:
            coords = _as_list(point)
            if len(coords) < 2:
                return []
            normalized.append([float(coords[0]), float(coords[1])])
        return normalized
    except (TypeError, ValueError):
        return []


def _box_top(box: list[list[float]]) -> float:
    """文字框上边缘（左上角 y）。"""
    return min(point[1] for point in box)


def _box_bottom(box: list[list[float]]) -> float:
    return max(point[1] for point in box)


def _box_left(box: list[list[float]]) -> float:
    """文字框左边缘（左上角 x）。"""
    return min(point[0] for point in box)


class OcrEngine:
    """端侧 OCR 引擎。"""

    def recognize(self, image: bytes) -> list[dict]:
        """识别图片字节，返回 `[{"text", "score", "box"}, ...]`。

        图片损坏或没有识别到文本时返回空列表，不抛异常。
        """
        if not image:
            return []

        try:
            result, _ = _get_engine()(image)
        except Exception:  # 损坏图片、解码失败等
            return []

        if not result:
            return []

        items: list[dict] = []
        for raw in result:
            try:
                box = _normalize_box(raw[0])
                text = str(raw[1]).strip()
                score = float(raw[2])
            except (TypeError, ValueError, IndexError):
                continue
            if not box or not text:
                continue
            items.append({"text": text, "score": score, "box": box})
        return items

    def recognize_text(self, image: bytes) -> str:
        """识别图片并拼接为文本。

        先按文字框左上角 y 聚类成行，行内按 x 排序，行间用换行分隔。
        没有文本时返回空字符串。
        """
        items = self.recognize(image)
        if not items:
            return ""

        ordered = sorted(items, key=lambda item: _box_top(item["box"]))
        lines: list[dict] = []
        for item in ordered:
            box = item["box"]
            top = _box_top(box)
            height = max(_box_bottom(box) - top, 1.0)
            if lines:
                line = lines[-1]
                tolerance = max(height, line["height"]) * _LINE_TOLERANCE
                if abs(top - line["top"]) <= tolerance:
                    line["items"].append(item)
                    line["top"] = (line["top"] + top) / 2
                    line["height"] = max(line["height"], height)
                    continue
            lines.append({"top": top, "height": height, "items": [item]})

        rows: list[str] = []
        for line in lines:
            parts = sorted(line["items"], key=lambda entry: _box_left(entry["box"]))
            text = "".join(part["text"] for part in parts).strip()
            if text:
                rows.append(text)
        return "\n".join(rows)
