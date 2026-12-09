"""Checking the downloaded avatar: real format, matching extension, size."""

from __future__ import annotations

import io
from dataclasses import dataclass

from PIL import Image, UnidentifiedImageError

from .errors import FactoryError

FORMAT_EXT = {"JPEG": "jpg", "PNG": "png", "WEBP": "webp"}
ALLOWED_EXT = ("jpg", "jpeg", "png", "webp")
MAX_BYTES = 25 * 1024 * 1024
TARGET_RATIO = 3 / 4  # the site shows portraits at 3:4
RATIO_TOLERANCE = 0.03


@dataclass(frozen=True)
class ImageInfo:
    ext: str
    format: str
    width: int
    height: int
    size: int
    warnings: tuple[str, ...] = ()


def inspect_image(data: bytes) -> ImageInfo:
    if not data:
        raise FactoryError("Görsel boş.")
    if len(data) > MAX_BYTES:
        raise FactoryError(f"Görsel çok büyük ({len(data)} bayt, sınır {MAX_BYTES}).")
    try:
        with Image.open(io.BytesIO(data)) as probe:
            probe.verify()
        with Image.open(io.BytesIO(data)) as img:
            fmt = img.format or ""
            width, height = img.size
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise FactoryError(f"İndirilen dosya geçerli bir görsel değil: {exc}") from exc
    ext = FORMAT_EXT.get(fmt)
    if ext is None:
        raise FactoryError(f"Desteklenmeyen görsel biçimi: {fmt or 'bilinmiyor'} (jpg, png, webp desteklenir).")
    warnings = []
    ratio = width / height
    if abs(ratio - TARGET_RATIO) > RATIO_TOLERANCE:
        warnings.append(f"Görsel oranı {width}x{height} (≈{ratio:.2f}); web 3:4 portre gösteriyor, kenarlar kırpılabilir.")
    return ImageInfo(ext, fmt, width, height, len(data), tuple(warnings))
