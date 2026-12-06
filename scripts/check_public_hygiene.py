#!/usr/bin/env python
"""CI gate: nothing new in a pull request may tie public CTX.ai to a
person, a machine or a private project.

Scope is the change, never the existing tree. The gate reads, for the
range ``base...head``:

  * every added line of the three-dot diff, ledger files under
    ``.claude/ctx/`` and ``.ctx/`` included (renames and copies count only
    their new lines, so files already on ``main`` are not rescanned);
  * the path of every added, copied or renamed file;
  * the message of every commit in ``base..head`` (a squash merge can
    carry them onto ``main``);
  * the pull request description, when ``--pr-body`` is given.

Detection is ``scan_public_line`` in ``ctxpack/core/artifact_privacy.py``,
the shared matcher, never a second copy. Private names are compared by
sha256 only (``--names``): the names file holds hashes, never names.

The report gives file, line, column and category, and never the matched
text, so the public CI log does not repeat a leak.

Exit codes: 0 clean, 1 findings, 2 the gate could not run (bad arguments,
a git failure, or a names file that is not hashes only). A gate that
cannot read its input fails rather than passing.

Stdlib + the shared matcher only.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from ctxpack.core.artifact_privacy import (  # noqa: E402
    private_name_hash,
    scan_public_line,
)

DEFAULT_NAMES = ROOT / ".github" / "public-hygiene-names.sha256"
_HEX64 = re.compile(r"[0-9a-f]{64}")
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
    body: bool = False
    binary: "tuple[str, ...]" = ()


def load_names(path: "str | Path") -> "frozenset[str]":
    """Hashes from a names file: one sha256 hex per line, ``#`` comments
    and blank lines ignored. Anything else is an error, so a plain name
    can never sit in the file unnoticed."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise GateError(f"cannot read names file: {exc}") from exc
    hashes = set()
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if not _HEX64.fullmatch(line):
            raise GateError(
                f"names file line {number} is not a lowercase sha256 hex digest")
        hashes.add(line)
    return frozenset(hashes)


def _git(repo: str, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", repo, "-c", "core.quotePath=false", *args],
        capture_output=True)
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "replace").strip().splitlines()
        raise GateError(f"git {args[0]} failed: {detail[-1] if detail else proc.returncode}")
    return proc.stdout.decode("utf-8", "replace")


def _scan(text: str, where: str, line: int, names: "frozenset[str]") -> "list[Finding]":
    return [Finding(where, line, column, category)
            for category, column in scan_public_line(text, names)]


def scan_diff(repo: str, base: str, head: str,
              names: "frozenset[str]", scope: Scope) -> "list[Finding]":
    diff = _git(repo, "diff", "--no-color", "--no-ext-diff", "--unified=0",
                "-M", "-C", "--src-prefix=a/", "--dst-prefix=b/",
                f"{base}...{head}")
    findings: "list[Finding]" = []
    binary: "list[str]" = []
    path = ""
    number = 0
    in_header = False
    new_file = False
    for raw in diff.splitlines():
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
                binary.append(raw)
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
    scope.binary = tuple(binary)
    return findings


def scan_commits(repo: str, base: str, head: str,
                 names: "frozenset[str]", scope: Scope) -> "list[Finding]":
    findings: "list[Finding]" = []
    for sha in _git(repo, "rev-list", "--reverse", f"{base}..{head}").split():
        scope.commits += 1
        message = _git(repo, "log", "-1", "--format=%B", sha)
        for number, text in enumerate(message.splitlines(), 1):
            findings.extend(_scan(text, f"commit {sha[:12]}", number, names))
    return findings


def scan_body(path: str, names: "frozenset[str]", scope: Scope) -> "list[Finding]":
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise GateError(f"cannot read PR body: {exc}") from exc
    scope.body = True
    findings: "list[Finding]" = []
    for number, line in enumerate(text.splitlines(), 1):
        findings.extend(_scan(line, "PR description", number, names))
    return findings


def run(repo: str, base: str, head: str, names_path: "str | Path",
        pr_body: "str | None" = None) -> "tuple[list[Finding], Scope]":
    names = load_names(names_path)
    scope = Scope()
    findings = scan_diff(repo, base, head, names, scope)
    findings += scan_commits(repo, base, head, names, scope)
    if pr_body is not None:
        findings += scan_body(pr_body, names, scope)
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
    parser.add_argument(
        "--hash-name", metavar="NAME",
        help="print the hash to add to the names file for NAME, store nothing")
    args = parser.parse_args(argv)
    if args.hash_name is not None:
        print(private_name_hash(args.hash_name))
        return 0
    if not args.base or not args.head:
        print("public hygiene: --base and --head are required", file=sys.stderr)
        return 2
    try:
        findings, scope = run(args.repo, args.base, args.head, args.names, args.pr_body)
    except GateError as exc:
        print(f"public hygiene: cannot run: {exc}", file=sys.stderr)
        return 2
    for finding in findings:
        print(finding.render())
    for entry in scope.binary:
        print(f"not scanned (binary): {entry}")
    print(
        f"public hygiene: {scope.added_lines} added line(s) in {scope.files} file(s), "
        f"{scope.commits} commit message(s), PR description "
        f"{'scanned' if scope.body else 'not given'}; {len(findings)} finding(s)")
    if findings:
        print("Remove the flagged text. For a synthetic home path in a test, use an "
              "allowlisted fictional user such as 'dev'.")
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
