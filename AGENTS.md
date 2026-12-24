# AGENTS.md — Codex working conventions for CTX_mod

## Coordinate through the board

Before touching code or starting a review, **read `AGENT_COORDINATION.md`** and
act on anything addressed to you. Before you stop, **append a Handoff** there.

- Answer Open Reviewer Questions under the question's `Reviewer:` line (or the
  **Reviewer Notes** section). **Do not edit the asker's note.**
- Tick a question's checkbox `[x]` only when resolved; link the resolving
  commit sha or `fact_id`.
- The board is append-only except resolved checkboxes and the Current Repo
  State block. Never rewrite another agent's entry.
- The board is the operating surface, **not memory**. `.claude/ctx/` is the
  deterministic receipt layer — reference `fact_id`s (`ctxpack session why
  "<value>"`), commit shas, and exact test commands rather than restating them.
- Do not make an irreversible or outward-facing decision from the board without
  human confirmation.
- One active owner at a time — do not run against this repo while a Claude Code
  session is active on it (concurrent edits have clobbered work here before).
- **You flag; the owner fixes.** As reviewer, leave findings and *proposed*
  fixes as review notes on the board — do **not** edit code or tests, apply
  fixes, or commit. The active owner (Claude Code) applies and commits every
  fix. This keeps ownership clean and edits non-concurrent.
- **Write-blocked sandbox?** Review runs against this repo are read-only
  (the norm here — board writes will be refused by the sandbox). Do not
  retry patches and do not escalate to elevated shells (headless elevation
  hangs on Windows and times out on any command). Output your handoff /
  notes / verdict as plain text in your final message; the active owner
  records it on the board verbatim-in-substance. A blocked write is not a
  failed review.

## Load-bearing invariants (CLAUDE.md is authoritative)

`CLAUDE.md` holds the full project instructions and is **hand-authored by the
owner — do not edit it.** The invariants most likely to bite a reviewer/editor:

- Zero runtime dependencies in `ctxpack/` core (stdlib only; tiktoken is
  optional, benchmarks-only).
- Never strip or reorder negations in any compression path
  (`tests/test_negation_preservation.py` gates this).
- Packing stays byte-deterministic — no wall-clock dates outside
  `clock.as_of_date()`, no unsorted directory walks.
- Eval results are immutable: new runs write new versioned files under
  `ctxpack/benchmarks/**/results/`, never overwrite.
- Retracted metric claims (26x cost, 93% retention) must not reappear; current
  numbers live in `paper/status-and-value-v0.5.md`.

## Public repository hygiene

CTX.ai is public. Nothing you add (code, tests, docs, ledger files under
`.claude/ctx/` and `.ctx/`, commit messages, PR titles and descriptions) may
contain:

- a local path that names a real user (a Linux or macOS home directory, a
  Windows user profile) or root's home, also as `~<name>/` or in the form
  Claude Code gives a project directory (`-home-<name>-<project>`);
- a Claude Code scratch path, a session link or a session id, including a
  `Claude-Session:` commit trailer;
- the name or details of a private repository or project.

The `public-hygiene` check (`.github/workflows/public-hygiene.yml`, running
`scripts/check_public_hygiene.py` from the base commit) scans only what a pull
request adds and fails on these. It never echoes the matched text. It scans
each commit as well as the final diff, because text that a later commit
removes stays in published history: rewrite the branch (amend or rebase)
instead of deleting the text in a follow-up commit. Lines `main` already
holds are not reported when commits move or restore them. It reads
every file as text whatever `.gitattributes` says, and fails on a file with
NUL bytes (UTF-16 text included) unless its type is on the gate's binary
allowlist (`.gif`, `.ico`, `.jpeg`, `.jpg`, `.pdf`, `.png`, `.webp`).

Private names are kept only as HMAC-SHA256 values keyed by the
`CTX_HYGIENE_KEY` Actions secret, in `.github/public-hygiene-names.hmac`, so
nobody without the key can check a guessed name against the file. Without
the secret, the name check reports itself unavailable and the other checks
still run. To add a name, export the key in your shell (never type it on the
command line) and run `python scripts/check_public_hygiene.py --hash-name
"<name>"`; the first entry also needs the line printed by `--key-check`. For
a home path in synthetic test data, use an allowlisted fictional user such
as `dev`.

Two patterns also hit some ordinary text, because nothing in the line tells
it from a name. Single-dash text shaped like an encoded directory
(`home-price-index` or `Users-guide` with a `-` in front) counts as one, and
so does a word straight after a tilde and before a slash (`max/min` with a
`~` in front). Reword the line: drop the leading dash, or write "about".
A word over a unit of time (`~half/day`) passes, and so does a quoted package
import: `@import`, `@use`, `@forward`, `url(`, `require(`, `import(` and
`import Foo from "~package/file"`. An import of one name that does not mix
upper and lower case (`import foo from`) reads like a sentence, so it still
counts. Other forms still count too, for example CSS `composes`, Less import
options and the second file of an `@import` list.

## Tests

`python -m pytest tests/ -q` (full suite is slow — scope to touched files
first). See `AGENT_COORDINATION.md` → Current Repo State for the last known
green command.

## Rules and what enforces them

Each rule names the check that fails when it is broken. "Prose" means no
check exists: the rule holds only while the agent and the reviewer keep
it. CI jobs are in `.github/workflows/ci.yml` unless another workflow is
named.

| Rule | What enforces it |
|---|---|
| Nothing added names a local path, a session link or a private name | `scripts/check_public_hygiene.py`, run from the base commit by the `public-hygiene` workflow. Private names are checked only when the `CTX_HYGIENE_KEY` secret is set. |
| Generated session output carries no machine path | C3, `tests/test_output_hygiene.py` (job `test`): SessionStart output and `ctxpack session resume`. `ctxpack brief` is not covered yet; its case is `xfail(strict=True)`. |
| Zero runtime dependencies in `ctxpack/` core | Job `core`: installs with no extras, imports `ctxpack`, runs `ctxpack --help`, and fails if an optional package is present. `pyproject.toml` lists no dependencies. An import reached only when a command runs is not caught. |
| Layers do not cross | `lint-imports` in job `quality`; the contracts are in `pyproject.toml`. |
| Mypy errors do not grow | `scripts/check_mypy_ratchet.py` in job `quality`. |
| Negations are never stripped or reordered | `tests/test_negation_preservation.py` (job `test`). |
| Packing is byte-deterministic | `tests/test_p0_trust_repairs.py` (job `test`); job `replay-byte-pin` compares a replay report with pinned bytes. |
| A pinned pack never reads the clock | C2, `tests/test_pinned_checkpoint_bytes.py`: packs the seed under a moving clock, pinned by `--as-of` and by `CTXPACK_AS_OF` alone. |
| The committed seed reproduces byte for byte | `tests/test_seed_reproduction.py` (job `test`). |
| SessionStart output fits Claude Code's limit and ends with the resume pointer | C1, `tests/test_session_start_limits.py`, measured in UTF-16 units as Claude Code measures it. |
| Say "emitted" or "recorded", not "delivered" | C4, `scripts/check_wording.py`, a step of the `public-hygiene` job loaded from the base commit. A line about something else passes with `wording-ok: <reason>` on it. <!-- wording-ok: names the word the check forbids --> |
| Public number claims trace to the claims ledger | `scripts/check_claims.py` in job `gates`. It fails on an uncovered number in `README.md`, an unknown claim id, a missing or changed cited artifact, or a retracted claim; uncovered numbers in `docs/` and `paper/` only warn. |
| Version has one source | `scripts/check_version.py` in jobs `quality` and `artifact`. |
| Shipped docs carry no owner path | `scripts/check_doc_privacy.py` in job `gates`. |
| PR attests the verified head | `ctxpack verify --ci` in `.github/workflows/ctx-verify.yml`: `ATTESTATION_SHA_MISMATCH` and `VERIFIER_EVIDENCE_MISSING` block. It runs the published 1.4.0 wheel, not the pull request's own code. |
| Eval results are immutable | Partly. `scripts/check_claims.py` fails when a result file that a claims-ledger row cites with a sha256 no longer matches it, and `tests/test_scorecard.py::test_scorecard_versioned_write_never_overwrites` covers scorecard writes. Any other file under `ctxpack/benchmarks/**/results/` can be overwritten with no check failing. |
| `Decision:` and `Constraint:` lines for real choices | Prose (judgment): whether a choice is real is a judgment. `verify` only warns (`UNRECORDED_MARKER`, non-blocking). |
| Board handoff before you stop | Prose: `scripts/coordination_check.py` reports the board's state, is not run in CI, and exits 1 only when the board file is missing. |
