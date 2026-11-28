"""Added lines from a pinned unified diff, grouped by destination path."""

from __future__ import annotations


def added_by_path(diff: str) -> tuple[tuple[str, str], ...]:
    """``(path, added text)`` for each file that gained a line.

    ``+++`` headers set the path. A ``/dev/null`` destination is a
    deletion and contributes nothing. Context lines and removed lines
    are not added code.
    """
    text = (diff or "").replace("\r\n", "\n").replace("\r", "\n")
    path = ""
    buckets: dict[str, list[str]] = {}
    order: list[str] = []
    for line in text.split("\n"):
        if line.startswith("+++ "):
            path = _plus_path(line)
            if path and path not in buckets:
                buckets[path] = []
                order.append(path)
            continue
        if path and line.startswith("+") and not line.startswith("+++"):
            buckets[path].append(line[1:])
    rows: list[tuple[str, str]] = []
    for item in order:
        body = "\n".join(buckets[item])
        if body:
            rows.append((item, body))
    return tuple(rows)


def _plus_path(line: str) -> str:
    raw = line[4:].strip().replace("\\", "/")
    if raw.startswith("b/"):
        raw = raw[2:]
    if raw in {"/dev/null", "dev/null"}:
        return ""
    return raw
