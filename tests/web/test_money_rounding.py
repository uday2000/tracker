"""Review A notes for PR #162: screen rounding, same-day notes and the footer date."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from chavanni.core import clock


def _payload(res: object) -> dict:
    sc = getattr(res, "structured_content", None)
    return sc.get("result", sc) if isinstance(sc, dict) else res

@pytest.fixture(autouse=True)
def _pinned_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    fixed = datetime(2026, 12, 10, 6, 0, tzinfo=UTC)
    monkeypatch.setattr(clock, "now_utc", lambda: fixed)