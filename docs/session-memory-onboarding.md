# CtxPack Session Memory: Team Onboarding

*Share this doc with any repo team (Scriptiva, analytics, pharma, …) that
wants durable, auditable session memory for Claude Code.*

## What you get

On compaction and on session end, a hook packs the Claude Code session
transcript into a ledger at `.claude/ctx/`. The packer stores decisions,
constraints, failed approaches, errors, files changed, tasks, and exact
identifiers (commit SHAs, PR numbers, UUIDs, versions, file paths, domain
ids), each with turn-level provenance. A decision or constraint from the
assistant is stored when the line starts with `Decision:` or `Constraint:`.
Unmarked prose is not the capture contract. Session start re-injects the
budgeted brief from `ctxpack.agent.brief` (the same text as `ctxpack brief`
and MCP `ctx/brief`). It does not inject the gist files themselves. The
agent can also query the ledger during the session. This page does not
claim that the ledger uses fewer tokens than the transcript, or that it
recalls more than grep.

**Identifier fidelity across folds.** The literals ledger keeps an exact
id through packing. Values such as `508e5733-…`, `b1dda66`, `#305`,
`v0.5.0`, and `services/llm.py:42` are stored verbatim. They are not
truncated or paraphrased. `ctxpack session why "<id>"` resolves one of
them to its origin turn. This page does not claim that the model will
copy the id correctly.

The ledger is written without a model call. You can commit `.claude/ctx/`
with the repo and read each fact back to a turn. That is a difference in
mechanism from native compaction and from Claude auto-memory. It is not a
recall result, and it is not a claim that the ledger replaces grep.

The checkpoint does not delete the transcript. The ledger stores extracted
facts, not a copy of every line.

## Setup (one command + one restart)

Prerequisite: `ctxpack` importable (`pip install -e <path-to-CTX_mod>`;
already true machine-wide on shared dev machines).

```bash
cd your-repo
python -m ctxpack.cli.main onboard
```

This idempotently wires five things:

1. **Hooks** into `.claude/settings.json` — PreCompact / SessionStart /
   SessionEnd / Stop run the checkpoint engine (fail-open: a broken
   ledger never breaks your session). The **Stop hook checkpoints every
   ~10 turns** (debounced; `CTXPACK_STOP_DEBOUNCE_TURNS` to tune), so
   even a hard crash — VS Code killed, power loss — costs at most a few
   turns of ledger staleness, recoverable from the raw transcript.
2. **MCP server** into `.mcp.json` — the **default agent surface is
   five operations**: `ctx/resume`, `ctx/session_recall`, `ctx/why`,
   `ctx/session_literals`, and the agent-invokable write path
   `ctx/checkpoint`. Advanced tools (`ctx/session_timeline`,
   `ctx/session_decisions`, `ctx/graph_query`) and the doc/code packer
   tools are there when the five defaults aren't enough.
   Recall and `ctxpack session recall` read the latest session, and search
   the others, newest first, when it has no match. The note in the answer
   says what was searched.
3. **CLAUDE.md conventions** (marker-guarded, versioned block) — tells
   every session to state decisions as `Decision: ...` lines (and its own
   operating rules as `Constraint: ...`), to state an approach not to retry
   as `Dead end: ...` or `Rejected: ...`, and to use the ledger read path
   before grepping the transcript.
4. **`.claude/ctx/` ledger dir** — commit it to git if you want the
   memory shared across machines and reviewable in PRs (recommended).
5. **Attestation block** in `.github/pull_request_template.md`, which
   `ctxpack verify` reads in a PR body. `--no-pr-template` leaves it out.

Then **restart Claude Code in that repo** and approve the hooks + MCP
server when prompted. This step is not optional: Claude Code snapshots
hook/MCP config at process startup, so until you restart, nothing fires
(`/clear` is not a restart).

### Committed config: `--portable`

By default the hooks and the MCP entry name the Python that ran `onboard`,
by its full path. That is exact on one machine and wrong on every other.
To commit `.claude/settings.json` and `.mcp.json` for teammates or cloud
sessions, run:

```bash
ctxpack onboard --portable
```

- **No path from your machine is written.** Each hook looks for ctxpack in
  this order and runs the first that starts: `python3`, `.venv` and `venv`
  in the project, the `ctxpack` script on PATH, then the script in `.venv`
  and `venv`. The module form needs Python 3.11 or newer (`-P`); on 3.10
  only the script is found.
- **A missing ctxpack is shown and never blocks.** The hook always exits 0.
  At session start it prints `CTX is off: ...` into the session. The other
  hooks print the same line on stderr.
- **The MCP entry only uses `python3` on PATH.** An `.mcp.json` entry is one
  command, not a search. If ctxpack is only in `.venv`, the hooks work and
  the server does not start; `ctxpack onboard --check` reports that.
- **It starts Python twice per hook**, once to find ctxpack and once to run
  it.
- **Windows is not tried.** The hooks need `sh`, and the `Scripts` folder of
  a Windows virtual environment is not searched.

Keep passing the flag: `ctxpack onboard` without it replaces the portable
hooks with this machine's path. Neither form duplicates the other, and hooks
that ctxpack did not write are kept.

A hook you wrote yourself is replaced only when it is known to run ctxpack.
Common launchers are followed, for example `uvx --from`, `uv run --with`,
`pipx run`, `poetry run`, `conda run`, `timeout`, `env` and `sudo`. Every
other hook is kept. When the text of a kept hook has `ctxpack` directly
followed by `hook`, `onboard`, `install-hooks` and `--uninstall` print a line
with that text. A variable is followed only when its name says that it holds
Python, such as `"$PYTHON" -m ctxpack.cli.main hook stop`. Delete the hook
yourself if it runs ctxpack, or ctxpack runs twice. A wrapper that hides those
words, such as a script of your own, is kept without a line.

A hook that runs ctxpack and also does other work, such as
`./lint.sh && ctxpack hook stop`, is replaced or removed as a whole. The same
commands print a line with its old text, so you can add the other part again.
They do the same for a hook that writes a file (`>> stop.log`), has a
here-document, or begins like the portable hook but is not exactly what this
version writes. The same goes for an unquoted path with a space, such as
`/opt/my tools/bin/python3 -m ctxpack.cli.main hook stop`: early versions wrote
that, but it may also be a program with an argument. A step that only prepares the call or prints text, such as
`cd`, `test` or `echo`, does not count as other work and gives no line.

### Cursor

`ctxpack onboard` does not install Cursor hooks. For the Cursor IDE, the
Cursor CLI, and self-hosted workers, run `ctxpack install --harness cursor`.
That merges `sessionStart`, `sessionEnd`, `preCompact`, and `stop` into
`.cursor/hooks.json`. `sessionStart` prints the same brief. `preCompact`,
`stop`, and `sessionEnd` checkpoint. Cursor cloud agents do not run
`sessionStart`, so they do not get that brief automatically. Checkpoint
still runs on `preCompact` and `stop` when the transcript file is readable.
The orchestrator prepends `ctxpack prompt-wrap` to the cloud agent's
prompt. The protocol is [`docs/orchestrator.md`](orchestrator.md). The
event list and the gaps are in
[`docs/cursor-integration.md`](cursor-integration.md).

**Already onboarded before?** Re-run `ctxpack onboard` after ctxpack
upgrades — it's idempotent: it picks up new hook entries (e.g. the Stop
hook) and **refreshes an older CLAUDE.md conventions block in place**
(the block is versioned; v1 repos taught agents a read path missing
`resume`/`literals`/`checkpoint`). Improvements *inside* existing hooks
and MCP tools arrive with the package upgrade automatically.

### Marked and unmarked rows

Only a line that leads with a marker (bullet, list number, heading and bold
forms included) is shown as a decision or a constraint, in the gists, the
brief, `session decisions` and `session resume`. The markers are `Decision:`,
or its aliases `Verdict:`, `Conclusion:` and `Confirmed:`, and `Constraint:`,
or its alias `Invariant:`. The parser also banks some unmarked sentences: user
sentences with words such as "never", and assistant sentences with a decision
verb. They stay in the ledger with their basis, and `session why` and
`session recall` find them. When the same text is also stated with a marker,
in any session, it is binding. Within one session the row then takes the
marked line's basis and turn.

The user sentences are shown under "Unmarked, not binding", which gives way to
every binding row under budget. The assistant ones are only counted. In the
brief and `step-brief`, everything else is fitted first, as if no unmarked row
existed. The unmarked rows and their count line use only the space left over,
so a full brief can leave out the line: its absence does not mean that there
are none. `ctxpack session decisions --unmarked` lists both kinds from every
session, unless `--session` is given. `ctxpack verify` never raises
`CONSTRAINT_CONFLICT` against an unmarked row, and an unmarked decision to
delete a file does not excuse other rows that name the file.

Known limit: a rule that a user only quoted, as in `> Constraint: ...`, still
counts as marked.

### Multi-day memory

Checkpoint still writes `latest-gist.md` and `project-gist.md` as ledger
artifacts. Session start does not inject those files. It injects the
budgeted brief composed by `ctxpack.agent.brief` from the live set
(`ctxpack.agent.live_set`). Superseded and retracted facts leave that
set and stay in the ledger. A fact is stale only when it is explicitly
scoped and every scope is in `done_milestones`. A mention of a milestone
is not a scope. Explicit forms are `Constraint (M3 only):`,
`Decision (milestone 3 only):`, `Decision (step 4 only):`, a `Scope:`
line under the decision or constraint it follows, `until` / `during` /
`scoped to` a milestone, and `milestone N will`. `in`, `for`, and
`within` do not scope a fact. An empty list drops nothing
for staleness. The brief can still name a replacement
or a withdrawal. It does not restate the old fact as the current decision.

The last word counts. A `Decision:` or `Constraint:` line with the text of a
superseded or retracted fact makes that fact current again, unless it is
withdrawn once more. Turns order the lines of one session, and recorded message
times order those of sessions that ran side by side. Where the ledger does not
prove that a withdrawal came last, the fact stays current and the brief says so
under "Supersession unresolved". `docs/verify-ci.md` has the full rule.

## Habits the parser reads

- **State decisions explicitly.** A sentence-leading `Decision: use X because Y`
  is extracted with turn provenance. The same content with no marker is
  not part of the capture contract. Dead ends use the same kind of
  explicit line (`Rejected:` or `Dead end:`), which lists them under
  "Failed approaches (do not retry)". A `Decision:` sentence is not
  listed there, even when it says what failed. A failure told without a
  marker is listed only in a few fixed phrasings, such as "didn't work
  because", so use the marker. A sentence-leading
  `Rationale:` is banked and linked, with `Rejected:` and `Dead end:`,
  to the nearest preceding `Decision:` or `Constraint:` in the same
  turn. The link does not cross turns. The brief indents those lines
  under that decision when they fit.
- **Constraints live in user messages.** When you (the human) type "do
  not touch the auth service", that's extracted verbatim as a CONSTRAINT
  — negations are never compressed away (CI-gated). It is binding only when
  the line starts with a marker such as `Constraint:`.
- **Resume with the ledger, not your memory.** New session? The SessionStart
  hook injects `ctxpack brief` (default 12000 characters; Claude Code's hook
  stops at 9000, below its 10,000-character limit, and its last line points
  at `ctxpack session resume`). The same text
  is `ctxpack brief`, `ctxpack.brief()`, and MCP `ctx/brief`. Order is
  conflicts and changed choices, open constraints, decisions, dead ends,
  plan progress when `plan.md` or `plan.json` is in the ledger, then file
  names, then a code map of the touched Python and TypeScript files
  (top-level symbols and one-line signatures, at most 20% of the
  budget, with 10% reserved from lower-priority facts, never from
  open constraints or decisions, whole files dropped lowest-priority
  first). A fact that does
  not fit is omitted whole. The last lines name how many of each kind
  were omitted, list the dropped fact ids in sorted order (recall one
  with `ctxpack session why <id>`), and name each open constraint that
  did not fit instead of counting it. When there is no room for every
  name beside the first conflicts and changed choices, those come first,
  and the last line says how many more facts there are and which command
  prints them. A row of `events.jsonl`, or a `plan.md` or `plan.json`,
  that cannot be read is skipped with a note on stderr.
  `ctxpack brief --no-code-map` leaves the map out.
  Set `[brief]` `budget`, `unit` (`chars` or `tokens`), `priority`,
  `code_map`, `code_map_share`, and `code_map_floor` in `ctxpack.toml`.
  `ctxpack brief --ack` adds a `CTX-Ack:` line to echo back;
  `ctxpack ack check --token T` reports whether a later transcript turn
  or commit body contains it. Need the full ledger? `ctxpack session resume` (or MCP
  `ctx/resume`) returns the brief plus decisions, constraints, failed
  approaches, and every exact identifier in one call;
  `ctxpack session why "<value>"` traces where a value came from and its
  revision chain; `ctxpack session literals` lists every banked id so you
  write shas/versions/paths verbatim instead of reconstructing them;
  `--session <id>` reaches older sessions.
- **Agents can state constraints too.** A sentence-leading
  `Constraint: ...` in an assistant reply banks as a CONSTRAINT with turn
  provenance — use it for operating rules the agent sets for itself
  (review gates, immutability rules, "do not merge until X").
- **Put a marked line in one sentence.** Only the first sentence after a
  `Decision:` or `Constraint:` marker is stored as the decision or the rule, and
  nothing reports the rest. Join the parts with a comma or `because`, or give the
  second part its own marker.
- **Keep a marked rule on one line.** Known limit: the rule is cut at a line
  break when it is a list item or heading and the next line is not indented
  (under a heading, any next line), or when the line ends on a full stop,
  "e.g." included. An indented line under a list item is joined.
- **Do not begin a list item with a bare fence mark.** Known limit: an item
  such as `- ~~~ approx value` opens a code fence, as it does in Markdown. The
  lines after it are taken as quoted code and bank nothing until the fence
  closes, or until an unindented line follows a blank one. Put a word
  before the mark.
- **Revising a prior decision? Declare it with `Supersedes:`.** When a new
  `Decision:` or `Constraint:` knowingly changes a banked fact, follow it with a
  sentence-leading `Supersedes: <fact_id> — <reason>` line (recover the id
  via `ctxpack session why "<value>"`). `session why` then reports that
  fact's supersession state — current vs superseded, what it supersedes or
  is superseded by, and an unresolved **fork** when two decisions
  independently replaced the same fact. Retracting one side settles the fork.
  A decision that replaces several facts takes one `Supersedes:` line for each,
  in one message or whenever it is stated again, or one line with all the ids:
  `Supersedes: <id1>, <id2> - reason`. After the last id put a dash, a colon, a
  full stop or nothing. After anything else only the first id is recorded.
  Each id may have a label, if they all do and a reason follows:
  `<id1> (cache), <id2> (queue) - reason`. A label on the first id alone is fine
  too. With brackets after a later id but not after every id, only the first id
  is recorded. A label never keeps a fact current, whatever it says, so leave
  out an id that is not withdrawn.
  Bold counts, as for a decision, and so does an id in backticks or bold.
  A retracted fact carries `retracted` with the reason, session and turn, and
  `session recall` ends its section with a line that says so. Operational status today: the
  supersession DAG is **dormant until this convention is used** (a fresh
  repo has zero edges); a target the producer cannot
  record, because its line follows no decision or constraint in the message, is
  named at the top of the gist until restated. The gist also names a
  `Supersedes:` or `Retracted:` line of this session without a full id directly
  after the colon, such as a shortened id, or an id behind a word or a bracket.
  Such a line withdraws nothing. If the fact is still current, state the line
  again with the full id first, then a dash and the same words. That removes the
  note, whatever the decision above it says, and so does withdrawing the id that
  it shows. A line that says `none` is not named. A further id on a line that
  was not read as a target is named by itself. Give it
  a line of its own if that fact is withdrawn too. Otherwise the line said again
  without it removes the note. Parallel-session **forks** are
  real but **diamonds** (one decision reconciling two) are
  synthetic-test-only; gist surfacing and
  top-of-gist conflict warnings stay gated until real ledgers produce edges.
- **Commit `.claude/ctx/`.** A committed ledger is what other clones of
  the branch can read. Two pull requests that both commit it conflict once one
  of them merges, and keeping both sides is reported as `LEDGER_TAMPERED`.
  [Parallel pull requests](verify-ci.md#parallel-pull-requests) has the steps
  for a merge, a rebase and a revert, and the simpler rule: keep the ledger out
  of feature branches.
- **One ledger per project.** The Claude Code hooks write to the project's
  ledger even after the agent has changed into a subdirectory. They use
  `CLAUDE_PROJECT_DIR` when the current directory is inside it, else they
  look upwards inside the git repository. A nested repository, submodule or
  git worktree keeps its own ledger. So does a subfolder with its own
  ctxpack hooks in `.claude/settings.json` or `.cursor/hooks.json`, for
  sessions started in it. A Claude Code session started in the outer
  project keeps the outer ledger there. If the agent changes to a
  directory outside the project, the hooks still use a second ledger
  there: in that directory, or in its own project if it is in a git
  repository.
  `ctxpack session`, `brief`, `step-brief`, `prompt-wrap` and `status`
  read `.claude/ctx` in the current directory when `--ledger` is omitted.
  If there is none, they find the project's ledger the same way the hooks
  do. If both exist, a note on stderr names the one that was not
  read. `ctxpack checkpoint` looks for the transcript of the directory it is
  run in, and writes there, so run it from the project root. From a
  subdirectory, `--out <project>/.claude/ctx` alone fails with "No Claude Code
  transcript found". Pass `--transcript <session>.jsonl` as well. Older versions could leave a second
  `.claude/ctx` in a subdirectory. The hooks no longer use it, and it is
  not merged or deleted. In that directory, read the project's ledger with
  `ctxpack session resume --ledger <project>/.claude/ctx`.
- **Checkpoint before you `/clear`.** The Stop hook packs again after the
  transcript grows by the debounce interval (default 10 turns,
  `STOP_DEBOUNCE_TURNS_DEFAULT` in `ctxpack/agent/checkpoint.py`). It does
  not close that gap to zero. To pack the current transcript now, call MCP
  `ctx/checkpoint`, or run `ctxpack checkpoint`. Both resolve the live
  transcript under `~/.claude/projects/<project>/` unless you pass
  `--transcript`. Pair that with whatever curated notes the repo already
  keeps, such as `CLAUDE.md`. The notes are narrative. The ledger is the
  extracted facts, each with turn provenance. A teammate who resumes the
  branch reads the brief built from that ledger, not a promise that the
  gist file itself was injected.

## How we measure whether it's working (built-in)

Telemetry is automatic and deterministic — it's computed from the
transcript itself at checkpoint time and accumulates in
`.claude/ctx/checkpoints.jsonl`. Pull the report anytime:

```bash
ctxpack session stats
```

Key metrics and how to read them:

- **`read_path.raw_fallback_rate`** — of all attempts to recall
  past-session detail, what fraction fell back to grepping the raw
  transcript instead of using the ledger? **This is the honest
  value signal**: trending to 0 means the ledger answers the questions
  agents actually have; staying high means the format adds nothing over
  a file-retention convention (and we want to know that).
- **`captured.decisions` / `captured.constraints`** — how much
  load-bearing state each session banks. If decisions ≈ 0, the team
  isn't using the `Decision:` convention — fix the habit, not the tool.
  **`captured.literals`** counts the exact identifiers banked (auto-extracted,
  no convention needed) — the raw material for identifier fidelity across folds.
- **`gist_bpe`** and **`turns_packed`** are fields on the checkpoint
  journal. This page does not turn them into a token-savings figure.
- **`checkpoint_latency_ms`** is recorded on the same journal. This page
  does not state a latency bound.
- **`startup_injection`** counts what the SessionStart hook wrote to its
  stdout (`measures: emitted_to_hook_stdout`), and `by_trigger` splits it
  by Claude Code's `source` (startup, resume, clear, compact).
  **`startup_injection.transcript_check`** says, for each emitted start,
  whether Claude Code's transcript shows it: `seen`, `not_seen` or
  `cannot_tell`. A transcript record pairs once, with a receipt of the
  same text written at or before it and less than 10 seconds earlier.
  The check pairs as many records as it can, and among the ways to do
  that each record, in time order, prefers the nearest earlier receipt.
  The check says `not_seen` only for a receipt from the Claude Code
  hook, in a transcript that records SessionStart output, once the
  session has moved 10 seconds past the receipt. It never says
  `not_seen` when an unpaired record of the same text is stamped just
  before the receipt (clock skew), or when a record of the same text,
  or an entry too broken to show its text, has a time that cannot be
  read; both read `cannot_tell`. The journal row carries these records
  only when the transcript holds at least one.
  It reads Claude Code's own transcript format, which can change without
  notice, and `seen` does not mean the model read or used the text.

### The two-week protocol (per repo)

1. Onboard, work normally for 2 weeks.
2. Run `ctxpack session stats`; record fallback rate + capture counts.
3. Run the **resume probe**: in a fresh session, ask "what did we decide
   about <topic from last week> and why?" — grade whether the answer
   cites the ledger (turn provenance) or hallucinates/greps. Do the same
   in a repo *without* the ledger for the baseline.
4. Send the stats JSON + probe results back to the CTX team.

### The full measurement stack (central — your repo does nothing extra)

| Layer | Instrument | What it records |
|---|---|---|
| 1 · observational | `ctxpack scorecard` rolls up ledger telemetry and writes a static HTML page | adoption counters already on the ledger |
| 2 · quasi-experimental | `run_resume_probe.py` recalls a repo's own history under budget-parity arms (CTX, grep over the transcript, closed book), with rule-based grading | a per-repo recall run, when someone runs it |
| 3 · controlled | CompactBench: decision recall across K forced compaction cycles, 6 arms, pre-registered (`ctxpack/benchmarks/compactbench/PREREGISTRATION.md`) | a pre-registered experiment, not a result quoted here |

Repo teams only work normally and commit `.claude/ctx/`; the CTX team
runs the instruments centrally.

## Troubleshooting

- **"Compaction blocked by PreCompact hook … invalid choice: 'hook'"** →
  the repo resolved a stale/vendored ctxpack copy (a `ctxpack/` dir in
  the repo root shadows the installed package under `python -m`).
  Fix: re-run `ctxpack onboard` — hook commands now use `python -P`
  (safe path), and a hook whose checkpoint fails still exits 0, so it
  does not block compaction.
- **Gist never appears at session start** → you didn't restart Claude
  Code after onboarding, or didn't approve the hooks (`/hooks` menu).
- **`ctxpack session ...` says `no session ledger yet`** → no checkpoint
  has run yet. Force one: `ctxpack checkpoint --transcript <path-to-session.jsonl>`
  (transcripts live under `~/.claude/projects/<project>/`). With `--session`,
  `unknown session id` means that the id does not match exactly one session.
- **MCP tools missing** → check `.mcp.json` exists and the server was
  approved; the CLI twins work regardless.
- **Something broke mid-session?** The hooks are fail-open by design —
  a failed checkpoint does not block your session. Worst case you lose a
  checkpoint, never work.
- **Uninstall** — run `ctxpack install-hooks --uninstall` to remove the
  ctxpack hooks from `.claude/settings.json`, then delete the `ctxpack` entry from `.mcp.json`, and the
  marked blocks from `CLAUDE.md` and `.github/pull_request_template.md`. The ledger dir is yours to keep.
  `.claude/ctx.ctxpack.lock` beside it is a one-byte lock file that checkpoints
  use. ctxpack 1.4.0 also left `.github.ctxpack.lock` in the
  repository root. Delete either only when no ctxpack command is running.

## Capture unmarked context

Add this to the project's `ctxpack.toml` to opt in:

```toml
[capture]
unmarked = ["hook_context", "instruction"]
```

A note such as `Ops note 2: The lab printer queue is named west-3 and stays paused on weekends.`
is one row. A label of up to six words owns the remainder of its line, including
later sentences. The brief reproduces that row as one line. If it exceeds the
space left after the ordinary brief, `ctxpack brief --format json` reports its SHA-256 and label
under `dropped_context`.

`hook_context` captures every sentence of an event's `additionalContext`,
including the `hookSpecificOutput.additionalContext` form. Include the hook
event name and timestamp in the input. Events can be in the session JSONL
or in a separate JSONL file supplied with
`ctxpack checkpoint --transcript SESSION.jsonl --hook-events HOOKS.jsonl`.
Supply the full session event history at each checkpoint. The `instruction`
source captures the first user prompt and explicit user instruction fields.
It skips Codex's AGENTS.md wrapper. It selects labelled notes and sentences with instruction terms,
identifiers, numbers, paths, or quoted values. Existing explicit markers
continue through their original extraction path.

Verbatim rows and provenance are in `events.jsonl`. Exact SHA-256 duplicates
share a row per session. The brief deduplicates across sessions and gives
hook provenance priority. With both sources disabled, checkpointing uses the
1.2.0 capture path. Python harnesses can pass a deterministic
`redact_capture(text)` predicate to `run_checkpoint`. A true result keeps
only the span's SHA-256 in its receipt and excludes its text and label from
the brief and launch payload.

## Hand back facts at a step

Put `Scope: M3, M4` or `Paths: src/a/**, tests/test_m3_*.py` on a line
after a `Decision:` or `Constraint:` in the same turn. Paths are
repository-relative and case-sensitive. `*` and `?` stay in one path
component, while `**` can cross components.

```sh
ctxpack step-brief --ledger .claude/ctx --step M3 --paths src/a/example.py --done M1,M2
```

The output quotes matching live facts whole. Use `--format json` for the
same text, its record IDs, and `unmarked`, the number of rows for the step
that no marker line stated. Pass those IDs back with `--seen` to skip
facts the caller already has. When they cover every row for the step, the text is
empty and `unmarked` still counts the decisions that have no row. The default budget is 2000 characters, including
the envelope. Override it with `--budget` or the project's `[step]` table.
Map exact labels from captured context in `[step.labels]`, for example
`"Pinned note" = ["M7", "src/a/**"]`. Prefix a root filename with `./`
when using it as a path tag.

`ctxpack verify` reports live path tags that matched each commit through
`SCOPED_PATH_TOUCHED`. The finding is informational and never blocks.
