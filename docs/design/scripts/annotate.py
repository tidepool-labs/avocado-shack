"""Number a few observed regions without changing the original captures."""
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont

root = Path(__file__).resolve().parent.parent / "evidence"
pages = {
    "item": ("390-item.png", [(26,228,"1"),(29,521,"2"),(29,629,"3")]),
    "home": ("390-home.png", [(67,189,"1"),(26,266,"2"),(357,626,"3")]),
    "catalog": ("390-catalog.png", [(39,375,"1"),(350,423,"2"),(354,499,"3")]),
}
try:
    font = ImageFont.truetype("/System/Library/Fonts/Helvetica.ttc", 18)
except OSError:
    font = ImageFont.load_default(size=18)
for name,(source,markers) in pages.items():
    image = Image.open(root / source).convert("RGB")
    draw = ImageDraw.Draw(image)
    for x,y,label in markers:
        draw.ellipse((x-13,y-13,x+13,y+13),fill="#8e3829",outline="white",width=2)
        draw.text((x,y),label,fill="white",font=font,anchor="mm")
    image.save(root / f"annotation-{name}.png", optimize=True)
