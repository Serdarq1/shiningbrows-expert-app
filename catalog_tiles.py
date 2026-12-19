"""Render a package tile for native clients that display a single image URL."""
from functools import lru_cache
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

PRODUCT_PAIRS = (
    ("Saç & Kaş Vitamini", "3+1 Shining Vitamin"),
    ("Hybrid Remover", "3+1 Shining Remover"),
    ("Brow Henna Dark", "3+1 Shining Henna Dark Brown"),
    ("Brow Henna Medium", "3+1 Shining Henna Medium Brown"),
    ("Brow Henna Light", "3+1 Shining Henna Light Brown"),
    ("Vitamin Home Serum", "5+1 Vitamin Home Serum"),
    ("Intensive Repairing Care Cream", "5+1 Intensive Repairing Care Cream"),
    ("Vitamin Hair Elixir", "5+1 Vitamin Hair Elixir"),
)
POSITIONS = {name: 2*i+j for i, pair in enumerate(PRODUCT_PAIRS) for j, name in enumerate(pair)}
PACKAGES = {package for _, package in PRODUCT_PAIRS}


@lru_cache(maxsize=len(PACKAGES))
def package_tile(name: str) -> bytes:
    if name not in PACKAGES:
        raise KeyError(name)
    path = Path(__file__).parent / "static" / "img" / "product-images" / (name + ".webp")
    with Image.open(path) as photo:
        tile = photo.convert("RGB")
    # The grid center-crops to a square. The detail page uses the full height.
    size = min(tile.size)
    scale = 3
    w, h = round(size * .29), round(size * .15)
    badge = Image.new("RGBA", (w * scale, h * scale))
    draw = ImageDraw.Draw(badge)
    draw.rounded_rectangle((0, 0, badge.width-1, badge.height-1), radius=badge.height//2,
                           fill="#251D18", outline="#F2D6A6", width=scale*2)
    font = ImageFont.load_default(size=round(h * scale * .62))
    label = name.split()[0]
    for i, char in enumerate(label):
        x0, y0, x1, y1 = font.getbbox(char)
        center = badge.width * (.5 + (i - 1) * .213)
        draw.text((round(center - (x0+x1)/2), round((badge.height-y0-y1)/2)), char,
                  font=font, fill="#F4C980" if char == "+" else "#FFFAF2", stroke_width=scale*2)
    badge = badge.resize((w, h), Image.Resampling.LANCZOS)
    inset = round(size * .055)
    tile.paste(badge, ((tile.width+size)//2-w-inset, (tile.height-size)//2+inset), badge)
    result = BytesIO()
    tile.save(result, "WEBP", quality=92)
    return result.getvalue()
