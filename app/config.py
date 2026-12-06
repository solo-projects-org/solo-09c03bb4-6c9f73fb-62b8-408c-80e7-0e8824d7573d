"""Runtime configuration.

Data layout under ``DATA_DIR`` (each pier gets its own directory)::

    DATA_DIR/<pier_id>/manifest.json
    DATA_DIR/<pier_id>/page_<n>.json
"""

from __future__ import annotations

import os
from pathlib import Path

DEFAULT_DATA_DIR = Path(__file__).resolve().parent.parent / "data"

# The two piers being checked.  ``left`` / ``right`` are the stable pier ids
# used both on disk and in the API contract.
PIER_IDS: tuple[str, str] = ("left", "right")


def data_dir() -> Path:
    return Path(os.environ.get("DATA_DIR", str(DEFAULT_DATA_DIR))).resolve()


def pier_dir(pier_id: str) -> Path:
    return data_dir() / pier_id


def manifest_path(pier_id: str) -> Path:
    return pier_dir(pier_id) / "manifest.json"


def page_path(pier_id: str, file_name: str) -> Path:
    return pier_dir(pier_id) / file_name
