"""素材图片处理：压缩到入包规格（T-7：立绘长边 768、背景 1920×1080）。"""

from __future__ import annotations

import io

from PIL import Image


class ImageProcessError(Exception):
    """图片处理失败（坏文件、无法解码等）。"""


def _load(data: bytes) -> Image.Image:
    try:
        img = Image.open(io.BytesIO(data))
        img.load()
    except Exception as e:
        raise ImageProcessError(f"图片解码失败：{e}") from e
    return img


def fit_long_edge(data: bytes, long_edge: int) -> bytes:
    """等比缩到长边 ≤ long_edge（只缩不放），保持透明通道，输出 PNG。"""
    img = _load(data)
    w, h = img.size
    longest = max(w, h)
    if longest > long_edge:
        scale = long_edge / longest
        img = img.resize((max(1, round(w * scale)), max(1, round(h * scale))), Image.LANCZOS)
    out = io.BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()


def fit_exact(data: bytes, width: int, height: int) -> bytes:
    """缩放到精确尺寸（背景用），输出 PNG。"""
    img = _load(data)
    if img.size != (width, height):
        img = img.resize((width, height), Image.LANCZOS)
    out = io.BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()


def has_transparent_pixels(data: bytes) -> bool:
    """检测图片是否真的含透明像素（透明底立绘真测断言用）。"""
    img = _load(data)
    if img.mode not in ("RGBA", "LA") and not (img.mode == "P" and "transparency" in img.info):
        return False
    alpha = img.convert("RGBA").getchannel("A")
    min_alpha, _max = alpha.getextrema()
    return min_alpha == 0
