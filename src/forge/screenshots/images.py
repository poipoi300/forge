"""Decide whether a capture replaces the committed image.

Rendering is not bit-exact between runs (GPU timing, animation phase), so a capture
replaces the committed PNG only when enough pixels differ by more than a tolerance.
That keeps the repository free of commits that change nothing a reader can see.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from PIL import Image, ImageChops

from forge.screenshots.scenario import Encoding, Threshold

Outcome = Literal["new", "updated", "unchanged"]


def changed_fraction(old: Path, new: Path, tolerance: int) -> float:
    """The share of pixels whose largest channel difference exceeds `tolerance`; 1.0 if sizes differ."""
    with Image.open(old) as a, Image.open(new) as b:
        first, second = a.convert("RGBA"), b.convert("RGBA")
    if first.size != second.size:
        return 1.0
    channels = ImageChops.difference(first, second).split()
    largest = channels[0]
    for channel in channels[1:]:
        largest = ImageChops.lighter(largest, channel)
    histogram = largest.histogram()
    return sum(histogram[tolerance + 1 :]) / (first.width * first.height)


def encode(capture: Path, out: Path, encoding: Encoding) -> None:
    with Image.open(capture) as image:
        if encoding.format == "png":
            image.save(out, format="PNG", optimize=True)
        elif encoding.format == "webp":
            image.save(out, format="WEBP", quality=encoding.quality, method=6)
        else:
            image.convert("RGB").save(out, format="JPEG", quality=encoding.quality, optimize=True, progressive=True)


def publish(capture: Path, target: Path, threshold: Threshold, encoding: Encoding, *, force: bool = False) -> Outcome:
    """Encode `capture` and replace `target` with it unless the two look the same.

    The comparison uses the encoded image, so lossy compression alone never counts as a change.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    staged = target.with_name(f".{target.name}.tmp")
    try:
        encode(capture, staged, encoding)
        outcome: Outcome = "updated" if target.exists() else "new"
        if (
            outcome == "updated"
            and not force
            and changed_fraction(target, staged, threshold.pixel_tolerance) <= threshold.max_changed_fraction
        ):
            return "unchanged"
        staged.replace(target)
        return outcome
    finally:
        staged.unlink(missing_ok=True)
