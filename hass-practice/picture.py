"""Decode a product image and return a metadata-free thumbnail."""
from io import BytesIO
import subprocess

from PIL import Image, ImageOps, UnidentifiedImageError


def model_jpeg(pixels):
    """Convert the already decoded and scrubbed thumbnail to the model's image format."""
    with Image.open(BytesIO(pixels), formats=["WEBP"]) as image:
        output = BytesIO()
        image.save(output, format="JPEG", quality=90)
        return output.getvalue()


def label(pixels, layout="11"):
    """Independently read visible text without sending the photo elsewhere."""
    try:
        result = subprocess.run(
            ["/usr/bin/tesseract", "stdin", "stdout", "--psm", layout], input=pixels,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=3, check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return " ".join(result.stdout.decode(errors="replace").split())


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
