"""Thin launcher shim forwarding to `cosori_smartsync/service.py`.

Allows running `.venv/bin/python service.py` and `import service` directly from
the repository root while keeping `cosori_smartsync/` self-contained for both
Home Assistant App and standalone Docker builds.
"""

from __future__ import annotations

from pathlib import Path
import sys

_PKG_DIR = str(Path(__file__).resolve().parent / "cosori_smartsync")
if _PKG_DIR not in sys.path:
    sys.path.insert(0, _PKG_DIR)

from cosori_smartsync.service import *  # noqa: F401, F403, E402
from cosori_smartsync.service import main  # noqa: E402

if __name__ == "__main__":
    main()
