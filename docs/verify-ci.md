# `ctxpack verify` in CI

`ctxpack verify` checks a pull request range against the session ledger
and an optional task contract. The default is report-only: the process
exits 0 unless a finding code is listed in `--block`, in
`ctxpack.toml` under `[verify] block`, or in the contract's
`blocking_codes`.

JSON output uses sorted keys and `\n` newlines. The same range, body,
contract, and ledger produce the same bytes on every operating system.
Pass `--ci` when a missing or unreadable ledger must fail the job.
Without `--ci`, a missing ledger is an empty fact set.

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

`.github/workflows/ctx-verify.yml` runs `ctxpack verify` for pull requests
to `main` using `pull_request_target` and the base checkout. It has read
permissions for contents, pull requests, and Actions. The check is named
`CTX Verify / verify` and fails when the command exits non-zero. It installs
the published 1.4.0 wheel
from `https://github.com/cryogenic22/CTX.ai/releases/download/v1.4.0/ctxpack-1.4.0-py3-none-any.whl`
and checks sha256 `280aeb7ea571533ba6afd1f48acc7f68b3188b4bc2a0d9038d5069331d37fc19`.
The verify step passes `--ci`. The contract is `.ctx/contract.json`.

This repository's `blocking_codes` are the ones that mean the pull
request contradicts or bypasses the ledger, or the attestation check
cannot be read:

- `CONSTRAINT_CONFLICT`: a `Decision:` shares a phrase with a live constraint and is not resolved.
- `SUPERSEDED_STILL_IN_CODE`: a superseded fact's identifier appears again in a changed file.
- `STALE_IDENTIFIER`: a live fact names a path or symbol that is present at the merge base and missing at head.
- `ATTESTATION_SHA_MISMATCH`: a stated SHA is not a prefix of head, a commit with the same tree, or a commit that introduces the same patch against the named base.
- `VERIFIER_EVIDENCE_MISSING`: the verifier attestation is missing, short, or not a prefix of head. This contract does not set `require_verifier_evidence`, so the code does not fire until that flag is on.
- `LEDGER_UNAVAILABLE`: `--ci` found the named base commit's `.claude/ctx` missing or unreadable. The workflow passes `--ci`, and this code is in `blocking_codes`, so that case exits 1.

Left non-blocking:

- `SUPERSEDED_REASSERTED`: added text restates a superseded or retracted fact. The matcher ignores negation and has no waiver, so its false-positive rate has to be measured before this code blocks.
- `UNRECORDED_MARKER`: a marker line is not in the ledger yet. That is informational, including a new `Rejected:` line.
- `UNVERIFIED_CLAIM`: a test claim lacks evidence or says tests were not run. That is not a ledger contradiction.
- `CONTRACT_RULE_VIOLATION`: a path, vocabulary, or flag rule failed. This contract sets none of those fields.
- `VERSION_PIN_DRIFT`: a pinned version string does not match a changed file. This contract sets no pins.
- `MILESTONE_UNRECORDED`: only when a contract sets `require_milestone_capture`. This repository's contract does not.

`ONE_WAY_PATH_TOUCHED` blocks independently of `blocking_codes`. A PR-body acknowledgement can waive declared paths. Implicit governance paths require SSH ratification. `LEDGER_UNAVAILABLE` is in `blocking_codes`. With `--ci`, a missing or unreadable ledger exits 1.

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
when the head links have been recomputed. Session file hashes normalize
line endings, so a CRLF working checkout can still match an LF ledger.
A retention receipt can account for a deleted session file.

A failed check emits `LEDGER_TAMPERED`. It blocks when a contract is in
use or when included in `--block`. `ctxpack brief` warns on stderr and
continues to print its normal output. Use `ctxpack brief --strict` to
return exit 1 and suppress stdout on an integrity failure. SessionStart
records the failure and prepends a budgeted warning to the injected
brief while keeping the hook fail-open.

The chain makes silent edits, rewritten history, and unrecorded
deletions visible. An edited session file can still pass if someone
also appends a valid row with its new hash. That append is visible in
the PR diff. The transcript that could disprove the new row usually
lives outside the repository, and the chain has no external signature.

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

### Base verification and CI evidence

`CTX Verify / verify` uses GitHub's base workflow and default checkout on
`pull_request_target`. It fetches the event head as Git objects, verifies
the fetched SHA, and keeps the working tree on the base branch. It installs
the pinned wheel into an isolated environment and sends the report to the
step summary. The PR number and SHAs enter through environment variables
and are validated before use.

Both jobs obtain the current body and head through `scripts/ci_pr_state.py`.
The reader preserves the body's UTF-8 bytes and rejects a stale event head.
A re-run therefore sees a body edited since the original run and rejects
an event whose head has moved.

`CI / verify-evidence` runs after `ci-required` on pull requests using the PR
copy of `ci.yml`. A PR can edit that job. Base verification reports declared
workflow edits as `ONE_WAY_PATH_TOUCHED`, which a PR-body acknowledgement
can still waive until R3. The two jobs carry the same published wheel pin.
The current contract has no `required_checks`, so the downstream job
exercises the wiring and continues to enforce the other blocking findings.

GitHub's default policy can block this event in public repositories. Before
merging the trigger change, the repository owner must confirm that the
Actions event policy permits `pull_request_target` for
`ctx-verify.yml`. Any allow policy should be scoped to that workflow file.
After merge, the owner runs the disposable PR checks in issue #68 before
using the check for branch protection or proceeding with R3.

GitHub describes how the default-branch checkout works and why later
execution of fetched PR content would cross the trust boundary.
[Securely using pull_request_target](https://docs.github.com/actions/reference/security/securely-using-pull_request_target)

GitHub recommends a different event for workflows that build or run PR
code. Its security reference recommends passing untrusted expressions
through environment variables and pinning actions to full commit SHAs.
[Events that trigger workflows](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#pull_request_target)
[Secure use reference](https://docs.github.com/en/actions/reference/security/secure-use)

GitHub Security Lab explains the risks of combining privileged events
with PR execution. GitHub's changelog documents the default public-repository
event restrictions.
[Preventing pwn requests](https://securitylab.github.com/resources/github-actions-preventing-pwn-requests/)
[Workflow execution protections](https://github.blog/changelog/2026-09-17-workflow-execution-protections-in-github-actions-generally-available/)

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
compares them to the merge-base diff. A match emits
`ONE_WAY_PATH_TOUCHED` with severity `error`.

For contract-declared paths, that code blocks even in report-only mode (an empty blocking list, or
a list that names other codes). It stops blocking only when the PR
body has both an unfenced same-line `one-way-ack:` with a real reason
and a same-line `verified-sha:` of at least 7 hex characters that
prefixes head. A reason on the following line does not count. Stub
reasons do not count: angle brackets, whitespace, punctuation only
(`-`, `.`, `--`), and the words `todo`, `tbd`, `n/a`, `na`, `none`,
`placeholder`, and `reason`. The finding stays in the report; the
acknowledgement removes the block.

Globs strip one leading `./` and nothing else. `.github/**` matches
`.github/workflows/ci.yml` and does not match `github/x.yml`.

## Attestation SHA

`verified-sha:`, `attested-sha:`, and `head-sha:` (plus any contract
`attestation_sha_patterns`) are read from the PR body. A stated SHA
matches the range when any of these is true:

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
`ATTESTATION_SHA_MISMATCH`. A SHA that does not resolve, and is not a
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

## Superseded re-assertion

`SUPERSEDED_REASSERTED` (severity `warning`) fires when added diff
lines, the commit message, or the pull-request body restate a fact
the ledger marks superseded or retracted. It stays out of
`blocking_codes`. The matcher ignores negation and has no waiver, so
its false-positive rate has to be measured before it blocks.
`SUPERSEDED_STILL_IN_CODE` still looks for identifiers in the whole
changed file. This code looks for key terms on the added text and the
prose surfaces.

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
