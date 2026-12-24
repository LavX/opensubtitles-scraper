"""Pytest configuration ensuring tests import the repo root and vendored cloudscraper."""

import sys
from pathlib import Path

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
_VENDOR_DIR = str(Path(__file__).resolve().parent.parent / "vendor")

if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)
if _VENDOR_DIR not in sys.path:
    sys.path.insert(0, _VENDOR_DIR)
