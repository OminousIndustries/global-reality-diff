"""Pillow vision tests: 4K PNG input is compressed to <=1280px-wide JPEG for
the LLM payload while the full-resolution original is preserved untouched."""

from __future__ import annotations

import io

from PIL import Image

from app.vision import (
    VISION_JPEG_QUALITY,
    VISION_MAX_WIDTH,
    downscale_for_vision,
    sniff_image_format,
    to_data_uri,
)


def make_png(width: int, height: int) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), (12, 34, 56)).save(buffer, format="PNG")
    return buffer.getvalue()


def test_4k_png_downscaled_to_max_1280_width_jpeg():
    original = make_png(3840, 2160)
    copy = downscale_for_vision(original)

    # LLM payload copy: <= 1280 px wide, proportional, JPEG, RGB.
    assert copy.width <= VISION_MAX_WIDTH == 1280
    assert copy.width == 1280
    assert copy.height == 720
    assert copy.source_width == 3840 and copy.source_height == 2160
    with Image.open(io.BytesIO(copy.jpeg_bytes)) as im:
        assert im.format == "JPEG"
        assert im.mode == "RGB"  # alpha stripped for vision payload
        assert im.size == (1280, 720)
    assert copy.data_uri.startswith("data:image/jpeg;base64,")
    # JPEG compression actually happened (raw 4K PNG would be far larger).
    assert len(copy.jpeg_bytes) < len(original)


def test_full_resolution_original_preserved_untouched():
    original = make_png(3840, 2160)
    snapshot = bytes(original)
    copy = downscale_for_vision(original)
    # The browser-serving bytes are byte-identical to the input.
    assert original == snapshot
    fmt, width, height = sniff_image_format(original)
    assert (fmt, width, height) == ("PNG", 3840, 2160)
    # ...while the vision copy is the downscaled one.
    assert copy.width < width


def test_small_images_not_upscaled():
    original = make_png(800, 600)
    copy = downscale_for_vision(original)
    assert copy.width == 800
    assert copy.height == 600


def test_rgba_converted_to_rgb():
    buffer = io.BytesIO()
    Image.new("RGBA", (2000, 1000), (10, 20, 30, 128)).save(buffer, format="PNG")
    copy = downscale_for_vision(buffer.getvalue())
    with Image.open(io.BytesIO(copy.jpeg_bytes)) as im:
        assert im.mode == "RGB"


def test_quality_and_data_uri_helpers():
    # Noisy image so JPEG quality visibly affects payload size.
    noise = Image.effect_noise((400, 300), 128).convert("RGB")
    buffer = io.BytesIO()
    noise.save(buffer, format="PNG")
    original = buffer.getvalue()
    high = downscale_for_vision(original, quality=95)
    low = downscale_for_vision(original, quality=60)
    assert len(high.jpeg_bytes) > len(low.jpeg_bytes)
    assert VISION_JPEG_QUALITY == 80
    assert to_data_uri(b"abc") == "data:image/jpeg;base64,YWJj"


def test_sniff_image_format_defensive():
    assert sniff_image_format(b"not an image") == (None, None, None)
    png = make_png(10, 10)
    assert sniff_image_format(png) == ("PNG", 10, 10)
