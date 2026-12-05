"""Exclusive lock for one ledger directory.

The sidecar is ``<directory>.ctxpack.lock``, beside the directory, so
replacing a file inside the directory does not drop the lock and
``git add`` of the directory does not stage the sidecar.

POSIX locks with ``fcntl.flock``. Windows locks one byte of the sidecar
with ``msvcrt.locking``. A waiter that cannot enter within ``timeout``
seconds prints one line to stderr and raises :class:`LedgerLockTimeout`.

``CTXPACK_DISABLE_LEDGER_LOCK=1`` skips the lock. Tests use that switch
to show a concurrent read-modify-write loses lines. Leave it unset
outside those tests.
"""

from __future__ import annotations

import os
import sys
import threading
import time
from contextlib import contextmanager
from typing import Iterator, NoReturn

DISABLE_ENV = "CTXPACK_DISABLE_LEDGER_LOCK"
DEFAULT_TIMEOUT_S = 5.0
# Public so verify can recognise a committed sidecar as lock state, not work.
SIDECAR_SUFFIX = ".ctxpack.lock"
_SUFFIX = SIDECAR_SUFFIX

_guards: dict[str, threading.Lock] = {}
_guards_mu = threading.Lock()


class _Depth(threading.local):
    def __init__(self) -> None:
        self.depth: dict[str, int] = {}


_local = _Depth()


class LedgerLockTimeout(RuntimeError):
    """The ledger lock was still held when the wait bound elapsed."""


def lock_disabled() -> bool:
    """True when the test-only switch is set to ``1``."""
    return os.environ.get(DISABLE_ENV, "") == "1"


def lock_sidecar(directory: str) -> str:
    """Absolute sidecar path beside ``directory``."""
    return os.path.abspath(directory or ".") + _SUFFIX


@contextmanager
def ledger_lock(
    directory: str, timeout: float = DEFAULT_TIMEOUT_S,
) -> Iterator[None]:
    """Hold the exclusive lock for ``directory`` for the ``with`` body.

    Reentrant on the same thread. A nested call for the same directory
    does not lock the sidecar again. Windows rejects a second lock of
    the same byte in one process.
    """
    if lock_disabled():
        yield
        return
    key = os.path.abspath(directory or ".")
    depth = _local.depth
    if depth.get(key, 0) > 0:
        depth[key] += 1
        try:
            yield
        finally:
            depth[key] -= 1
        return
    guard = _thread_guard(key)
    deadline = time.monotonic() + max(0.0, timeout)
    if not guard.acquire(timeout=max(0.0, deadline - time.monotonic())):
        _fail(key, timeout)
    fd: int | None = None
    try:
        fd = _acquire_file(lock_sidecar(key), deadline, key, timeout)
        depth[key] = 1
        yield
    finally:
        depth[key] = 0
        if fd is not None:
            _unlock_fd(fd)
        guard.release()


def _thread_guard(key: str) -> threading.Lock:
    with _guards_mu:
        guard = _guards.get(key)
        if guard is None:
            guard = threading.Lock()
            _guards[key] = guard
        return guard


def _fail(key: str, timeout: float) -> NoReturn:
    base = os.path.basename(key) or key
    message = f"ctxpack: ledger lock busy for {timeout:.1f}s ({base})"
    print(message, file=sys.stderr)
    raise LedgerLockTimeout(message)


def _acquire_file(
    path: str, deadline: float, key: str, timeout: float,
) -> int:
    while True:
        _seed(path)
        fd = _try_lock(path)
        if fd is not None:
            return fd
        if time.monotonic() >= deadline:
            _fail(key, timeout)
        time.sleep(0.01)


def _seed(path: str) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        return
    try:
        os.write(fd, b"\0")
        os.fsync(fd)
    finally:
        os.close(fd)


def _try_lock(path: str) -> int | None:
    if sys.platform == "win32":
        return _try_lock_windows(path)
    return _try_lock_posix(path)


def _try_lock_posix(path: str) -> int | None:
    import fcntl

    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


def _try_lock_windows(path: str) -> int | None:
    import msvcrt

    try:
        fd = os.open(path, os.O_RDWR)
    except OSError:
        return None
    try:
        if os.fstat(fd).st_size < 1:
            try:
                os.write(fd, b"\0")
            except PermissionError:
                pass
        os.lseek(fd, 0, os.SEEK_SET)
        getattr(msvcrt, "locking")(fd, getattr(msvcrt, "LK_NBLCK"), 1)
    except OSError:
        os.close(fd)
        return None
    return fd


def _unlock_fd(fd: int) -> None:
    try:
        if sys.platform == "win32":
            _unlock_windows(fd)
        else:
            _unlock_posix(fd)
    finally:
        os.close(fd)


def _unlock_posix(fd: int) -> None:
    import fcntl

    fcntl.flock(fd, fcntl.LOCK_UN)


def _unlock_windows(fd: int) -> None:
    import msvcrt

    os.lseek(fd, 0, os.SEEK_SET)
    getattr(msvcrt, "locking")(fd, getattr(msvcrt, "LK_UNLCK"), 1)
