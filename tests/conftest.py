"""Shared pytest configuration: keep unit tests isolated from live local IB Gateway sockets."""
from __future__ import annotations

from pathlib import Path
import sys

import pytest

ROOT = str(Path(__file__).resolve().parent.parent)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


@pytest.fixture(autouse=True)
def _disable_live_ibkr_options_in_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("IBKR_OPTIONS_DISABLE", "1")
