"""Deterministic ledger-to-PR verifier (issue #16).

``ctxpack verify --range A..B`` compares commit messages, an optional PR
body, the base ledger, and an optional task contract. ``A..B`` and
``A...B`` name the same two refs. The changed-file set and the
stale-identifier baseline are the three-dot PR diff (merge base to head)
when a merge base exists, and a direct two-dot tree diff only when the
histories do not meet. Commit messages stay on ``git log A..B``. The
same inputs produce byte-identical JSON on Linux, macOS, and Windows.
Nothing here calls the network. An optional Jev adapter is a separate
advisory path and does not change this exit code. ``verify()`` writes
no repository files. The CLI appends a findings log only when
``--record-findings`` or ``--findings-log`` is set.

Exit status is 0 unless a finding's code is in the blocking list. The
list comes from ``--block``, then ``ctxpack.toml`` ``[verify] block``,
then the contract's ``blocking_codes``. The default list is empty
(report-only). ``ONE_WAY_PATH_TOUCHED`` blocks even when the list omits
it. Declared paths can be waived with PR-body acknowledgement.
Implicit governance paths require SSH ratification against the base.
``LEDGER_UNAVAILABLE`` blocks when ``--ci`` emits it. ``MILESTONE_UNRECORDED`` blocks when the contract asks for milestone
capture and a commit trips it. A contract or git error exits 2 from the
CLI. When ``--ledger-dir`` is omitted, facts are read from the named
base commit's ``.claude/ctx``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import posixpath
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, replace
from functools import partial
from itertools import takewhile
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from ..core.model import KeyValue
from ..core.parser import parse
from .checkpoint import build_project_gist, latest_live_sid
from .ci_evidence import EvidenceError, latest_runs, load_evidence
from .conflict_lint import lint_decisions
from .decided_removal import decided_removals
from .diff_text import added_by_path
from .event_proof import event_withdrawals, lost_statements, unproven_withdrawals
from .journal_integrity import (
    JOURNAL, is_leftover_name, journal_bytes, journal_extension_issue, leftover_files,
    recover_pending, settle_views, verify_journal_integrity,
)
from .ledger import (
    GIST_SUFFIX, PENDING_SUFFIX, SESSION_PREFIX,
    _kind_of, _sections, _turn_of, committed_events, committed_paths, is_unreadable,
    read_ledger_text, session_ctx_name, uncommitted_rows,
)
from .ledger_at import (
    DEFAULT_REPO_LEDGER, follow_links, holds_ledger, materialize_ledger, prepare_ledger,
    repo_ledger_path)
from .milestone import compile_milestone, milestone_shas, unfenced
from .reassert import reassert_hits
from .contract import (
    FINDING_CODES,
    ContractError,
    FlagOffInvariant,
    TaskContract,
    load_contract,
    load_toml_mapping,
    parse_contract,
)
from .filelock import SIDECAR_SUFFIX
from .live_set import event_records, is_unmarked, ledger_live_set, said_at
from .marker_bind import (
    INLINE_CODE_RE, WITHDRAWAL_RE, normalize_path, paths_match, withdrawal_targets,
)
from .session_reader import _kv, ledger_facts
from .transcript_parser import _FenceTracker, decision_marker, leads_with_marker
from .verify_coverage import CoverageRow, check_coverage
from .verify_coverage import summary as coverage_summary

MAX_FINDINGS = 200
_EVIDENCE_CHARS = 240

SEVERITY = {
    "ATTESTATION_SHA_MISMATCH": "error",
    "CONSTRAINT_CONFLICT": "warning",
    "CONTRACT_RULE_VIOLATION": "error",
    "CONTRACT_MISSING_AT_BASE": "error",
    "CITED_TEST_MISSING": "warning",
    "EVIDENCE_UNAVAILABLE": "error",
    "LEDGER_UNAVAILABLE": "error",
    "LEDGER_TAMPERED": "error",
    "LEDGER_PENDING": "warning",  # report-only, outside FINDING_CODES
    "MILESTONE_UNRECORDED": "error",
    "ONE_WAY_PATH_TOUCHED": "error",
    "RETIREMENT_UNPROVEN": "warning",
    "STALE_IDENTIFIER": "warning",
    "SCOPED_PATH_TOUCHED": "warning",  # report-only, outside FINDING_CODES
    "SUPERSEDED_REASSERTED": "warning",
    "SUPERSEDED_STILL_IN_CODE": "warning",
    "UNRECORDED_MARKER": "warning",
    "UNVERIFIED_CLAIM": "warning",
    "VERIFIER_EVIDENCE_MISSING": "error",
    "VERSION_PIN_DRIFT": "error",
}

_MARKER_LABEL = {
    "constraint": "Constraint",
    "dead end": "Dead end",
    "decision": "Decision",
    "rejected": "Rejected",
    "supersedes": "Supersedes",
}

# A test named in the PR body that the head tree does not contain. Inline
# code outside fences, plus pytest node ids (``::test_x``) anywhere, so a
# pasted run counts. A line that says the test was removed is a dismissal,
# not a claim that it exists.
_CITED_TEST = re.compile(
    r"^(?:[A-Za-z_][A-Za-z0-9_]*(?:\.|::))?(test_[A-Za-z0-9_]{3,})(?:\(\))?$")
_NODE_TEST = re.compile(r"::(test_[A-Za-z0-9_]{3,})(?![A-Za-z0-9_])")
_REMOVED_TEST = re.compile(
    r"(?i)\b(?:remov(?:e|ed|es|ing)|delet(?:e|ed|es|ing)|drop(?:s|ped|ping)?|"
    r"renam(?:e|ed|es|ing)|retir(?:e|ed|es|ing)|replac(?:e|ed|es|ing))\b")
_CITED_TEST_CAP = 50
_MARKER_LINE = re.compile(
    r"(?i)^(?:[-*•>]\s*)*(?:\*{1,2}|_{1,2})?"
    r"(decision|constraint|rejected|dead end|supersedes)"
    r"(?:\*{1,2}|_{1,2})?\s*:\s*(.*?)\s*$")
_BACKTICK = re.compile(r"`([^`\n]+)`")
_BARE_PATH = re.compile(
    r"(?<![\w./])((?:[\w.-]+/)+[\w.-]+\.[\w]+|(?:[\w.-]+\.(?:py|md|toml|json|yml|yaml|txt|rs|go|ts|tsx|js)))")
_SYMBOL = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{3,}$")
_ID_TOKEN = re.compile(r"[0-9a-fA-F]{64}|[0-9a-fA-F]{16}")
_SUPERSEDES_FIELD = re.compile(
    r"(?im)^SUPERSEDES-FACT-ID(?:-\d+)?:[ \t]*([0-9a-fA-F]{64}|[0-9a-fA-F]{16})[ \t]*$")
_DEFAULT_SHA = (
    re.compile(
        r"(?im)^[ \t>*_-]*(?:verified-sha|attested-sha|head-sha)"
        r"(?:\*{1,2}|_{1,2})?\s*:(?:\*{1,2}|_{1,2})?\s*`?([0-9a-fA-F]{7,40})\b"),
)
# One-way acknowledgement is the ``verified-sha`` label only. A
# placeholder such as ``<7+ char head sha>`` does not match.
_VERIFIED_SHA_LINE = re.compile(
    r"(?im)^[ \t>*-]*(?:\*{1,2}|_{1,2})?verified-sha"
    r"(?:\*{1,2}|_{1,2})?[ \t]*:(?:\*{1,2}|_{1,2})?[ \t]*`?([0-9a-fA-F]{7,40})\b")
# ``[ \t]`` after the colon keeps the reason on the same line. ``\s``
# would swallow the newline and treat the next line as the reason.
_ONE_WAY_ACK = re.compile(
    r"(?im)^[ \t>*-]*(?:\*{1,2}|_{1,2})?one-way-ack"
    r"(?:\*{1,2}|_{1,2})?[ \t]*:[ \t]*(\S.*?)[ \t]*$")
_ACK_PLACEHOLDERS = frozenset({
    "todo", "tbd", "n/a", "na", "none", "placeholder", "reason",
})
_PASS_STATUS = frozenset({"pass", "ok", "passed", "green"})
_STATUS_WORD = (
    r"(?<![A-Za-z0-9_])(?P<status>passed|pass|green|ok|failed|fail|"
    r"skipped|error|red|not[-_ ]run)(?![A-Za-z0-9_])")
_STATUS_EXACT = re.compile(
    r"(?i)^(?:passed|pass|green|ok|failed|fail|skipped|error|red|not[-_ ]run)$")
_SHA_ALT = r"[0-9a-fA-F]{7,40}"
_SHA_EXACT = re.compile(rf"(?i)^{_SHA_ALT}$")
_VERIFIER_AT = re.compile(
    rf"(?i)^(?P<name>.*?)\s*{_STATUS_WORD}\s+@\s+(?P<sha>{_SHA_ALT})\s*$")
_VERIFIER_PAREN = re.compile(
    rf"(?i)^(?P<name>.*?)\s*{_STATUS_WORD}\s+\((?P<sha>{_SHA_ALT})\)\s*$")
_VERIFIER_TRAIL = re.compile(
    rf"(?i)^(?P<name>.*?)\s*{_STATUS_WORD}(?:\s+(?P<sha>{_SHA_ALT}))?\s*$")
_GREEN_CLAIM = re.compile(
    r"(?i)\b(?:all tests passed|tests passed|0 errors)\b"
    r"|\b\d+(?:\.\d+)?%\s*coverage\b"
    r"|\bcoverage(?:\s+is|\s*[:=])?\s*\d+(?:\.\d+)?%")
# Up to two words may sit between "run" and "pytest"/"tests"
# ("could not run required pytest", "did not run the full tests").
# Bare "tests skipped" / "skipped tests" is not an admission: a negated
# or partial skip ("no tests skipped", "e2e tests skipped") is normal.
_NOT_RUN = re.compile(
    r"(?i)\btests (?:were )?not run\b"
    r"|\bdid not run (?:\w+\s+){0,2}(?:pytest|tests?)\b"
    r"|\b(?:could not|couldn't|cannot|unable to) run "
    r"(?:\w+\s+){0,2}(?:pytest|tests?)\b"
    r"|\b(?:pytest|tests) could not be run\b")
_EVIDENCE = (
    re.compile(r"(?i)evidence-sha256:\s*[0-9a-f]{64}\b"),
    re.compile(r"(?i)test-command:\s*\S+"),
    re.compile(r"(?i)\b\d+\s+passed\b"),
)
_FLOATING = re.compile(
    r"(?i)(?<![A-Za-z0-9_])(?:latest|floating)(?![A-Za-z0-9_])"
    r"|\"\*\"|'\*'"
    r"|(?<![\w.])[\^~]\d"
    r"|(?<![\w.])>=\s*\d")
_ON = frozenset({"true", "1", "on", "enabled", "yes"})
_TEXT_EXTS = (
    ".py", ".md", ".toml", ".json", ".yml", ".yaml", ".txt", ".rs",
    ".go", ".ts", ".tsx", ".js", ".css", ".html", ".cfg", ".ini",
)


class VerifyError(ValueError):
    """The range, git repo, or verifier config cannot be checked."""


@dataclass(frozen=True)
class Finding:
    """One deterministic verifier finding."""

    code: str
    severity: str
    fact_id: str | None
    location: str
    message: str
    evidence: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "evidence": self.evidence,
            "fact_id": self.fact_id,
            "location": self.location,
            "message": self.message,
            "severity": self.severity,
        }


@dataclass(frozen=True)
class VerifyReport:
    """Sorted findings plus the exit code a caller should return."""

    range_spec: str
    base: str
    head: str
    findings: tuple[Finding, ...]
    blocking: tuple[str, ...]
    exit_code: int
    contract: str | None
    dropped: int
    contract_source: str | None = None
    coverage: tuple[CoverageRow, ...] = ()
    #: Every finding that makes ``exit_code`` 1, including any that were dropped.
    blockers: tuple[Finding, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "base": self.base,
            "blocking": list(self.blocking),
            "contract": self.contract,
            **({"contract_source": self.contract_source} if self.contract_source else {}),
            **({"coverage": [row.to_dict() for row in self.coverage],
                "coverage_summary": coverage_summary(self.coverage)}
               if self.coverage else {}),
            "dropped": self.dropped,
            "exit_code": self.exit_code,
            "findings": [row.to_dict() for row in self.findings],
            "head": self.head,
            "range": self.range_spec,
        }


@dataclass(frozen=True)
class _Fact:
    fact_id: str
    kind: str
    texts: tuple[str, ...]
    source: str
    superseded: bool
    retracted: bool
    live: bool
    successor_text: str
    paths: str = ""
    unmarked: bool = False
    # Retracted, and no marked copy is left standing (docs/verify-ci.md).
    withdrawn: bool = False


@dataclass(frozen=True)
class _Marked:
    kind: str
    line: str
    payload: str
    location: str
    alone: bool = False  # no text follows on the next line


@dataclass
class _Field:
    key: str
    value: str


@dataclass
class _Entity:
    name: str
    fields: list[_Field]
    sources: list


_GOVERNANCE_PATHS = frozenset({
    ".ctx/contract.json", ".ctx/contract.toml", ".ctx/plan.md", ".ctx/plan.json",
    "ctxpack.toml",
})


@dataclass(frozen=True)
class _Governance:
    contract: TaskContract | None
    implicit: frozenset[str] = frozenset()
    ratifiers: str = ""
    missing: str = ""
    source: str | None = None


def verify(
    range_spec: str,
    *,
    repo: str | os.PathLike[str] = ".",
    pr_body: str | None = None,
    pr_body_label: str = "pr-body",
    contract: str | os.PathLike[str] | TaskContract | None = None,
    ledger_dir: str | os.PathLike[str] | None = None,
    block: Sequence[str] | None = None,
    max_findings: int = MAX_FINDINGS,
    ci: bool = False,
    local_uncommitted: bool = False,
    evidence_json: str | os.PathLike[str] | None = None,
    coverage: bool = False,
) -> VerifyReport:
    """Verify ``range_spec`` (``A..B`` or ``A...B``) against the ledger and contract.

    ``pr_body`` is the description text, not a path. ``contract`` is a
    path or a loaded :class:`TaskContract`. The changed-file set and the
    stale-identifier baseline use the merge base when the two refs share
    one. An attestation SHA matches the head commit, a commit with the
    same tree, or a commit that introduces the same patch against the
    named base. A different patch still mismatches. Findings are sorted
    by ``(code, location, fact_id, message)``.

    ``coverage=True`` adds a section naming each check, whether it had
    the inputs it needs, and why it was skipped. It is off by default so
    reports without it keep their earlier bytes.
    """
    if max_findings < 1:
        raise VerifyError("max_findings must be >= 1")
    if ci and local_uncommitted:
        raise VerifyError("--local-uncommitted cannot be used with --ci")
    if ci and evidence_json is not None and os.environ.get("GITHUB_ACTIONS") == "true":
        raise VerifyError("--evidence-json cannot be used with --ci when GITHUB_ACTIONS=true")
    root = Path(repo)
    git = GitRepo(root)
    base_rev, head_rev = _split_range(range_spec)
    base = git.rev_parse(base_rev)
    head = git.rev_parse(head_rev)
    governance = _load_governance(git, base, head, contract, ci, local_uncommitted)
    blocking = _resolve_block(git, base, block, governance.contract, local_uncommitted)
    ledger, problem, cleanup = prepare_ledger(git, root, base, ledger_dir, ci)
    try:
        return _report(
            range_spec, root, git, base, head, governance, blocking,
            ledger, problem, ledger_dir, ci, pr_body, pr_body_label,
            max_findings, evidence_json, cleanup, coverage)
    finally:
        if cleanup is not None:
            shutil.rmtree(os.fspath(cleanup), ignore_errors=True)


def _report(
    range_spec: str,
    root: Path,
    git: GitRepo,
    base: str,
    head: str,
    governance: _Governance,
    blocking: tuple[str, ...],
    ledger: Path,
    problem: str,
    ledger_dir: str | os.PathLike[str] | None,
    ci: bool,
    pr_body: str | None,
    pr_label: str,
    max_findings: int,
    evidence_json: str | os.PathLike[str] | None,
    committed_base: Path | None,
    want_coverage: bool = False,
) -> VerifyReport:
    """Findings for one range. ``problem`` is empty or a ledger gap."""
    if problem == "unreadable" and not ci and ledger_dir is None:
        raise VerifyError("cannot read the base ledger")
    facts, problem = _facts_or_problem(ledger, ci, problem)
    effective_base = git.merge_base(base, head) or base
    commits = git.commits(base, head)
    changed = git.changed(effective_base, head)
    trees = {effective_base: git.tree(effective_base), head: git.tree(head)}
    findings = _all_findings(
        git, root, base, head, effective_base, commits, changed, trees,
        facts, problem, ledger, governance.contract, pr_body, pr_label,
        selected=repo_ledger_path(root, ledger_dir))
    if ci and governance.contract and governance.contract.required_checks:
        findings = [row for row in findings if row.code not in {
            "UNVERIFIED_CLAIM", "VERIFIER_EVIDENCE_MISSING",
        }]
        evidence = _ci_findings(governance.contract, head, evidence_json, pr_body, pr_label)
        findings.extend(evidence)
        blocking = tuple(sorted(set(blocking).union(row.code for row in evidence)))
    elif ci and governance.contract and governance.contract.require_verifier_evidence:
        # Under --ci a prose ``verifier:`` line is not evidence. Without
        # required_checks there is nothing to confirm it against, so fail closed.
        findings.append(_finding(
            "EVIDENCE_UNAVAILABLE", "github-actions",
            "required Actions evidence is unavailable", "required_checks not set", None))
        blocking = tuple(sorted(set(blocking) | {"EVIDENCE_UNAVAILABLE"}))
    integrity = _committed_integrity_findings(
        git, base, head, repo_ledger_path(root, ledger_dir),
        committed_base if not problem else None, named=ledger_dir is not None)
    findings.extend(integrity)
    if governance.implicit and any(row.code == "LEDGER_TAMPERED" for row in integrity):
        blocking = tuple(sorted(set(blocking) | {"LEDGER_TAMPERED"}))
    implicit, ratified = _governance_touches(git, base, head, governance)
    # Exact implicit paths take precedence over overlapping declared globs.
    findings = [row for row in findings
                if row.code != "ONE_WAY_PATH_TOUCHED" or row.location not in implicit]
    findings.extend(_implicit_findings(implicit, ratified))
    if governance.missing:
        findings.append(_finding(
            "CONTRACT_MISSING_AT_BASE", governance.missing,
            "contract is absent at the base and head commits", "missing", None))
    coverage: tuple[CoverageRow, ...] = ()
    if want_coverage:
        selected = repo_ledger_path(root, ledger_dir) or DEFAULT_REPO_LEDGER
        prefixes = sorted({DEFAULT_REPO_LEDGER.rstrip("/") + "/",
                           selected.rstrip("/") + "/"})
        coverage = check_coverage(
            facts=facts,
            problem=problem,
            marker_kinds=[row.kind for row in _collect_markers(commits, pr_body, pr_label)],
            contract=governance.contract,
            pr_body=pr_body,
            ci=ci,
            committed_ledger=any(
                path.startswith(prefix) for tree in trees.values() for path in tree
                for prefix in prefixes),
            implicit_governance=bool(governance.implicit),
            attestation_tokens=len(_attestation_tokens(pr_body, governance.contract))
            if pr_body is not None else 0,
            test_claim=pr_body is not None and _has_test_claim(pr_body),
            cited_names=len(cited_test_names(pr_body)) if pr_body is not None else 0,
            live_identifiers=sum(
                len(_identifiers("\n".join(fact.texts))) for fact in facts if fact.live),
            milestone_commits=_milestone_candidates(governance.contract, commits),
        )
    return _pack(
        range_spec, base, head, findings, blocking, pr_body, governance.contract,
        max_findings, implicit, ratified, governance.source, coverage)


_PARALLEL_HINT = ("; if parallel branches both committed the ledger, see "
                  "'Parallel pull requests' in docs/verify-ci.md")


def _committed_integrity_findings(
    git: GitRepo, base: str, head: str, selected: str | None,
    prepared_base: Path | None, named: bool = False,
) -> list[Finding]:
    findings: list[Finding] = []
    directories = sorted({DEFAULT_REPO_LEDGER, selected or DEFAULT_REPO_LEDGER})
    for relative in directories:
        with tempfile.TemporaryDirectory(prefix="ctxpack-integrity-") as temp:
            root = Path(temp)
            before = prepared_base if selected == relative else None
            issues = []
            if before is None:
                before = root / "base"
                if materialize_ledger(git, base, before, relative) == "unreadable":
                    issues.append("base ledger unreadable")
            after = before
            if head != base:
                after = root / "head"
                if materialize_ledger(git, head, after, relative) == "unreadable":
                    issues.append("head ledger unreadable")
            findings.extend(_not_plain(
                git, base, head, relative, selected if named else ""))
            report = verify_journal_integrity(before)
            issues.extend(report.issues)
            if after != before:
                report = verify_journal_integrity(after)
                issues.extend(report.issues)
                if not _only_behind(git, base, head, relative):
                    try:
                        rewrite = journal_extension_issue(
                            journal_bytes(before), journal_bytes(after))
                    except OSError:
                        rewrite = "checkpoint journal unreadable"
                    if rewrite:
                        issues.append(rewrite)
                findings.extend(_unproven_retirements(git, base, head, relative, before, after))
            findings.extend(_finding(
                "LEDGER_TAMPERED", relative, "ledger integrity check failed" + (
                    _PARALLEL_HINT if issue.startswith(("chain break", "journal rewritten"))
                    else ""), issue, None,
            ) for issue in sorted(set(issues)))
            # Only the head matters: a base left mid-checkpoint may be settled here.
            findings.extend(_finding(
                "LEDGER_PENDING", relative,
                "an interrupted checkpoint is waiting to be finished; run ctxpack checkpoint",
                name, None,
            ) for name in report.pending)
    return findings


def _unproven_retirements(
    git: GitRepo, base: str, head: str, relative: str, before: Path, after: Path,
) -> list[Finding]:
    """Withdrawals that the range adds to events.jsonl without a source, and
    statements that it takes from there without a checkpoint.

    Rows that the base or a fork point holds are not of this range, and a branch
    that is only behind the base has taken nothing away.
    """
    rows = unproven_withdrawals(after, event_withdrawals(after) - event_withdrawals(before))
    lost: dict[str, int] = {}
    for fork in git.merge_bases(base, head) or [base]:
        with tempfile.TemporaryDirectory(prefix="ctxpack-fork-") as temp:
            older = before
            if fork != base:
                older = Path(temp)
                if materialize_ledger(git, fork, older, relative) != "ok":
                    continue
                known = event_withdrawals(older)
                rows = [item for item in rows if item[0] not in known]
            if after.exists():  # without a ledger at all, the journal says it
                lost.update(lost_statements(older, after))
    location = "events.jsonl" if relative == "." else f"{relative}/events.jsonl"
    # A row may hold anything, also what cannot be printed.
    return [_finding(
        "RETIREMENT_UNPROVEN", location,
        "an added event row retires a fact, but the text of its session does not say so"
        if denied else
        "an added event row retires a fact, and its session has no text or journal "
        "record to check that with",
        ascii(f"{row.target} {f'superseded by {row.by}' if row.by else 'retracted'} "
              f"at turn {row.turn} of session {row.session or '(none)'}")[1:-1],
        row.target if _ID_TOKEN.fullmatch(row.target) else None,
    ) for row, denied in rows] + [_finding(
        "RETIREMENT_UNPROVEN", location,
        "event rows that state facts are gone or changed without a checkpoint, and their "
        "session has no text, so an older withdrawal may count again",
        ascii(f"{count} of session {session or '(none)'}")[1:-1], None,
    ) for session, count in lost.items()]


def _not_plain(
    git: GitRepo, base: str, head: str, relative: str, selected: str | None,
) -> list[Finding]:
    """What stands at the head where the ledger needs a directory or a file.

    A checkout follows a symbolic link and reads other bytes than the blob,
    which is only the name of its target. So nothing here has checked them.
    That is tampering when the range put the entry in the place of a ledger, or
    of a link to one. Otherwise it is a warning, and only where a ledger may be
    reached: many repositories have a ``.claude`` link and no ledger.

    ``selected`` is the ledger that the caller named, "" when none was named and
    None for one outside the repository.
    """
    earlier = sorted({base, *git.merge_bases(base, head)})
    if selected not in ("", relative) and not any(
            holds_ledger(git, rev, relative) for rev in (head, *earlier)):
        return []
    parts = [] if relative == "." else relative.split("/")
    wanted: dict[str, tuple[str, ...]] = {
        "/".join(parts[:count]): ("040000",) for count in range(1, len(parts) + 1)}
    wanted.update(("/".join([*parts, name]), ("100644", "100755"))
                  for name in ("events.jsonl", JOURNAL))

    def reached(rev: str) -> bool:
        return holds_ledger(git, rev, follow_links(git, rev, relative))

    findings = []
    for path, modes in wanted.items():
        entry = git.entry(head, path)
        if not entry or entry.startswith(modes):
            continue
        # A link is its target. Of a submodule or a file only the kind matters.
        kind = entry if entry.startswith("120000") else entry[:6]
        before = {rev: git.entry(rev, path) for rev in earlier}
        evidence = (f"{path} is not a "
                    f"{'directory' if modes == ('040000',) else 'regular file'} in git")
        if not any(old.startswith(kind) for old in before.values()) and any(
                holds_ledger(git, rev, relative)
                or old.startswith("120000") and (selected == relative or reached(rev))
                for rev, old in before.items()):
            findings.append(_finding(
                "LEDGER_TAMPERED", relative, "ledger integrity check failed", evidence, None))
        elif selected == relative or modes != ("040000",) or (
                entry.startswith("120000") and any(map(reached, (head, *earlier)))):
            findings.append(_finding(
                "RETIREMENT_UNPROVEN", path,
                "the ledger is reached through a link or another special entry, "
                "so verify cannot check it", evidence, None))
    return findings


def _only_behind(git: GitRepo, base: str, head: str, relative: str) -> bool:
    """True when head holds a fork point's ledger and dropped no row of another.

    Pending and set-aside files and event rows that a killed checkpoint left
    without a journal row do not count, and a finished checkpoint equals the
    same one still waiting to be finished.
    Branches merged both ways have several merge bases. A head that merged
    the base's rows in and then took them out equals the older one only.
    """
    path = JOURNAL if relative == "." else f"{relative}/{JOURNAL}"
    journal = git.blob(head, path) or b""
    forks = {fork: git.blob(fork, path) or b"" for fork in git.merge_bases(base, head)}
    if any(journal_extension_issue(earlier, journal) for earlier in forks.values()):
        return False
    ledger = git.entries(head, relative)
    if any(git.entries(fork, relative) == ledger for fork in forks):
        return True
    same = [fork for fork, earlier in forks.items() if earlier == journal]
    settled = _settled_files(git, head, relative) if same else None
    return settled is not None and any(
        _settled_files(git, fork, relative) == settled for fork in same)


def _settled_files(git: GitRepo, rev: str, relative: str) -> dict[str, bytes] | None:
    """The ledger at ``rev`` as the next checkpoint would find it, without leftovers.

    This runs the writer's own recovery on a copy. A missing ledger has no
    files, as has one that a killed first checkpoint left. None when what is
    there is not a directory or cannot be read or settled.
    """
    with tempfile.TemporaryDirectory(prefix="ctxpack-settled-") as temp:
        ledger = Path(temp) / "ledger"  # its lock file lands beside it
        try:
            if not git.entries(rev, relative):
                return {}
            if materialize_ledger(git, rev, ledger, relative) != "ok":
                return None
            recover_pending(os.fspath(ledger))
            settle_views(os.fspath(ledger))
            leftovers = set(leftover_files(ledger))
            files = {path.relative_to(ledger).as_posix(): path.read_bytes()
                     for path in sorted(ledger.rglob("*")) if path.is_file()}
        except (OSError, ValueError):
            return None
    # A killed first checkpoint leaves events.jsonl with no row that counts.
    return {name: data for name, data in files.items()
            if name not in leftovers and (data or name != "events.jsonl")}


def evaluate_evidence(
    contract: TaskContract,
    head: str,
    runs: Iterable[Mapping[str, Any]],
    jobs: Mapping[str, Sequence[Mapping[str, Any]]],
) -> list[Finding]:
    """Evaluate recorded Actions responses for exactly the selected head."""
    selected = latest_runs(contract, head, runs)
    rows = []
    for check in contract.required_checks:
        location = f"{check.workflow} / {check.job}"
        run = selected.get(check.workflow)
        if run is None or str(run[0]) not in jobs:
            rows.append(_finding("EVIDENCE_UNAVAILABLE", location,
                                 "required Actions evidence is unavailable",
                                 "no matching run" if run is None else f"run {run[0]}", None))
            continue
        run_id, attempt = run
        named = [job for job in jobs[str(run_id)] if job.get("name") == check.job
                 and job.get("run_attempt", attempt) == attempt]
        unsuccessful = [job for job in named if job.get("status") != "completed"
                        or job.get("conclusion") != "success"]
        if not named or unsuccessful:
            known = ("success", "failure", "cancelled", "skipped", "neutral",
                     "timed_out", "action_required", "stale", "startup_failure")
            conclusions = sorted({
                str(job["conclusion"]) if job.get("conclusion") in known else "none"
                for job in unsuccessful
            })
            conclusion = ",".join(conclusions) if conclusions else "missing"
            rows.append(_finding(
                "VERIFIER_EVIDENCE_MISSING", location,
                "required Actions job did not complete successfully",
                f"run {run_id}; conclusion {conclusion}", None))
    return rows


def _ci_findings(
    contract: TaskContract, head: str, evidence_json: str | os.PathLike[str] | None,
    pr_body: str | None, pr_label: str,
) -> list[Finding]:
    try:
        runs, jobs = load_evidence(contract, head, evidence_json)
    except EvidenceError as exc:
        rows = [_finding("EVIDENCE_UNAVAILABLE", "github-actions",
                         "required Actions evidence is unavailable", str(exc), None)]
    else:
        rows = evaluate_evidence(contract, head, runs, jobs)
    visible = _unfenced(pr_body or "")
    if rows and (_GREEN_CLAIM.search(visible)
                 or re.search(r"(?i)\b\d+\s+passed\b", visible)
                 or _verifier_candidates(visible)):
        rows.append(_finding(
            "UNVERIFIED_CLAIM", pr_label, "claim lacks required Actions evidence",
            "required Actions checks did not pass", None))
    return rows


def _facts_or_problem(
    ledger: Path,
    ci: bool,
    problem: str,
) -> tuple[list[_Fact], str]:
    """Load facts, or keep ``problem`` when the ledger cannot be used."""
    if problem:
        return [], problem
    try:
        return _load_facts(ledger), ""
    except (VerifyError, UnicodeError, OSError):
        if ci:
            return [], "unreadable"
        raise


def _all_findings(
    git: GitRepo,
    root: Path,
    base: str,
    head: str,
    effective_base: str,
    commits: list[tuple[str, str]],
    changed: list[str],
    trees: dict[str, set[str]],
    facts: list[_Fact],
    problem: str,
    ledger: Path,
    loaded: TaskContract | None,
    pr_body: str | None,
    pr_label: str,
    selected: str | None = None,
) -> list[Finding]:
    blobs = _BlobCache(git)
    findings: list[Finding] = []
    if problem:
        findings.append(_ledger_gap(problem))
    readable = ledger if not problem else ledger.with_name(ledger.name + "-gap")
    marked = _collect_markers(commits, pr_body, pr_label)
    findings.extend(_unrecorded(
        marked, facts, readable, partial(_head_facts, git, head, selected),
        "the base ledger could not be read" if problem == "unreadable"
        else "not yet on the base"))
    findings.extend(_stale(facts, git, effective_base, head, trees))
    findings.extend(_superseded_in_code(facts, changed, blobs, head, _ledger_dirs(selected)))
    findings.extend(_reasserted(
        facts, git, effective_base, head, commits, pr_body, pr_label, selected))
    findings.extend(_milestone_rows(loaded, commits, git))
    findings.extend(_scoped_paths(facts, commits, git))
    findings.extend(_conflicts(marked, facts, readable, changed, root))
    findings.extend(_body_findings(
        pr_body, pr_label, loaded, head, git, base, changed, blobs,
        _ledger_sidecar(selected)))
    return findings


def _ledger_sidecar(selected: str | None) -> str | None:
    """Repository path of the selected ledger's lock sidecar, if inside the repo."""
    if not selected or selected == ".":
        return None
    return selected.rstrip("/") + SIDECAR_SUFFIX


def _ledger_dirs(selected: str | None) -> tuple[str, ...]:
    """Committed ledger directories. Their files are ctxpack's own output."""
    return tuple(sorted({DEFAULT_REPO_LEDGER, selected or DEFAULT_REPO_LEDGER} - {"."}))


def _body_findings(
    pr_body: str | None,
    pr_label: str,
    loaded: TaskContract | None,
    head: str,
    git: GitRepo,
    base: str,
    changed: list[str],
    blobs: _BlobCache,
    ledger_sidecar: str | None = None,
) -> list[Finding]:
    findings: list[Finding] = []
    if pr_body is None and loaded is not None:
        findings.extend(_missing_body(loaded, pr_label))
    elif pr_body is not None:
        findings.extend(_present_body(
            pr_body, pr_label, loaded, head, git, base))
    if loaded is not None:
        findings.extend(_contract_rules(loaded, changed, blobs, base, head, ledger_sidecar))
        findings.extend(_version_pins(loaded, changed, blobs, head))
        findings.extend(_one_way_paths(loaded, changed))
    return findings


def _missing_body(loaded: TaskContract, label: str) -> list[Finding]:
    rows: list[Finding] = []
    if loaded.require_attestation_sha:
        rows.append(_finding(
            "ATTESTATION_SHA_MISMATCH", label,
            "attestation SHA does not match head", "missing", None))
    if loaded.require_test_evidence:
        rows.append(_finding(
            "UNVERIFIED_CLAIM", label,
            "claim lacks required test evidence", "missing", None))
    if loaded.require_verifier_evidence:
        rows.append(_finding(
            "VERIFIER_EVIDENCE_MISSING", label,
            "verifier evidence is missing", "missing", None))
    return rows


def _present_body(
    pr_body: str,
    pr_label: str,
    loaded: TaskContract | None,
    head: str,
    git: GitRepo,
    base: str,
) -> list[Finding]:
    rows: list[Finding] = []
    rows.extend(_attestation(pr_body, head, loaded, pr_label, git, base))
    rows.extend(_claims(pr_body, loaded, pr_label))
    if loaded is not None and loaded.check_cited_tests:
        rows.extend(_cited_tests(pr_body, pr_label, head, git))
    if loaded is not None and loaded.require_verifier_evidence:
        rows.extend(_verifier_evidence(pr_body, head, loaded, pr_label))
    return rows


def _pack(
    range_spec: str,
    base: str,
    head: str,
    findings: list[Finding],
    blocking: tuple[str, ...],
    pr_body: str | None,
    loaded: TaskContract | None,
    max_findings: int,
    implicit: frozenset[str],
    ratified: bool,
    contract_source: str | None,
    coverage: tuple[CoverageRow, ...] = (),
) -> VerifyReport:
    ordered = _acknowledged_labels(_dedupe_sort(findings), pr_body, head, implicit)
    milestone = loaded is not None and loaded.require_milestone_capture
    effective = _effective_blocking(
        blocking, ordered, pr_body, head, milestone=milestone,
        implicit=implicit, ratified=ratified)
    # An acknowledged row never decides the verdict: its code stays in
    # ``effective`` only when another one-way row still blocks.
    blockers = tuple(
        row for row in ordered
        if row.code in effective and row.severity != "acknowledged" and not (
            row.code == "ONE_WAY_PATH_TOUCHED" and row.location in implicit and ratified))
    dropped = max(0, len(ordered) - max_findings)
    return VerifyReport(
        range_spec=range_spec,
        base=base,
        head=head,
        findings=tuple(ordered[:max_findings]),
        blocking=effective,
        exit_code=int(bool(blockers)),
        contract=loaded.name if loaded is not None else None,
        dropped=dropped,
        contract_source=contract_source,
        coverage=coverage,
        blockers=blockers,
    )


def _ledger_gap(problem: str) -> Finding:
    return _finding(
        "LEDGER_UNAVAILABLE", ".claude/ctx",
        "ledger is missing or unreadable", problem, None)


def _reasserted(
    facts: Sequence[_Fact],
    git: GitRepo,
    base: str,
    head: str,
    commits: Sequence[tuple[str, str]],
    pr_body: str | None,
    label: str,
    selected: str | None = None,
) -> list[Finding]:
    surfaces = _added_surfaces(
        git, base, head, selected,
        {fact.texts[0] for fact in facts if fact.superseded or fact.retracted})
    for sha, message in commits:
        surfaces.append((sha, _unfenced(message)))
    if pr_body is not None:
        surfaces.append((label, _unfenced(pr_body)))
    hits = reassert_hits(_retired_rows(facts), surfaces)
    return [_finding(
        "SUPERSEDED_REASSERTED", hit.location,
        "pull request re-asserts a superseded or retracted fact",
        hit.term, hit.fact_id or None) for hit in hits]


def _added(git: GitRepo, base: str, head: str, *paths: str) -> list[tuple[str, str]]:
    return list(added_by_path(git.diff_bytes(base, head, *paths).decode("utf-8", "replace")))


def _added_surfaces(
    git: GitRepo, base: str, head: str, selected: str | None,
    retired: set[str],
) -> list[tuple[str, str]]:
    """Added text per path, without what a killed checkpoint left behind.

    No reader uses those files and event rows, so they assert nothing. They
    are judged from the committed ledger at the head. Git leaves the paths
    out: a line in another file that looks like a diff header must not be
    able to pass for one of them.

    In the gists, the lines that record what was replaced or withdrawn are
    left out too when the head ledger renders the same line, and so are the
    facts in the project gist. What they say is in the session files and
    events.jsonl, which are read. Only removed rows can make a fact current
    again without adding text there, so a line with one of the ``retired``
    texts of the base that is current at the head is always read.
    """
    surfaces = _added(git, base, head)
    skip: list[str] = []
    kept: list[tuple[str, str]] = []
    touched = {path for path, _ in surfaces}
    for relative in sorted({DEFAULT_REPO_LEDGER, selected or DEFAULT_REPO_LEDGER}):
        prefix = "" if relative == "." else relative + "/"
        if not any(path.startswith(prefix) for path in touched):
            continue
        with tempfile.TemporaryDirectory(prefix="ctxpack-added-") as temp:
            if materialize_ledger(git, head, Path(temp), relative) != "ok":
                continue
            skip.extend(prefix + name for name in leftover_files(temp))
            log = prefix + "events.jsonl"
            added = _added(git, base, head, f":(top,literal){log}")
            lines = [line for _, text in added for line in text.split("\n")]
            ignored = uncommitted_rows(temp, lines)
            if ignored:
                skip.append(log)
                kept.append((log, "\n".join(
                    line for line in lines if line not in ignored)))
            gists = [prefix + name for name in sorted(os.listdir(temp))
                     if _is_gist_name(name) and prefix + name in touched
                     and prefix + name not in skip]
            records = _rendered_lines(Path(temp), retired) if gists else frozenset()
            if records:
                skip.extend(gists)
                kept.extend((path, "\n".join(
                    line for line in text.split("\n") if line not in records))
                    for path, text in _added(
                        git, base, head, *(f":(top,literal){path}" for path in gists)))
    if not skip:
        return surfaces
    return kept + _added(
        git, base, head, ":(top)", *(f":(top,exclude,literal){path}" for path in skip))


def _is_gist_name(name: str) -> bool:
    """True for a gist that a checkpoint writes, also while it waits."""
    name = name.removesuffix(PENDING_SUFFIX)
    return name in ("latest-gist.md", "project-gist.md") or (
        name.startswith(SESSION_PREFIX) and name.endswith(GIST_SUFFIX))


def _rendered_lines(ledger: Path, retired: set[str]) -> frozenset[str]:
    """The lines of the project gist of ``ledger`` before the trim. Its lines on
    replaced, withdrawn and disputed facts are those of every other gist too.

    None that states a ``retired`` text which is current in ``ledger``.
    """
    out = os.fspath(ledger)
    try:
        revived = retired.intersection(
            fact.texts[0] for fact in _load_facts(ledger) if fact.live)
        gist = build_project_gist(out, latest_live_sid(out), budget=sys.maxsize)
    except (VerifyError, UnicodeError, OSError):
        return frozenset()  # LEDGER_TAMPERED names the damage. Read every line.
    return frozenset(line for line in gist.split("\n")
                     if line and not any(text in line for text in revived))


def _retired_rows(facts: Sequence[_Fact]) -> list[tuple[str, str, str]]:
    live = "\n".join(
        text for fact in facts if fact.live for text in fact.texts)
    rows: list[tuple[str, str, str]] = []
    for fact in facts:
        if not fact.superseded and not fact.retracted:
            continue
        cover = fact.successor_text if fact.superseded else live
        rows.append((fact.fact_id, "\n".join(fact.texts), cover))
    return rows


def _scoped_paths(
    facts: Sequence[_Fact], commits: Sequence[tuple[str, str]], git: GitRepo,
) -> list[Finding]:
    tagged = [fact for fact in facts if fact.fact_id and fact.live and fact.paths
              and not fact.unmarked and fact.kind in ("CONSTRAINT", "DECISION")]
    if not tagged:
        return []
    findings = []
    for sha, _ in commits:
        paths = tuple(path for raw in git.commit_paths(sha)
                      if (path := normalize_path(raw)))
        ids = sorted({fact.fact_id for fact in tagged if paths_match(fact.paths, paths)})
        if ids:
            findings.append(Finding(
                code="SCOPED_PATH_TOUCHED", severity=SEVERITY["SCOPED_PATH_TOUCHED"],
                location=sha, message="commit touches paths governed by live facts",
                evidence=", ".join(ids), fact_id=ids[0] if len(ids) == 1 else None,
            ))
    return findings


def _milestone_candidates(
    loaded: TaskContract | None,
    commits: Sequence[tuple[str, str]],
) -> int:
    """Commits whose message matches the milestone pattern (coverage input)."""
    if loaded is None or not loaded.require_milestone_capture:
        return 0
    compiled = compile_milestone(loaded.milestone_pattern)
    return sum(1 for _, message in commits if compiled.search(unfenced(message)))


def _milestone_rows(
    loaded: TaskContract | None,
    commits: Sequence[tuple[str, str]],
    git: GitRepo,
) -> list[Finding]:
    if loaded is None or not loaded.require_milestone_capture:
        return []
    rows = [
        (sha, message, tuple(git.commit_paths(sha)))
        for sha, message in commits]
    found = milestone_shas(rows, loaded.milestone_pattern)
    return [_finding(
        "MILESTONE_UNRECORDED", sha,
        "milestone commit changes code without a decision marker",
        "milestone", None) for sha in found]


def render_json(report: VerifyReport) -> str:
    """JSON with sorted keys and ``\\n`` newlines, including a trailing newline."""
    return json.dumps(
        report.to_dict(), sort_keys=True, indent=2, ensure_ascii=True) + "\n"


def render_markdown(report: VerifyReport) -> str:
    """Stable markdown rendering of ``report``."""
    lines = [
        f"# ctxpack verify {report.range_spec}",
        "",
        f"base: {report.base}",
        f"head: {report.head}",
        f"contract: {report.contract or '-'}",
        f"exit_code: {report.exit_code}",
        f"dropped: {report.dropped}",
        "blocking: " + (", ".join(report.blocking) if report.blocking else "-"),
        f"findings: {len(report.findings)}",
    ]
    if report.coverage:
        counts = coverage_summary(report.coverage)
        lines.append(f"checks_ran: {counts['ran']} of {counts['total']}")
    lines.append("")
    if report.contract_source:
        lines.insert(5, f"contract_source: {report.contract_source}")
    for row in report.findings:
        lines.append(
            f"- {row.code} [{row.severity}] {row.location} "
            f"fact {row.fact_id or '-'}")
        lines.append(f"  message: {row.message}")
        lines.append(f"  evidence: {row.evidence}")
    if report.coverage:
        lines.append("")
        lines.append("## What was checked")
        lines.append("")
        for cov in report.coverage:
            lines.append(f"- {cov.check}: {cov.status} ({cov.detail})")
    lines.append("")
    return "\n".join(lines)


def run_cli(args: argparse.Namespace) -> int:
    """CLI entry. Returns 0, 1 (blocking finding), or 2 (cannot verify).

    ``--report-only`` returns 0 in place of 1. It never replaces 2.
    """
    from .verify_report_only import REPORTED_EXIT_CODE, gap_notes, render

    try:
        pr_text = None
        pr_label = "pr-body"
        if getattr(args, "pr_body", None):
            pr_label = str(args.pr_body).replace("\\", "/")
            pr_text = Path(args.pr_body).read_text(encoding="utf-8")
        block = None
        if getattr(args, "block", None) is not None:
            block = [part.strip() for part in str(args.block).split(",")
                     if part.strip()]
        ledger_dir = getattr(args, "ledger_dir", None)
        repo = getattr(args, "repo", ".") or "."
        if (ledger_dir is not None and repo_ledger_path(Path(repo), ledger_dir) is None
                and not Path(ledger_dir).is_dir()):
            sys.stderr.write(
                "warning: ledger directory does not exist: "
                f"{ledger_dir}\n")
        report = verify(
            args.range,
            repo=repo,
            pr_body=pr_text,
            pr_body_label=pr_label,
            contract=getattr(args, "contract", None),
            ledger_dir=ledger_dir,
            block=block,
            ci=bool(getattr(args, "ci", False)),
            local_uncommitted=bool(getattr(args, "local_uncommitted", False)),
            evidence_json=getattr(args, "evidence_json", None),
            coverage=True,
        )
        report_only = bool(getattr(args, "report_only", False))
        notes = gap_notes(report, bool(getattr(args, "contract", None)))
        if report_only:
            text = render(report, notes, args.format)
        else:
            for note in notes:
                sys.stderr.write(f"ctxpack verify: note: {note['message']}\n")
            if not getattr(args, "coverage", False):
                report = replace(report, coverage=())
            text = render_markdown(report) if args.format == "md" else render_json(report)
        sys.stdout.buffer.write(text.encode("utf-8"))
        _record_findings(args, report)
        return REPORTED_EXIT_CODE if report_only else report.exit_code
    except (VerifyError, ContractError, OSError, UnicodeError) as exc:
        sys.stderr.write(f"ctxpack verify: {exc}\n")
        return 2


def _record_findings(args: argparse.Namespace, report: VerifyReport) -> None:
    """Append findings when the CLI asked for a log. Otherwise do nothing."""
    record = bool(getattr(args, "record_findings", False))
    explicit = getattr(args, "findings_log", None)
    if explicit is not None and not str(explicit).strip():
        explicit = None
    if not record and explicit is None:
        return
    from .findings_log import append_findings

    repo = Path(getattr(args, "repo", ".") or ".")
    if explicit is None:
        log_path = repo / ".ctx" / "findings.jsonl"
    else:
        log_path = Path(str(explicit))
        if not log_path.is_absolute():
            log_path = repo / log_path
    append_findings(report, log_path)


class GitRepo:
    """Git reads with locale and config pinned so output bytes stay stable."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._raw_names: dict[str, bytes] = {}

    def run(self, *args: str, check: bool = True,
            input_bytes: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
        env = os.environ.copy()
        env["LC_ALL"] = "C"
        env["LANG"] = "C"
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        env["GIT_CONFIG_GLOBAL"] = os.devnull
        env["GIT_CONFIG_SYSTEM"] = os.devnull
        env["GIT_PAGER"] = "cat"
        env["GIT_OPTIONAL_LOCKS"] = "0"
        env["GIT_TERMINAL_PROMPT"] = "0"
        command = [
            "git", "-C", os.fspath(self.root),
            "-c", "core.quotepath=false",
            "-c", "core.autocrlf=false",
            "-c", "core.safecrlf=false",
            "-c", "i18n.logOutputEncoding=utf-8",
            *args,
        ]
        try:
            proc = subprocess.run(
                command, input=input_bytes, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, env=env, check=False)
        except FileNotFoundError as exc:
            raise VerifyError("git is not available") from exc
        if check and proc.returncode != 0:
            detail = proc.stderr.decode("utf-8", "replace").strip()
            raise VerifyError(detail or f"git {args[0]} failed")
        return proc

    def rev_parse(self, rev: str) -> str:
        proc = self.run("rev-parse", "--verify", f"{rev}^{{commit}}")
        sha = proc.stdout.decode("utf-8").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise VerifyError(f"could not resolve {rev}")
        return sha

    def try_rev_parse(self, rev: str) -> str | None:
        """Full commit id, or None when ``rev`` is missing or ambiguous."""
        proc = self.run("rev-parse", "--verify", f"{rev}^{{commit}}", check=False)
        if proc.returncode != 0:
            return None
        sha = proc.stdout.decode("utf-8").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            return None
        return sha

    def tree_oid(self, rev: str) -> str:
        proc = self.run("rev-parse", "--verify", f"{rev}^{{tree}}")
        sha = proc.stdout.decode("utf-8").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise VerifyError(f"could not resolve tree of {rev}")
        return sha

    def blob_oid(self, rev: str, path: str) -> str | None:
        proc = self.run("rev-parse", "--verify", f"{rev}:{path}", check=False)
        if proc.returncode != 0:
            return None
        sha = proc.stdout.decode("utf-8").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            return None
        return sha

    def diff_bytes(self, src: str, dst: str, *paths: str) -> bytes:
        """Tree diff with flags pinned so the bytes do not follow local config."""
        proc = self.run(
            "diff",
            "--no-color",
            "--no-ext-diff",
            "--no-renames",
            "--diff-algorithm=myers",
            "--unified=3",
            "--src-prefix=a/",
            "--dst-prefix=b/",
            src,
            dst,
            "--",
            *paths,
        )
        return proc.stdout

    def commits(self, base: str, head: str) -> list[tuple[str, str]]:
        proc = self.run(
            "log", "--reverse", "--format=%H%x1e%B%x1f", f"{base}..{head}")
        text = proc.stdout.decode("utf-8", "replace").replace("\r\n", "\n")
        rows: list[tuple[str, str]] = []
        for part in text.split("\x1f"):
            part = part.strip("\n")
            if not part:
                continue
            sha, sep, message = part.partition("\x1e")
            sha = sha.strip().lower()
            if sep and re.fullmatch(r"[0-9a-f]{40}", sha):
                rows.append((sha, message.replace("\r\n", "\n")))
        return rows

    def merge_bases(self, base: str, head: str) -> list[str]:
        """Every best common ancestor, or none when the histories do not meet."""
        proc = self.run("merge-base", "--all", base, head, check=False)
        if proc.returncode not in (0, 1):
            raise VerifyError("git merge-base failed")
        return sorted(proc.stdout.decode("ascii").split())

    def merge_base(self, base: str, head: str) -> str | None:
        """Best common ancestor, or None when the histories do not meet."""
        proc = self.run("merge-base", base, head, check=False)
        if proc.returncode != 0:
            return None
        sha = proc.stdout.decode("utf-8").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            return None
        return sha

    def changed(self, base: str, head: str) -> list[str]:
        """Paths that differ between ``base`` and ``head``.

        ``verify`` passes the merge base (or the named base when the
        histories do not meet), which is ``git diff base...head``.
        """
        # Without --no-renames git lists only where a moved file went.
        proc = self.run("diff", "--name-only", "--no-renames", "-z", base, head)
        return sorted(self._names(proc.stdout))

    def merged_cleanly(self, sha: str, path: str) -> bool:
        """True when ``sha`` merges two parents and holds their plain merge of ``path``."""
        parents = self.run("rev-list", "--parents", "-n", "1", sha).stdout.decode("ascii").split()[1:]
        return (len(parents) == 2
                and self._merged(parents[0], parents[1], path) == self.entries(sha, path))

    def _merged(self, ours: str, theirs: str, path: str) -> bytes | None:
        """The file entry a three-way merge gives, or None when both sides changed it.

        Two merge bases are merged first, as git does. Taking just one of
        them would let a merge that drops the base's edit look clean.
        """
        left, right = self.entries(ours, path), self.entries(theirs, path)
        forks = self.merge_bases(ours, theirs)
        if not 1 <= len(forks) <= 2:
            return None
        start = (self.entries(forks[0], path) if len(forks) == 1
                 else self._merged(forks[0], forks[1], path))
        if start is None:
            return None
        if left == right or right == start:
            return left
        return right if left == start else None

    def commit_paths(self, sha: str, *, no_renames: bool = False) -> list[str]:
        """Paths this commit changes, including a parentless root commit."""
        proc = self.run(
            "diff-tree", "--no-commit-id", "--name-only", "-z",
            "-r", "--root", "-m", *(("--no-renames",) if no_renames else ()), sha)
        return sorted(self._names(proc.stdout))

    def tree(self, rev: str) -> set[str]:
        return self._names(self.run("ls-tree", "-r", "--name-only", "-z", rev).stdout)

    def entries(self, rev: str, path: str) -> bytes:
        """Modes, object ids and names under ``path``, empty when it is absent."""
        return self.run("ls-tree", "-r", "-z", rev, "--",
                        f":(literal){path}" if path != "." else ".").stdout

    def entry(self, rev: str, path: str) -> str:
        """Mode, type and object id of one entry, or "" when there is none."""
        row = self.run("ls-tree", "-z", rev, "--", f":(literal){path}").stdout
        return row.partition(b"\t")[0].decode("ascii")

    def _names(self, listing: bytes) -> set[str]:
        """Names from a ``-z`` listing.

        A byte that is not UTF-8 becomes a lone surrogate, which no UTF-8 name
        can contain, so the name never stands for another file. ``_finding``
        shows it as ``%E9``. The original bytes are kept for :meth:`blob`.
        """
        names: set[str] = set()
        for raw in listing.split(b"\0"):
            if not raw:
                continue
            try:
                names.add(raw.decode("utf-8").replace("\\", "/"))
            except UnicodeDecodeError:
                name = raw.decode("utf-8", "surrogateescape").replace("\\", "/")
                if self._raw_names.setdefault(name, raw) != raw:
                    raise VerifyError("two file names differ only in their slashes")
                names.add(name)
        return names

    def blob(self, rev: str, path: str) -> bytes | None:
        spec = f"{rev}:{path}"
        if path in self._raw_names:
            # The object id, as the bytes may not survive a command line and a
            # newline in them would end a line of standard input.
            listing = self.run("ls-tree", "-r", "-z", "--full-tree", rev).stdout
            entries = (row.partition(b"\t") for row in listing.split(b"\0"))
            found = [entry.split()[2] for entry, _, name in entries
                     if name == self._raw_names[path]]
            if not found:
                return None
            spec = found[0].decode("ascii")
        proc = self.run("cat-file", "blob", spec, check=False)
        if proc.returncode != 0:
            return None
        return proc.stdout

    def contains(self, rev: str, literal: str) -> bool:
        proc = self.run(
            "grep", "-F", "-I", "--quiet", "-e", literal, rev, "--",
            check=False)
        if proc.returncode in (0, 1):
            return proc.returncode == 0
        detail = proc.stderr.decode("utf-8", "replace").strip()
        raise VerifyError(detail or "git grep failed")


class _BlobCache:
    def __init__(self, git: GitRepo) -> None:
        self.git = git
        self._cache: dict[tuple[str, str], str | None] = {}

    def text(self, rev: str, path: str) -> str | None:
        key = (rev, path)
        if key not in self._cache:
            raw = self.git.blob(rev, path)
            if raw is None or b"\0" in raw:
                self._cache[key] = None
            else:
                self._cache[key] = (
                    raw.decode("utf-8", "replace")
                    .replace("\r\n", "\n")
                    .replace("\r", "\n"))
        return self._cache[key]


def _split_range(spec: str) -> tuple[str, str]:
    """Split ``A..B`` or ``A...B`` into the two refs.

    Both spellings name the same commits. The file diff is three-dot
    either way; this only rejects a spec that is not two refs.
    """
    if not isinstance(spec, str) or any(ch.isspace() for ch in spec):
        raise VerifyError("range must be A..B or A...B")
    if spec.count("...") == 1 and spec.count("..") == 1:
        base, head = spec.split("...", 1)
    elif "..." not in spec and spec.count("..") == 1:
        base, head = spec.split("..", 1)
    else:
        raise VerifyError("range must be A..B or A...B")
    if not base or not head:
        raise VerifyError("range must be A..B or A...B")
    return base, head


def _load_governance(
    git: GitRepo, base: str, head: str,
    contract: str | os.PathLike[str] | TaskContract | None,
    ci: bool, local_uncommitted: bool,
) -> _Governance:
    if contract is None or contract == "":
        return _Governance(None)
    if isinstance(contract, TaskContract):
        return _Governance(contract, _GOVERNANCE_PATHS, contract.ratifiers_file)

    path = Path(contract)
    root = Path(os.path.abspath(git.root))
    absolute = Path(os.path.abspath(root / path))
    try:
        relative = absolute.relative_to(root).as_posix()
    except ValueError:
        if ci:
            raise VerifyError("--contract must be inside --repo under --ci") from None
        loaded = load_contract(absolute)
        return _Governance(loaded, _GOVERNANCE_PATHS, source="disk")

    blob = git.blob(base, relative)
    base_contract = parse_contract(blob.decode("utf-8"), relative) if blob is not None else None
    ratifiers = base_contract.ratifiers_file if base_contract else ""
    implicit = _GOVERNANCE_PATHS.union({relative}, {ratifiers} if ratifiers else ())
    if local_uncommitted:
        return _Governance(load_contract(absolute), implicit, ratifiers, source="disk")
    missing = relative if blob is None and git.blob(head, relative) is None else ""
    if missing and not ci:
        raise VerifyError(f"contract is absent at the base and head commits: {relative}")
    return _Governance(base_contract, implicit, ratifiers, missing)


def _governance_touches(
    git: GitRepo, base: str, head: str, governance: _Governance,
) -> tuple[frozenset[str], bool]:
    if not governance.implicit:
        return frozenset(), False
    shas = git.run("rev-list", "--reverse", "--topo-order", f"{base}..{head}").stdout
    commits = shas.decode("ascii").splitlines()
    touched: set[str] = set()
    writers: list[str] = []
    last = 0
    for index, sha in enumerate(commits):
        paths = governance.implicit.intersection(git.commit_paths(sha, no_renames=True))
        if paths:
            # Merging the base brings its accepted edits in. A merge is a touch
            # only where it differs from what git merges without a conflict.
            paths = frozenset(path for path in paths if not git.merged_cleanly(sha, path))
        if paths:
            touched.update(paths)
            writers.append(sha)
            last = index
    if not touched or not governance.ratifiers:
        return frozenset(touched), False
    keyring = git.blob(base, governance.ratifiers)
    if not keyring:
        return frozenset(touched), False
    with tempfile.TemporaryDirectory(prefix="ctxpack-ratifiers-") as tmp:
        allowed = Path(tmp) / "allowed_signers"
        allowed.write_bytes(keyring)
        for sha in commits[last:]:
            if _ratifies(git, sha, touched, writers, allowed):
                return frozenset(touched), True
    return frozenset(touched), False


def _ratifies(
    git: GitRepo, sha: str, touched: set[str], writers: list[str], allowed: Path,
) -> bool:
    commit = git.run("cat-file", "commit", sha).stdout
    header, _, message = commit.partition(b"\n\n")
    if b"gpgsig -----BEGIN SSH SIGNATURE-----" not in header.splitlines():
        return False
    trailers = git.run("interpret-trailers", "--parse", input_bytes=message).stdout
    paths = {part.strip() for line in trailers.decode("utf-8", "replace").splitlines()
             if line.partition(":")[0].lower() == "ratifies"
             for part in line.partition(":")[2].split(",")}
    if not touched.issubset(paths):
        return False
    if any(writer != sha and git.run(
        "merge-base", "--is-ancestor", writer, sha, check=False
    ).returncode != 0 for writer in writers):
        return False
    return git.run(
        "-c", "gpg.format=ssh",
        "-c", "gpg.ssh.program=ssh-keygen",
        "-c", f"gpg.ssh.allowedSignersFile={allowed}",
        "verify-commit", sha, check=False,
    ).returncode == 0


def _implicit_findings(paths: frozenset[str], ratified: bool) -> list[Finding]:
    evidence = "implicit governance path (ratified)" if ratified else "implicit governance path"
    return [_finding("ONE_WAY_PATH_TOUCHED", path, "changed file matches a one-way path",
                     evidence, None) for path in sorted(paths)]


def _resolve_block(
    git: GitRepo,
    base: str,
    block: Sequence[str] | None,
    contract: TaskContract | None,
    local_uncommitted: bool,
) -> tuple[str, ...]:
    if block is not None:
        codes = list(block)
    else:
        configured = _toml_block(git, base, local_uncommitted)
        if configured is not None:
            codes = configured
        elif contract is not None:
            codes = list(contract.blocking_codes)
        else:
            codes = []
    unknown = sorted({code for code in codes if code not in FINDING_CODES})
    if unknown:
        raise VerifyError("unknown blocking code: " + ", ".join(unknown))
    return tuple(sorted(set(codes)))


def _toml_block(git: GitRepo, base: str, local_uncommitted: bool) -> list[str] | None:
    if local_uncommitted:
        path = git.root / "ctxpack.toml"
        blob = path.read_bytes() if path.is_file() else None
    else:
        blob = git.blob(base, "ctxpack.toml")
    if blob is None:
        return None
    try:
        data = load_toml_mapping(blob.decode("utf-8"))
    except ContractError as exc:
        raise VerifyError(str(exc)) from exc
    section = data.get("verify")
    if not isinstance(section, dict) or "block" not in section:
        return None
    block = section["block"]
    if (not isinstance(block, list)
            or not all(isinstance(item, str) and item for item in block)):
        raise VerifyError(
            "ctxpack.toml [verify] block must be a list of strings")
    return list(block)


def _session_files(ledger: Path) -> list[tuple[str, Path]]:
    """``(stem, path)`` of each session's committed text, by ``.ctx`` name.

    A constraint the journal has committed binds even while its text still
    waits in the pending file, so an older ``.ctx`` put back beside it does
    not switch the constraint off.
    """
    paths = committed_paths(os.fspath(ledger))
    return [(stem, Path(paths[stem])) for stem in sorted(paths, key=session_ctx_name)
            if os.path.isfile(paths[stem])]


def _load_facts(ledger: Path) -> list[_Fact]:
    """Ledger facts, classified with the same live set the brief uses, so a
    withdrawal applies here exactly when it does there.

    ``events.jsonl`` supersession and retraction rows are folded in as
    well, so a declared override counts whether it was written on the
    section or only in the event journal.
    """
    if not ledger.is_dir():
        return []
    pending: list[tuple[str, str, tuple[str, ...], str, str, str]] = []
    records: list[dict[str, Any]] = []
    # Every marked copy counts, not only a live one: retiring a quote must
    # not make it look marked.
    marked_ids: set[str] = set()
    for session, path in _session_files(ledger):
        try:
            doc = parse(read_ledger_text(os.fspath(path)), level=2,
                        filename=path.name)
        except Exception as exc:
            raise VerifyError(f"cannot parse ledger file {path.name}") from exc
        for section in _sections(doc):
            if _kind_of(section) == "RETRACT":
                records.append({
                    "kind": "RETRACT",
                    "session": session,
                    "turn": _turn_of(section),
                    "retracts": _kv(section, "RETRACTS-FACT-ID").lower(),
                    "retract_reason": _kv(section, "REASON"),
                    **said_at(partial(_kv, section)),
                })
        for row in ledger_facts(doc):
            section = row["section"]
            text_list: list[str] = [str(row["text"])]
            for child in section.children:
                if (isinstance(child, KeyValue) and child.key.upper() != "PATHS"
                        and child.value not in text_list):
                    text_list.append(child.value)
            fact_id = str(row["fact_id"] or "")
            kind = str(row["kind"])
            status = _kv(section, "STATUS").strip().lower()
            turn = row["turn"] if isinstance(row["turn"], int) else 0
            pending.append((fact_id, kind, tuple(text_list), path.name, status,
                            _kv(section, "PATHS")))
            if not is_unmarked(kind, _kv(section, "BASIS"), str(row["text"])):
                marked_ids.add(fact_id.lower())
            records.append({
                "fact_id": fact_id.lower(),
                "kind": kind,
                "text": str(row["text"]),
                "turn": turn,
                "session": session,
                "basis": _kv(section, "BASIS"),
                "supersedes": (_kv(section, "SUPERSEDES-FACT-ID") or "").lower(),
                "supersedes_reason": _kv(section, "SUPERSEDES-REASON"),
                "retracts": (_kv(section, "RETRACTS-FACT-ID") or "").lower(),
                "retract_reason": _kv(section, "REASON") if kind == "RETRACT" else "",
                "ambiguous": _kv(section, "ID-AMBIGUOUS"),
                "scope": _kv(section, "SCOPE"),
                "linked": (_kv(section, "LINKED-FACT-ID") or "").lower(),
                **said_at(partial(_kv, section)),
            })
    _event_records(ledger)  # An events.jsonl that cannot be read is an error.
    live = ledger_live_set(os.fspath(ledger), records)
    superseded_ids = live.superseded
    retracted_ids = {fact_id for fact_id, _reason in live.retracted}
    stale_ids = {item.fact_id for item in live.stale}
    text_by_id: dict[str, str] = {}
    for fact_id, _kind, text_values, _source, _status, _paths in pending:
        if fact_id:
            text_by_id[fact_id.lower()] = "\n".join(text_values)
    successor_by_old: dict[str, str] = {}
    for repl in live.replacements:
        parts = [successor_by_old.get(repl.old_id, ""), repl.new_text,
                 text_by_id.get(repl.new_id, "")]
        successor_by_old[repl.old_id] = "\n".join(part for part in parts if part)
    facts: list[_Fact] = []
    for fact_id, kind, text_values, source, status, path_globs in pending:
        fid = fact_id.lower()
        is_superseded = (
            status == "superseded" or (bool(fid) and fid in superseded_ids))
        dropped = is_superseded or (
            bool(fid) and fid in (retracted_ids | stale_ids))
        facts.append(_Fact(
            fact_id=fact_id,
            kind=kind,
            texts=text_values,
            source=source,
            superseded=is_superseded,
            retracted=bool(fid) and fid in retracted_ids and not is_superseded,
            live=not dropped,
            successor_text=successor_by_old.get(fid, ""),
            paths=path_globs,
            unmarked=(bool(fid) and kind in ("CONSTRAINT", "DECISION")
                      and fid not in marked_ids),
            withdrawn=fid in retracted_ids,
        ))
    facts.sort(key=lambda fact: (fact.source, fact.fact_id, fact.kind, fact.texts))
    return facts


def _ledger_events(ledger: Path) -> list[dict[str, Any]]:
    """Event rows of committed checkpoints. An unreadable file is an error.

    So is one bad byte, or a value the JSON reader gives up on. The brief
    skips such a line; a check must not pass without it.
    """
    path = ledger / "events.jsonl"
    if not path.is_file():
        return []
    try:
        path.read_bytes().decode("utf-8")
        notes: list[dict] = []
        rows = committed_events(os.fspath(ledger), diagnostics=notes)
    except OSError as exc:
        raise VerifyError("cannot read ledger events") from exc
    if any(map(is_unreadable, notes)):
        raise VerifyError("cannot read ledger events")
    return rows


def _event_records(ledger: Path) -> list[dict[str, Any]]:
    return event_records(_ledger_events(ledger))


def _detail_map(value: Any) -> dict[str, Any]:
    """A JSON object, or an empty map when the field is absent or not an object."""
    if isinstance(value, dict):
        return {str(key): item for key, item in value.items()}
    return {}


def _collect_markers(
    commits: Sequence[tuple[str, str]],
    pr_body: str | None,
    pr_label: str,
) -> list[_Marked]:
    marked: list[_Marked] = []
    for sha, message in commits:
        for kind, line, payload, alone in _marker_lines(message):
            marked.append(_Marked(kind, line, payload, sha, alone))
    if pr_body is not None:
        for kind, line, payload, alone in _marker_lines(pr_body):
            marked.append(_Marked(kind, line, payload, pr_label, alone))
    return marked


def _supersedes_payload(line: str) -> str | None:
    """What follows ``Supersedes:`` in a line that the ledger reads as one."""
    match = WITHDRAWAL_RE.match(line)
    if match and match[1].lower() == "supersedes":
        return line[match.end():]
    return None


def _marker_lines(text: str) -> list[tuple[str, str, str, bool]]:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    found: list[tuple[str, str, str, bool]] = []
    fenced = False
    fences = _FenceTracker()    # as the ledger reads them, for Supersedes: only
    lines = text.split("\n")
    for raw, after in zip(lines, [*lines[1:], ""]):
        quoted = fences.quoted(raw)
        stripped = raw.strip()
        if stripped.startswith("```"):
            fenced = not fenced
            continue
        if fenced:
            continue
        prose = INLINE_CODE_RE.sub(" ", stripped)
        match = _MARKER_LINE.match(prose)
        override = None if quoted else _supersedes_payload(stripped)
        if override is not None:
            kind, payload = "supersedes", override
        elif match and match.group(1).lower() != "supersedes":
            kind, payload = match.group(1).lower(), match.group(2)
        elif leads_with_marker(prose):
            # "1. Decision: X" is not read here. The override under it is not
            # one for the decision above it.
            found.append(("", " ".join(stripped.split()), "", False))
            continue
        else:
            continue
        payload = " ".join(payload.split())
        if len(payload) < 8:
            continue
        alone = (not after.strip() or _MARKER_LINE.match(after.strip()) is not None
                 or _supersedes_payload(after.strip()) is not None)
        found.append((kind, " ".join(stripped.split()), payload, alone))
    return found


def _unrecorded(
    marked: Sequence[_Marked],
    facts: Sequence[_Fact],
    ledger: Path,
    head_facts: Callable[[], list[_Fact]],
    base_state: str,
) -> list[Finding]:
    known = _supersede_ids(ledger)
    banked: list[_Fact] | None = None
    corpus = "\n".join(text for fact in facts for text in fact.texts)
    norm_corpus = " ".join(corpus.split())
    rows: list[Finding] = []
    for mark in marked:
        if not mark.kind:
            continue
        payload = " ".join(mark.payload.split())
        # The payload has lost its inline code, so also compare the whole line.
        if payload in norm_corpus or _banked(mark, facts):
            continue
        if mark.kind == "supersedes" and _supersede_recorded(payload, known):
            continue
        if banked is None:
            banked = head_facts()
        where = (f"is recorded in this pull request's ledger, {base_state}"
                 if _banked(mark, banked) else "is not recorded in the ledger")
        rows.append(_finding(
            "UNRECORDED_MARKER", mark.location,
            f"{_MARKER_LABEL[mark.kind]} marker {where}", mark.line, None))
    return rows


def _head_facts(git: GitRepo, head: str, selected: str | None) -> list[_Fact]:
    """Facts of the ledger committed at ``head``, or none when it cannot be used."""
    if selected is None:
        return []
    with tempfile.TemporaryDirectory(prefix="ctxpack-head-") as temp:
        try:
            if materialize_ledger(git, head, Path(temp), selected) == "ok":
                return _load_facts(Path(temp))
        except (VerifyError, UnicodeError, OSError):
            pass  # LEDGER_TAMPERED names the damage; the marker stays unrecorded.
    return []


def _banked(mark: _Marked, facts: Sequence[_Fact]) -> bool:
    """True when ``facts`` hold the marker: the same statement in a fact of its
    kind that is current, or every replacement that a ``Supersedes:`` line names.

    Stricter than the search in the base ledger, because the row then says
    that the statement is recorded: a part of a longer sentence is not enough.
    """
    if mark.kind == "supersedes":
        replaced = {fact.fact_id.lower() for fact in facts if fact.superseded}
        targets = {token for token, _reason in _split_supersedes(mark.payload)}
        return bool(targets) and targets <= replaced
    kind = {"constraint": "CONSTRAINT", "decision": "DECISION"}.get(
        mark.kind, "FAILED-APPROACH")
    return any(
        fact.kind == kind and fact.live and not fact.unmarked
        and any(_MARKER_LINE.match(text) and _statement(text) == _statement(mark.line)
                for text in fact.texts)
        for fact in facts)


def _supersede_ids(ledger: Path) -> set[str]:
    ids: set[str] = set()
    for row in _ledger_events(ledger):
        if row.get("event") != "fact_superseded":
            continue
        detail = _detail_map(row.get("detail"))
        for token in (str(row.get("fact_id") or ""), str(detail.get("by") or "")):
            if _ID_TOKEN.fullmatch(token):
                ids.add(token.lower())
    for _stem, path in _session_files(ledger):
        try:
            body = read_ledger_text(os.fspath(path))
        except OSError as exc:
            raise VerifyError(f"cannot read ledger file {path.name}") from exc
        for match in _SUPERSEDES_FIELD.finditer(body):
            ids.add(match.group(1).lower())
    return ids


def _supersede_recorded(payload: str, known: set[str]) -> bool:
    return any(token.lower() in known for token in _ID_TOKEN.findall(payload))


def _stale(
    facts: Sequence[_Fact],
    git: GitRepo,
    base: str,
    head: str,
    trees: Mapping[str, set[str]],
) -> list[Finding]:
    rows: list[Finding] = []
    removals = {
        fact: _decided_removals(fact, trees[head]) for fact in facts
        if fact.live and fact.kind == "DECISION"}
    # Only a marker line orders anything. An unmarked decision to delete a path
    # still excuses its own row, which names no more than what it says is gone.
    decided = frozenset(name for fact, names in removals.items()
                        if not fact.unmarked for name in names)
    for fact in facts:
        if not fact.live:
            continue
        # A decision, constraint or rejection is judged on its own words. Other
        # kinds only record a mention, so a decision to remove the path settles it.
        expected = (removals.get(fact, frozenset())
                    if fact.kind in _COMMITMENTS else decided)
        for ident in _identifiers("\n".join(fact.texts)):
            if ident not in expected and _identifier_stale(ident, git, base, head, trees):
                rows.append(_finding(
                    "STALE_IDENTIFIER", fact.source,
                    "live fact names an identifier missing at head",
                    ident, fact.fact_id or None))
    return rows


_COMMITMENTS = frozenset({"DECISION", "CONSTRAINT", "FAILED-APPROACH"})
_NAMED = re.compile(f"{_BACKTICK.pattern}|{_BARE_PATH.pattern}")


def _decided_removals(fact: _Fact, tree: set[str]) -> frozenset[str]:
    """Paths this decision orders removed, spelled as :func:`_identifiers`.

    Every name the decision keeps must be a file or directory in ``tree``.
    A name that is neither, such as ``New.java``, ``Makefile`` or a library,
    cannot be told from a lost file, so the check still fires. A symbol is
    never returned, so the check on symbols stays as it was.
    """
    def present(name: str) -> bool:
        name = name.strip().replace("\\", "/")
        folder = name.rstrip("/") + "/"
        return _path_exists(name, tree) or any(path.startswith(folder) for path in tree)

    names = (name.strip().replace("\\", "/")
             for name in decided_removals(fact.texts[0], _NAMED, present))
    return frozenset(name for name in names if _is_path(name))


def _identifiers(text: str) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()

    def add(token: str) -> None:
        token = token.strip().strip("`").replace("\\", "/")
        if token in seen or not _concrete(token):
            return
        seen.add(token)
        found.append(token)

    for match in _BACKTICK.finditer(text):
        add(match.group(1))
    blanked = _BACKTICK.sub(" ", text)
    for match in _BARE_PATH.finditer(blanked):
        add(match.group(1))
    found.sort()
    return found


def _concrete(token: str) -> bool:
    if len(token) < 4 or len(token) > 200 or any(ch.isspace() for ch in token):
        return False
    if "://" in token:
        return False
    return _is_path(token) or _SYMBOL.fullmatch(token) is not None


def _is_path(token: str) -> bool:
    if "://" in token or any(ch.isspace() for ch in token):
        return False
    if "/" in token:
        return True
    return token.endswith(_TEXT_EXTS)


def _path_exists(token: str, tree: set[str]) -> bool:
    if token in tree:
        return True
    if "/" not in token:
        suffix = "/" + token
        return any(path.endswith(suffix) for path in tree)
    return False


def _identifier_stale(
    ident: str,
    git: GitRepo,
    base: str,
    head: str,
    trees: Mapping[str, set[str]],
) -> bool:
    """True when ``ident`` exists at ``base`` and is gone at ``head``.

    ``base`` is the merge base when the range has one, so a path added
    only on the named base after the branch point is not stale.
    """
    if _is_path(ident):
        return (_path_exists(ident, trees[base])
                and not _path_exists(ident, trees[head]))
    if _SYMBOL.fullmatch(ident) is None:
        return False
    return git.contains(base, ident) and not git.contains(head, ident)


def _superseded_in_code(
    facts: Sequence[_Fact],
    changed: Sequence[str],
    blobs: _BlobCache,
    head: str,
    ledger_dirs: Sequence[str] = (),
) -> list[Finding]:
    texts: list[tuple[str, str]] = []
    for path in changed:
        # The ledger keeps the old choice on record. It is not code.
        if any(path.startswith(directory + "/")
               and (path.endswith((".ctx", ".md", ".json", ".jsonl"))
                    or is_leftover_name(path[len(directory) + 1:]))
               for directory in ledger_dirs):
            continue
        body = blobs.text(head, path)
        if body is not None:
            texts.append((path, body))
    rows: list[Finding] = []
    for fact in facts:
        if not fact.superseded:
            continue
        for ident in _identifiers("\n".join(fact.texts)):
            if _ident_in(ident, fact.successor_text):
                continue
            for path, body in texts:
                if _ident_in(ident, body):
                    rows.append(_finding(
                        "SUPERSEDED_STILL_IN_CODE", path,
                        "superseded fact identifier still appears in a changed file",
                        ident, fact.fact_id or None))
    return rows


def _ident_in(ident: str, text: str) -> bool:
    """True when ``ident`` appears as its own token, not inside a longer name."""
    if not ident or not text:
        return False
    return re.search(
        rf"(?<![A-Za-z0-9_]){re.escape(ident)}(?![A-Za-z0-9_])",
        text,
    ) is not None


def _conflicts(
    marked: Sequence[_Marked],
    facts: Sequence[_Fact],
    ledger: Path,
    changed: Sequence[str],
    repo: Path,
) -> list[Finding]:
    decisions = _decision_rows(marked, facts, changed, repo, ledger)
    if not decisions:
        return []
    entities = []
    locations: dict[str, str] = {}
    for index, (text, location, fact_id, overrides) in enumerate(decisions):
        entities.append(_Entity(
            name=f"DECISION-{index:04d}",
            fields=[
                _Field("DECISION", text),
                _Field("BASIS", "marker_stated"),
                _Field("FACT-ID", fact_id),
                *(_Field(f"SUPERSEDES-{key}{'-' + str(at) if at > 1 else ''}", value)
                  for at, override in enumerate(overrides, 1)
                  for key, value in zip(("FACT-ID", "REASON"), override)),
            ],
            # Text order says nothing about time, so no turn: one decision
            # here must never clear another as "later".
            sources=[],
        ))
        locations[fact_id] = location
    # The lint itself clears a constraint that a later fact provably retired.
    rows = lint_decisions(entities, os.fspath(ledger), "verify01",
                          ignore=_repeats(marked), marked_only=True)
    findings: list[Finding] = []
    for row in rows:
        if row.get("resolved"):
            continue
        against_raw = str(row.get("against_fact_id") or "")
        decision_id = str(row.get("decision_fact_id") or "")
        against_id = against_raw if against_raw else None
        findings.append(_finding(
            "CONSTRAINT_CONFLICT",
            locations.get(decision_id, "ledger"),
            "decision conflicts with a live constraint",
            str(row.get("phrase") or ""),
            against_id))
    return findings


_STATEMENT_MARKER = re.compile(
    r"^(?:[-*\u2022>]\s*)*_{0,2}(?:decision|constraint)[*_]*\s*:[\s*_]*")


# Bold or italics that open right before the marker word. Stars and underscores
# in inline code or inside a name (``foo_bar``) do not close them.
_EMPHASIS = re.compile(
    r"(?i)(?P<mark>\*{1,3}|_{1,3})(?:decision|constraint)(?P<rest>[^:]*)")


def _without_emphasis(line: str) -> str:
    """The line without the bold or italics its marker word opens, wherever
    they close: ``**Decision:** X``, ``**Decision: X**`` and ``**Decision**: X``
    are all ``Decision: X``. A mark that never closes is left as it is."""
    head, colon, body = line.partition(":")
    opened = _EMPHASIS.search(head)
    if not colon or opened is None:
        return line
    mark = opened["mark"]
    before = head[:opened.start()] + head[opened.end("mark"):opened.start("rest")]
    if mark in opened["rest"]:
        return before + opened["rest"].replace(mark, "", 1) + colon + body
    closed = re.match(
        rf"((?:`[^`]*`|[^`])*?)(?<!\s){re.escape(mark)}(?!\w)", colon + body)
    if closed is None:
        return line
    return before + opened["rest"] + closed[1] + body[closed.end() - 1:]


def _restates(decision: str, constraint: str) -> bool:
    """True when the decision is the constraint again, word for word.

    Case, spacing, backticks, the marker and its bold or italics, a final full
    stop and a final ", ever" are ignored. Any other shorter form may drop a
    limit or part of an exception ("unless the tests pass on main"), so it is
    not a repeat.
    """
    ours, theirs = (
        _STATEMENT_MARKER.sub("", " ".join(
            _without_emphasis(text).replace("`", "").replace("\u2019", "'")
            .casefold().split()))
        .rstrip(" .").removesuffix(", ever") for text in (decision, constraint))
    return ours == theirs


def _repeats(marked: Sequence[_Marked]) -> Callable[[str, str], bool]:
    """Whether a decision line in the commits or the PR body only repeats a constraint.

    The line must stand alone each time it is stated: "except on Friday" may
    follow on the next line, where the lint does not see it.
    """
    stated: dict[str, list[_Marked]] = {}
    for mark in marked:
        if mark.kind == "decision":
            stated.setdefault(_statement(_decision_line(mark)), []).append(mark)

    def repeats(decision: str, constraint: str) -> bool:
        marks = stated.get(_statement(decision), [])
        return bool(marks) and all(
            mark.alone and _restates(mark.line, constraint) for mark in marks)
    return repeats


_DECISION_START = re.compile(r"(?i)(?:\*{1,3}|_{1,3})?decision")


def _decision_line(mark: _Marked) -> str:
    """The line from the marker on, its bold and inline code kept as the ledger
    keeps them."""
    start = _DECISION_START.search(mark.line)
    return mark.line[start.start():] if start else "Decision: " + mark.payload


def _payload(line: str) -> str:
    return " ".join((line.split(":", 1)[1] if ":" in line else line).split())


def _statement(line: str) -> str:
    """The payload without the marker's bold, so ``**Decision:** X`` or
    ``**Decision: X**`` in the ledger and ``Decision: X`` in a commit are one
    statement."""
    return _payload(_without_emphasis(line))


def _decision_rows(
    marked: Sequence[_Marked],
    facts: Sequence[_Fact],
    changed: Sequence[str],
    repo: Path,
    ledger: Path,
) -> list[tuple[str, str, str, list[tuple[str, str]]]]:
    """(marker line, location, fact id, and id and reason of each override)."""
    grouped: dict[str, list[_Marked]] = {}
    order: list[str] = []
    for mark in marked:
        if mark.location not in grouped:
            grouped[mark.location] = []
            order.append(mark.location)
        grouped[mark.location].append(mark)
    raw: list[tuple[str, str, list[tuple[str, str]]]] = []
    for location in order:
        lines = grouped[location]
        for index, mark in enumerate(lines):
            if mark.kind != "decision":
                continue
            raw.append((_decision_line(mark), location, [
                override for after in takewhile(
                    lambda after: after.kind == "supersedes", lines[index + 1:])
                for override in _split_supersedes(after.payload)]))
    declared: dict[str, list[tuple[str, str]]] = {}
    for line, _location, overrides in raw:
        declared.setdefault(_statement(line), overrides)
    for fact in facts:
        if fact.kind != "DECISION" or fact.superseded or fact.unmarked:
            continue
        if not _ledger_file_changed(fact.source, ledger, repo, changed):
            continue
        text = next((item for item in fact.texts
                     if decision_marker(item) == "decision"), "")
        if not text:
            continue
        # A retraction leaves a plain "Decision:" row open, as it always has.
        # The bold and scoped forms are read since they count as marked, and
        # withdrawing one must clear it.
        if fact.withdrawn and not text.lower().lstrip().startswith("decision:"):
            continue
        # An override declared beside the same decision in a commit or the PR
        # body covers the ledger's copy, also when only one of them is bold.
        raw.append((" ".join(text.split()), fact.source,
                    declared.get(_statement(text), [])))
    dedup: dict[str, tuple[str, str, list[tuple[str, str]]]] = {}
    for line, location, overrides in raw:
        dedup.setdefault(_payload(line), (line, location, overrides))
    rows: list[tuple[str, str, str, list[tuple[str, str]]]] = []
    for key in sorted(dedup):
        line, location, overrides = dedup[key]
        fact_id = _decision_fact_id(key, facts)
        rows.append((line, location, fact_id, overrides))
    return rows


def _split_supersedes(payload: str) -> list[tuple[str, str]]:
    """Id and reason of each target. Marks or a code span alone are no reason."""
    ids, reason, _missed = withdrawal_targets(payload)
    if not INLINE_CODE_RE.sub("", reason).strip(" *_—–-:,."):
        return []
    return [(token, reason.strip()) for token in ids]


def _decision_fact_id(payload: str, facts: Sequence[_Fact]) -> str:
    needle = " ".join(payload.split())
    for fact in facts:
        if fact.fact_id and any(needle in " ".join(text.split()) for text in fact.texts):
            return fact.fact_id.lower()
    return hashlib.sha256(needle.encode("utf-8")).hexdigest()[:16]


def _ledger_file_changed(
    source: str,
    ledger: Path,
    repo: Path,
    changed: Sequence[str],
) -> bool:
    try:
        rel = (ledger / source).resolve().relative_to(repo.resolve()).as_posix()
    except (OSError, ValueError):
        return False
    return rel in set(changed)


def _attestation_tokens(pr_body: str, contract: TaskContract | None) -> list[str]:
    """Stated SHA tokens in the body, in first-seen order."""
    compiled: list[re.Pattern[str]] = list(_DEFAULT_SHA)
    if contract is not None:
        for raw_pattern in contract.attestation_sha_patterns:
            compiled.append(re.compile(raw_pattern))
    found: list[str] = []
    seen: set[str] = set()
    for compiled_pattern in compiled:
        for match in compiled_pattern.finditer(pr_body):
            token = match.group(1).strip().lower()
            if token not in seen:
                seen.add(token)
                found.append(token)
    return found


def _has_test_claim(pr_body: str) -> bool:
    """True when the body has a green-test claim or a not-run admission."""
    visible = _unfenced(pr_body)
    return _GREEN_CLAIM.search(visible) is not None or _NOT_RUN.search(visible) is not None


def _attestation(
    pr_body: str,
    head: str,
    contract: TaskContract | None,
    label: str,
    git: GitRepo,
    integration_base: str,
) -> list[Finding]:
    """Compare stated SHAs to the change under review, not only to ``head``.

    A stated SHA is the commit the author verified. On a real pull
    request that commit is often not the range head: squash produces a
    new commit with the same tree, rebase and force-push replay the
    same patch under new ids, and GitHub's synthetic merge commit
    differs from the branch tip. Those still name the reviewed change.
    Comparing the hex only to ``head`` reports ``ATTESTATION_SHA_MISMATCH``
    for each of them.

    A token matches when it is a prefix of ``head``, when it resolves to
    a commit with the same tree, or when the patch it introduces against
    the named base normalizes to the same patch as ``head``. A later
    commit that changes the patch does not match. A token that does not
    resolve, and is not a prefix of ``head``, does not match. Missing
    text when the contract requires a SHA does not match.
    """
    found = _attestation_tokens(pr_body, contract)
    rows: list[Finding] = []
    if contract is not None and contract.require_attestation_sha and not found:
        rows.append(_finding(
            "ATTESTATION_SHA_MISMATCH", label,
            "attestation SHA does not match head",
            "missing", None))
    for token in found:
        if not _attested_sha_matches(git, token, head, integration_base):
            stale = _earlier_on_branch(git, token, head, integration_base)
            rows.append(_finding(
                "ATTESTATION_SHA_MISMATCH", label,
                _STALE_ATTESTATION if stale else "attestation SHA does not match head",
                token, None))
    return rows


_STALE_ATTESTATION = (
    "attestation SHA names an earlier commit on this branch; stale, recheck")


def _earlier_on_branch(
    git: GitRepo,
    token: str,
    head: str,
    integration_base: str,
) -> bool:
    """True when ``token`` resolves to a commit inside ``integration_base..head``.

    That is a body written before later commits changed the patch. Only
    the message changes: the code, severity, evidence and block stay as
    they were. The base itself, a commit on another branch, a commit the
    base already holds, and a token that does not resolve are not stale.
    """
    if not re.fullmatch(r"[0-9a-f]{7,40}", token):
        return False
    attested = git.try_rev_parse(token)
    if attested is None or attested == head:
        return False
    if git.merge_base(attested, head) != attested:
        return False
    return git.merge_base(attested, integration_base) != attested


def _attested_sha_matches(
    git: GitRepo,
    token: str,
    head: str,
    integration_base: str,
) -> bool:
    """True when ``token`` names the same reviewed change as ``head``."""
    if not re.fullmatch(r"[0-9a-f]{7,40}", token):
        return False
    if head.startswith(token):
        return True
    attested = git.try_rev_parse(token)
    if attested is None:
        return False
    if attested == head or git.tree_oid(attested) == git.tree_oid(head):
        return True
    return _same_introduced_patch(git, attested, head, integration_base)


def _same_introduced_patch(
    git: GitRepo,
    attested: str,
    head: str,
    integration_base: str,
) -> bool:
    """True when both commits introduce one normalized patch vs the base.

    Each side is the diff from ``merge-base(integration_base, commit)``
    to that commit. A squash, a clean rebase, and a merge commit of the
    branch tip share that patch. A later edit does not. Unrelated
    histories fail closed.
    """
    left = git.merge_base(integration_base, attested)
    right = git.merge_base(integration_base, head)
    if left is None or right is None:
        return False
    return _patch_fingerprint(git, left, attested) == _patch_fingerprint(
        git, right, head)


_INDEX_LINE = re.compile(r"^index [0-9a-f]+\.\.[0-9a-f]+")
_BINARY_LINE = re.compile(
    r"^Binary files (?:a/(.+)|/dev/null) and (?:b/(.+)|/dev/null) differ$")


def _patch_fingerprint(git: GitRepo, src: str, dst: str) -> str:
    """Identity of a tree diff, stable across rebase line-number shifts.

    Index lines carry blob ids that change when the base moves, and hunk
    headers carry line numbers. Both are dropped. Added, removed, and
    context lines stay, so a real edit changes the identity. Binary
    files contribute destination blob ids because the text diff does not
    name their bytes.
    """
    text = (
        git.diff_bytes(src, dst)
        .decode("utf-8", "replace")
        .replace("\r\n", "\n")
        .replace("\r", "\n"))
    lines: list[str] = []
    binary_rows: list[str] = []
    for line in text.split("\n"):
        if _INDEX_LINE.match(line):
            continue
        if line.startswith("@@"):
            lines.append("@@")
            continue
        binary = _BINARY_LINE.match(line)
        if binary:
            old_path, new_path = binary.group(1), binary.group(2)
            path = new_path or old_path or ""
            old_oid = git.blob_oid(src, old_path) if old_path else None
            new_oid = git.blob_oid(dst, new_path) if new_path else None
            binary_rows.append(
                f"binary {path} {old_oid or 'absent'} {new_oid or 'absent'}")
        lines.append(line)
    binary_rows.sort()
    payload = "\n".join(lines)
    if binary_rows:
        payload += "\n" + "\n".join(binary_rows)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _claims(
    pr_body: str,
    contract: TaskContract | None,
    label: str,
) -> list[Finding]:
    visible = _unfenced(pr_body)
    needs = contract is not None and contract.require_test_evidence
    not_run = _NOT_RUN.search(visible)
    match = _GREEN_CLAIM.search(visible)
    has_evidence = any(pattern.search(visible) for pattern in _EVIDENCE)
    # A green claim contradicted by a not-run admission stays unverified.
    # A standalone admission counts only when the contract requires
    # evidence and the body has none: a later "N passed" count is that
    # evidence (a historical "could not run" note followed by a pass count).
    if not_run is not None and match is not None:
        claim = " ".join(match.group(0).split())
        return [_finding(
            "UNVERIFIED_CLAIM", label,
            "claim states tests were not run",
            claim, None)]
    if not_run is not None and needs and not has_evidence:
        claim = " ".join(not_run.group(0).split())
        return [_finding(
            "UNVERIFIED_CLAIM", label,
            "claim states tests were not run",
            claim, None)]
    if match is None:
        return []
    claim = " ".join(match.group(0).split())
    if needs and not has_evidence:
        return [_finding(
            "UNVERIFIED_CLAIM", label,
            "claim lacks required test evidence",
            claim, None)]
    return []


def cited_test_names(pr_body: str) -> list[str]:
    """Test names the body presents as present: sorted, unique, capped.

    Inline code spans outside fenced blocks whose whole text is a test name
    (``test_x``, ``Class.test_x``, ``Class::test_x``, ``test_x()``), and
    pytest node ids (``::test_x``) anywhere, fenced output included.
    A name whose line says it was removed, deleted, dropped, renamed,
    retired or replaced is skipped.
    """
    text = pr_body.replace("\r\n", "\n").replace("\r", "\n")
    names: set[str] = set()
    for line in _unfenced(text).split("\n"):
        if _REMOVED_TEST.search(line):
            continue
        for span in INLINE_CODE_RE.findall(line):
            whole = _CITED_TEST.match(span.strip("`").strip())
            if whole:
                names.add(whole.group(1))
    for line in text.split("\n"):
        if _REMOVED_TEST.search(line):
            continue
        names.update(_NODE_TEST.findall(line))
    return sorted(names)[:_CITED_TEST_CAP]


def _cited_tests(pr_body: str, label: str, head: str, git: GitRepo) -> list[Finding]:
    """A cited name is present when the head has it in a file's text or as
    a file stem (``tests/test_x.py`` for a cited module ``test_x``)."""
    names = cited_test_names(pr_body)
    if not names:
        return []
    stems = {posixpath.splitext(posixpath.basename(path))[0] for path in git.tree(head)}
    return [
        _finding("CITED_TEST_MISSING", label,
                 "PR body names a test that the head commit does not contain",
                 name, None)
        for name in names
        if name not in stems and not git.contains(head, name)
    ]


def _contract_rules(
    contract: TaskContract,
    changed: Sequence[str],
    blobs: _BlobCache,
    base: str,
    head: str,
    ledger_sidecar: str | None = None,
) -> list[Finding]:
    rows: list[Finding] = []
    for path in changed:
        for pattern in contract.forbidden_paths:
            if _glob_match(path, pattern):
                rows.append(_finding(
                    "CONTRACT_RULE_VIOLATION", path,
                    "changed file matches a forbidden path",
                    f"forbidden_paths:{pattern}", None))
        # The selected ledger's lock sidecar sits beside the ledger
        # directory, so ``git add -A`` stages it with an honest checkpoint.
        # It holds no work; scope rules skip that one exact path, and
        # forbidden_paths still apply. Any other *.ctxpack.lock is ordinary.
        if contract.allowed_paths and path != ledger_sidecar and not any(
                _glob_match(path, pattern) for pattern in contract.allowed_paths):
            rows.append(_finding(
                "CONTRACT_RULE_VIOLATION", path,
                "changed file is outside allowed paths",
                "allowed_paths", None))
    for rule in contract.flag_off_invariants:
        rows.extend(_flag_rule(rule, changed, blobs, base, head))
    for pattern, terms in contract.forbidden_vocabulary:
        for path in changed:
            if not _glob_match(path, pattern):
                continue
            body = blobs.text(head, path)
            if body is None:
                continue
            for term in terms:
                if term in body:
                    rows.append(_finding(
                        "CONTRACT_RULE_VIOLATION", path,
                        "changed file contains forbidden vocabulary",
                        f"forbidden_vocabulary:{term}", None))
    for pattern, terms in contract.required_vocabulary:
        for path in changed:
            if not _glob_match(path, pattern):
                continue
            body = blobs.text(head, path)
            if body is None:
                continue
            for term in terms:
                if term not in body:
                    rows.append(_finding(
                        "CONTRACT_RULE_VIOLATION", path,
                        "changed file misses required vocabulary",
                        f"required_vocabulary:{term}", None))
    return rows


def _flag_rule(
    rule: FlagOffInvariant,
    changed: Sequence[str],
    blobs: _BlobCache,
    base: str,
    head: str,
) -> list[Finding]:
    rows: list[Finding] = []
    for path in changed:
        if any(_glob_match(path, pattern) for pattern in rule.config_globs):
            before = _flag_value(blobs.text(base, path), rule.flag)
            after = _flag_value(blobs.text(head, path), rule.flag)
            if (after is not None and after.lower() in _ON
                    and (before is None or before.lower() not in _ON)):
                rows.append(_finding(
                    "CONTRACT_RULE_VIOLATION", path,
                    "changed file flips a default-off flag on",
                    f"flag_off:{rule.flag}", None))
        if any(_glob_match(path, pattern) for pattern in rule.guarded_globs):
            body = blobs.text(head, path)
            if body is not None and re.search(
                    rf"\b{re.escape(rule.flag)}\b", body) is None:
                rows.append(_finding(
                    "CONTRACT_RULE_VIOLATION", path,
                    "changed file bypasses a flag guard",
                    f"flag_guard:{rule.flag}", None))
    return rows


def _flag_value(text: str | None, flag: str) -> str | None:
    if not text:
        return None
    pattern = re.compile(
        rf"(?m)^[ \t]*[\"']?{re.escape(flag)}[\"']?[ \t]*[:=][ \t]*"
        rf"[\"']?([A-Za-z0-9_.-]+)[\"']?")
    found = pattern.findall(text)
    return found[-1] if found else None


def _version_pins(
    contract: TaskContract,
    changed: Sequence[str],
    blobs: _BlobCache,
    head: str,
) -> list[Finding]:
    rows: list[Finding] = []
    for key, pin in contract.pinned_versions:
        if _pin_key_is_path(key):
            for path in changed:
                if not _glob_match(path, key) and path != key:
                    continue
                body = blobs.text(head, path)
                if body is None:
                    continue
                reasons = _pin_reasons(body, pin, _pin_label(key, pin))
                if reasons:
                    rows.append(_finding(
                        "VERSION_PIN_DRIFT", path,
                        "pinned version does not match a changed file",
                        f"pin={pin}; {','.join(reasons)}", None))
        else:
            for path in changed:
                body = blobs.text(head, path)
                if body is None:
                    continue
                values = _field_values(body, key)
                if any(value != pin for value in values):
                    rows.append(_finding(
                        "VERSION_PIN_DRIFT", path,
                        "pinned version does not match a changed file",
                        f"pin={pin}; field-mismatch", None))
    return rows


def _pin_key_is_path(key: str) -> bool:
    return any(ch in key for ch in "*?[") or "/" in key or "." in key


def _pin_label(key: str, pin: str) -> str:
    """Name a line must mention before a pin rule looks at it.

    A field key is that name. A path or glob pin uses the package prefix
    of ``jev-1.13.0`` (``jev``). A bare semver has no extra label, so
    every line in the pinned file is in scope.
    """
    if not _pin_key_is_path(key):
        return key
    match = re.match(r"^([A-Za-z][\w]*?)-\d+\.\d+\.\d+$", pin)
    return match.group(1) if match else ""


def _pin_reasons(text: str, pin: str, label: str) -> list[str]:
    reasons: list[str] = []
    if pin not in text:
        reasons.append("missing-exact")
    scoped = _lines_mentioning(text, label) if label else text
    if _FLOATING.search(scoped):
        reasons.append("floating-alias")
    if _family_mismatch(scoped, pin):
        reasons.append("mismatched-token")
    reasons.sort()
    return reasons


def _lines_mentioning(text: str, label: str) -> str:
    return "\n".join(line for line in text.splitlines() if label in line)


def _family_mismatch(text: str, pin: str) -> bool:
    match = re.search(r"(\d+)\.(\d+)\.(\d+)$", pin)
    if not match:
        return False
    major, minor, patch = match.group(1), match.group(2), match.group(3)
    exact = f"{major}.{minor}.{patch}"
    pattern = re.compile(
        rf"(?<![\w.]){re.escape(major)}\.{re.escape(minor)}(?:\.\d+)?(?![\w.])")
    return any(token != exact for token in pattern.findall(text))


def _field_values(text: str, field: str) -> list[str]:
    pattern = re.compile(
        rf"(?m)(?:^|[^A-Za-z0-9_])[\"']?{re.escape(field)}[\"']?\s*[:=]\s*"
        rf"(?:[\"']([^\"'\n]+)[\"']|([A-Za-z0-9._*^~+-]+))")
    values: list[str] = []
    for quoted, bare in pattern.findall(text):
        values.append(quoted or bare)
    return values


def _effective_blocking(
    blocking: tuple[str, ...],
    findings: Sequence[Finding],
    pr_body: str | None,
    head: str,
    *,
    milestone: bool = False,
    implicit: frozenset[str] = frozenset(),
    ratified: bool = False,
) -> tuple[str, ...]:
    """Blocking codes, with one-way paths always blocking unless waived.

    A waiver is an unfenced same-line ``one-way-ack:`` with a real
    reason plus a same-line ``verified-sha:`` that is a 7+ hex prefix
    of ``head``. Placeholder reasons do not waive. The finding stays
    in the report, labelled ``acknowledged`` by :func:`_acknowledged_labels`;
    only the block is removed. Advisory mode (an empty
    blocking list, or a list that names other codes) does not waive
    an unacknowledged one-way touch.
    """
    codes = set(blocking)
    declared = any(row.code == "ONE_WAY_PATH_TOUCHED" and row.location not in implicit
                   for row in findings)
    if (implicit and not ratified) or (declared and not _one_way_acknowledged(pr_body, head)):
        codes.add("ONE_WAY_PATH_TOUCHED")
    elif implicit or declared:
        codes.discard("ONE_WAY_PATH_TOUCHED")
    if any(row.code == "CONTRACT_MISSING_AT_BASE" for row in findings):
        codes.add("CONTRACT_MISSING_AT_BASE")
    if any(row.code == "LEDGER_UNAVAILABLE" for row in findings):
        codes.add("LEDGER_UNAVAILABLE")
    if milestone and any(
            row.code == "MILESTONE_UNRECORDED" for row in findings):
        codes.add("MILESTONE_UNRECORDED")
    return tuple(sorted(codes))


def _acknowledged_labels(
    findings: list[Finding],
    pr_body: str | None,
    head: str,
    implicit: frozenset[str],
) -> list[Finding]:
    """Label declared one-way rows ``acknowledged`` when the body waives them.

    The test is :func:`_one_way_acknowledged`, the same one the waiver
    uses, so the label cannot claim more than the waiver grants. Implicit
    governance paths are never waived by ``one-way-ack`` and keep their
    severity. Codes, order and blocking are unchanged.
    """
    if not any(row.code == "ONE_WAY_PATH_TOUCHED" and row.location not in implicit
               for row in findings):
        return findings
    if not _one_way_acknowledged(pr_body, head):
        return findings
    return [
        replace(row, severity="acknowledged")
        if row.code == "ONE_WAY_PATH_TOUCHED" and row.location not in implicit
        else row
        for row in findings]


def _one_way_acknowledged(pr_body: str | None, head: str) -> bool:
    if not pr_body:
        return False
    visible = _unfenced(pr_body)
    reasons = [match.group(1) for match in _ONE_WAY_ACK.finditer(visible)]
    if not any(_ack_reason_ok(reason) for reason in reasons):
        return False
    shas = [match.group(1).lower() for match in _VERIFIED_SHA_LINE.finditer(visible)]
    if not shas:
        return False
    head_sha = head.lower()
    return all(
        re.fullmatch(r"[0-9a-f]{7,40}", token) and head_sha.startswith(token)
        for token in shas)


def _ack_reason_ok(reason: str) -> bool:
    """True when ``reason`` is a same-line acknowledgement, not a stub.

    Rejects angle-bracket placeholders, whitespace, punctuation-only
    text, and the case-insensitive stubs ``todo``, ``tbd``, ``n/a``,
    ``na``, ``none``, ``placeholder``, and ``reason``. Markdown emphasis
    and backticks around the reason are not part of it.
    """
    text = " ".join(reason.split()).strip("*_` ")
    if not text:
        return False
    if "<" in text or ">" in text:
        return False
    if not re.search(r"[A-Za-z0-9]", text):
        return False
    if text.casefold() in _ACK_PLACEHOLDERS:
        return False
    return True


def _one_way_paths(
    contract: TaskContract,
    changed: Sequence[str],
) -> list[Finding]:
    rows: list[Finding] = []
    if not contract.one_way_paths:
        return rows
    for path in changed:
        for pattern in contract.one_way_paths:
            if _glob_match(path, pattern):
                rows.append(_finding(
                    "ONE_WAY_PATH_TOUCHED", path,
                    "changed file matches a one-way path",
                    f"one_way_paths:{pattern}", None))
    return rows


@dataclass(frozen=True)
class _Attestation:
    payload: str
    status: str
    shas: tuple[str, ...]
    sha_invalid: bool
    command_segment: str


def _verifier_evidence(
    pr_body: str,
    head: str,
    contract: TaskContract,
    label: str,
) -> list[Finding]:
    """Require an explicit passing verifier attestation. Fail closed.

    Accepted unfenced forms (label case-insensitive):

    - ``verifier: <command> | pass | <sha>``
    - ``verifier: <command> pass @ <sha>``
    - ``verifier: <command> pass (<sha>)``
    - ``verifier: pass <sha>``
    - ``verifier-cmd: <command>`` plus ``verifier-result: pass <sha>``

    Status must be ``pass``, ``ok``, ``passed``, or ``green``. The line
    must include a SHA of at least 7 hex characters that prefixes
    ``head``. When ``verifier_command`` is set, it must match the
    command segment as a whole shell token (or a contiguous token
    sequence), not as a raw substring. Angle-bracket placeholders are
    ignored, so an unfilled template is not a pass. Labels and values
    stay on the same line.
    """
    visible = _unfenced(pr_body)
    command = contract.verifier_command.strip()
    candidates = _verifier_candidates(visible)
    if not candidates:
        return [_finding(
            "VERIFIER_EVIDENCE_MISSING", label,
            "verifier evidence is missing",
            "missing", None)]
    defects = [
        _attestation_defect(row, command, head) for row in candidates]
    if any(defect is None for defect in defects):
        return []
    return [_verifier_finding(label, defects[0] or "missing", command)]


def _verifier_candidates(visible: str) -> list[_Attestation]:
    rows: list[_Attestation] = []
    for payload in _real_payloads(_labeled_lines(visible, "verifier")):
        rows.append(_payload_attestation(payload))
    commands = _real_payloads(_labeled_lines(visible, "verifier-cmd"))
    results = _real_payloads(_labeled_lines(visible, "verifier-result"))
    paired = _pair_attestation(commands, results)
    if paired is not None:
        rows.append(paired)
    return rows


def _labeled_lines(text: str, label: str) -> list[str]:
    """Values for ``label:`` on the same line. ``[ \t]`` does not cross newlines."""
    pattern = re.compile(
        rf"(?im)^[ \t>*-]*(?:\*{{1,2}}|_{{1,2}})?"
        rf"{re.escape(label)}"
        rf"(?:\*{{1,2}}|_{{1,2}})?[ \t]*:[ \t]*(.*?)[ \t]*$")
    return [value for match in pattern.finditer(text)
            if (value := match.group(1).strip())]


def _real_payloads(lines: Iterable[str]) -> list[str]:
    """Drop unfilled template lines. ``<command>`` is not an attestation."""
    return [line for line in lines if "<" not in line and ">" not in line]


def _canon_status(token: str) -> str:
    return re.sub(r"[-_]+", " ", token.strip().lower())


def _payload_attestation(payload: str) -> _Attestation:
    name, status, sha, sha_invalid = _parse_verifier_payload(payload)
    shas = (sha.lower(),) if sha else ()
    if sha_invalid and not shas:
        shas = ("invalid",)
    # The command is the first pipe field. Forms without a pipe use the
    # text that sits before the status word.
    if "|" in payload:
        segment = payload.split("|", 1)[0].strip()
    else:
        segment = name.strip()
    return _Attestation(payload, status, shas, sha_invalid, segment)


def _parse_verifier_payload(payload: str) -> tuple[str, str, str, bool]:
    """Return ``(name, status, sha, sha_invalid)``."""
    if "|" in payload:
        return _parse_verifier_pipes(payload)
    for pattern in (_VERIFIER_AT, _VERIFIER_PAREN, _VERIFIER_TRAIL):
        match = pattern.fullmatch(payload.strip())
        if match is None:
            continue
        status = _canon_status(match.group("status") or "")
        sha = (match.group("sha") or "").lower()
        name = (match.group("name") or "").strip()
        return name, status, sha, False
    return payload.strip(), "", "", False


def _parse_verifier_pipes(payload: str) -> tuple[str, str, str, bool]:
    parts = [part.strip() for part in payload.split("|")]
    parts = [part for part in parts if part]
    if len(parts) == 3:
        name, status_tok, sha_tok = parts
        status = _canon_status(status_tok) if _STATUS_EXACT.fullmatch(status_tok) else ""
        if _SHA_EXACT.fullmatch(sha_tok):
            return name, status, sha_tok.lower(), False
        return name, status, sha_tok, True
    if len(parts) == 2:
        left, right = parts
        if _STATUS_EXACT.fullmatch(left) and _SHA_EXACT.fullmatch(right):
            return "", _canon_status(left), right.lower(), False
        if _STATUS_EXACT.fullmatch(right) and _SHA_EXACT.fullmatch(left):
            return "", _canon_status(right), left.lower(), False
        if _STATUS_EXACT.fullmatch(right):
            return left, _canon_status(right), "", False
        if _STATUS_EXACT.fullmatch(left):
            return right, _canon_status(left), "", False
    return payload.strip(), "", "", False


def _pair_attestation(
    commands: Sequence[str],
    results: Sequence[str],
) -> _Attestation | None:
    if not commands or not results:
        return None
    statuses: list[str] = []
    shas: list[str] = []
    sha_invalid = False
    for result in results:
        _name, status, sha, bad = _parse_verifier_payload(result)
        if bad:
            sha_invalid = True
        if status:
            statuses.append(status)
        if sha:
            shas.append(sha.lower())
    for command in commands:
        for token in command.split():
            if _SHA_EXACT.fullmatch(token):
                shas.append(token.lower())
    bad_status = next(
        (item for item in statuses if _canon_status(item) not in _PASS_STATUS),
        "")
    status = bad_status or (statuses[0] if statuses else "")
    payload = " ".join([*commands, *results])
    return _Attestation(
        payload, status, tuple(shas), sha_invalid, "\n".join(commands))


def _attestation_defect(
    row: _Attestation,
    command: str,
    head: str,
) -> str | None:
    if row.sha_invalid:
        shown = next((item for item in row.shas if item != "invalid"), "")
        return f"sha:{shown or 'invalid'}"
    canon = _canon_status(row.status) if row.status else ""
    if canon not in _PASS_STATUS:
        return f"status:{canon}" if canon else "no-status"
    if command and not _command_matches(command, row.command_segment):
        return "command"
    if not row.shas:
        return "sha:missing"
    head_sha = head.lower()
    for sha in row.shas:
        token = sha.lower()
        if (not re.fullmatch(r"[0-9a-f]{7,40}", token)
                or not head_sha.startswith(token)):
            return f"sha:{token}"
    return None


def _command_matches(expected: str, segment: str) -> bool:
    """True when ``expected`` is a contiguous shell-token sequence in ``segment``.

    ``verify`` matches ``verify`` and ``verify -q``. It does not match
    ``notverify`` or ``my-verify-fake``. ``pytest -q`` and
    ``scripts/verify.sh`` match those invocations as whole tokens.
    Each line of ``segment`` is tried on its own.
    """
    expected_tokens = [token.casefold() for token in expected.split() if token]
    if not expected_tokens:
        return True
    lines = [line.strip() for line in segment.splitlines() if line.strip()]
    if not lines:
        return False
    width = len(expected_tokens)
    for line in lines:
        got = [token.casefold() for token in line.split() if token]
        if any(got[index:index + width] == expected_tokens
               for index in range(0, len(got) - width + 1)):
            return True
    return False


def _verifier_finding(label: str, defect: str, command: str) -> Finding:
    if defect == "command":
        return _finding(
            "VERIFIER_EVIDENCE_MISSING", label,
            "verifier evidence does not name the contract command",
            command or "command", None)
    if defect.startswith("sha:"):
        evidence = defect.split(":", 1)[1] or "sha"
        return _finding(
            "VERIFIER_EVIDENCE_MISSING", label,
            "verifier evidence SHA does not match head",
            evidence, None)
    if defect == "no-status" or defect.startswith("status:"):
        evidence = defect.split(":", 1)[1] if ":" in defect else "no-status"
        return _finding(
            "VERIFIER_EVIDENCE_MISSING", label,
            "verifier evidence is not a pass",
            evidence or "no-status", None)
    return _finding(
        "VERIFIER_EVIDENCE_MISSING", label,
        "verifier evidence is missing",
        "missing", None)


def _unfenced(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    kept: list[str] = []
    fenced = False
    for raw in text.split("\n"):
        if raw.strip().startswith("```"):
            fenced = not fenced
            continue
        if not fenced:
            kept.append(raw)
    return "\n".join(kept)


def _glob_normalize(value: str) -> str:
    """Slash-normalize and strip one leading ``./``.

    ``str.lstrip("./")`` would also strip the dot in ``.github``, so
    ``.github/**`` used to match ``github/x.yml``. Only a ``./`` prefix
    is a relative-path marker; a leading dot that is part of the name
    stays.
    """
    value = value.replace("\\", "/").strip()
    if value.startswith("./"):
        value = value[2:]
    return value


def _glob_match(path: str, pattern: str) -> bool:
    if _shown(path) != path and _glob_match(_shown(path), pattern):
        return True
    path = _glob_normalize(path)
    pattern = _glob_normalize(pattern)
    if _glob_parts(path.split("/"), pattern.split("/")):
        return True
    if "/" not in pattern:
        return _glob_parts([path.rsplit("/", 1)[-1]], pattern.split("/"))
    return False


def _glob_parts(path: list[str], pattern: list[str]) -> bool:
    if not pattern:
        return not path
    head, rest = pattern[0], pattern[1:]
    if head == "**":
        if _glob_parts(path, rest):
            return True
        return bool(path) and _glob_parts(path[1:], pattern)
    if not path:
        return False
    if _segment_match(path[0], head):
        return _glob_parts(path[1:], rest)
    return False


def _segment_match(segment: str, pattern: str) -> bool:
    return re.fullmatch(_segment_regex(pattern), segment) is not None


def _segment_regex(pattern: str) -> str:
    out: list[str] = []
    for char in pattern:
        if char == "*":
            out.append("[^/]*")
        elif char == "?":
            out.append("[^/]")
        else:
            out.append(re.escape(char))
    return "".join(out)


def _shown(text: str) -> str:
    """``text`` with each byte that was not UTF-8 written as ``%E9``."""
    return re.sub("[\udc80-\udcff]",
                  lambda match: f"%{ord(match.group()) - 0xDC00:02X}", text)


def _finding(
    code: str,
    location: str,
    message: str,
    evidence: str,
    fact_id: str | None,
) -> Finding:
    cleaned = _shown(" ".join(str(evidence).split()))[:_EVIDENCE_CHARS]
    fid = fact_id or None
    return Finding(
        code=code,
        severity=SEVERITY[code],
        fact_id=fid,
        location=_shown(location).replace("\\", "/"),
        message=message,
        evidence=cleaned,
    )


def _dedupe_sort(findings: Iterable[Finding]) -> list[Finding]:
    uniq: dict[tuple[str, str, str, str, str], Finding] = {}
    for row in findings:
        key = (row.code, row.location, row.fact_id or "", row.message, row.evidence)
        uniq.setdefault(key, row)
    return sorted(uniq.values(), key=lambda row: (
        row.code, row.location, row.fact_id or "", row.message, row.evidence))


__all__ = [
    "FINDING_CODES",
    "Finding",
    "MAX_FINDINGS",
    "VerifyError",
    "VerifyReport",
    "render_json",
    "render_markdown",
    "run_cli",
    "verify",
]
