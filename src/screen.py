"""Lightweight primary-monitor screen capture, visual diff, grid overlay and zoom crops."""

from dataclasses import dataclass, field
from io import BytesIO
from typing import Optional

import mss
import numpy as np
from PIL import Image, ImageDraw

_THUMB_SIZE = (480, 270)  # fine enough to see a single changed digit
_PIXEL_DELTA = 24  # grayscale delta that counts as a real change (ignores JPEG noise)
_MSS_FACTORY = getattr(mss, "MSS", None) or mss.mss  # mss>=10 renamed the factory


@dataclass(frozen=True)
class ScreenFrame:
    """Captured screenshot bytes along with the real monitor geometry.

    `raw` (full-resolution RGB image) and `thumb` (small grayscale array for fast diffs) are
    optional caches filled by `capture_primary_screen`; frames built elsewhere still work.
    """

    image_bytes: bytes
    width: int
    height: int
    left: int
    top: int
    raw: Optional[Image.Image] = field(default=None, compare=False, repr=False)
    thumb: Optional[np.ndarray] = field(default=None, compare=False, repr=False)


def _make_thumb(img: Image.Image) -> np.ndarray:
    return np.asarray(img.convert("L").resize(_THUMB_SIZE, Image.Resampling.BILINEAR), dtype=np.float32)


def capture_primary_screen(quality: int = 70, max_width: int = 1440) -> ScreenFrame:
    """Capture the primary monitor and return JPEG bytes, geometry and fast-diff thumbnail.

    Screens up to `max_width` wide are sent at native resolution (sharper targets, no resize
    cost). Wider screens are downscaled with a fast BILINEAR reduce.
    """
    with _MSS_FACTORY() as sct:
        monitor = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
        raw = sct.grab(monitor)

    img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
    send = img
    if max_width > 0 and img.width > max_width:
        ratio = max_width / float(img.width)
        new_height = max(1, int(img.height * ratio))
        send = img.resize((max_width, new_height), Image.Resampling.BILINEAR, reducing_gap=2.0)

    buffer = BytesIO()
    send.save(buffer, format="JPEG", quality=quality)

    return ScreenFrame(
        image_bytes=buffer.getvalue(),
        width=monitor["width"],
        height=monitor["height"],
        left=monitor["left"],
        top=monitor["top"],
        raw=img,
        thumb=_make_thumb(img),
    )


def _frame_image(frame: ScreenFrame) -> Image.Image:
    if frame.raw is not None:
        return frame.raw
    with Image.open(BytesIO(frame.image_bytes)) as im:
        return im.convert("RGB")


def annotate_grid_bytes(frame: ScreenFrame, quality: int = 80) -> bytes:
    """Return a copy of the frame with a subtle 0..1000 coordinate grid for hard targets."""
    with Image.open(BytesIO(frame.image_bytes)) as base_img:
        overlay = base_img.convert("RGBA")
        draw = ImageDraw.Draw(overlay)
        w, h = overlay.size

        for tick in range(100, 1000, 100):
            gx = int((tick / 1000.0) * w)
            gy = int((tick / 1000.0) * h)
            draw.line([(gx, 0), (gx, h)], fill=(255, 60, 60, 95), width=1)
            draw.line([(0, gy), (w, gy)], fill=(255, 60, 60, 95), width=1)
            draw.text((gx + 3, 4), str(tick), fill=(255, 240, 0, 220))
            draw.text((4, gy + 2), str(tick), fill=(255, 240, 0, 220))

        out = BytesIO()
        overlay.convert("RGB").save(out, format="JPEG", quality=quality)
        return out.getvalue()


def crop_zoom(
    frame: ScreenFrame,
    x: int,
    y: int,
    span: int = 220,
    zoom: float = 2.5,
    quality: int = 85,
) -> Optional[tuple[bytes, tuple[float, float, float, float]]]:
    """Crop a region of `span`x`span` (normalized 0..1000 units scaled per axis) around (x, y).

    Returns (jpeg_bytes, (left_n, top_n, width_n, height_n)) in normalized screen units so a
    point found inside the crop can be mapped back, or None if the image is unavailable.
    """
    try:
        img = _frame_image(frame)
    except Exception:
        return None
    w, h = img.size
    half = span / 2.0
    left_n = max(0.0, min(1000.0 - span, x - half))
    top_n = max(0.0, min(1000.0 - span, y - half))
    box = (
        int(left_n / 1000.0 * w),
        int(top_n / 1000.0 * h),
        int((left_n + span) / 1000.0 * w),
        int((top_n + span) / 1000.0 * h),
    )
    crop = img.crop(box)
    if crop.width < 2 or crop.height < 2:
        return None
    crop = crop.resize(
        (int(crop.width * zoom), int(crop.height * zoom)), Image.Resampling.BICUBIC
    )
    out = BytesIO()
    crop.save(out, format="JPEG", quality=quality)
    # Report the exact normalized rect actually cropped (integer pixel rounding).
    rect = (
        box[0] / w * 1000.0,
        box[1] / h * 1000.0,
        (box[2] - box[0]) / w * 1000.0,
        (box[3] - box[1]) / h * 1000.0,
    )
    return out.getvalue(), rect


def compute_frame_diff(prev_frame: ScreenFrame, curr_frame: ScreenFrame) -> float:
    """Return the percentage (0..100) of pixels that visibly changed between two screenshots.

    Counting changed pixels (instead of the mean intensity delta) keeps small but real
    changes visible: one digit changing in a calculator display is ~0.1%, while the old
    mean-based metric reported ~0.0% and made the agent think its click had failed.
    """
    if prev_frame.thumb is not None and curr_frame.thumb is not None:
        a, b = prev_frame.thumb, curr_frame.thumb
    else:
        with (
            Image.open(BytesIO(prev_frame.image_bytes)) as img_a,
            Image.open(BytesIO(curr_frame.image_bytes)) as img_b,
        ):
            a = np.asarray(img_a.convert("L").resize(_THUMB_SIZE), dtype=np.float32)
            b = np.asarray(img_b.convert("L").resize(_THUMB_SIZE), dtype=np.float32)
    if a.shape != b.shape:
        return 100.0
    return float(np.count_nonzero(np.abs(a - b) > _PIXEL_DELTA) / a.size * 100.0)


def region_diff(prev_frame: ScreenFrame, curr_frame: ScreenFrame, x: int, y: int, half: int = 40) -> float:
    """% of changed pixels in a window around normalized point (x, y) (~±115 px on 1366 wide)."""
    if prev_frame.thumb is None or curr_frame.thumb is None:
        return compute_frame_diff(prev_frame, curr_frame)
    h, w = prev_frame.thumb.shape
    cx = round(max(0, min(1000, x)) / 1000 * (w - 1))
    cy = round(max(0, min(1000, y)) / 1000 * (h - 1))
    sl = (slice(max(0, cy - half), cy + half + 1), slice(max(0, cx - half), cx + half + 1))
    a, b = prev_frame.thumb[sl], curr_frame.thumb[sl]
    if a.size == 0:
        return 0.0
    return float(np.count_nonzero(np.abs(a - b) > 24) / a.size * 100.0)
