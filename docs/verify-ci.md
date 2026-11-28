# `ctxpack verify` in CI

`ctxpack verify` checks a pull request range against the session ledger
and an optional task contract. The default is report-only: the process
exits 0 unless a finding code is listed in `--block`, in
`ctxpack.toml` under `[verify] block`, or in the contract's
`blocking_codes`.

JSON output uses sorted keys and `\n` newlines. The same range, body,
contract, and ledger produce the same bytes on every operating system.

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
when the command exits non-zero. It installs the published 1.1.0 wheel
and checks the wheel sha256. The pin moves to the next release once the
pending verify fixes ship. The contract is `.ctx/contract.json`.

The 1.1.0 wheel's finding codes are the ten names in `FINDING_CODES`.
This repository's `blocking_codes` are the ones that mean the pull
request contradicts or bypasses the ledger, or the attestation check
the 1.1.0 docs describe next to that:

- `CONSTRAINT_CONFLICT`: a `Decision:` shares a phrase with a live constraint and is not resolved.
- `SUPERSEDED_STILL_IN_CODE`: a superseded fact's identifier appears again in a changed file. The 1.1.0 wheel has no separate rejected-alternative code.
- `STALE_IDENTIFIER`: a live fact names a path or symbol that is present at the merge base and missing at head.
- `ATTESTATION_SHA_MISMATCH`: a stated SHA is not a 7+ hex prefix of head. That is the 1.1.0 check. Later same-tree matching is not in this wheel.
- `VERIFIER_EVIDENCE_MISSING`: the verifier attestation is missing, short, or not a prefix of head. This contract does not set `require_verifier_evidence`, so the code does not fire until that flag is on.

Left non-blocking:

- `UNRECORDED_MARKER`: a marker line is not in the ledger yet. That is informational, including a new `Rejected:` line.
- `UNVERIFIED_CLAIM`: a test claim lacks evidence or says tests were not run. That is not a ledger contradiction.
- `CONTRACT_RULE_VIOLATION`: a path, vocabulary, or flag rule failed. This contract sets none of those fields.
- `VERSION_PIN_DRIFT`: a pinned version string does not match a changed file. This contract sets no pins.

`ONE_WAY_PATH_TOUCHED` is not in `blocking_codes`. The 1.1.0 wheel already exits 1 for it unless the body waives it. An unreadable ledger file is not a finding code. The CLI exits 2, and the job fails. A missing ledger directory is not a finding code either. The 1.1.0 wheel then loads no facts and can still exit 0.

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

That code blocks even in report-only mode (an empty blocking list, or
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
