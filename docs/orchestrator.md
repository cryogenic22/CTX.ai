# Orchestrator protocol

Cursor cloud agents do not run `sessionStart`. The brief is not injected
by the model, and a hook on that surface does not run at launch. The
process that starts the agent and the process that sends each later
message have to inject the brief. That process is the orchestrator.

The block below is a pure function of the ledger directory, the brief
settings the composer already loads, and the budget and unit. It has no
clock and no ack token. The code map is off, so a source edit outside
the ledger does not change the bytes. The first two lines are a fixed
banner and `head <sha256>`. Those lines stay the same across calls
while the hashed ledger files stay the same, which is what a provider
needs to reuse a cached prompt prefix.

## Commands

### `ctxpack prompt-wrap`

Prints the block on stdout. Errors go to stderr. Exit 0 means the
stdout bytes are the block and nothing else.

```text
<<<ctxpack-prompt v1>>>
head <64 hex chars>
omissions ["<record id>", "..."]
---
<ledger brief, code map off>
<<<end ctxpack-prompt>>>
```

`omissions` is a JSON array of record ids that did not fit, sorted.
An empty array is `[]`. `--ledger` defaults to `.claude/ctx`.
`--budget` and `--unit` match `ctxpack brief`.

### `ctxpack commit-ledger`

Stages the ledger directory and commits only that path. The message is:

```text
ctxpack: commit ledger

Ledger-Head: <same sha256 as prompt-wrap>
```

There is no timestamp in the message. A ledger with nothing new to
commit prints `commit-ledger: clean` and does not create an empty
commit. The sidecar lock file lives beside the directory
(`<ledger>.ctxpack.lock`), so this command does not stage it.

### `ctxpack status`

Prints recent rows from `<ledger>/hook-failures.jsonl`. Exit 0.
`--limit` is the tail of the file (default 20). `--format json` prints
sorted keys. A missing ledger prints a total of 0 and a warning on
stderr.

## Protocol

1. Launch. Run `ctxpack prompt-wrap` and prepend the block to the
   launch prompt.
2. Each reply. Run `ctxpack prompt-wrap` again and prepend the block to
   the next user message. Re-inject every time. A cloud agent does not
   keep the launch context on its own.
3. Each milestone. Run `ctxpack checkpoint` (or let `preCompact` / `stop`
   do it when the transcript file is readable), then
   `ctxpack commit-ledger`. The commit is the durable copy of the ledger.
4. CI. Run `ctxpack verify` on the pull request range. Run
   `ctxpack status` and read `hook-failures-total`. `status` is
   report-only. `verify` is the gate described in `docs/verify-ci.md`.

## Single writer

`events.jsonl` is a read-modify-write of the whole file. The checkpoint
journal is an append. Both take the ledger lock (`fcntl.flock` on
POSIX, `msvcrt.locking` on Windows) with a 5 second wait. If the wait
expires, the writer prints `ctxpack: ledger lock busy for 5.0s (<name>)`
and raises `LedgerLockTimeout`. Hooks still fail open, and that failure
is one of the status rows (`ledger_lock_timeout`).

`CTXPACK_DISABLE_LEDGER_LOCK=1` turns the lock off. That switch is for
the test that shows the lost update. Leave it unset for real runs.

## Hook failures

Hooks still exit 0 when they fail, so a broken ledger does not block
the session. The same failure appends one JSON object to
`hook-failures.jsonl`. The row has `schema`, `event`, `code`,
`category`, and `session`. It does not store exception text or a class
name. `ctxpack status` prints those rows.
