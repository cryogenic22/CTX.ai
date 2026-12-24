"""``ctxpack verify --report-only``: show what would block, and never block.

The verdict is computed by :mod:`ctxpack.agent.verify` as usual. This module
only presents it: findings that would block are marked and counted, the real
exit code is kept beside the reported one, and the process exits 0. A run
that could not be checked raises before it gets here and still exits 2.

:func:`gap_notes` reads the existing coverage rows, so an absent ledger or
contract is named in words and is not read as a clean pass.
"""

from __future__ import annotations

import json
from dataclasses import replace
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .verify import VerifyReport

REPORTED_EXIT_CODE = 0

#: Says what was read, not why it was empty: the hooks may have written a
#: ledger that is not committed, or one that only the head commit holds.
NO_LEDGER_FACTS = (
    "no ledger facts were read from the base commit or the selected directory, "
    "so no check against ledger facts ran; commit the ledger the hooks write")


def gap_notes(report: VerifyReport, contract_named: bool) -> list[dict[str, str]]:
    """Notes for a ledger or contract that gave verify nothing to compare.

    ``report`` must carry coverage rows. A gap that is already a finding
    (``LEDGER_UNAVAILABLE``, ``CONTRACT_MISSING_AT_BASE``) is not repeated.
    """
    codes = {row.code for row in report.findings}
    rows = {row.check: row for row in report.coverage}
    notes: list[dict[str, str]] = []
    if report.contract is None and "CONTRACT_MISSING_AT_BASE" not in codes:
        cause = "contract is absent at the base commit" if contract_named \
            else "no contract selected"
        notes.append({"check": "contract",
                      "message": f"{cause}; no contract rule was checked"})
    if rows["ledger"].status == "skipped" and "LEDGER_UNAVAILABLE" not in codes:
        notes.append({"check": "ledger", "message": NO_LEDGER_FACTS})
    return notes


def render(report: VerifyReport, notes: list[dict[str, str]], fmt: str) -> str:
    """The report-only document, as ``json`` or ``md``."""
    from .verify import render_markdown

    total = len(report.findings) + report.dropped
    if fmt != "md":
        payload: dict[str, Any] = report.to_dict()
        for finding, row in zip(payload["findings"], report.findings):
            finding["would_block"] = row in report.blockers
        payload["exit_code"] = REPORTED_EXIT_CODE
        payload["notes"] = notes
        payload["report_only"] = {
            "real_exit_code": report.exit_code,
            "reported_exit_code": REPORTED_EXIT_CODE,
            "would_block": len(report.blockers),
        }
        return json.dumps(payload, sort_keys=True, indent=2, ensure_ascii=True) + "\n"
    marked = tuple(
        replace(row, severity=f"{row.severity}, WOULD BLOCK")
        if row in report.blockers else row for row in report.findings)
    text = render_markdown(replace(
        report, findings=marked, exit_code=REPORTED_EXIT_CODE))
    title, _, rest = text.partition("\n\n")
    head = [title, "",
            f"Report only: {len(report.blockers)} of {total} findings would block. "
            f"Exit code {REPORTED_EXIT_CODE} reported, {report.exit_code} without "
            "--report-only.", ""]
    head += [f"note: {row['message']}" for row in notes]
    if notes:
        head.append("")
    return "\n".join(head) + "\n" + rest
