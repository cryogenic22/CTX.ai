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
  Windows user profile) or root's home;
- a Claude Code scratch path, a session link or a session id, including a
  `Claude-Session:` commit trailer;
- the name or details of a private repository or project.

The `public-hygiene` check (`.github/workflows/public-hygiene.yml`, running
`scripts/check_public_hygiene.py` from the base commit) scans only what a pull
request adds and fails on these. It never echoes the matched text. It reads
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

## Tests

`python -m pytest tests/ -q` (full suite is slow — scope to touched files
first). See `AGENT_COORDINATION.md` → Current Repo State for the last known
green command.
