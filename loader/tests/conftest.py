"""Shared test bootstrap for loader tests.

Puts loader/ on sys.path (tests import embed/ask directly) and scrubs EMBED_MODEL
so the DEFAULT model under test is deterministic, not whatever the ambient shell
exports (drift between the two hardcoded defaults is exactly what we pin here).
"""
import os
import sys
from pathlib import Path

os.environ.pop("EMBED_MODEL", None)

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
