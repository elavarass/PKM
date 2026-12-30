"""Vercel Python serverless entrypoint for Synapse PKM."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app import PKMRequestHandler  # noqa: E402


class handler(PKMRequestHandler):
    """Vercel serverless HTTP request handler."""

    pass
