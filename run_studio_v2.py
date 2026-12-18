#!/usr/bin/env python3
"""Entry-point runner for Studio Control Center v2 (Path B daemon + web UI)."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from studio_core.server import main

if __name__ == "__main__":
    main()
