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
stderr. After the rows it names each ledger line that is damaged now, with
the file, the line number and what to do (`ledger_damage` in JSON).
`ledger_damaged` rows are in the total and get a count of their own
(`ledger_damaged_total` in JSON). They are not listed and do not use up
`--limit`, because each checkpoint adds one for each file and reason until
the damage is gone.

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

A hook or checkpoint whose stderr pipe is closed loses its messages, not
its work: the session is saved and the failure row is written.

## A damaged ledger line

A checkpoint reads past a line it cannot use and still saves the session.
The line keeps its bytes. Each checkpoint names the file and the line on
stderr and adds a `ledger_damaged` row to `hook-failures.jsonl`.

- `events.jsonl`: a line that is not UTF-8 or not a JSON object is not used.
  A retraction or supersession in it is not applied, and the message says so.
  SessionStart and `ctxpack brief` still give the brief, without that line.
  `ctxpack brief --strict` refuses, and so does `ctxpack verify` for a range
  whose base commit has bytes that are not UTF-8 in this file
  (`LEDGER_UNAVAILABLE` with `--ci`, exit 2 without). Both also refuse a
  value too large for the JSON reader, and both read past a torn row.
  `verify` takes its facts from the base, so it does not report such a line
  in the change that adds it.
- `checkpoints.jsonl`: the row still counts as damage. The next row's `prev`
  covers the damaged bytes, so `verify` reports `LEDGER_TAMPERED` before and
  after the checkpoint. Stopping instead would lose every later session.
- A session file or `protected.json` that is not UTF-8 is not used. When the
  damaged session file belongs to the session being saved, the checkpoint
  names it and then replaces it with one packed from the transcript. Gists
  are always written again, and damage in them is not reported.
- `ctxpack session recall` and `ctxpack session why` name, in the note beside
  a match, the damaged rows and the sessions they could not read: a retraction
  there may be missing from the answer. When recall finds nothing, it does not
  claim a search of the full ledger.
- Behind a damaged journal row, the order of checkpoints does not prove that a
  retraction came last. With a damaged row anywhere, no order is proven for a
  session whose file is gone or cannot be read. The fact then stays current and
  the brief names it (see [verify-ci.md](verify-ci.md), "Retracted decisions").
- `ctxpack.toml`: the checkpoint stops and names the line. Its `[capture]`
  rules decide what must stay out of the ledger. A hook records
  `checkpoint_failed`.
