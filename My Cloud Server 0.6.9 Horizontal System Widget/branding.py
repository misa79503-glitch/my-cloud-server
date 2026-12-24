from __future__ import annotations

from io import BytesIO
import re
from pathlib import Path
from PIL import Image, ImageDraw

BLACK = "#000000"
DEFAULT_ACCENT = "#8B5CF6"


def normalize_accent(value: str | None) -> str:
    if isinstance(value, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", value):
        return value.upper()
    return DEFAULT_ACCENT


def make_brand_icon(accent: str = DEFAULT_ACCENT, size: int = 512) -> Image.Image:
    """Flat app mark: pure black background, accent cloud, black upload arrow."""
    accent = normalize_accent(accent)
    size = max(32, min(1024, int(size)))
    scale = 4
    n = size * scale
    image = Image.new("RGB", (n, n), BLACK)
    draw = ImageDraw.Draw(image)

    # Broad cloud silhouette, leaving a clear black margin around the mark.
    draw.rounded_rectangle(
        (int(n * 0.20), int(n * 0.48), int(n * 0.80), int(n * 0.79)),
        radius=int(n * 0.15), fill=accent
    )
    draw.ellipse((int(n * 0.12), int(n * 0.39), int(n * 0.56), int(n * 0.79)), fill=accent)
    draw.ellipse((int(n * 0.30), int(n * 0.18), int(n * 0.72), int(n * 0.73)), fill=accent)
    draw.ellipse((int(n * 0.48), int(n * 0.37), int(n * 0.88), int(n * 0.79)), fill=accent)

    # Black upload arrow, centered and fully inside the cloud.
    arrow_width = max(8, int(n * 0.065))
    draw.line([(n * 0.50, n * 0.70), (n * 0.50, n * 0.39)], fill=BLACK, width=arrow_width)
    draw.line(
        [(n * 0.32, n * 0.55), (n * 0.50, n * 0.36), (n * 0.68, n * 0.55)],
        fill=BLACK, width=arrow_width, joint="curve"
    )
    return image.resize((size, size), Image.Resampling.LANCZOS)


def brand_png_bytes(accent: str = DEFAULT_ACCENT, size: int = 512) -> bytes:
    output = BytesIO()
    make_brand_icon(accent, size).save(output, format="PNG", optimize=True)
    return output.getvalue()


def save_brand_assets(directory: str | Path, accent: str = DEFAULT_ACCENT) -> None:
    target = Path(directory)
    target.mkdir(parents=True, exist_ok=True)
    for filename, size in (("icon-192.png", 192), ("icon-512.png", 512), ("apple-touch-icon.png", 180)):
        make_brand_icon(accent, size).save(target / filename, format="PNG", optimize=True)
    make_brand_icon(accent, 256).save(
        target / "MyCloudServer.ico", format="ICO",
        sizes=[(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)]
    )
