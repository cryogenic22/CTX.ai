"""Ledger file lock: concurrent rewrites keep every line.

The disabled run is the can-fail proof. ``CTXPACK_DISABLE_LEDGER_LOCK=1``
is the test-only switch. With it set, the same read-modify-write loses
lines. With it unset, every line remains.

On Windows a concurrent ``os.replace`` of the same file raises
``PermissionError``. The writer retries that replace of the snapshot it
already read, so the disabled run still finishes with a short file.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time

from ctxpack.agent.ledger import atomic_write_text, rewrite_text

_WORKERS = 4

_REWRITE = r"""
import os, sys, time
from ctxpack.agent.ledger import rewrite_text
path, line, peers, slot, n_s, disable = sys.argv[1:]
if disable == "1":
    os.environ["CTXPACK_DISABLE_LEDGER_LOCK"] = "1"
else:
    os.environ.pop("CTXPACK_DISABLE_LEDGER_LOCK", None)

def _wait() -> None:
    if disable != "1":
        return
    n = int(n_s)
    with open(os.path.join(peers, slot), "w", encoding="utf-8", newline="\n") as handle:
        handle.write("ready\n")
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        names = [name for name in os.listdir(peers) if name.startswith("slot-")]
        if len(names) >= n:
            return
        time.sleep(0.02)
    raise SystemExit("peers did not arrive")

def transform(current: str) -> str:
    _wait()
    if current and not current.endswith("\n"):
        current += "\n"
    return current + line

rewrite_text(path, transform)
"""

_HOLDER = r"""
import os, sys, time
from ctxpack.agent.filelock import ledger_lock
directory, ready, release = sys.argv[1:]
with ledger_lock(directory, timeout=5):
    with open(ready, "w", encoding="utf-8", newline="\n") as handle:
        handle.write("held\n")
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline and not os.path.exists(release):
        time.sleep(0.02)
"""

_WAITER = r"""
import sys
from ctxpack.agent.filelock import LedgerLockTimeout, ledger_lock
directory = sys.argv[1]
try:
    with ledger_lock(directory, timeout=0.4):
        sys.stderr.write("acquired\n")
except LedgerLockTimeout as exc:
    sys.stderr.write(str(exc) + "\n")
    raise SystemExit(2)
"""


def _lines(path: str) -> set[str]:
    with open(path, encoding="utf-8", newline="\n") as handle:
        return {line for line in handle.read().splitlines() if line}


def _run_rewrites(root: str, disable: bool) -> set[str]:
    ledger = os.path.join(root, "off" if disable else "on")
    peers = os.path.join(root, "peers-off" if disable else "peers-on")
    os.makedirs(ledger)
    os.makedirs(peers)
    target = os.path.join(ledger, "events.jsonl")
    with open(target, "w", encoding="utf-8", newline="\n") as handle:
        handle.write("")
    flag = "1" if disable else "0"
    procs = []
    for index in range(_WORKERS):
        procs.append(subprocess.Popen(
            [sys.executable, "-c", _REWRITE, target, f"row-{index}\n",
             peers, f"slot-{index}", str(_WORKERS), flag],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ))
    for proc in procs:
        _out, err = proc.communicate(timeout=60)
        assert proc.returncode == 0, err.decode("utf-8", errors="replace")
    return _lines(target)


def test_unlocked_rewrite_loses_lines_and_locked_rewrite_keeps_them(tmp_path):
    lost = _run_rewrites(str(tmp_path), disable=True)
    kept = _run_rewrites(str(tmp_path / "kept"), disable=False)
    assert len(lost) < _WORKERS
    assert kept == {f"row-{index}" for index in range(_WORKERS)}


def test_lock_timeout_is_loud(tmp_path):
    directory = tmp_path / "heldledger"
    directory.mkdir()
    ready = tmp_path / "ready"
    release = tmp_path / "release"
    holder = subprocess.Popen(
        [sys.executable, "-c", _HOLDER, str(directory), str(ready), str(release)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not ready.exists():
            time.sleep(0.02)
        assert ready.exists()
        waiter = subprocess.run(
            [sys.executable, "-c", _WAITER, str(directory)],
            capture_output=True, text=True, encoding="utf-8", timeout=20,
        )
        assert waiter.returncode == 2
        assert "ledger lock busy" in waiter.stderr
        assert "heldledger" in waiter.stderr
    finally:
        release.write_text("go\n", encoding="utf-8")
        _out, err = holder.communicate(timeout=10)
        assert holder.returncode == 0, err.decode("utf-8", errors="replace")


def test_nested_ledger_write_returns(tmp_path):
    ledger = tmp_path / "ctx"
    ledger.mkdir()
    target = ledger / "events.jsonl"
    other = ledger / "other.txt"

    def transform(_current: str) -> str:
        atomic_write_text(str(other), "side\n")
        return "row\n"

    rewrite_text(str(target), transform)
    assert target.read_text(encoding="utf-8") == "row\n"
    assert other.read_text(encoding="utf-8") == "side\n"
