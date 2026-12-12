"""One strict matcher for machine-local paths and owner identity in
committed/publishable artifacts (Codex RF3, 2026-08-24).

The scored-eval report gate (`benchmarks/agentic/fork_cluster.py`) and
the cohort scorecard both publish release-surface artifacts that must
never embed a machine-local path or the owner's identity. They had
DIVERGED — fork_cluster carried the reviewed, URL-aware, denylist-free
strict form; scorecard grew a weaker `/home`+`/Users`-only copy that
reopened the bypass class (forward-UNC, `/tmp`, `/var`, `/root`, owner
identity, path-bearing external names all passed). This module is the
single reviewed matcher both call.

Strict semantics (round-3/4 residuals, preserved verbatim from
fork_cluster): ANY absolute filesystem path of ANY form is a leak —
drive-letter (either slash), MSYS drive-root, UNC (both slash styles),
`file://` URIs, and EVERY POSIX absolute path including innocuous roots
(`/guides/x` is rejected, not just `/tmp`). The single allowance:
http(s) URL spans are masked out BEFORE the POSIX/forward-UNC scan (a
URL's own `/home/` segment is not a filesystem path); drive-letter,
backslash-UNC, `file://`, and owner-identity are checked on the RAW
string, URLs included, so nothing can be smuggled inside a URL.

Stdlib only (core rule): ``re`` and ``hashlib``.
"""

from __future__ import annotations

import hashlib
import hmac
import re

# Owner identity + machine temp roots — checked on the raw lowercased
# string, URLs included.
FORBIDDEN_IDENTITY_SUBSTRINGS = (
    "kapil", "c--users-kapil",
    "appdata\\local\\temp", "appdata/local/temp",
)

_HTTP_URL_SPAN_RE = re.compile(r"https?://[^\s\"'`<>)\]]+", re.IGNORECASE)

# Checked on the RAW string (never legitimate inside an http(s) URL on
# these artifact surfaces).
_RAW_PATH_RES = (
    ("drive-letter path", re.compile(r"\b[a-z]:[\\/]", re.IGNORECASE)),
    ("UNC path", re.compile(r"\\\\[a-z0-9._$-]+\\", re.IGNORECASE)),
    ("file:// URI path", re.compile(r"\bfile://", re.IGNORECASE)),
)

# Checked AFTER http(s) URL spans are masked out. Token boundary is a
# generic NEGATIVE class (any non-word, non-slash char delimits — ':',
# ',', '{', '-' all count), never an allowlist; the path start is any
# non-whitespace non-slash char, so Unicode paths match too.
_MASKED_PATH_RES = (
    ("UNC path", re.compile(
        r"(?:^|(?<=[^\w\\/]))//[^\s/\\]+[\\/]", re.IGNORECASE)),
    ("POSIX absolute path", re.compile(
        r"(?:^|(?<=[^\w\\/]))/(?=[^\s/])")),
    ("home-directory segment", re.compile(
        r"[\\/](?:users|home)[\\/]", re.IGNORECASE)),
)

# The category label used for an owner-identity hit.
IDENTITY = "identity"


def scan_artifact_string(s: str) -> "list[tuple[str, str]]":
    """``[(category, detail), …]`` for one string; empty = clean.

    Order is identity → raw-path → masked-path, matching the reviewed
    fork_cluster priority; a caller that raises on the first finding
    reproduces the original precedence exactly. ``detail`` is the
    matched substring (identity) or a context snippet (paths).
    """
    findings: "list[tuple[str, str]]" = []
    low = s.lower()
    for pat in FORBIDDEN_IDENTITY_SUBSTRINGS:
        if pat in low:
            findings.append((IDENTITY, pat))
    for kind, rx in _RAW_PATH_RES:
        m = rx.search(s)
        if m:
            findings.append((kind, s[max(0, m.start() - 20):m.end() + 30]))
    scan = _HTTP_URL_SPAN_RE.sub(" ", s)
    for kind, rx in _MASKED_PATH_RES:
        m = rx.search(scan)
        if m:
            findings.append(
                (kind, scan[max(0, m.start() - 20):m.end() + 30]))
    return findings


def artifact_categories(text: str) -> "list[str]":
    """Sorted unique categories present in ``text`` (labels only) —
    empty = clean. Convenience for gates that report labels, not spans."""
    return sorted({cat for cat, _ in scan_artifact_string(text)})


def is_safe_identity(name: str) -> bool:
    """True when ``name`` is a plain artifact identity, not path-bearing
    text: no path separators or scheme, and no machine-path/identity
    match. Used to validate cohort/artifact names AS identities."""
    if not isinstance(name, str) or not name.strip():
        return False
    if any(c in name for c in "/\\") or ":" in name:
        return False
    return not scan_artifact_string(name)


# ── Public-repository hygiene: lines added to a public repository ──
#
# A narrower check than ``scan_artifact_string``. That matcher treats
# every absolute path as a leak, which suits a published artifact but
# not a code diff: on this repository's history its drive-letter, UNC
# and generic POSIX categories fired on ordinary code (``b"class C:\n"``,
# ``b'\\n---\\n'``, ``/tmp/...``). This check looks only for text that
# ties a line to a person, a machine or a session: a home directory with
# a real user name, root's home, a Claude Code scratch path, a session
# link or id, or a private name given by its keyed hash. Each pattern
# is written so that its own source line cannot match it.

# Users deliberately authored into synthetic fixtures (the E-6A list in
# tests/test_fixture_privacy.py) plus the GitHub Actions runner's home.
# Adding a name here is a review-visible act.
FICTIONAL_HOME_USERS = frozenset({"dev", "müller", "zoë", "runner"})

_HOME_USER_RE = re.compile(
    r"[\\/](?:users|home)[\\/]+([^\\/\s\"'`|>]+)", re.IGNORECASE)
# Route parameters, placeholders and variables, never a real user name:
# ``/users/{uid}``, ``/home/<user>``, ``/home/$USER``, ``%USERNAME%``.
_PLACEHOLDER_START = "{<$%"
_ROOT_HOME_RE = re.compile(r"(?:^|[^\w.~-])/root[\\/]")
_SCRATCH_RE = re.compile(r"/tmp/claude-[0-9]+[\\/]")
_SESSION_URL_RE = re.compile(
    r"claude\.ai/(?:code/session_|chat/|share/|project/)"
    r"|chatgpt\.com/(?:c|share|codex)/", re.IGNORECASE)
_SESSION_ID_RE = re.compile(r"\b(?:session|cse)_01[0-9A-Za-z]{20,}\b")
_NAME_TOKEN_RE = re.compile(r"[^\W_](?:[\w-]*[^\W_])?")

PUBLIC_HOME_PATH = "home-directory path"
PUBLIC_ROOT_HOME = "root home path"
PUBLIC_SCRATCH = "session scratch path"
PUBLIC_SESSION_URL = "session link"
PUBLIC_SESSION_ID = "session id"
PUBLIC_PRIVATE_NAME = "private name"


NAME_HASH_PREFIX = "hmac-sha256:"


def private_name_hash(name: str, key: bytes) -> str:
    """``hmac-sha256:<hex>`` of ``name`` stripped and lowercased, keyed by
    ``key``: the only form in which a private name is ever stored. A plain
    hash of a short name can be confirmed by guessing; a keyed one cannot
    be checked by anyone who lacks the key."""
    if not key:
        raise ValueError("private_name_hash needs a non-empty key")
    digest = hmac.new(key, name.strip().lower().encode("utf-8"), hashlib.sha256)
    return NAME_HASH_PREFIX + digest.hexdigest()


_NAME_PART_RE = re.compile(r"[^\W_]+")
_MAX_NAME_PARTS = 8


def _name_candidates(text: str) -> "set[str]":
    """Each word, every contiguous run of its hyphen/underscore parts with
    the original separators (``acme-widget-api`` inside
    ``acme-widget-api-notes``), and adjacent word pairs."""
    words = _NAME_TOKEN_RE.findall(text.lower())
    found = set(words)
    for word in words:
        parts = list(_NAME_PART_RE.finditer(word))[:_MAX_NAME_PARTS]
        for i, first in enumerate(parts):
            for last in parts[i:]:
                found.add(word[first.start():last.end()])
    found.update(f"{a} {b}" for a, b in zip(words, words[1:]))
    return found


def scan_public_line(
    text: str, private_hashes: "frozenset[str] | set[str]" = frozenset(),
    name_key: bytes = b"",
) -> "list[tuple[str, int]]":
    """``[(category, column), …]`` for one line bound for a public
    repository; empty = clean. Columns are 1-based. The matched text is
    never returned, so a report can name a leak without repeating it.

    ``private_hashes`` are ``private_name_hash`` values made with
    ``name_key``. Hashes without a key are an error, never a silent skip:
    a caller that cannot run the name check must say so itself."""
    if private_hashes and not name_key:
        raise ValueError("private_hashes given without name_key")
    found: "list[tuple[str, int]]" = []
    masked = _HTTP_URL_SPAN_RE.sub(lambda m: " " * len(m.group(0)), text)
    for match in _HOME_USER_RE.finditer(masked):
        user = match.group(1)
        if user[0] in _PLACEHOLDER_START:
            continue
        if user.lower() in FICTIONAL_HOME_USERS:
            continue
        found.append((PUBLIC_HOME_PATH, match.start() + 1))
    for category, rx in (
        (PUBLIC_ROOT_HOME, _ROOT_HOME_RE),
        (PUBLIC_SCRATCH, _SCRATCH_RE),
        (PUBLIC_SESSION_URL, _SESSION_URL_RE),
        (PUBLIC_SESSION_ID, _SESSION_ID_RE),
    ):
        for match in rx.finditer(text):
            found.append((category, match.start() + 1))
    if private_hashes:
        for candidate in sorted(_name_candidates(text)):
            if private_name_hash(candidate, name_key) in private_hashes:
                column = text.lower().find(candidate.split(" ")[0])
                found.append((PUBLIC_PRIVATE_NAME, column + 1))
    return sorted(set(found), key=lambda row: (row[1], row[0]))


_DRIVE_BEFORE_RE = re.compile(r"(?:^|(?<=[^\w]))[A-Za-z]:$")
_URL_TAIL_RE = re.compile(r"[^\s\"'`<>)\]]*")
REDACTED_HOME = "~"
REDACTED_SCRATCH = "<scratch>"
REDACTED_SESSION_URL = "<session link>"
REDACTED_SESSION_ID = "<session id>"


def redact_public_text(text: str) -> str:
    """``text`` with what :func:`scan_public_line` reports, other than a
    private name, replaced: a home directory (with any drive letter before
    it) or ``/root`` becomes ``~``, a session scratch directory
    ``<scratch>``, a session link ``<session link>`` and a session id
    ``<session id>``. The same patterns, placeholder and fictional-user
    allowances and URL masking as the scan, so the scan finds nothing in
    the result. Every replacement is shorter than what it replaces.

    For rendered output only (SessionStart, ``session resume``). Ledger
    rows are append-only and hash-chained, and are never rewritten.
    """
    text = re.sub(f"(?:{_SESSION_URL_RE.pattern}){_URL_TAIL_RE.pattern}",
                  REDACTED_SESSION_URL, text, flags=re.IGNORECASE)
    text = _SESSION_ID_RE.sub(REDACTED_SESSION_ID, text)
    text = _SCRATCH_RE.sub(lambda m: REDACTED_SCRATCH + m.group(0)[-1], text)
    text = _ROOT_HOME_RE.sub(
        lambda m: (m.group(0)[:m.group(0).rfind("/root")] + REDACTED_HOME
                   + m.group(0)[-1]),
        text)
    urls = [m.span() for m in _HTTP_URL_SPAN_RE.finditer(text)]
    out, last = [], 0
    for match in _HOME_USER_RE.finditer(text):
        user = match.group(1)
        if (user[0] in _PLACEHOLDER_START
                or user.lower() in FICTIONAL_HOME_USERS
                or any(start <= match.start() < end for start, end in urls)):
            continue
        start = match.start()
        drive = _DRIVE_BEFORE_RE.search(text, last, start)
        if drive is not None:
            start = drive.start()
        out.append(text[last:start] + REDACTED_HOME)
        last = match.end()
    out.append(text[last:])
    return "".join(out)
