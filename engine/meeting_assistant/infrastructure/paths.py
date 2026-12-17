"""Filesystem path helpers shared by catalog installs and runtime verification."""

from __future__ import annotations

import os
from pathlib import Path


def long_path(path: Path) -> Path:
    # Windows MAX_PATH: deep runtime trees (e.g. torch licenses) exceed 260 chars under the
    # install root; the \\?\ device prefix opts out of the limit.
    text = str(path)
    if os.name == "nt" and len(text) > 240 and not text.startswith("\\\\?\\"):
        return Path("\\\\?\\" + text)
    return path
