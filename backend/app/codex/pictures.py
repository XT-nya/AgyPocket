"""Raster-only payloads for phone input, native Codex files and inline images."""
from __future__ import annotations

import base64
from dataclasses import dataclass
import io
import re
import warnings

from PIL import Image, ImageOps

# Keep binary content out of JSON snapshots. Raw native images are loaded on tap.
MAX_READ = 32 * 1024 * 1024
MAX_UPLOAD = 8 * 1024 * 1024
MAX_PIXELS = 40_000_000
MIME = {"JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp", "GIF": "image/gif",
        "BMP": "image/bmp", "AVIF": "image/avif", "ICO": "image/x-icon"}


@dataclass(frozen=True)
class Picture:
    data: bytes
    mime: str

    @property
    def suffix(self):
        return "." + {"image/jpeg": "jpg", "image/x-icon": "ico"}.get(self.mime, self.mime[6:])

    def url(self):
        return f"data:{self.mime};base64," + base64.b64encode(self.data).decode("ascii")


def unpack(value, *, raw=False, limit=MAX_READ):
    """Never fetch external URLs or accept HTML or SVG as image input."""
    if not isinstance(value, str) or not value or len(value) > limit * 4 // 3 + 128:
        raise ValueError("image length")
    mime = ""
    if value.startswith("data:"):
        header, _, value = value.partition(",")
        if not re.fullmatch(r"data:image/(?:jpg|jpeg|png|gif|webp|bmp|avif|x-icon);base64", header):
            raise ValueError("image type")
        mime = header[5:-7].replace("image/jpg", "image/jpeg")
    elif not raw:
        raise ValueError("inline images only")
    data = base64.b64decode(value, validate=True)
    if not 0 < len(data) <= limit:
        raise ValueError("image length")
    return data, mime


def inspect(data: bytes, mime: str = "", *, preview=False, validate=False) -> Picture:
    if not 0 < len(data) <= MAX_READ:
        raise ValueError("image length")
    # Only the first frame is included in a preview. Never forward EXIF or other
    # metadata with a thumbnail. Users can still open the original separately.
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data), formats=[f for f in MIME if f in Image.registered_extensions().values()]) as im:
                actual = MIME[im.format]
                if im.width * im.height > MAX_PIXELS or (mime and actual != mime):
                    raise ValueError("invalid dimensions or format")
                if validate:
                    im.verify()
                elif preview:
                    im.draft("RGB", (800, 800))
                    im.thumbnail((800, 800), Image.Resampling.LANCZOS)
                    image = ImageOps.exif_transpose(im)
                    alpha = "A" in image.getbands() or image.info.get("transparency") is not None
                    image = image.convert("RGBA" if alpha else "RGB")
                    image.info.clear()
                    output = io.BytesIO()
                    image.save(output, "WEBP", quality=82, method=3)
                    return Picture(output.getvalue(), "image/webp")
                return Picture(data, actual)
    except (Image.DecompressionBombWarning, Image.DecompressionBombError, SyntaxError, OSError,
            TypeError, KeyError, OverflowError, EOFError) as exc:
        raise ValueError("invalid image") from exc


def uploads(values: list[str]) -> list[Picture]:
    """One authenticated request carries all images, without an upload ticket."""
    if len(values) > 4 or sum(len(v) for v in values) > MAX_UPLOAD * 4 // 3 + 512:
        raise ValueError("image budget")
    result = []
    left = MAX_UPLOAD
    for value in values:
        data, mime = unpack(value, limit=left)
        if mime not in {"image/jpeg", "image/png", "image/webp"}:
            raise ValueError("unsupported input")
        result.append(inspect(data, mime, validate=True))
        left -= len(data)
    return result
