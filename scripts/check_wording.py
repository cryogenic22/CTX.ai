#!/usr/bin/env python
"""CI gate: new text about session context says "emitted" or "recorded".

A SessionStart receipt proves the hook wrote its context to stdout
("emitted"); Claude Code's transcript can show the start ("recorded").
Nothing CTX holds proves the agent received the text, so a word that says
it did claims more than we know. The ``Delivery`` enum and a docstring in
``ctxpack/agent/injection_log.py`` already say so for identifiers; this
gate covers free text.

Scope is the change, as in ``scripts/check_public_hygiene.py``: the added
lines of every file in the three-dot diff ``base...head`` (read by that
script's ``added_lines``, so no ``.gitattributes`` entry and no file name
hides a file), and the pull request title and description when given. Text
already on ``main`` is not scanned.

A line fails when it holds, as a whole word in any case, the verb or noun
that ``WORD`` below matches, unless the same line carries
``wording-ok: <reason>``. Two kinds of name are not matched: a member of
the enum (``Delivery.INJECTED``), and a backticked span that holds only an
identifier, dotted (``states.Delivery``) or the enum's own name. A plain
word in backticks, or the bare enum name in code, still needs the waiver. Markdown emphasis written
with underscores does not hide a word when it opens and closes on the line
and holds no other underscore.

Exit codes: 0 clean, 1 findings, 2 the gate could not run (bad arguments,
a git failure or git output it cannot read).

Stdlib and ``scripts/check_public_hygiene.py``, which must sit beside this
file, as CI places it.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_public_hygiene import GateError, added_lines, printable  # noqa: E402

WORD = re.compile(r"\bdeliver(?:y|ies|ed|s|ing)?\b", re.IGNORECASE)  # wording-ok: the pattern
# Names, not prose. CamelCase and snake_case names need no entry: WORD stops
# at word boundaries, so it matches only a whole part of a dotted name.
NAME = re.compile(
    r"\bDelivery\.[A-Z][A-Z0-9_]*\b"
    r"|(?<!`)(`{1,2})(?:Delivery|[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+)\1(?!`)")  # wording-ok: the enum
# "_like this_": the underscore is a word character, so \b sees no boundary
# beside it. In backticks it is part of a name and is left alone.
EMPHASIS = re.compile(r"(?<![\w`])(_+)(?=[^\s_])([^_]*[^\s_])\1(?![\w`])")
WAIVER = re.compile(r"wording-ok:\s*\S")
MESSAGE = (
    "'deliver*' claims the agent received the text. We only know the hook "  # wording-ok: the message
    "emitted it ('emitted') or the transcript recorded it ('recorded'). Use "
    "one of those. If the sentence is not about session context, add "
    "'wording-ok: <reason>' to the line.")


def scan_line(text: str, where: str, number: int) -> "list[str]":
    """``where:line:column: word`` for each match on a line not waived."""
    if WAIVER.search(text):
        return []
    # Blanked to the same length, so the columns stay right.
    text = EMPHASIS.sub(lambda m: m.group(0).replace("_", " "), text)
    names = [match.span() for match in NAME.finditer(text)]
    return [f"{where}:{number}:{match.start() + 1}: {match.group(0)}"
            for match in WORD.finditer(text)
            if not any(start <= match.start() < end for start, end in names)]


def scan_file(path: str, where: str) -> "list[str]":
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise GateError(f"cannot read {where}: {exc}") from exc
    findings: "list[str]" = []
    for number, line in enumerate(text.splitlines(), 1):
        findings += scan_line(line, where, number)
    return findings


def main(argv: "list[str] | None" = None) -> int:
    parser = argparse.ArgumentParser(
        description="Flag claims that the agent received session context.")
    parser.add_argument("--repo", default=".")
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument("--pr-body-file")
    parser.add_argument("--pr-title-file")
    args = parser.parse_args(argv)
    findings: "list[str]" = []
    lines = 0
    files: "set[str]" = set()
    try:
        for path, number, text in added_lines(args.repo, args.base, args.head):
            if not number:  # a path, not a line
                continue
            lines += 1
            files.add(path)
            findings += scan_line(text, printable(path), number)
        for name, given in (("PR title", args.pr_title_file),
                            ("PR description", args.pr_body_file)):
            if given is not None:
                findings += scan_file(given, name)
    except GateError as exc:
        print(f"wording: cannot run: {exc}", file=sys.stderr)
        return 2
    for finding in findings:
        print(finding)
    print(f"wording: {lines} added line(s) in {len(files)} file(s), "
          f"PR title {'scanned' if args.pr_title_file else 'not given'}, "
          f"PR description {'scanned' if args.pr_body_file else 'not given'}; "
          f"{len(findings)} finding(s)")
    if findings:
        print(MESSAGE)
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
