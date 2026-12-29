"""Confined child entry point."""
import sys

sys.path.insert(0, "/app")

from serve import child

child()
