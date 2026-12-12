"""A checkpoint pinned by ``CTXPACK_AS_OF`` alone writes the same bytes
twice.

``--as-of`` and ``CTXPACK_AS_OF`` both pin a pack's date. A pinned pack
must not read the clock anywhere, the journal row included, or a pinned
ledger cannot be rebuilt byte for byte. ``clock.pinned_as_of()`` is the
one place that says whether a pack is pinned.
"""

from __future__ import annotations

import datetime
import json
import time
from pathlib import Path

from ctxpack.agent.checkpoint import run_checkpoint

SEED = Path(__file__).resolve().parent.parent / ".ctx" / "seed" / \
    "ledger-seed-2026-12-06.jsonl"
JOURNAL = "checkpoints.jsonl"


def _clock_at(monkeypatch, moment: datetime.datetime, ticks: float):
    """Make the wall clock read ``moment`` and the monotonic clock advance
    ``ticks`` seconds per call."""
    class _Fixed(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return moment if tz is None else moment.astimezone(tz)

    monkeypatch.setattr(datetime, "datetime", _Fixed)
    counter = iter(range(1, 10_000))
    monkeypatch.setattr(time, "perf_counter", lambda: next(counter) * ticks)


def _differing_fields(first: bytes, second: bytes) -> list[str]:
    rows = [[json.loads(line) for line in blob.decode().splitlines()]
            for blob in (first, second)]
    fields = set()
    for a, b in zip(*rows):
        fields |= {key for key in a.keys() | b.keys() if a.get(key) != b.get(key)}
    return sorted(fields)


def _pack_twice(tmp_path, monkeypatch, as_of):
    """Pack the seed transcript into two clean directories, the second
    time a day later on the wall clock and with a slower monotonic clock."""
    outputs = []
    start = datetime.datetime(2026, 12, 6, 9, 0, tzinfo=datetime.timezone.utc)
    for run, (later, ticks) in enumerate(((0, 0.001), (1, 0.003))):
        _clock_at(monkeypatch, start + datetime.timedelta(days=later), ticks)
        out = tmp_path / f"run{run}"
        run_checkpoint(str(SEED), str(out), as_of=as_of)
        outputs.append((out / JOURNAL).read_bytes())
    return outputs


def test_env_pinned_runs_write_the_same_journal(tmp_path, monkeypatch):
    """Red on d54b970: with only CTXPACK_AS_OF set, the journal row took a
    wall-clock ``ts`` and a measured ``latency_ms``."""
    monkeypatch.setenv("CTXPACK_AS_OF", "2026-12-06")
    first, second = _pack_twice(tmp_path, monkeypatch, None)
    fields = _differing_fields(first, second)
    assert first == second, (
        f"Two runs pinned by CTXPACK_AS_OF wrote different journal rows "
        f"(fields: {', '.join(fields)}). A pinned pack must not read the "
        "clock. Use clock.pinned_as_of().")


def test_flag_pinned_runs_write_the_same_journal(tmp_path, monkeypatch):
    """Regression pin (passes on d54b970): with ``--as-of`` the journal row
    was already the same under a moving clock."""
    monkeypatch.delenv("CTXPACK_AS_OF", raising=False)
    first, second = _pack_twice(tmp_path, monkeypatch, "2026-12-06")
    assert first == second, _differing_fields(first, second)


def test_unpinned_runs_read_the_clock(tmp_path, monkeypatch):
    """Forward guard (passes on d54b970): with no pin at all, the journal
    row keeps the wall clock, so the pinned tests above are not passing
    only because the clock stood still."""
    monkeypatch.delenv("CTXPACK_AS_OF", raising=False)
    first, second = _pack_twice(tmp_path, monkeypatch, None)
    assert first != second
    assert {"ts", "latency_ms"} <= set(_differing_fields(first, second))


def test_pinned_as_of_is_the_one_owner():
    """``pinned_as_of`` resolves an explicit date, then the environment,
    then none; ``as_of_date`` falls back to today only past it."""
    from ctxpack.core.packer import clock

    pinned_as_of = getattr(clock, "pinned_as_of", None)
    assert pinned_as_of is not None, (
        "ctxpack/core/packer/clock.py has no pinned_as_of(); it is the one "
        "place that says whether a pack is pinned.")
    import os
    saved = os.environ.pop("CTXPACK_AS_OF", None)
    try:
        assert pinned_as_of(None) is None
        assert pinned_as_of("2026-01-02") == "2026-01-02"
        os.environ["CTXPACK_AS_OF"] = "2025-12-31"
        assert pinned_as_of(None) == "2025-12-31"
        assert pinned_as_of("2026-01-02") == "2026-01-02"
        assert clock.as_of_date(None) == "2025-12-31"
    finally:
        os.environ.pop("CTXPACK_AS_OF", None)
        if saved is not None:
            os.environ["CTXPACK_AS_OF"] = saved
