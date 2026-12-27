"""What a ``ctxpack verify`` run was able to check, and why it skipped the rest.

A report with no findings means two different things: the checks ran and
found nothing, or the inputs they need were absent and nothing was checked.
Without this section the two look identical. Each row names one check, whether
it ran, the finding codes it can emit, and the input that was present or
missing. The rows are derived only from the inputs verify already reads, so the
section is deterministic and adds no new reads, network calls or wall-clock.

Status values:

- ``ran``: the input the check compares was present, or a contract made
  its absence a finding (for example a required ``verified-sha`` line that
  is missing is reported, so the check ran).
- ``skipped``: the input was absent and nothing required it, so the check
  could not emit. The detail names the missing input.

``ran`` is not a claim that the check is sufficient. It says only that the
check had something to compare.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

MARKER_KINDS_FOR_CONFLICT = frozenset({"decision"})


@dataclass(frozen=True)
class CoverageRow:
    """One check's status for a verify run."""

    check: str
    status: str
    detail: str
    codes: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "check": self.check,
            "codes": list(self.codes),
            "detail": self.detail,
            "status": self.status,
        }


def _row(check: str, ran: bool, ran_detail: str, skip_detail: str,
         codes: Sequence[str]) -> CoverageRow:
    return CoverageRow(
        check=check,
        status="ran" if ran else "skipped",
        detail=ran_detail if ran else skip_detail,
        codes=tuple(sorted(codes)),
    )


def check_coverage(
    *,
    facts: Sequence[Any],
    problem: str,
    marker_kinds: Sequence[str],
    contract: Any,
    pr_body: str | None,
    ci: bool,
    committed_ledger: bool,
    implicit_governance: bool,
    attestation_tokens: int = 0,
    test_claim: bool = False,
    cited_names: int = 0,
    live_identifiers: int = 0,
    milestone_commits: int = 0,
) -> tuple[CoverageRow, ...]:
    """Coverage rows for one verify run, sorted by check name.

    ``facts`` are the loaded ledger facts (objects with ``kind``, ``live``,
    ``superseded``, ``retracted`` and ``paths``). ``problem`` is ``""``,
    ``"missing"`` or ``"unreadable"``. ``marker_kinds`` are the lower-case
    marker kinds found in the commit messages and the PR body. The counts
    after ``implicit_governance`` are the inputs read from the PR body, the
    live facts and the commits; a check whose input count is zero is
    skipped unless the contract requires that input.
    """
    live = [f for f in facts if getattr(f, "live", False)]
    standing = [f for f in live if getattr(f, "kind", "") == "CONSTRAINT"]
    constraints = [f for f in standing if not getattr(f, "unmarked", False)]
    unmarked = len(standing) - len(constraints)
    retired = [f for f in facts if getattr(f, "superseded", False) or getattr(f, "retracted", False)]
    tagged = [f for f in live if getattr(f, "paths", "")
              and not getattr(f, "unmarked", False)
              and getattr(f, "kind", "") in ("CONSTRAINT", "DECISION")]
    kinds = {kind.lower() for kind in marker_kinds}
    has_body = pr_body is not None
    if problem:
        no_facts = f"ledger {problem}"
    elif not facts:
        no_facts = "ledger has no facts"
    else:
        no_facts = ""

    def facts_skip(extra: str) -> str:
        return no_facts or extra

    rows = [
        _row("ledger", bool(facts) and not problem,
             f"{len(facts)} facts: {len(live)} live, {len(retired)} superseded or retracted",
             no_facts or "ledger has no facts", ["LEDGER_UNAVAILABLE"]),
        _row("recorded_markers", bool(marker_kinds),
             f"{len(marker_kinds)} marker lines in commits or PR body",
             "no Decision, Constraint, Rejected, Dead end or Supersedes lines in commits or PR body",
             ["UNRECORDED_MARKER"]),
        _row("constraint_conflict", bool(constraints) and bool(kinds & MARKER_KINDS_FOR_CONFLICT),
             f"{len(constraints)} live constraints against Decision lines"
             + (f"; {unmarked} unmarked, not compared" if unmarked else ""),
             (f"no marked live constraints; {unmarked} unmarked, not compared"
              if unmarked else facts_skip("no live constraints"))
             if not constraints
             else "no Decision lines in commits or PR body", ["CONSTRAINT_CONFLICT"]),
        _row("stale_identifier", live_identifiers > 0,
             f"{live_identifiers} identifiers named by {len(live)} live facts",
             facts_skip("no live facts") if not live else "live facts name no identifiers",
             ["STALE_IDENTIFIER"]),
        _row("superseded_facts", bool(retired), f"{len(retired)} superseded or retracted facts",
             facts_skip("no superseded or retracted facts"),
             ["SUPERSEDED_REASSERTED", "SUPERSEDED_STILL_IN_CODE"]),
        _row("scoped_paths", bool(tagged), f"{len(tagged)} live facts tagged with paths",
             facts_skip("no live facts tagged with paths"), ["SCOPED_PATH_TOUCHED"]),
        _row("ledger_integrity", committed_ledger,
             "committed ledger compared at base and head",
             "no committed ledger at base or head", ["LEDGER_TAMPERED", "RETIREMENT_UNPROVEN"]),
    ]

    def has(field: str) -> bool:
        return contract is not None and bool(getattr(contract, field, None))

    no_contract = "no contract selected"
    path_rules = has("allowed_paths") or has("forbidden_paths")
    vocab = has("forbidden_vocabulary") or has("required_vocabulary")
    one_way = has("one_way_paths") or implicit_governance
    required_checks = has("required_checks")
    attestation_required = has("require_attestation_sha")
    rows += [
        _row("path_rules", path_rules, "allowed or forbidden paths set",
             no_contract if contract is None else "contract sets no allowed or forbidden paths",
             ["CONTRACT_RULE_VIOLATION"]),
        _row("vocabulary_rules", vocab, "forbidden or required vocabulary set",
             no_contract if contract is None else "contract sets no vocabulary rules",
             ["CONTRACT_RULE_VIOLATION"]),
        _row("flag_rules", has("flag_off_invariants"), "flag-off invariants set",
             no_contract if contract is None else "contract sets no flag-off invariants",
             ["CONTRACT_RULE_VIOLATION"]),
        _row("version_pins", has("pinned_versions"), "version pins set",
             no_contract if contract is None else "contract sets no version pins",
             ["VERSION_PIN_DRIFT"]),
        _row("one_way_paths", one_way,
             "declared or implicit one-way paths compared to the diff",
             no_contract if contract is None else "contract sets no one-way paths",
             ["ONE_WAY_PATH_TOUCHED"]),
        _row("milestone_capture", has("require_milestone_capture") and milestone_commits > 0,
             f"{milestone_commits} milestone commits checked for a recorded decision",
             no_contract if contract is None else (
                 "contract does not require milestone capture"
                 if not has("require_milestone_capture")
                 else "no commit matches the milestone pattern"),
             ["MILESTONE_UNRECORDED"]),
        _row("attestation_sha", attestation_tokens > 0 or attestation_required,
             f"{attestation_tokens} stated SHAs compared to the change"
             if attestation_tokens else "contract requires a SHA line; none found, reported missing",
             "no PR body" if not has_body else "no verified-sha or other SHA line in PR body",
             ["ATTESTATION_SHA_MISMATCH"]),
        _row("cited_tests", has("check_cited_tests") and cited_names > 0,
             f"{cited_names} test names in the PR body looked up at head",
             no_contract if contract is None else (
                 "contract does not set check_cited_tests" if not has("check_cited_tests")
                 else "no PR body" if not has_body else "PR body cites no test names"),
             ["CITED_TEST_MISSING"]),
        _row("test_claims", test_claim or has("require_test_evidence"),
             ("test claim read from the PR body" if test_claim
              else "contract requires test evidence; no claim found")
             + (" (evidence required)" if has("require_test_evidence") else " (evidence not required)"),
             "no PR body" if not has_body else "no test claim or not-run note in PR body",
             ["UNVERIFIED_CLAIM"]),
        _row("verifier_evidence", has("require_verifier_evidence"),
             "verifier attestation required" + ("" if has_body else "; no PR body, reported missing"),
             no_contract if contract is None else "contract does not require verifier evidence",
             ["VERIFIER_EVIDENCE_MISSING"]),
        _row("ci_evidence", ci and (required_checks or has("require_verifier_evidence")),
             "GitHub Actions evidence for required checks" if required_checks
             else "contract requires verifier evidence; no required_checks, reported unavailable",
             "not in --ci mode" if not ci else (
                 no_contract if contract is None else "contract has no required_checks"),
             ["EVIDENCE_UNAVAILABLE", "UNVERIFIED_CLAIM", "VERIFIER_EVIDENCE_MISSING"]),
    ]
    return tuple(sorted(rows, key=lambda row: row.check))


def summary(rows: Sequence[CoverageRow]) -> dict[str, int]:
    ran = sum(1 for row in rows if row.status == "ran")
    return {"ran": ran, "skipped": len(rows) - ran, "total": len(rows)}
