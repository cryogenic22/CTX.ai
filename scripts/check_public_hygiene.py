#!/usr/bin/env python
"""CI gate: nothing new in a pull request may tie public CTX.ai to a
person, a machine or a private project.

Scope is the change, never the existing tree. The gate reads, for the
range ``base...head``:

  * every added line of the three-dot diff, ledger files under
    ``.claude/ctx/`` and ``.ctx/`` included (renames and copies count only
    their new lines, so files already on ``main`` are not rescanned). The
    diff is taken with ``-a --no-textconv --no-ext-diff``, so no
    ``.gitattributes`` entry (``binary``, ``-diff``, a diff driver) can
    turn a text file into an unscanned one;
  * the bytes of every added or changed file: a file holding NUL bytes is
    a finding unless its type is on ``BINARY_ALLOWLIST`` (UTF-16 text holds
    NUL bytes, so it fails rather than passing unread);
  * the path of every added, copied or renamed file;
  * the message of every commit in ``base..head`` (a squash merge can
    carry them onto ``main``);
  * the pull request title and description, when ``--pr-title`` and
    ``--pr-body`` are given (the title becomes the squash commit subject).

Detection is ``scan_public_line`` in ``ctxpack/core/artifact_privacy.py``,
the shared matcher, never a second copy. Private names are compared only
as HMAC-SHA256 keyed by the ``CTX_HYGIENE_KEY`` environment variable (an
Actions secret in CI). The names file holds those keyed hashes, never
names, so nobody without the key can check a guessed name against it. A
``key-check`` line in the file lets the gate tell a wrong key from a clean
change. Without the key, the name check reports itself unavailable and
every other check still runs.

The report gives file, line, column and category, and never the matched
text, so the public CI log does not repeat a leak.

Exit codes: 0 clean, 1 findings, 2 the gate could not run (bad arguments,
a git failure, a names file holding anything but keyed hashes, or a key
that is too short or does not match the names file). A gate that cannot
read its input fails rather than passing.

Stdlib + the shared matcher only.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from ctxpack.core.artifact_privacy import (  # noqa: E402
    NAME_HASH_PREFIX,
    private_name_hash,
    scan_public_line,
)

DEFAULT_NAMES = ROOT / ".github" / "public-hygiene-names.hmac"
KEY_ENV = "CTX_HYGIENE_KEY"
MIN_KEY_CHARS = 32
KEY_CHECK_LABEL = "ctx-hygiene-key-check"
_KEY_CHECK = "key-check "
_ENTRY = re.compile(re.escape(NAME_HASH_PREFIX) + r"[0-9a-f]{64}")
# The binary types this repository holds (figures). Any other file with
# NUL bytes is a finding. The list loads from the base commit with the
# rest of the gate, so a pull request cannot extend it for itself.
BINARY_ALLOWLIST = (".gif", ".ico", ".jpeg", ".jpg", ".pdf", ".png", ".webp")
BINARY_NOT_ALLOWED = "binary content (NUL bytes) in a file type not on the allowlist"
_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


class GateError(Exception):
    """The gate could not read its input."""


@dataclass(frozen=True)
class Finding:
    where: str
    line: int
    column: int
    category: str

    def render(self) -> str:
        return f"{self.where}:{self.line}:{self.column}: {self.category}"


@dataclass
class Scope:
    added_lines: int = 0
    files: int = 0
    commits: int = 0
    title: bool = False
    body: bool = False
    binary: "tuple[str, ...]" = ()
    names: str = ""


@dataclass(frozen=True)
class Names:
    """The private-name entries to check, and the key they were made with.
    Empty ``hashes`` means the name check does not run (see Scope.names)."""
    hashes: "frozenset[str]" = frozenset()
    key: bytes = b""


def key_check_line(key: bytes) -> str:
    """The names file line that ties the file to its key."""
    return _KEY_CHECK + private_name_hash(KEY_CHECK_LABEL, key)


def name_key_from_env(environ: "dict[str, str] | os._Environ[str] | None" = None
                      ) -> "bytes | None":
    """The key from ``CTX_HYGIENE_KEY``, stripped; None when unset or
    empty. A key shorter than MIN_KEY_CHARS is an error, not a weak pass."""
    value = (os.environ if environ is None else environ).get(KEY_ENV, "").strip()
    if not value:
        return None
    if len(value) < MIN_KEY_CHARS:
        raise GateError(f"{KEY_ENV} is shorter than {MIN_KEY_CHARS} characters")
    return value.encode("utf-8")


def load_names(path: "str | Path") -> "tuple[frozenset[str], str]":
    """``(entries, key_check)`` from a names file: ``hmac-sha256:<hex>``
    entries, at most one ``key-check`` line, ``#`` comments and blank
    lines. Anything else is an error, so neither a plain name nor a plain
    sha256 digest can sit in the file unnoticed. Entries need a key-check
    line, so a wrong key can never pass as a clean change."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise GateError(f"cannot read names file: {exc}") from exc
    hashes = set()
    key_check = ""
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith(_KEY_CHECK) and _ENTRY.fullmatch(line[len(_KEY_CHECK):]):
            if key_check:
                raise GateError(f"names file line {number} is a second key-check line")
            key_check = line
        elif _ENTRY.fullmatch(line):
            hashes.add(line)
        else:
            raise GateError(
                f"names file line {number} is not a {NAME_HASH_PREFIX}<64 hex> entry")
    if hashes and not key_check:
        raise GateError("names file has entries but no key-check line")
    return frozenset(hashes), key_check


def _git_bytes(repo: str, *args: str) -> bytes:
    proc = subprocess.run(
        ["git", "-C", repo, "-c", "core.quotePath=false", *args],
        capture_output=True)
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "replace").strip().splitlines()
        raise GateError(f"git {args[0]} failed: {detail[-1] if detail else proc.returncode}")
    return proc.stdout


def _git(repo: str, *args: str) -> str:
    return _git_bytes(repo, *args).decode("utf-8", "replace")


def _scan(text: str, where: str, line: int, names: Names) -> "list[Finding]":
    return [Finding(where, line, column, category)
            for category, column in scan_public_line(text, names.hashes, names.key)]


def scan_diff(repo: str, base: str, head: str,
              names: Names, scope: Scope) -> "list[Finding]":
    diff = _git(repo, "diff", "-a", "--no-textconv", "--no-ext-diff", "--no-color",
                "--unified=0", "-M", "-C", "--src-prefix=a/", "--dst-prefix=b/",
                f"{base}...{head}")
    findings: "list[Finding]" = []
    path = ""
    number = 0
    in_header = False
    new_file = False
    # Split on newlines only: str.splitlines() also breaks on form feeds and
    # other separators, which would shift every later line number.
    for raw in diff.split("\n"):
        if raw.startswith("diff --git "):
            path, number, in_header, new_file = "", 0, True, False
            continue
        if in_header:
            # Header lines are read only before a file's first hunk, so an
            # added line whose content starts "++ b/" is still content.
            if raw.startswith("new file mode "):
                new_file = True
            elif raw.startswith(("rename to ", "copy to ")):
                target = raw.split(" to ", 1)[1]
                findings.extend(_scan(target, target, 0, names))
            elif raw.startswith("Binary files ") and raw.endswith(" differ"):
                # -a means git never summarises a file as binary. If it
                # does, the file went unread: fail rather than pass.
                raise GateError("git summarised a file as binary despite -a")
            elif raw.startswith("+++ "):
                path = raw[6:] if raw.startswith("+++ b/") else ""
                if path:
                    scope.files += 1
                    if new_file:
                        findings.extend(_scan(path, path, 0, names))
            else:
                hunk = _HUNK.match(raw)
                if hunk:
                    in_header = False
                    number = int(hunk.group(1))
            continue
        hunk = _HUNK.match(raw)
        if hunk:
            number = int(hunk.group(1))
            continue
        if raw.startswith("+") and path:
            scope.added_lines += 1
            findings.extend(_scan(raw[1:], path, number, names))
            number += 1
    return findings


def scan_binary(repo: str, base: str, head: str, scope: Scope) -> "list[Finding]":
    """A finding for each added or changed file holding NUL bytes whose type
    is not on BINARY_ALLOWLIST. Allowlisted ones are listed in the report;
    their bytes were still scanned as text by scan_diff."""
    raw = _git_bytes(repo, "diff", "--raw", "-z", "--no-abbrev", "-M", "-C",
                     "--diff-filter=ACMRT", f"{base}...{head}")
    fields = raw.split(b"\0")
    findings: "list[Finding]" = []
    allowed: "list[str]" = []
    index = 0
    while index < len(fields) and fields[index]:
        meta = fields[index].decode("ascii", "replace")
        parts = meta[1:].split(" ")
        if not meta.startswith(":") or len(parts) != 5:
            raise GateError("unexpected git diff --raw output")
        _, mode, _, blob, status = parts
        step = 3 if status[:1] in ("R", "C") else 2
        path = fields[index + step - 1].decode("utf-8", "replace")
        index += step
        if mode == "160000":  # a submodule commit, not file content
            continue
        if b"\0" not in _git_bytes(repo, "cat-file", "blob", blob):
            continue
        if path.lower().endswith(BINARY_ALLOWLIST):
            allowed.append(path)
        else:
            findings.append(Finding(path, 0, 0, BINARY_NOT_ALLOWED))
    scope.binary = tuple(sorted(allowed))
    return findings


def scan_commits(repo: str, base: str, head: str,
                 names: Names, scope: Scope) -> "list[Finding]":
    findings: "list[Finding]" = []
    for sha in _git(repo, "rev-list", "--reverse", f"{base}..{head}").split():
        scope.commits += 1
        message = _git(repo, "log", "-1", "--format=%B", sha)
        for number, text in enumerate(message.splitlines(), 1):
            findings.extend(_scan(text, f"commit {sha[:12]}", number, names))
    return findings


def scan_text(path: str, where: str, names: Names) -> "list[Finding]":
    """Scan a text file line by line: the PR title or description."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise GateError(f"cannot read {where}: {exc}") from exc
    findings: "list[Finding]" = []
    for number, line in enumerate(text.splitlines(), 1):
        findings.extend(_scan(line, where, number, names))
    return findings


def resolve_names(names_path: "str | Path", name_key: "bytes | None",
                  scope: Scope) -> Names:
    """The entries to check, or none, with the reason in ``scope.names``."""
    hashes, key_check = load_names(names_path)
    if not hashes:
        scope.names = "not run (no names listed)"
        return Names()
    if name_key is None:
        scope.names = f"unavailable ({KEY_ENV} is not set)"
        return Names()
    if key_check != key_check_line(name_key):
        raise GateError(f"{KEY_ENV} does not match the names file's key-check line")
    scope.names = f"checked ({len(hashes)} listed)"
    return Names(hashes, name_key)


def run(repo: str, base: str, head: str, names_path: "str | Path",
        pr_body: "str | None" = None, pr_title: "str | None" = None,
        name_key: "bytes | None" = None) -> "tuple[list[Finding], Scope]":
    scope = Scope()
    names = resolve_names(names_path, name_key, scope)
    findings = scan_diff(repo, base, head, names, scope)
    findings += scan_binary(repo, base, head, scope)
    findings += scan_commits(repo, base, head, names, scope)
    if pr_title is not None:
        findings += scan_text(pr_title, "PR title", names)
        scope.title = True
    if pr_body is not None:
        findings += scan_text(pr_body, "PR description", names)
        scope.body = True
    unique = sorted(set(findings),
                    key=lambda f: (f.where, f.line, f.column, f.category))
    return unique, scope


def main(argv: "list[str] | None" = None) -> int:
    parser = argparse.ArgumentParser(
        description="Scan what a pull request adds to a public repository.")
    parser.add_argument("--repo", default=".")
    parser.add_argument("--base")
    parser.add_argument("--head")
    parser.add_argument("--names", default=str(DEFAULT_NAMES))
    parser.add_argument("--pr-body")
    parser.add_argument("--pr-title")
    parser.add_argument(
        "--hash-name", metavar="NAME",
        help=f"print the names-file entry for NAME, keyed by ${KEY_ENV}; store nothing")
    parser.add_argument(
        "--key-check", action="store_true",
        help=f"print the names file's key-check line for ${KEY_ENV}")
    args = parser.parse_args(argv)
    if args.hash_name is not None or args.key_check:
        try:
            key = name_key_from_env()
        except GateError as exc:
            print(f"public hygiene: {exc}", file=sys.stderr)
            return 2
        if key is None:
            print(f"public hygiene: set {KEY_ENV} to the names key first", file=sys.stderr)
            return 2
        if args.key_check:
            print(key_check_line(key))
        if args.hash_name is not None:
            print(private_name_hash(args.hash_name, key))
        return 0
    if not args.base or not args.head:
        print("public hygiene: --base and --head are required", file=sys.stderr)
        return 2
    try:
        findings, scope = run(args.repo, args.base, args.head, args.names,
                              args.pr_body, args.pr_title, name_key_from_env())
    except GateError as exc:
        print(f"public hygiene: cannot run: {exc}", file=sys.stderr)
        return 2
    for finding in findings:
        print(finding.render())
    for entry in scope.binary:
        print(f"binary file on the allowlist, scanned as text: {entry}")
    if scope.names.startswith("unavailable") and os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::warning::public hygiene: private-name check {scope.names}; "
              "the path and session checks ran.")
    print(
        f"public hygiene: {scope.added_lines} added line(s) in {scope.files} file(s), "
        f"{scope.commits} commit message(s), "
        f"PR title {'scanned' if scope.title else 'not given'}, "
        f"PR description {'scanned' if scope.body else 'not given'}; "
        f"private-name check {scope.names}; {len(findings)} finding(s)")
    if findings:
        print("Remove the flagged text. For a synthetic home path in a test, use an "
              "allowlisted fictional user such as 'dev'. A binary file needs a type "
              "on the allowlist in scripts/check_public_hygiene.py.")
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
