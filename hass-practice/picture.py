"""Decode a product image and return a metadata-free thumbnail."""
from io import BytesIO

from PIL import Image, ImageOps, UnidentifiedImageError


def webp(data):
    try:
        with Image.open(BytesIO(data), formats=["JPEG", "PNG", "WEBP"]) as image:
            if image.width * image.height > 16_000_000:
                raise ValueError("Photo exceeds the pixel limit.")
            pixels = ImageOps.exif_transpose(image).convert("RGB")
            pixels.thumbnail((640, 640), Image.Resampling.LANCZOS)
            target = BytesIO()
            pixels.save(target, format="WEBP", quality=82)
            return target.getvalue()
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError) as exc:
        raise ValueError("Photo could not be decoded.") from exc
