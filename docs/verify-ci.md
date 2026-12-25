# `ctxpack verify` in CI

## Try it first: report only

To see what CTX would say about real pull requests without failing any of
them, run one command:

```bash
ctxpack verify --report-only --range origin/main..HEAD --format md
```

In GitHub Actions, run it on `pull_request` and name the event types:

```yaml
on:
  pull_request:
    types: [opened, edited, synchronize, reopened]
```

GitHub's default types leave out `edited`. Verify reads the pull request
description, and lines such as `verified-sha:` and `one-way-ack:` are often
added after the push. Without `edited` they are not checked until the next push.

The step, with ctxpack installed and the checkout made with `fetch-depth: 0`:

```yaml
- name: CTX report (never blocks on a finding)
  env:
    BASE: ${{ github.event.pull_request.base.sha }}
    HEAD: ${{ github.event.pull_request.head.sha }}
    PR_BODY: ${{ github.event.pull_request.body }}
  run: |
    printf '%s' "$PR_BODY" > "$RUNNER_TEMP/pr_body.md"
    ctxpack verify --report-only --range "$BASE..$HEAD" \
      --pr-body "$RUNNER_TEMP/pr_body.md" --format md > "$RUNNER_TEMP/ctx.md"
    cat "$RUNNER_TEMP/ctx.md" >> "$GITHUB_STEP_SUMMARY"
```

`--report-only` needs ctxpack 1.5.0 or newer. It works with or without
`--ci`, `--contract` and `--block`, and it changes only how the result is
reported:

- Every finding is computed and shown. Those that would block are marked
  `WOULD BLOCK` in markdown and `"would_block": true` in JSON, with a count.
  The usual limit of 200 listed findings applies; the count includes any
  that were dropped.
- The process exits 0. In JSON, `exit_code` is 0 and the `report_only`
  object holds `real_exit_code`, `reported_exit_code` and `would_block`.
- Exit 2 stays exit 2: bad arguments, a range or base commit that cannot be
  read, or an invalid contract. A check that did not run is not a pass.
- The `--coverage` section is included, so checks that were skipped are listed.
- `notes` says when no ledger facts were read from the base commit or the
  selected directory, or when no contract applied. Such a run is not a clean
  pass. Commit the ledger the hooks write, so that later pull requests are
  checked against it. With `--ci`, a missing ledger or contract is the
  finding `LEDGER_UNAVAILABLE` or `CONTRACT_MISSING_AT_BASE` instead.

When the reports look right, remove `--report-only` and choose what blocks.

## How it blocks

`ctxpack verify` checks a pull request range against the session ledger
and an optional task contract. By default almost nothing blocks: the process
exits 0 unless a finding code is listed in `--block`, in
`ctxpack.toml` under `[verify] block`, or in the contract's
`blocking_codes`.

JSON output uses sorted keys and `\n` newlines. The same range, body,
contract, and ledger produce the same bytes on every operating system.
Pass `--ci` when a missing or unreadable ledger must fail the job.
Without `--ci`, a missing ledger is an empty fact set. A run that found no
ledger facts or no contract prints a note on stderr; the report on stdout
and the exit code do not change.

```yaml
- name: Ledger and contract check
  run: |
    git fetch --no-tags origin "${{ github.event.pull_request.base.sha }}"
    python - <<'PY'
    import os
    from pathlib import Path
    Path("pr_body.md").write_text(os.environ["PR_BODY"], encoding="utf-8")
    PY
    ctxpack verify \
      --range "${{ github.event.pull_request.base.sha }}..${{ github.event.pull_request.head.sha }}" \
      --pr-body pr_body.md \
      --format json
  env:
    PR_BODY: ${{ github.event.pull_request.body }}
```

## This repository

`.github/workflows/ctx-verify.yml` runs `ctxpack verify` on pull requests
to `main`. The workflow name is `CTX Verify` and the job name is
`verify`, so the GitHub check is `CTX Verify / verify`. The job fails
when the command exits non-zero. It installs the published 1.4.0 wheel
from `https://github.com/cryogenic22/CTX.ai/releases/download/v1.4.0/ctxpack-1.4.0-py3-none-any.whl`
and checks sha256 `280aeb7ea571533ba6afd1f48acc7f68b3188b4bc2a0d9038d5069331d37fc19`.
The verify step passes `--ci`. The contract is `.ctx/contract.json`.

This repository's `blocking_codes` are the ones that mean the pull
request contradicts or bypasses the ledger, or the attestation check
cannot be read:

- `CONSTRAINT_CONFLICT`: a `Decision:` shares a phrase with a live constraint that a marker line stated, and is not resolved. A constraint that a later fact superseded or retracted is cleared only when that fact gave a reason and the journal proves that it came later. A checkpoint pinned with `--as-of` records no clock time and proves nothing. That fact must be in the base ledger: a retraction or replacement that is only in the pull request's own ledger does not count yet, and a `Retracted:` line in a commit message or the PR body is not read. To retire a constraint in the same pull request, put `Supersedes: <constraint id> - <reason>` directly under the `Decision:` line there. A `Decision:` line in a commit message or the PR body is not a conflict when it repeats the constraint word for word; only a final `, ever` may differ. A shorter or longer form still conflicts, and so does a repeat with more text on the next line, which may hold an exception. A next line that is itself a marker line is judged on its own. Such a repeat, or a `Supersedes:` line with a reason under the decision, also covers the copy of that decision in the ledger, whether or not one of them is bold, at the marker or as a whole line. In a commit message or the PR body, a line with a scope (`Decision (step 4 only):`), a list number (`1. **Decision:**`) or a heading mark (`### Decision:`) is not read, although the ledger accepts it. Write the repeat or the override there as a plain or bulleted `Decision:` line. A `Supersedes:` line is read there in every form that the ledger accepts, also with a list number, a heading mark, a scope or bold (`**Supersedes:** <id> - reason`), and with the id in backticks or bold. In a quote or a code fence it counts for nothing. It belongs to the marker line above it, so one under a `Decision:` line that is not read clears nothing. Nor does one under a `Confirmed:`, `Verdict:`, `Conclusion:` or `Invariant:` line that stands between it and the decision: put it directly under the `Decision:` line. Bold inside the sentence, as in `Decision: **X**`, is not dropped, so repeat that form as it stands in the ledger. Verify does not read an exception in a later paragraph.
- `SUPERSEDED_STILL_IN_CODE`: a superseded fact's identifier appears anywhere in a changed file, also on lines that the pull request did not touch and in prose, such as a changelog entry that says what was replaced. There is no waiver, so leave this code out of `blocking_codes` if your changelog or README names replaced things. The `.ctx`, `.md`, `.json` and `.jsonl` files under `.claude/ctx/` and the selected ledger directory are skipped, because the ledger keeps the old choice on record. So are the `.pending` and `.aside-<sha256>` files of a killed checkpoint directly in that directory. Files with such names anywhere else are checked.
- `STALE_IDENTIFIER`: a live fact names a path or symbol that is present at the merge base and missing at head. A symbol is looked up in every text file, the ledger included. Known gap: a committed ledger goes on naming a removed symbol, so a removed symbol that only the ledger still names is not reported. A decision that orders the removal of a path does not fire for that path, and when a `Decision:` line stated it, neither do rows that only mention the path. An unmarked decision excuses no row but its own. The wording: it opens with `delete`, `remove`, `drop` or `retire` and the path, or with `rename` or `replace` and the old path. Only wording recognised in full counts. After the path may come the end of the sentence, `now`, `in this release`, `in favour of Y`, one of a few listed reasons (`because nothing calls it`, `because it is no longer used`), or another such clause (`and use Y`). Every name the decision keeps or puts in its place must be a file or directory at head, whatever its extension, so `drop X in favour of` a library or a class still fires. Any other wording still fires, for example `do not delete X`, `delete X once Y lands`, `remove X from Y`, `drop X as the default`, `drop X in favour of Y next year` or `delete X: rejected`. So does any other live decision or constraint that names a removed path. The ledger keeps one sentence of a decision, so put a condition in the same sentence as the removal: verify cannot see it in the next one. If the check fires on an honest removal, word the decision in one of these forms, or supersede it in a pull request that merges first: facts are read from the base, so superseding it in the pull request that removes the path does not clear it.
- `ATTESTATION_SHA_MISMATCH`: a stated SHA is not a prefix of head, a commit with the same tree, or a commit that introduces the same patch against the named base.
- `VERIFIER_EVIDENCE_MISSING`: the verifier attestation is missing, short, or not a prefix of head. This contract does not set `require_verifier_evidence`, so the code does not fire until that flag is on.
- `LEDGER_UNAVAILABLE`: `--ci` found the named base commit's `.claude/ctx` missing or unreadable. The workflow passes `--ci`, and this code is in `blocking_codes`, so that case exits 1.

Left non-blocking:

- `SUPERSEDED_REASSERTED`: added text restates a superseded or retracted fact. The matcher ignores negation and has no waiver, so its false-positive rate has to be measured before this code blocks.
- `UNRECORDED_MARKER`: a marker line is not in the base ledger yet. That is informational, including a new `Rejected:` line. When the ledger at the head commit holds the same statement as a current fact of the same kind, the message says "is recorded in this pull request's ledger, not yet on the base". If the base ledger could not be read, it says that instead of "not yet on the base". A `Supersedes:` line with a reason gets that message when the head ledger records the replacement. The code and its severity stay the same, so a repository that blocks on it still blocks. The ledger keeps one sentence of a decision, so a marker line with more text after it is still "not recorded".
- `RETIREMENT_UNPROVEN`: the pull request adds a row to `events.jsonl` that retires a fact, and the row's session does not account for it, or takes away rows that state facts of a session whose file is gone. See "Event rows that retire a fact". Warning; this contract does not list it.
- `UNVERIFIED_CLAIM`: a test claim lacks evidence or says tests were not run. That is not a ledger contradiction.
- `CONTRACT_RULE_VIOLATION`: a path, vocabulary, or flag rule failed. This contract sets none of those fields.
- `VERSION_PIN_DRIFT`: a pinned version string does not match a changed file. This contract sets no pins.
- `MILESTONE_UNRECORDED`: only when a contract sets `require_milestone_capture`. This repository's contract does not.
- `CITED_TEST_MISSING`: only when a contract sets `check_cited_tests` to true. This repository's contract does not. The PR body names a test (inline code such as `test_x` or `Class.test_x`, or a pytest node id `::test_x` anywhere, pasted output included) that the head commit contains neither as text nor as a file stem. A line that says the test was removed, deleted, dropped, renamed, retired or replaced is skipped. Known limits: it fires on a test promised for a follow-up, a moved test and a test in another repository; it misses a name that appears only in a code comment, a name without backticks, and a claim on a line that also says "replaced". Warning; it blocks only when a contract lists it.

`--coverage` adds a `What was checked` section (JSON keys `coverage` and `coverage_summary`): one row per check, whether it ran, the codes it can emit, and the missing input when it was skipped. It is off by default so existing report bytes do not change. A check counts as run only when its input exists (a `verified-sha` line, a test claim, an identifier named by a live fact, a milestone commit), or when the contract requires that input and its absence is reported. A report with no findings and most checks skipped is not a clean report.

`ONE_WAY_PATH_TOUCHED` is not in `blocking_codes`. The published wheel exits 1 for it unless the body waives it. `LEDGER_UNAVAILABLE` is in `blocking_codes`. With `--ci`, a missing or unreadable ledger exits 1.

To fail the job on selected codes, add `--block UNRECORDED_MARKER,CONTRACT_RULE_VIOLATION`
or commit a `ctxpack.toml`:

```toml
[verify]
block = ["UNRECORDED_MARKER", "CONTRACT_RULE_VIOLATION"]
```

A task contract (`--contract path.json` or `.toml`) adds path, version
pin, vocabulary, flag, attestation, test-evidence, verifier-evidence,
and one-way-path checks. See `ctxpack.agent.contract.TaskContract`.
The optional `ctxpack[jev]` adapter is advisory only and is not part
of this exit code.

## Checkpoint journal integrity

New checkpoint rows retain the session file's `sha256` and record its
`ledger_file` and a `prev` hash. Each chained row hashes the preceding
row's stored UTF-8 bytes without its line ending. The first chained row
seals the legacy prefix by hashing its non-blank lines with LF endings.
An empty prefix uses 64 zeros. Existing rows are left in place. A legacy
row without a hash identifies its session file but cannot attest to its bytes.

`verify` checks session files and journal links at both named commits.
It also checks a repository-relative `--ledger-dir` from the committed
trees. The head journal must retain every byte of the base journal and
append only chained rows. This catches rewritten legacy history even
when the head links have been recomputed. The comparison is skipped for a
branch whose ledger is unchanged since the merge base: it is only behind.
Three things that a checkpoint killed before its journal row leaves are not a
change, also when it was the first one: pending files, `.aside-<sha256>` files
whose name matches their bytes, and event rows still waiting for that row.
Neither is finishing a checkpoint that the journal had already committed.
A kill during a write can also leave a `.ctxpack-*.tmp` file. Committed with
the branch, it still counts as a change. No reader uses it, so delete it.
When there are several merge bases, head must also keep the journal rows of
every one of them.
A force push that drops ledger commits looks the same in a push range, so
verify does not report it. Branch protection must refuse the force push.
Session file hashes normalize line endings, so a CRLF working checkout
can still match an LF ledger.
A retention receipt can account for a deleted session file.

A failed check emits `LEDGER_TAMPERED`. It blocks when a contract is in
use or when included in `--block`. `ctxpack brief` warns on stderr and
continues to print its normal output. Use `ctxpack brief --strict` to
return exit 1 and suppress stdout on an integrity failure. It does the same,
and says so on stderr, when `events.jsonl`, `plan.md` or `plan.json` holds
bytes that are not UTF-8. A torn row, or a plan that is not valid JSON, is
named on stderr and does not stop the brief. SessionStart
records the failure and prepends a budgeted warning to the injected
brief while keeping the hook fail-open.

A checkpoint writes the new session text to `session-<id>.ctx.pending`,
appends the journal row, then renames the pending file over the `.ctx`.
If it is killed after the row, the pending file matches the latest row
and the `.ctx` still matches an earlier one. `verify` reports that state
at the head as `LEDGER_PENDING`, a warning that never blocks, and the next
checkpoint finishes the rename. Until then the pending file is the session's
text for every reader: `verify` enforces its constraints, and the brief,
SessionStart, the session commands and the MCP tools read it. Putting an
older `.ctx` back beside it therefore switches nothing off. Any other
mismatch, an edited `.ctx` beside a genuine pending file included, is still
`LEDGER_TAMPERED`. A
pending file the journal never committed is renamed to
`session-<id>.ctx.aside-<sha256>` and kept until `ctxpack retention`
removes its session. Commit pending files with the ledger; do not ignore them.

A journal row that was itself cut in half, for example by a full disk, is not
covered. It is still reported as `LEDGER_TAMPERED`, also after the next
checkpoint, because nothing on disk tells it from an edit. While the half row
is still the last line and not committed to Git, delete it and run the
checkpoint again.

The journal row commits the rest of a checkpoint too. The new gist waits as
`session-<id>-gist.md.pending`, and the new rows wait inside `events.jsonl`,
beside the session's older rows, with a `journal_prev` key that names the
journal row they need. Until that row exists no reader counts them, so a
killed checkpoint cannot supersede or retract a rule. Once it exists every
reader counts them in place of the older ones. The next checkpoint puts them
in place, or drops them when the row was never written. An event row with a
`checkpoint` value that no journal row of its session records is ignored. A
row without a `checkpoint` value still counts, as does any row of a session
journalled before rows held a `sha256`.

The chain makes silent edits, rewritten history, and unrecorded
deletions visible. An edited session file can still pass if someone
also appends a valid row with its new hash. That append is visible in
the PR diff. The transcript that could disprove the new row usually
lives outside the repository, and the chain has no external signature.

The chain covers the session files. Verify does not check the gists, and it
stops when `events.jsonl` cannot be read. What the rows of that file say is
checked only as described next.

### Event rows that retire a fact

A `fact_retracted` or `fact_superseded` row that someone adds to `events.jsonl`
by hand can retire a rule in the brief of everyone who pulls it. Verify itself
still compares decisions with that rule. No hash covers the file, but a
checkpoint writes each such row together with the session file. So for every
such row at the head that neither the base nor a fork point has, verify looks
for the same withdrawal in the row's own session: the same fact, the same
replacement, and a turn that is not earlier than the row's. It reads the session
file, or the times in the journal when the file is gone. A row without one is
reported as `RETIREMENT_UNPROVEN`, a warning at `events.jsonl`, with one of two
messages:

- `the text of its session does not say so`: the session file is there, the
  journal names its hash, and it holds no such withdrawal. No checkpoint writes
  this. Look at who added the row.
- `its session has no text or journal record to check that with`: nothing proves
  the row, and nothing says it is false.

The second message can be about an honest ledger. Versions before 1.5.0 did not
record in the journal what a session withdrew. When such a version saved a
session and `ctxpack retention` deleted its file in the same range, its rows
cannot be checked. Rows that the base has already are never reported. Version
0.5.0-rc1 could also write two sessions to one file, and the rows of the one
that was overwritten get this message.

A session whose file is gone also states its facts only in `events.jsonl`. When
such a row is removed or changed, a withdrawal from before it can count again
and retire the rule. A single added row with a `journal_prev` key can do this,
because it takes the place of all rows of its session. So verify also compares
those rows with the fork point. Only a checkpoint of the session changes them,
and that adds a row to the journal. Without one, the same code says
`event rows that state facts are gone or changed without a checkpoint`, with the
number of rows and the session.

The code does not block. To make it block, name it in `--block`, `ctxpack.toml` or
`blocking_codes`. That also blocks the messages that something cannot be
checked, a linked ledger included. ctxpack 1.5.0 and older reject a contract that names it.

At the head, `events.jsonl` and `checkpoints.jsonl` must be regular files in git
and the ledger directory must be a directory. For a symbolic link git holds only
the name of its target, while a checkout reads the target, so verify would check
other bytes than your sessions read. The directories above the ledger, such as
`.claude`, count too, and so does a submodule in the place of one of them.

- `LEDGER_TAMPERED`: the base or a fork point has a ledger there, and the pull
  request puts a link or another special entry in its place. Or it points a link
  elsewhere that led to a ledger. That is known when git has a ledger at the old
  target, or when you named this ledger with `--ledger-dir`.
- `RETIREMENT_UNPROVEN`, with the message `the ledger is reached through a link or
  another special entry, so verify cannot check it`: a link that the base or a
  fork point has too, or a new one where no ledger was, when git has a ledger
  behind it or you named this ledger. It may be there on purpose, so this is a
  warning about the check, not about the pull request, and it comes on every run.
- Nothing: git has no ledger there, with or without the link, and you did not name
  one. A `.claude` link to shared settings, or a submodule there, is fine, and so
  is a new target or commit for it. With `--ledger-dir` for another ledger, the
  default `.claude/ctx` is only looked at when git has a ledger in it.

Links are followed inside the repository only. An absolute target, one above the
root and what is in a submodule cannot be seen in git. A `.claude` link to such a
place is therefore not reported, even if your ledger is there. Name the ledger
with `--ledger-dir .claude/ctx` to get the warning. Changes to what a link points
to are not checked, so review them, or commit a real directory. `--ci` still
reports a linked ledger directory on the base as `LEDGER_UNAVAILABLE`, and a
linked `checkpoints.jsonl` is still `LEDGER_TAMPERED`, because it can't be read
as a journal.

What it does not see:

- A forged session file together with a journal row that has its hash.
- A forged journal row for a session whose file `ctxpack retention` deleted. The
  journal is then all there is to ask, so that row and a forged event row are
  enough, without a session file. The same row also excuses changed statements.
- A forged journal row alone, when some line already withdraws an id that is not
  the rule's. Its `renamed` field can say that this id is now the rule's. No event
  row is added then, and the session file may stay as it is.
- A row that is on the base already.
- Another reason in a genuine row, or an earlier turn. Neither retires more.
- An added `fact_asserted` row for a session whose file is gone. It can make a
  retired fact current.

A journal row can only be appended, so each of these forgeries shows in the diff.
Verify cannot tell such a row from a real one: the chain has no signature, and
only the transcript could disprove it.

Review changes to `events.jsonl` and `checkpoints.jsonl` in the diff.

## Parallel pull requests

Two branches that each commit `.claude/ctx` both append to the same journal.
Once one of them merges, the other conflicts in `checkpoints.jsonl`,
`events.jsonl` and `latest-gist.md`, and verify reports `journal rewritten`.
That is not tampering, but verify cannot tell: the journal must begin with every
row of the base. Keeping both sides, or your own side, stays `LEDGER_TAMPERED`,
also after another checkpoint.

What works is to take the base's whole ledger directory, then save the branch's
sessions again on top of it. The commands below use `origin/main` as the base.

First list the sessions the branch recorded. Do this before a rebase:

```bash
git fetch origin
git diff --name-only origin/main...HEAD -- '.claude/ctx/session-*.ctx'
```

The transcript of `session-<id>.ctx` is `<id>.jsonl`, for Claude Code under
`~/.claude/projects/<project>/`. The restore below also drops what the branch
changed by hand in `.claude/ctx`, such as `plan.md`, so copy that first. If
`git status` lists changes under `.claude/ctx`, commit them before you start.

### Merge

The merge stops on the ledger. Resolve conflicts in other files as usual before
the commit; the restore settles the ledger.

```bash
git merge origin/main
git restore --source=origin/main --staged --worktree -- .claude/ctx
ctxpack checkpoint --transcript <id>.jsonl
git add .claude/ctx
git commit --no-edit
```

Run the checkpoint line once for each session in the list, oldest session first.
The list is sorted by session id, not by time. The session saved last is the
newest one in the journal, and its gist becomes `latest-gist.md`.

### Rebase

```bash
git rebase origin/main
```

Each time it stops on `.claude/ctx`, resolve any other files as usual, then run
these three lines. Repeat until the rebase ends. Without the first line, the
restore fails with `is unmerged` when the branch committed a session more than
once.

```bash
git rm -rfq --ignore-unmatch -- .claude/ctx
git restore --source=origin/main --staged --worktree -- .claude/ctx
git rebase --continue
```

Then save the sessions again, once for each, oldest first:

```bash
git restore --source=origin/main --staged --worktree -- .claude/ctx
ctxpack checkpoint --transcript <id>.jsonl
git add .claude/ctx
git commit -m "Save the session ledger again"
```

### Revert of a merged pull request

A revert also takes journal rows away, so keep the base's ledger and revert
only the rest. No transcript is needed. For a squash merge, leave out `-m 1`.
The revert reports conflicts in the ledger if a later pull request saved one; the
restore settles them. Resolve conflicts in other files before the commit.

```bash
git fetch origin
git switch -c revert-change origin/main
git revert --no-commit -m 1 <merge-commit>
git restore --source=origin/main --staged --worktree -- .claude/ctx
git commit -m "Revert the change"
```

On a branch made by GitHub's Revert button, the restore and commit lines are
enough.

The ledger still holds the decisions of the reverted change. Withdraw each one
in a session with `Retracted: <fact_id> - <reason>`. If the revert removes a
file that the ledger names, `STALE_IDENTIFIER` fires. The retraction alone does
not clear it, because the ledger also stores the path as a fact of its own. State
the removal in the same session, one line for each such file:

```text
Decision: remove src/cache_store.py because it is no longer used.
```

Merge a pull request with that session's ledger first. Then make the revert from
the new `origin/main`, because verify reads the facts from the base.

Failed approaches and unmarked decisions that name the file count too. To find
them, make the revert locally first and run
`ctxpack verify --range origin/main..HEAD --format json`, then also retract
every `fact_id` that `STALE_IDENTIFIER` names.

### When the transcript is gone

Leave out the checkpoint line. In a rebase, leave out the last block too, unless
`git status` shows a change after its first line. Verify then passes, but the
branch loses that session's record: its decisions, constraints and failed
approaches, and its `Supersedes:` and `Retracted:` lines, so what those withdrew
is current again. The old text is still in the branch's earlier commits. Do not
copy the session file back without its journal row, because that is
`LEDGER_TAMPERED`. State what still matters again in a new session and save
that one.

### Simpler: keep the ledger out of feature branches

If parallel work is common, do not commit `.claude/ctx` from feature branches:

```bash
git add -A -- . ':(exclude).claude/ctx' ':(exclude).claude/ctx.ctxpack.lock'
```

The second path is the lock file that a checkpoint leaves beside the directory.
It never needs a commit, so you can also list it in `.gitignore`.

To take a ledger that is already committed off a branch, restore the version it
started from:

```bash
git restore --source=origin/main...HEAD --staged --worktree -- .claude/ctx
git commit -m "Leave the session ledger out"
```

Save the sessions in a separate pull request from a fresh `origin/main`, with
only one such pull request open at a time.

- Verify still checks each pull request against the ledger on the base, and
  still compares the `Decision:` lines in its commit messages and body.
- Verify does not see what the branch's own sessions recorded. A new constraint
  there protects nothing until the ledger pull request merges, and a decision
  that is not repeated in a commit message or the body is not compared.
- Git refuses to merge or switch while uncommitted ledger changes are in the
  way. Undo them with `git restore .claude/ctx` and `git clean -fd .claude/ctx`,
  then save the session again. Do this only while the transcript exists. It
  also removes what you wrote there by hand and did not commit.

To check any of these results:

```bash
ctxpack verify --range origin/main..HEAD --block LEDGER_TAMPERED
```

## Base-commit governance

`verify` reads an in-repository `--contract` and `ctxpack.toml [verify] block`
from the named base commit. The head and working tree cannot change those
inputs. If the base has no `[verify] block`, the contract's blocking codes
apply unless the command supplies `--block`. No contract is selected when
`--contract` is omitted.

With a contract in use, the implicit one-way paths are
`.ctx/contract.json`, `.ctx/contract.toml`, `.ctx/plan.md`, `.ctx/plan.json`,
`ctxpack.toml`, the selected contract path, and the base contract's optional
`ratifiers_file`. Each of these paths touched in the range produces `ONE_WAY_PATH_TOUCHED`,
including changes reverted later in the range.
Merging the base into the branch is not a touch when the merge holds the
version git gives without a conflict. A merge that keeps the branch's old
version over the base's edit is a touch, however often the two were merged.
PR-body acknowledgements still apply to contract-declared one-way paths.

To waive the implicit findings, configure `ratifiers_file` with a
repository-relative SSH `allowed_signers` file. The last commit touching
an implicit path, or a later commit that includes all of the touches in
its history, must have a valid SSH signature and a Git trailer such as
`Ratifies: .ctx/plan.json, ctxpack.toml`. The trailer must cover every
implicit path touched in the range. Verification uses the allowed signers
from the base commit. A ratified finding remains visible in the report.
Without a base signers file, no implicit finding can be waived.
Versions through 1.3.0 reject contracts that contain `ratifiers_file`.

Under `--ci`, an explicit contract missing at both refs emits the blocking
`CONTRACT_MISSING_AT_BASE` finding. A contract introduced at head is an
implicit one-way change. To try uncommitted contract or configuration edits,
run locally with `--local-uncommitted`. Reports identify a disk contract
with `contract_source: "disk"`. Combining that flag with `--ci` or supplying
an external contract path in CI exits 2.

## GitHub Actions evidence

In CI mode, a base contract can opt into verified test evidence with:

```json
{
  "required_checks": [
    {"workflow": ".github/workflows/ci.yml", "job": "ci-required"}
  ]
}
```

Both names match exactly. Verify selects runs for the range head SHA and
the configured workflow path, ignoring the API's `@ref` suffix. It takes
the highest run number and then the highest attempt. The named job must
be completed with a success conclusion. Verify reads one snapshot and
doesn't wait for a job to finish. An incomplete response fails closed.

In this mode, GitHub Actions supplies the test evidence. A pending, missing
or unsuccessful job emits `VERIFIER_EVIDENCE_MISSING`. Unavailable API
evidence emits `EVIDENCE_UNAVAILABLE`. Green claims or verifier lines in the
PR body without passing Actions evidence emit `UNVERIFIED_CLAIM`. These
findings block even when omitted from the contract's blocking list.

`--evidence-json FILE` supplies recorded responses and bypasses HTTPS. Its
`runs` object holds the Actions `workflow_runs` array. Its `jobs` object maps
string run IDs to their individual Actions job responses.

```json
{
  "runs": {"workflow_runs": [
    {"id": 42, "path": ".github/workflows/ci.yml", "head_sha": "<full head SHA>",
     "run_number": 7, "run_attempt": 1}
  ]},
  "jobs": {"42": {"jobs": [
    {"name": "ci-required", "status": "completed", "conclusion": "success"}
  ]}}
}
```

Without a recording, supply `GITHUB_TOKEN` with Actions read permission.
GitHub sets `GITHUB_REPOSITORY` on hosted runners. Without `--ci`, or when
the field is absent or empty, verify uses its existing prose rules and
makes no API requests. Older ctxpack versions reject `required_checks`.

Under `--ci`, a base contract that sets `require_verifier_evidence: true`
without `required_checks` fails closed. A prose `verifier:` line is not
evidence in CI mode, and there is no job to confirm it against, so verify
emits `EVIDENCE_UNAVAILABLE` with evidence `required_checks not set`, which
blocks. It makes no API request. Before this change that configuration
accepted the prose line under `--ci`. Without `--ci` it still does.

### Workflow snippet for rollout R2

In the workflow that owns `ci-required`, add a downstream verify job after
upgrading the installed ctxpack. The checkout must include the PR base and
head commits. This is the job fragment for that rollout. It passes the pull
request description, because an acknowledgement or a `verified-sha:` line is
read only from there. With `edited` among the event types, an edit of the
description runs the whole workflow again.

```yaml
verify-evidence:
  needs: [ci-required]
  if: always()
  runs-on: ubuntu-latest
  permissions:
    contents: read
    actions: read
  steps:
    # Check out the PR history and install the new ctxpack wheel here.
    - name: Verify using Actions evidence
      env:
        GITHUB_TOKEN: ${{ github.token }}
        BASE: ${{ github.event.pull_request.base.sha }}
        HEAD: ${{ github.event.pull_request.head.sha }}
        PR_BODY: ${{ github.event.pull_request.body }}
      run: |
        printf '%s' "$PR_BODY" > "$RUNNER_TEMP/pr_body.md"
        ctxpack verify --ci --range "$BASE...$HEAD" \
          --contract .ctx/contract.json --pr-body "$RUNNER_TEMP/pr_body.md"
```

## Verifier evidence

`require_verifier_evidence = true` asks the PR body for an unfenced
attestation. The label is case-insensitive. A passing status is
`pass`, `ok`, `passed`, or `green`. Accepted forms:

```text
verifier: <command> | pass | <head-sha>
verifier: <command> pass @ <head-sha>
verifier: <command> pass (<head-sha>)
verifier: pass <head-sha>
verifier-cmd: <command>
verifier-result: pass <head-sha>
```

The SHA is required. It must be at least 7 hex characters and a prefix
of the head commit. A missing, shorter, or mismatched SHA emits
`VERIFIER_EVIDENCE_MISSING`. When `verifier_command` is set, it must
match the command segment (the first `|` field, or the text before the
status) as a whole shell token or a contiguous token sequence.
`verify` matches `verify` and `verify -q`. It does not match
`notverify` or `my-verify-fake`. The label and its value stay on the
same line. Lines that still contain `<` or `>` are template
placeholders and are not attestations. A miss emits
`VERIFIER_EVIDENCE_MISSING` with severity `error`. The code blocks
only when it is in the blocking list. Omitting the PR body fails
closed (the finding is `missing`).

## One-way paths

`one_way_paths` is a list of globs for irreversible surfaces
(`migrations/**`, `schema/**`, `**/drop_*.sql`). `ctxpack verify`
compares them to the merge-base diff, in which a renamed file counts
under both its old and its new name. A match emits
`ONE_WAY_PATH_TOUCHED` with severity `error`.

For contract-declared paths, that code blocks even in report-only mode (an empty blocking list, or
a list that names other codes). It stops blocking only when the PR
body has both an unfenced same-line `one-way-ack:` with a real reason
and a same-line `verified-sha:` of at least 7 hex characters that
prefixes head. A reason on the following line does not count. Stub
reasons do not count: angle brackets, whitespace, punctuation only
(`-`, `.`, `--`), and the words `todo`, `tbd`, `n/a`, `na`, `none`,
`placeholder`, and `reason`. The finding stays in the report with
severity `acknowledged` in place of `error`; the acknowledgement removes
the block. Rows without a valid acknowledgement keep severity `error`.
Implicit governance paths (the `.ctx` contract and plan files,
`ctxpack.toml`, the selected contract and its ratifiers file) are never
waived by `one-way-ack:` and keep severity `error`.

Globs strip one leading `./` and nothing else. `.github/**` matches
`.github/workflows/ci.yml` and does not match `github/x.yml`.

## Attestation SHA

`verified-sha:`, `attested-sha:`, and `head-sha:` (plus any contract
`attestation_sha_patterns`) are read from the PR body. The label may be
in bold or italics and the SHA in backticks, so a wrong SHA written
that way is reported too. A stated SHA matches the
range when any of these is true:

- it is a hex prefix of the range head, including a short prefix of
  that commit
- it resolves to a commit whose tree is the same as the range head,
  such as a squash merge or a cherry-pick of the identical result
- it resolves to a commit that introduces the same normalized patch
  against the named base as the range head does, such as a rebase onto
  a moved base, or a synthetic merge commit versus the branch tip

The normalized patch drops index lines and hunk line numbers so a
replayed change still matches, and it keeps added, removed, and context
lines. A later commit that changes the patch still emits
`ATTESTATION_SHA_MISMATCH`. When the stated SHA is an earlier commit in
the range itself (on the branch, not already in the base), the message
reads `attestation SHA names an earlier commit on this branch; stale,
recheck`. The code, severity, evidence and blocking are unchanged; only
the message names the cause. A SHA that does not resolve, and is not a
prefix of head, still emits it. `require_attestation_sha` still fails
closed when the body has no SHA.

The one-way waiver and `verifier:` evidence still require a hex prefix
of the range head. Those checks are unchanged.

`ctxpack onboard` creates or appends this block to
`.github/pull_request_template.md`. A re-run sees the markers and
does not duplicate them or replace other template text:

```markdown
<!-- ctxpack:attestation:start -->
verified-sha: <7+ char head sha>
verifier: <command> | pass | <head-sha>
<!-- ctxpack:attestation:end -->
```

## Base ledger

When `--ledger-dir` is omitted, facts come from `.claude/ctx` on the
named base commit (the current tip of `A` in `A..B`), not from the
merge base and not from the pull-request work tree. A supersession
that lands on the base branch after the pull request opened is
visible. Pass `--ledger-dir` to read a directory instead. Outside
`--ci`, a base commit with no `.claude/ctx` falls back to the work
tree. In `--ci`, a missing or unreadable ledger emits
`LEDGER_UNAVAILABLE` (severity `error`) and that code blocks even when
the blocking list omits it. The evidence is `missing` or `unreadable`.

## Retracted decisions

`CONSTRAINT_CONFLICT` compares the `Decision:` lines in commit messages and the
pull request body with the constraints. When the base commit has a ledger, it
does not compare a decision that stands only in the ledger files the pull
request changes. Repeat such a decision in a commit message or the pull request
body.

Decisions in changed ledger files are compared only when the facts come from the
work tree: without `--ci`, on a base commit that has no `.claude/ctx`. Then a
`Decision:` line counts in bold or with a scope too. The aliases `Verdict:`,
`Conclusion:` and `Confirmed:` are not compared, although the brief shows them
as decisions. A `Retracted:` line clears a decision that was written in bold or
with a scope, such as `**Decision:**` or `Decision (step 4 only):`. A plain
`Decision:` row still counts after a retraction.

- In one session, the later turn counts. In one message, a retraction counts as
  later than the same decision stated beside it, whichever line comes first.
- Across sessions, the recorded message times count, with a pinned `--as-of`
  date too. A checkpoint records when its session last stated each decision,
  constraint and failed approach, once per statement (`said_times` in
  `checkpoints.jsonl`). So it does not matter when or in which order the
  sessions were packed, as by `ctxpack backfill`: a copy said before the
  retraction does not reopen the decision.
- Where the ledger has no time for the statement, as in rows of an older
  version, a last checkpoint before the retraction, by clock time, proves that
  the retraction came last. The `ts` of a row without a clock time is the time
  of its last message, or with `[capture] unmarked` of its first one. It can
  show that a statement came after a retraction, never the opposite.
- Where the times do not settle it, a retraction clears the decision when its
  session was first checkpointed after the checkpoint that held the statement
  and every later repeat of it. A decision without a recorded time that was
  stated again after the retraction, but packed before it, therefore stays
  cleared until its session is checkpointed again. A damaged journal row before
  that point could be an earlier checkpoint of any session, so then this proves
  nothing.
- A session keeps one row for a decision it states more than once, dated by the
  first marked line. When a marker line states it again after that session
  withdrew it, the row also records that turn (`RESTATED-TURN`), so the decision
  is open again. A quote does not reopen it. A ledger from a version without
  that field leaves it cleared until the session is checkpointed again.
- Such an older ledger does not say either which statement of a decision had
  the `Supersedes:` line, when the decision was stated more than once. The line
  names the id of the decision it replaces, so where only this session holds
  that one, the line came after its first statement. That settles the usual way
  to go back to a choice. Where a decision may have been stated after the line
  that replaced it, the order is not proven: it is open, with the note below.
- An older ledger dates a repeated `Retracted:` line by its first turn once the
  session file is gone. A decision that another session stated between the two
  is then open, and no note says so.
- A new checkpoint of the session corrects all of this while its transcript
  exists.
- A session whose file `ctxpack retention` deleted, or whose file cannot be
  read, still counts, with its statements and its withdrawals: `events.jsonl`
  says what they were and the journal says when. Every reader takes the same
  rows from there, so all give the same answer.
- While any row of `checkpoints.jsonl` is damaged, a session without a readable
  file is in doubt: the damaged row may have been its last one. No order with
  that session is then proven, whether it stated the decision or withdrew it.
  So each decision that only it retracted or replaced becomes current again,
  with the note below, for as long as the damaged row is there.
- When a session file is not the one that the last readable row of its session
  names, because it was edited or that row is damaged, the recorded times do not
  prove an order for it. The order of checkpoints still can, but not against the
  recorded times.
- In every other case the order is not proven and the decision stays open. A
  resumed session that retracts a decision from a newer session is such a case
  when the transcript or an older ledger has no message times.
- A decision has another id when a newer version reads its transcript to another
  text or kind, for example with a secret masked. A line that names the old id
  still applies: the checkpoint that changes the text records old id and new id
  in its row of `checkpoints.jsonl` (`renamed`, ids only). Then the rules above
  decide, for the copies in the sessions that made this change. A copy that was
  never stored under the old id is not withdrawn.
- That needs the previous session file, a statement at the same turn, and the
  same text but for Markdown, a sentence that was cut off, or a masked secret.
  Where more than one decision may be meant, or none, or where the session file
  is not the one its last row names, nothing is guessed: the line does not apply
  and the brief says so.
- When that file is missing, for example after `ctxpack retention`, or cannot be
  read, no text proves the match. The old ids then come from the session's rows
  in `events.jsonl` and `checkpoints.jsonl`, and the brief names each one that a
  line withdraws, with the new facts of the same turn. The decision stays open
  until you withdraw it by its new id.
- The id of a text that showed a secret, or of a text that is lost, is recorded
  only when some line names it already. A line that names it later is not
  followed, and nothing says so.
- Until a newer version has checkpointed every session that states a decision, a
  line with the new id does not reach a copy still stored under the old one.

A decision can name several `Supersedes:` targets, on one line each or on one
line (`Supersedes: <id1>, <id2> - reason`), where each gets the reason. The first is stored as
`SUPERSEDES-FACT-ID` with its reason. Each further one has its own numbered
fields (`SUPERSEDES-FACT-ID-2`, `SUPERSEDES-REASON-2`), and then every target
has its turn (`SUPERSEDES-TURN`, `SUPERSEDES-TURN-2`), so each is judged by
itself. Session files with one target are written as before. Version 1.4.0 reads
the first target from a session file and all of them from `events.jsonl`.
Its brief uses the session file only, so it can still list a second replaced
choice as current.

Version 1.4.0 also does not know that a fact got a new id. After this version
saves an old session again, a 1.4.0 brief can list a replaced or retracted
decision or constraint as current. When 1.4.0 then saves that session, this
version's brief can do so too, until this version saves it again. A CI job on
1.4.0 can also report `SUPERSEDED_STILL_IN_CODE` with the evidence `tp/1.7`,
which is a false alarm. Upgrade everyone who shares a committed ledger, and the
CI pin, together.

The same rule decides whether a `Supersedes:` line applies, and every reader
that says what is current uses it: the brief, both gists, `session resume`,
`session decisions`, `session why`, `session recall` and `ctxpack verify`.
`session timeline` and `session literals` list what a session said, not what is
current. The conflict lint is stricter: it needs
every session that holds the fact to end before the withdrawal, so a row can
stay open against a constraint that the brief no longer lists. Where no order
is proven, the fact stays current. The brief says so under "Supersession
unresolved", with the old ids that could not be followed. `session why`,
`session recall` and `session decisions` say so for each fact that they show and
that the line may mean, as does `session resume --session`. An old id for which
no fact is known is named by the brief, and by `session why` when asked for that
id. When two facts replaced each other and no
order is proven, both stay current. The brief lists recent sessions first by
their last checkpoint; that order plays no part here.

`session resume` and `session decisions` without `--session` leave out a fact of
the latest session that another session withdrew. With `--session` they show what
that session holds, so the fact stays, with `superseded_by` or `retracted` and
the reason, and `session resume` says the same above the stored gist. A fact that
`session decisions` leaves out is named in `changed_choices`, in `retracted`, or in
the `facts` of an entry in `conflicts`. `changed_choices` follows a choice through
later sessions: an entry whose new choice is not current either has
`superseded_by` or `retracted` too. Where a chain goes on, `leads_to` gives the
facts at its end.

`session why`, `session recall`, `session decisions` and `session resume
--session` name the session files and rows that they could not read. `ctxpack verify` refuses a session file it cannot parse, and an
`events.jsonl` with bytes that are not UTF-8 or a value too large for the JSON
reader.

## Superseded re-assertion

`SUPERSEDED_REASSERTED` (severity `warning`) fires when added diff
lines, the commit message, or the pull-request body restate a fact
the ledger marks superseded or retracted. It stays out of
`blocking_codes`. The matcher ignores negation and has no waiver, so
its false-positive rate has to be measured before it blocks.
`SUPERSEDED_STILL_IN_CODE` still looks for identifiers in the whole
changed file. This code looks for key terms on the added text and the
prose surfaces.

What a killed checkpoint left in the ledger directory is not added text:
pending files the journal did not commit, `.aside-<sha256>` files whose name
matches their bytes, and event rows still waiting for a journal row. No reader
uses them. Their text is checked once a checkpoint puts it in place. A file
with such a name anywhere else is checked as usual.

Some lines of the gists that ctxpack writes are not read either. This applies
to `latest-gist.md`, `project-gist.md` and `session-<id>-gist.md` (also while
it waits as `.pending`) directly in `.claude/ctx` or the selected ledger
directory. Verify renders the ledger at the head commit again and leaves out an
added line when it is, character for character, one of these:

- a line on a replaced, withdrawn or disputed fact, such as `- was: <old choice>`
- a line of the project gist

This hides nothing, because these lines only repeat the session `.ctx` files
and `events.jsonl`, and text added there is still read. A session that decides
the old choice again is reported on its `.ctx` file. A pull request can also
make an old choice current by removing rows, which adds no text. So a line that
states a fact retired on the base and current at the head is always read. Every
other line of a gist is read, so a decision typed into one by hand is reported.
A gist that another version of ctxpack rendered with other words is read in
full.

The matcher is deterministic. It casefolds text, drops fenced regions
in the message and the pull-request body, and sorts terms. A term is
a `[a-z0-9]` token of at least 4 characters that is not in a fixed
stopword list, or a backtick span that is one identifier (letters,
digits, `_`, `.`, `/`, `+`, `-`). Terms that also occur in the cover
text are removed. For a superseded fact the cover is the successor
text. For a retracted fact the cover is the text of the facts that
are still live. A plain term matches a token, so `sqlite_cache`
contains `sqlite` and `sqlitemode` does not. An identifier term
matches only as that whole string.

Known false negatives:

- A paraphrase that never uses a distinctive token does not match.
- Tokens shorter than 4 characters do not match.
- A term that also appears in the cover text is not distinctive. If
  the successor repeats the old term, restating it is missed. If the
  successor body is absent, the cover is empty and this subtraction
  does not happen.
- Deleted lines and unchanged lines are not added code.
- Fenced text in the message or the pull-request body is ignored.

Known false positives:

- The match is polarity-blind. `do not use SQLite` still matches
  `sqlite`.
- With an empty cover, ordinary words from the old fact match too.
- A 4 character token that is not a stopword can match (`path`,
  `hook`) when the cover does not contain it.
- Ledger field values (fact ids, session ids) are terms when they are
  not in the cover.
- A new session that uses an ordinary word of a replaced choice matches in its
  `.ctx` file, and again in its gist and in `latest-gist.md`.

## Milestone capture

Capture of a decision still requires a marker line. `ctxpack verify`
does not invent that line. A contract can require one on milestone
commits:

```json
{
  "require_milestone_capture": true
}
```

The default milestone line is `Milestone:` with a non-empty value.
`milestone_pattern` is an optional regex that replaces that line. An
invalid regex fails contract load. The check is off when
`require_milestone_capture` is false, including contracts that omit
the key, so an existing advisory rollout does not start failing.

A milestone commit that changes a non-doc path and whose message has
no unfenced `Decision:`, `Rejected:`, or `Supersedes:` line with a
non-empty value emits `MILESTONE_UNRECORDED` (severity `error`). That
code blocks while the contract enables the check. A doc-only commit
does not. Doc paths are `docs/`, `doc/`, `documentation/`, the
extensions `.md`, `.rst`, `.txt`, `.adoc`, and `.asciidoc`, and file
names whose stem is `readme`, `changelog`, `license`, `licence`,
`copying`, `authors`, or `contributing`. A marker or a milestone line
inside a fence does not count.

## File names that are not UTF-8

Git allows any bytes in a file name. A byte that is not UTF-8 is shown,
and matched against path globs, as `%` and two hex digits (`caf%E9.txt`).
The content checks still read the file, also when its name holds a newline. A file whose name really contains
`%E9` is a different file and is checked as well.

## Findings log

`ctxpack verify` writes nothing unless recording is requested.

```bash
ctxpack verify --range "$BASE..$HEAD" --record-findings
ctxpack verify --range "$BASE..$HEAD" --findings-log .ctx/findings.jsonl
```

`--record-findings` appends to `.ctx/findings.jsonl` under `--repo` (default: the current directory). `--findings-log PATH` records to that path and creates parent directories. A relative path is under `--repo`. Each finding is one JSON object with sorted keys and a trailing newline. The Python helpers are `append_findings` and `read_findings` in `ctxpack.agent.findings_log`. A corrupt line fails the reader and names the line number. `verify()` the function stays side-effect free; only the CLI records.

```bash
ctxpack lessons suggest
ctxpack lessons suggest --min-count 2 --format json
```

`ctxpack lessons suggest` groups the log by `(code, pattern)`. A group is listed when its `count` is at least `--min-count` (default 3, minimum 1). `distinct_heads` is the number of distinct non-empty `head_sha` values, so repeating one commit does not look like many commits. Output order is `(-count, code, pattern)`. The command prints a `contract_patch` for a person to review. It does not edit `.ctx/contract.json`. A missing log exits 0. A corrupt log exits 2 and names the bad lines.
