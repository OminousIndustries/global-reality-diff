"""Pillow helpers for Stage 3 vision-payload sizing.

CRITICAL sizing rule: raw full-resolution/4K screenshots are NEVER sent
directly to Qwen4 Vision (multimodal GPU OOM / CPU fallback risk). Each
Stage-3 screenshot is copied, downscaled to at most ``VISION_MAX_WIDTH``
pixels wide, converted to RGB, and JPEG-compressed (~quality 80) before being
embedded as an ``image_url`` base64 data URI in the chat-completion call.

The crisp full-resolution originals are stored untouched and served to the
browser (Visual Proof Strip + zoom lightbox) via
``GET /api/runs/{run_id}/screenshots/{country}``.
"""

from __future__ import annotations

import base64
import io
from dataclasses import dataclass
from typing import Optional, Tuple

from PIL import Image

VISION_MAX_WIDTH = 1280
VISION_JPEG_QUALITY = 80


@dataclass
class VisionCopy:
    """A downscaled JPEG copy of a screenshot, safe for the LLM payload."""

    jpeg_bytes: bytes
    width: int
    height: int
    source_width: int
    source_height: int
    data_uri: str

    @property
    def approx_bytes(self) -> int:
        return len(self.jpeg_bytes)


def sniff_image_format(image_bytes: bytes) -> Tuple[Optional[str], Optional[int], Optional[int]]:
    """Return ``(format, width, height)`` for image bytes, defensively."""
    try:
        with Image.open(io.BytesIO(image_bytes)) as im:
            return (im.format, im.width, im.height)
    except Exception:
        return (None, None, None)


def downscale_for_vision(
    image_bytes: bytes,
    *,
    max_width: int = VISION_MAX_WIDTH,
    quality: int = VISION_JPEG_QUALITY,
) -> VisionCopy:
    """Downscale + JPEG-compress a screenshot copy for the Vision LLM payload.

    The input ``image_bytes`` is never mutated; callers keep serving the
    original full-resolution bytes to the browser.
    """
    with Image.open(io.BytesIO(image_bytes)) as im:
        im.load()
        source_width, source_height = im.size
        if im.mode != "RGB":
            im = im.convert("RGB")
        target_width = source_width
        target_height = source_height
        if source_width > max_width:
            target_width = max_width
            target_height = max(1, round(source_height * max_width / source_width))
            im = im.resize((target_width, target_height), Image.LANCZOS)
        buffer = io.BytesIO()
        im.save(buffer, format="JPEG", quality=quality, optimize=True)
        jpeg_bytes = buffer.getvalue()

    return VisionCopy(
        jpeg_bytes=jpeg_bytes,
        width=target_width,
        height=target_height,
        source_width=source_width,
        source_height=source_height,
        data_uri=to_data_uri(jpeg_bytes),
    )


def to_data_uri(jpeg_bytes: bytes) -> str:
    """Render JPEG bytes as an OpenAI-compatible ``image_url`` data URI."""
    encoded = base64.b64encode(jpeg_bytes).decode("ascii")
    return f"data:image/jpeg;base64,{encoded}"
