#!/usr/bin/env python3
"""Assemble the phone preview without copying account data or application services."""
import argparse
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

source = Path(__file__).resolve().parent
repo = source.parents[1]
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("output", type=Path)
out = parser.parse_args().output.resolve()
if out.is_relative_to(repo) or out.exists():
    parser.error("Choose a new output directory outside the repository.")

with TemporaryDirectory(prefix="shack-public-catalog-") as snapshot:
    staging = Path(snapshot)
    subprocess.run([sys.executable, "-B", str(repo / "hass/sitegen.py"), "--publish", snapshot],
                   cwd=repo, check=True)
    out.mkdir()
    for path in ("catalog-products.js", "producers.js"):
        shutil.copyfile(staging / path, out / path)
    shutil.copytree(staging / "assets" / "products", out / "assets" / "products")
    for path in ("logo-header.png", "favicon.png"):
        shutil.copyfile(staging / "assets" / path, out / "assets" / path)
    for path in ("index.html", "counter.css", "counter.js"):
        shutil.copyfile(source / path, out / path)
print(f"Produce counter preview ready at {out}")
