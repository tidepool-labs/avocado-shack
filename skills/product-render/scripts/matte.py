"""The product's outline: BiRefNet (MIT licence) as a local ONNX file on the CPU. It only says WHERE the product is; it never draws a pixel."""
from __future__ import annotations

import functools
import hashlib
import os
from pathlib import Path

import numpy as np
from PIL import Image

MODEL = Path.home() / ".local/share/hass/models/birefnet.onnx"
MODEL_SHA = "58f621f00f5d756097615970a88a791584600dcf7c45b18a0a6267535a1ebd3c"
CACHE = Path.home() / ".cache/product-render/outlines"
MEAN, STD = np.array([.485, .456, .406], np.float32), np.array([.229, .224, .225], np.float32)


@functools.lru_cache(maxsize=2)
def model_sha(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while chunk := fh.read(1 << 22):
            h.update(chunk)
    return h.hexdigest()


@functools.lru_cache(maxsize=1)
def session(path):
    if model_sha(path) != MODEL_SHA:
        raise OSError(f"{path} is not the outline model this style was approved with")
    import onnxruntime as ort  # only when an outline is not in the cache yet

    o = ort.SessionOptions()
    o.intra_op_num_threads = int(os.environ.get("PRODUCT_RENDER_THREADS", "8"))
    o.enable_cpu_mem_arena = o.enable_mem_pattern = False  # keeps it near 8 GB instead of 20
    return ort.InferenceSession(str(path), o, providers=["CPUExecutionProvider"])


def outline(im, model, cache, key):
    """Soft outline 0..1 at the photo's own size. Kept in ``cache`` under the photo's sha256, so a second run is quick."""
    kept = Path(cache) / f"{key}-{MODEL_SHA[:12]}.png" if cache else None
    if kept and kept.is_file():
        try:
            with Image.open(kept) as cached:
                m = cached.convert("L")
        except (OSError, SyntaxError):
            pass  # A damaged derived outline is a cache miss.
        else:
            if m.size == im.size:
                return np.asarray(m, np.float32) / 255
    run = session(str(model))
    x = np.asarray(im.resize((1024, 1024), Image.Resampling.LANCZOS), np.float32) / 255
    y = np.squeeze(run.run(None, {run.get_inputs()[0].name: ((x - MEAN) / STD).transpose(2, 0, 1)[None]})[-1])
    if y.min() < -.01 or y.max() > 1.01:
        y = 1 / (1 + np.exp(-y))
    m = Image.fromarray((np.clip(y, 0, 1) * 255).round().astype(np.uint8)).resize(im.size, Image.Resampling.BICUBIC)
    if kept:
        kept.parent.mkdir(parents=True, exist_ok=True)
        tmp = kept.with_suffix(f".{os.getpid()}.tmp")
        m.save(tmp, "PNG")
        os.replace(tmp, kept)
    return np.asarray(m, np.float32) / 255
