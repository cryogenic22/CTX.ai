# Changelog

All notable changes to this project will be documented in this file.

## [Unreleased]

### Added
- `RETIREMENT_UNPROVEN` (warning, does not block unless you list it): `ctxpack verify` reports a row that a pull request adds to `events.jsonl` and that supersedes or retracts a fact, when the session it names does not say so. Before, such a row typed in by hand took a rule out of every session's brief and verify said nothing. Where the session file is gone and the journal has no record either, the message says that the row cannot be checked, not that it is false. The same code reports statements of a session without a file that disappear from `events.jsonl`, or change there, without a checkpoint of that session. A forged row in `checkpoints.jsonl` is not caught: together with a forged session file, together with a forged event row when `ctxpack retention` deleted the session file, or alone when it says that an id which some line already withdraws is now the rule's id. See "Event rows that retire a fact" in `docs/verify-ci.md`.

### Fixed
- `ctxpack verify` reports `LEDGER_TAMPERED` when a pull request puts a symbolic link or another special entry in the place of a committed ledger: its `events.jsonl` or `checkpoints.jsonl`, its directory, or a directory above it such as `.claude`. The same goes for a link to a ledger that is pointed elsewhere. Before, it read the name of the link's target, where a checkout reads the target. A link to a ledger that is the same on the base, or that replaces none, gives a `RETIREMENT_UNPROVEN` warning instead, which says that verify cannot check it. Without a ledger nothing is reported, so a `.claude` link to shared settings or a submodule there is fine.
- A row of `events.jsonl` whose session name holds half of a surrogate pair no longer stops the brief and `ctxpack verify` with an encoding error.

## [1.5.0] - 2026-12-24

### Before you upgrade

**`ctxpack verify` can fail a pull request that passed before:**

- A file renamed out of a one-way or forbidden path now counts as a change to the old path: `ONE_WAY_PATH_TOUCHED`, or `CONTRACT_RULE_VIOLATION` where that code blocks. A file moved in from outside `allowed_paths` reports its old name too (#104).
- A placeholder `one-way-ack` reason such as `todo` is rejected inside Markdown emphasis or backticks as well (#104).
- A wrong `verified-sha`, `attested-sha` or `head-sha` is reported as `ATTESTATION_SHA_MISMATCH` also when the label is bold or italic or the SHA is in backticks. A right SHA in those forms now counts (#104).
- **Behaviour change under `--ci`:** a base contract with `require_verifier_evidence: true` and no `required_checks` now fails closed with `EVIDENCE_UNAVAILABLE` (evidence `required_checks not set`), which blocks. Before, `--ci` accepted the prose `verifier:` line for that configuration. Outside `--ci` nothing changes. The R1 compatibility pin for that case (2G) is re-pinned to the new output.
- A constraint that was cut at "e.g." or "max." is stored whole once this version has checkpointed its session again, so more of it can raise `CONSTRAINT_CONFLICT` (#99, #107).
- Without `--ci`, when the base commit has no ledger, verify also compares the decisions in the ledger files that a pull request adds. Of those, a bold or scoped `Decision:` line, a `### Decision:` line and a decision whose reason mentions a failure can now raise `CONSTRAINT_CONFLICT` (#95, #99, #107). With a ledger on the base, only the decisions in commit messages and the PR body are compared, as before.
- A decision that was superseded or retracted and then stated again counts as open again, so it can block (#111).
- In `ctxpack verify`, a `Supersedes:` line that is quoted or inside a fence counts for nothing, bold marks or a second id are not a reason, and the line belongs to the marker line above it, also when that is `Confirmed:`, `Verdict:` or `Invariant:`. An override written that way no longer clears a `CONSTRAINT_CONFLICT` (#119).
- A decision withdrawn by a second `Supersedes:` line (#113), or by a line that 1.4.0 could not read, such as `**Supersedes:** <id> - reason` (#119), is now known to be withdrawn, once this version has checkpointed that session again. With `SUPERSEDED_STILL_IN_CODE` or `SUPERSEDED_REASSERTED` in `blocking_codes`, a pull request that still names it can block.

**What a session sees changes:**

- Only decisions and constraints stated on a marker line (`Decision:`, `Constraint:` or an alias) are shown as binding. A rule that was only ever written in prose now appears as unmarked and not binding. List those with `ctxpack session decisions --unmarked`, and state again, with a marker, any that must hold. Such a rule no longer raises `CONSTRAINT_CONFLICT`, and a decision in prose with a `Paths:` line no longer raises `SCOPED_PATH_TOUCHED`, so a pull request they used to flag now passes (#95).

**Existing ledgers:**

- Nothing is migrated. Files already written keep their text, their fact ids and any secret an older scanner missed; the new rules apply when a session is checkpointed again. Rotate a secret that is already in a committed ledger.
- The extractor stamp moves from `tp/1.6` to `tp/1.7` (#99) and the redaction receipt from `redact/v2` to `redact/v3` (#96).
- When an old session is checkpointed again, a fact whose stored text changes gets a new fact id. That is a sentence that was cut short before and no longer is (#99, #107), a `### Decision:` line, which loses its hashes (#99), a marked decision that was filed as a failed approach (#107), and a sentence in which the scanner now redacts something different, harmless text included (#96). A fact whose stored text stays the same keeps its id.
- A `Supersedes:` or `Retracted:` line that names the old id still applies: the checkpoint records old id and new id when it can prove the match. Where it can't, for example because `ctxpack retention` deleted the old session file, nothing is applied, the old decision is current again, and `ctxpack brief` names the old id under "Supersession unresolved" when a line withdraws it. Withdraw it by its new id, which `ctxpack session why` finds from the fact's words. A few cases give no message; see "Retracted decisions" in `docs/verify-ci.md` (#112).
- In a ledger from an older version, a withdrawn decision can show as current with a note where the order can't be proven, until its session is checkpointed again (#111).
- Version 1.4.0 can still read a ledger that this version wrote, but not everything in it. It does not know that a fact got a new id, so after this version saves an old session again, a 1.4.0 brief can list a replaced or retracted fact as current (#112). It also sees only the first `Supersedes:` target of a decision in a session file (#113). When 1.4.0 saves such a session again, it writes the old ids and the cut text back and drops bold withdrawal lines, so this version's brief can list a withdrawn fact as current too, until this version saves the session again. Upgrade everyone who shares a committed ledger, and the CI pin, at the same time.
- A CI job that still runs 1.4.0 can fail an unrelated pull request that commits ledger files, with `SUPERSEDED_STILL_IN_CODE` and the evidence `tp/1.7`. That is a false alarm: 1.4.0 takes the new extractor stamp of an old session for a name. Move the CI pin before the first ledger that this version wrote is committed, or in the same pull request.
- A conflict row clears only on evidence that a checkpoint records since #94, so an old retirement clears nothing until its session is checkpointed again.
- An event row left by a checkpoint that never wrote its journal row is now ignored, except in a session journalled before rows held a `sha256` (#101).

**What you may need to do:**

- Run `ctxpack onboard` again in every project. The conventions block in `CLAUDE.md` goes from v6 to v7, and `ctxpack onboard --check` reports the older block as stale until then. The old block told agents to write an abandoned approach as a `Decision:` line, which no longer reaches the do-not-retry list. The new one asks for `Dead end:` or `Rejected:` (#107, #117).
- If an earlier session used `**Supersedes:**` or `**Retracted:**` with the colon inside the bold, 1.4.0 ignored the line, and the old fact is still listed as current without a note. Save the session that holds the line again with `ctxpack checkpoint --transcript <file>.jsonl`. `ctxpack backfill` does not do it (#119).
- If you commit the ledger and several people or agents work in parallel, read "Parallel pull requests" in `docs/verify-ci.md`. Resolving a ledger conflict by keeping both sides is reported as `LEDGER_TAMPERED` (#114).
- Commit `*.pending` files in the ledger directory with the rest of the ledger, and do not ignore them (#101). Delete a stray `.ctxpack-*.tmp` file; if it is committed, it counts as a ledger change (#104).
- Fix a YAML file that now stops `ctxpack pack` with a line number. It uses syntax the parser cannot read; before, such lines could be misread or dropped without a word (#98). Packs of Markdown files are slightly larger, so pinned pack bytes change.
- If `onboard` or `install-hooks` prints a kept hook that does run ctxpack, delete that hook, or ctxpack runs twice (#102).
- If a script tests for exit code 2 from `ctxpack brief --strict`, change it: bytes that are not UTF-8 now give exit 1, like its other refusals (#108).
- If an older version left a second `.claude/ctx` in a subdirectory, name the project's ledger with `--ledger` when you read from there. The two are not merged (#97).

### Added
- `ctxpack verify --report-only` shows every finding, marks and counts those that would block, and exits 0. Exit 2 (could not verify) is unchanged, and in JSON the real verdict is `report_only.real_exit_code`. A run that read no ledger facts or had no contract now says so, on stderr for a plain run (#103).
- `ctxpack onboard --portable` writes hooks and an MCP entry with no path from this machine, so they can be committed. The hooks look for ctxpack in `python3`, the project's `.venv` and `venv`, and on PATH, always exit 0, and say "CTX is off" when it is missing. The MCP entry uses only `python3`. Not tried on Windows (#102).
- This repository's own pull request template has empty `Decision:` and `Constraint:` labels, which `verify` does not count, and a "What this does not prove" section (#102).
- SessionStart record check. The Claude Code SessionStart hook records Claude Code's `source` (`startup`, `resume`, `clear` or `compact`; any other value as `other`; none when the input has no `source`) as `trigger` in `injections.jsonl`, and `ctxpack session stats` counts it under `startup_injection.by_trigger`. When the transcript records at least one SessionStart context, the checkpoint journal row lists the timestamp and sha256 of each, never the text, plus the time of the last assistant turn; a transcript with none packs to the same bytes as before. `ctxpack session stats` pairs these with the hook's receipts in `startup_injection.transcript_check` as `seen`, `not_seen` or `cannot_tell`. A record pairs only with a receipt of the same text written at or before it and less than 10 seconds earlier, once, since an unchanged ledger repeats the same text at every start. Pairing pairs as many records as it can, and among the ways to do that each record, in time order, prefers the nearest earlier receipt. A receipt with an unpaired record of the same text stamped up to 10 seconds before it reads `cannot_tell`, not `not_seen`, to allow for clock skew, and so does a receipt in a session holding a record whose time cannot be read (no time zone, say) with the same text or an entry too broken to show its text (not a `[time, text]` pair, or a text that is not a string). The check reads Claude Code's own transcript format, which can change without notice, and `seen` does not mean the model read the text.
- Public-hygiene check for this repository: `scripts/check_public_hygiene.py` and `.github/workflows/public-hygiene.yml` scan only what a pull request adds (added lines of every file whatever `.gitattributes` says, ledger files included; NUL bytes outside an allowlist of binary types; new file paths; commit messages; the PR title and description) for home-directory paths with a real user name, root's home, Claude Code scratch paths, session links and ids, and private names compared only as HMAC-SHA256 keyed by the `CTX_HYGIENE_KEY` Actions secret (`.github/public-hygiene-names.hmac`; without the secret the name check reports itself unavailable). The gate code is read from the base commit. `ctxpack.core.artifact_privacy` gains `scan_public_line` and `private_name_hash`; the existing matcher is unchanged. It also catches a user name written as `~<name>/` or in the encoded directory form Claude Code uses for a project (#93), and reads files whose names git quotes, the names of empty files and submodules, and what each commit adds, not only the final diff, so a leak removed in a later commit fails until the branch is rewritten (#100). `AGENTS.md` lists the ordinary text that the name patterns also hit.
- Wording check for this repository: `scripts/check_wording.py`, run as one more step of the `public-hygiene` job and loaded from the base commit as the hygiene gate is, fails a pull request whose added lines, title or description use, as a whole word in any case, the verb or noun that says the agent received session context. Such text should say the hook emitted the context or the transcript recorded it. A name in code, such as a backticked dotted identifier, is not matched (#92). A line about something else passes with `wording-ok: <reason>` on it. Text already on `main`, a file only renamed, and commit messages are not scanned.
- `onboard --check` accepts the portable launch form for hooks and MCP: a bare interpreter name (`python3`, `python3.N`, `python`) with `-P`, in place of this machine's absolute path, and for hooks an optional fail-open tail, `|| true` or a single-quoted `|| echo '...'`. Any other text after `||` is rejected, except in the exact hooks that `onboard --portable` writes. The check still launches the command and compares the imported ctxpack, so a portable command whose `python3` cannot import ctxpack still fails it. This repository's own `.claude/settings.json` and `.mcp.json` now use that form, and its SessionStart hook prints one line when the hook cannot start, so a session without ctxpack shows that CTX is off.
- `ctxpack verify --coverage` adds a `What was checked` section listing every check, whether it ran, and which input was missing when it was skipped (no ledger, no `Decision:` lines, no contract field, no PR body, no `verified-sha` line, no test claim, no identifiers in live facts, no milestone commit, no `--ci`). A check counts as run only when its input exists, or when the contract requires that input and its absence is reported. Off by default; existing report bytes are unchanged.
- `CITED_TEST_MISSING` (warning, opt-in): with `check_cited_tests: true` in the contract, verify reports a PR body that names a test the head commit does not contain. Off by default. In a history replay on a private downstream repository it fired on 2 of 11 labelled problem PRs and none of 39 clean ones (in-sample). On 100 held-out PRs the pre-registered rule fired once, a false alarm on a cited test module; module stems now count as present, so that held-out set is no longer clean. Review probes found it false-fires on 3 of 5 honest bodies (a test promised in a follow-up, a moved test, a test in another repository) and misses 6 of 6 seeded false claims (a name present only in a code comment, a name without backticks, a claim on a line that says "Replaced").

- `docs/verify-ci.md` explains how parallel pull requests share a committed ledger, with tested steps for a merge, a rebase and a revert, and the simpler rule of keeping the ledger out of feature branches. The `chain break` and `journal rewritten` messages of `LEDGER_TAMPERED` point there (#114).

### Fixed
- `Supersedes:` and `Retracted:` lines are read in every form of a `Decision:` line, including `**Supersedes:** <id> - reason` with the colon inside the bold and ids in backticks, by the checkpoint and by `ctxpack verify`. Before, such a line was ignored without a word and the old decision stayed current. One line can name several ids: `Supersedes: <id1>, <id2> - reason`. The gist names a withdrawal line whose id it could not read (#119).
- `ctxpack session decisions` and `ctxpack session resume --session <id>` say when another session superseded or retracted a decision. Without a session, `session decisions` leaves such a row out and names it. `changed_choices` follows a choice through later sessions (#116).
- `ctxpack verify` no longer reports `SUPERSEDED_REASSERTED` on the lines that ctxpack writes into its own gists, such as `- was: <old choice>`. `UNRECORDED_MARKER` says when the marked fact is recorded in the pull request's own ledger but not yet on the base, and does not fire for a decision with inline code that the base ledger holds (#118).
- `ctxpack session ...` before the first checkpoint says that no checkpoint has run and names the command, and an unknown session id is called that. Both used to print `session_read_failed (unknown_exception)`. `ctxpack onboard` no longer leaves `.github.ctxpack.lock` in the repository root; delete a copy that 1.4.0 left. `ctxpack hook --help` exits 0 and writes nothing (#115).
- `ctxpack verify` no longer blocks these honest pull requests: a branch that is only behind the base ledger, a clean merge of the base's governance edits, a decision that repeats a constraint word for word, a superseded name that appears only in the ledger's own files, a path removed because a live decision orders it in one of the recognised forms, and a file name that is not UTF-8. Known gap: with a committed ledger, a removed symbol that only the ledger still names is not reported. See `docs/verify-ci.md` (#104).
- A checkpoint killed part way no longer leaves a ledger that reads as `LEDGER_TAMPERED`, and can no longer retire a rule. New text waits in `.pending` files until the journal row is written, and the next checkpoint finishes it or sets it aside. `verify` reports a committed but unfinished checkpoint as `LEDGER_PENDING`, a warning that never blocks. A journal row that was itself cut in half is still `LEDGER_TAMPERED` (#101).
- Marker lines are no longer cut at "e.g.", "i.e." or "vs.", or inside a short bracketed aside. After "max." or "min." a line also keeps a number that follows, so "never exceed max. 5 workers in the pool" is stored whole. Where a line is still cut at "max.", "min.", "approx." or "no." before a number, the gist names it and asks for it to be stated again (#107). `1) Decision:` and `### Decision:` are banked. `Supersedes:` binds to the nearest marked `Decision:` or `Constraint:` before it in the same message, and the gist names a target it could not record. Naming a gist heading or a harness tag no longer hides the rest of a reply, and a damaged transcript row is repaired or skipped and counted. A rule wrapped onto a second line can still be cut; keep it on one line (#99).
- A line marked `Decision:`, `Verdict:`, `Conclusion:` or `Confirmed:` is always recorded as a decision, also when its reason mentions a failure. Before, "cap retries at 3 because more didn't work" could be listed under "Failed approaches (do not retry)", and a `Supersedes:` line under it was lost. Use `Dead end:` or `Rejected:` for an approach that must not be retried (#107).
- The last word decides which facts are current, by one rule and with the same evidence for the brief, gists, `session resume`, `session why`, `session recall` and `ctxpack verify`. Stating a superseded or retracted fact again makes it current; before, the old withdrawal hid it for good. Recorded message times order sessions that ran side by side, and they still count after `ctxpack retention` deleted a session file. Where the order can't be proven, the fact stays current and the answer says so (#111).
- `Supersedes:` and `Retracted:` lines still apply after an upgrade that changes the id of the fact they name (#112).
- A decision or constraint keeps every `Supersedes:` target it declares, each with its own reason and turn. Before, only the first was stored, so going back to an earlier choice could leave both choices listed as current. `ctxpack verify` also reads every `Supersedes:` line under a decision in a commit message or PR description (#113).
- `ctxpack session recall` and MCP `ctx/session_recall` no longer deny a fact that an earlier session holds. When no session is given and the latest one has no match, they search the others, the most recently checkpointed first, and name the session that answered. They claim a search of the full ledger only when every part of it could be read (#110).
- The brief is no longer empty when there are hundreds of open constraints. It shows the first conflicts and changed choices, as many constraints as fit, how many more facts there are, and the command that prints them. A bad byte or row in `events.jsonl`, `plan.md` or `plan.json` costs only that row or file and is named on stderr. Facts that differ in an operator, a sign, a decimal point or a path separator are no longer merged as duplicates (#108).
- A line in `events.jsonl` that is not UTF-8, or that holds a number too large for the JSON reader, no longer stops every later checkpoint. The session is saved, the line is kept as it is and not used, and each checkpoint names the file and line on stderr. `ctxpack status` lists the damage. `ctxpack verify` and `ctxpack brief --strict` still refuse such a file. A line cut short is skipped and named on stderr, as before (#109).
- The conflict lint clears a row once a later fact provably superseded or retracted the decision or the constraint, with a reason. Anything it cannot prove stays open (#94).
- The redactor also catches secrets in JSON and dict keys, `PGPASSWORD`-style names, short passwords that hold a digit, `--password VALUE`, `curl -u`, Basic auth, URLs with a password and no user, and Stripe, npm, Hugging Face and Slack webhook formats. After a password or secret name, or `--password`, letters-only values under 16 characters stay readable, now also with punctuation after them, and some harmless text that holds a digit is redacted (#96).
- The Claude Code hooks keep one ledger when the agent changes into a subdirectory, and read commands find the project's ledger when the current directory has none. `ctxpack checkpoint` run by hand still writes where it is run (#97).
- `ctxpack pack` keeps fenced code, every CSV cell, top-level YAML lists and words that carry meaning in Markdown rules ("but", "to", "all", "may"), and prints a warning for most text it leaves out. `ctxpack session recall` prints the token estimator label as `estimator=`; before, it printed `token_estimator=` and its own redactor hid the value. `onboard` and `onboard --check` say when the `mcp` package is missing (#98).
- `onboard`, `install-hooks` and the Cursor installer replace or remove a hook only when it is known to run ctxpack. A hook that only mentions it is kept, and a removed hook that may have done other work is printed (#102).
- Gists of long sessions are trimmed in one pass, with the same output, so the ledger lock is held for less time. A checkpoint overtaken by a newer one of the same session reads the transcript again instead of replacing it, and a hook that could not get the lock leaves a row that `ctxpack status` shows (#105).
- The MCP server no longer stops with a `NameError` when the `mcp` extra is missing. Launched as a server (`python -m ctxpack.integrations.mcp_server` or `python -m ctxpack.integrations`) it prints one line naming the missing package and exits 1; imported, it raises `ImportError` with the same text.
- The selected ledger's own lock sidecar (`<ledger>.ctxpack.lock`, staged by `git add -A` after an honest checkpoint) no longer counts as outside `allowed_paths`. Any other file ending in `.ctxpack.lock` is checked as usual, and `forbidden_paths` still apply to the sidecar.

### Changed
- **Behaviour change:** the gists, the brief, `step-brief`, `session decisions` and `session resume` show only marked decisions and constraints as binding. Unmarked sentences stay in the ledger and are listed or counted apart; `ctxpack session decisions --unmarked` lists them. `ctxpack verify` compares decisions with marked constraints only, and only a marked decision to delete or rename a file clears findings about other facts (#95).
- The Claude Code SessionStart hook measures its output as Claude Code does, in UTF-16 units (`claude_len` in `ctxpack/cli/main.py`), as well as in the budget's unit, so a ledger dense in emoji or other characters outside the Basic Multilingual Plane stays inside the 9,000 too. It also raises a configured budget under 1,000 characters (250 tokens), `MIN_SESSION_START_BUDGET`, to that floor: a smaller budget printed the gap and integrity warnings without the `ctxpack session resume` line, or printed nothing at all. `ctxpack brief` and the Cursor hook are unchanged.
- The Claude Code SessionStart hook now emits at most 9,000 characters: it uses the lower of the configured brief budget and 9,000 characters (2,250 for a `tokens` budget). Claude Code replaces a hook's `additionalContext` over 10,000 characters with a file path and a 2,000-character preview, so a ledger that filled the default 12,000-character brief reached the agent only as that preview. Conflicts and changed choices still come first, and a gap or integrity warning shares the same 9,000 characters. The last line, inside the same 9,000 characters, points at `ctxpack session resume` for the full record. `ctxpack brief`, `ctxpack.brief()`, MCP `ctx/brief` and the Cursor hook keep the configured budget, 12,000 characters by default.
- SessionStart output (Claude Code and Cursor) and `ctxpack session resume` (CLI and MCP) replace, at render time, what the public-hygiene gate reports other than a private name: a home directory becomes `~`, a session scratch directory `<scratch>`, a session link `<session link>`, a session id `<session id>`, `~<name>` `~<user>` and an encoded project directory `<project dir>` (the last two in #93). `redact_public_text` in `ctxpack/core/artifact_privacy.py` uses the gate's own patterns. Ledger rows are never rewritten. `ctxpack brief` is not changed yet and still prints such paths from older ledger rows.
- A checkpoint pinned only by `CTXPACK_AS_OF` now writes the same reproducible journal row as `--as-of` (transcript `ts`, no `latency_ms`). `clock.pinned_as_of()` in `ctxpack/core/packer/clock.py` is the one place that says whether a pack is pinned: an explicit date, else `CTXPACK_AS_OF`, else none.
- `ctxpack checkpoint --as-of` now writes a reproducible journal row: `ts` is the transcript's last ISO-dated entry timestamp (the `--as-of` date when no entry has one) and `latency_ms` is left out, so two packs of the same transcript into clean directories give byte-identical `checkpoints.jsonl`. Packs without `--as-of`, which is every hook-driven live pack, keep a wall-clock `ts` and a measured `latency_ms`. A second pinned pack into the same directory still appends a chained row.
- `ctxpack verify` labels a one-way row that a valid `one-way-ack:` waives as severity `acknowledged` instead of `error`. The row stays in the report, and the test is the same one the waiver uses, so the label never claims more than the waiver grants. Unacknowledged rows and implicit governance paths keep severity `error`. Codes and blocking are unchanged.
- `ATTESTATION_SHA_MISMATCH` for a stated SHA that is an earlier commit in the range now reads `attestation SHA names an earlier commit on this branch; stale, recheck`. The code, severity, evidence and blocking are unchanged. Other mismatches keep the existing message.
- `.github/workflows/ctx-verify.yml` installs the published 1.4.0 wheel from the v1.4.0 GitHub Release, checks sha256 `280aeb7ea571533ba6afd1f48acc7f68b3188b4bc2a0d9038d5069331d37fc19`, and passes `--ci`. `.ctx/contract.json` `blocking_codes` includes `LEDGER_UNAVAILABLE`. `SUPERSEDED_REASSERTED` stays non-blocking.

## [1.4.0] - 2026-12-05

### Changed

- Verify reads the contract and `ctxpack.toml` `[verify] block` from the named base commit. Use `--local-uncommitted` to preview a working-tree-only `ctxpack.toml`. Implicit governance paths require SSH ratification against the base signers file. A PR-body `one-way-ack` still applies to declared `one_way_paths` until R3. The SSH ratification tests require `ssh-keygen`, and CI fails if it is missing. (#56, #57)
- Verify can require successful GitHub Actions jobs for the selected head and workflow. `--evidence-json` supports recorded responses. With `--ci`, it is refused when `GITHUB_ACTIONS` is exactly `true`. An empty or unset value, `1`, and `True` retain the prior behavior. (#58, #59, #62, #63)
- Checkpoints append hash-chained journal rows, and verify checks both committed ledgers and the exact base journal prefix. A chained row missing `sha256` emits `LEDGER_TAMPERED`. Legacy unhashed rows remain valid. (#60, #61, #62, #63)
- If session files exist without a checkpoint journal, `ctxpack brief` warns on stderr and keeps its normal stdout. `brief --strict` suppresses stdout and exits 1 on integrity failures. SessionStart logs the failure and prepends a warning to the injected context. (#60, #61)
- When two branches each append a checkpoint, merging the journals can produce a chain break reported as `LEDGER_TAMPERED`. A parallel-branch merge rule is still pending. Replacing a committed ledger file and appending a valid chained row with a matching `sha256` and a `prev` link covering the stored prefix passes this check. (#60, #61)

## [1.3.0]

### Added
- Opt-in capture keeps each labelled note whole, with its original label and exact text in the next brief. Capture also records hook context and session instructions with input provenance and exact SHA-256 deduplication. The JSON brief reports the hash and label of rows omitted by the budget. See [capture configuration](docs/session-memory-onboarding.md#capture-unmarked-context). (#52)

## [1.2.0] - 2026-11-28

### Added
- `ctxpack prompt-wrap` prints a stable block (brief, omission ids, ledger head hash) for an orchestrator to prepend on cloud-agent launch and on every reply. `ctxpack commit-ledger` commits the ledger directory with a `Ledger-Head` message. `ctxpack status` lists recent hook failures from `hook-failures.jsonl`. Ledger event-log writes take a file lock. See `docs/orchestrator.md`. (#47)
- `ctxpack install --harness cursor` merges `sessionStart`, `sessionEnd`, `preCompact`, and `stop` into `.cursor/hooks.json`. Cursor IDE, CLI, and self-hosted workers get the brief on `sessionStart` and a checkpoint on `preCompact`, `stop`, and `sessionEnd`. Cursor cloud agents checkpoint on `preCompact` and `stop` when the transcript file is readable. They do not run `sessionStart`, so there is no automatic brief at the start of a cloud agent session. The orchestrator prepends `ctxpack prompt-wrap`. See `docs/orchestrator.md`. (#44)
- `ctxpack brief` appends a code map of the files touched in the ledger: top-level symbols and one-line signatures from the structural code graph. The map uses at most 20% of the brief budget (`--code-map-share`, or `[brief] code_map_share`) and reserves 10% (`--code-map-floor`, or `[brief] code_map_floor`) by shrinking the lowest-priority fact sections first. Open constraints and decisions are never dropped to fund it. The map drops whole files, lowest priority first. `--no-code-map` (or `[brief] code_map = false`) keeps the previous briefing. (#43)
- Task contracts may set `require_milestone_capture`. A commit whose message matches `Milestone:` (or `milestone_pattern`) and that changes non-doc code must also carry `Decision:`, `Rejected:`, or `Supersedes:`. The finding is `MILESTONE_UNRECORDED`. The check stays off unless the contract enables it. (#48)

### Changed
- This repository's pull-request workflow is `.github/workflows/ctx-verify.yml`. The workflow name is `CTX Verify` and the job name is `verify`, so the GitHub check is `CTX Verify / verify`. The job fails when `ctxpack verify` exits non-zero. Exit 1 is a blocking finding. Exit 2 means verify could not run. `.ctx/contract.json` `blocking_codes` are `ATTESTATION_SHA_MISMATCH`, `CONSTRAINT_CONFLICT`, `STALE_IDENTIFIER`, `SUPERSEDED_STILL_IN_CODE`, and `VERIFIER_EVIDENCE_MISSING`. `SUPERSEDED_REASSERTED` stays non-blocking because its matcher ignores negation and has no waiver. `UNRECORDED_MARKER`, `UNVERIFIED_CLAIM`, `CONTRACT_RULE_VIOLATION`, and `VERSION_PIN_DRIFT` stay non-blocking. The one-line reason for each code is in `docs/verify-ci.md`. The job still installs the published 1.1.0 wheel and checks its sha256. That wheel has no `--ci` flag and rejects `LEDGER_UNAVAILABLE` as an unknown blocking code. The pin bump, `--ci` on the verify step, and adding `LEDGER_UNAVAILABLE` to `blocking_codes` follow the next release. (#46)
- Public pages state the behaviors the code implements: the three module behaviors, the supported transcript adapters, and the qualified claims in the onboarding guide, the pilot brief, and CTX Legions. (#42)
- Package version is `1.2.0`. Publication is a GitHub Release. The verify workflow keeps the published 1.1.0 wheel pin.

### Fixed
- The brief lists dropped fact ids, sorted, in a fixed 480-character room, and names each open constraint that does not fit. `ctxpack session why <id>` and `session recall` with that id read the fact back. A `Rationale:` line is banked. `Rationale:`, `Rejected:`, and `Dead end:` link to the nearest preceding `Decision:` or `Constraint:` in the same turn (`LINKED-FACT-ID`), and the brief indents them under that anchor when they fit. A constraint is milestone-stale only when it is explicitly scoped (`Constraint (M3 only):`, `Scope:`, `until` / `during` / `scoped to`, or `milestone N will`). A mention such as "for milestone 3" does not drop it. Extractor provenance is `tp/1.6`. `prompt-wrap` still reads the same omitted record ids from `BriefResult.omitted_ids`. (#49)
- `ctxpack verify` flags `SUPERSEDED_REASSERTED` when added code, a commit message, or the pull-request body restates a ledger fact that is superseded or retracted. The terms are deterministic. With `--ledger-dir` omitted, the ledger is the named base commit's `.claude/ctx`, so a supersession that landed on the base after the pull request opened is visible. `--ci` emits `LEDGER_UNAVAILABLE` and fails closed when that ledger is missing or unreadable. (#48)
- `ctxpack verify` no longer emits `ATTESTATION_SHA_MISMATCH` when the stated SHA names the same change as the range head under a different commit id: a squash of that tree, a rebase that replays the same patch, or a merge commit versus the branch tip. A later commit that changes the patch, and a SHA that names a different change or does not resolve, still mismatch. Verifier evidence and the one-way waiver still require a hex prefix of the range head. (#45)

## [1.1.0] - 2026-11-26

### Changed
- The mypy ratchet on product code (`ctxpack/`, benchmarks excluded) is now **0**. CI keeps that count at zero with mypy 2.4.1. The product-code coverage floor in CI is **85%** (measured 88.60% on the non-slow suite). (#39)
- Package version is `1.1.0`.

### Fixed
- Backfill no longer treats an 8-character session-id prefix as the live session when two transcripts share it. Matching uses the full id, with the unique legacy-prefix fallback. (#39)
- Read commands `brief`, `session`, and `verify` name an explicit ledger directory that does not exist, instead of treating that path as an empty ledger. Write commands still create their directories. (#39)
- A markdown blockquote (`> Decision:` / `> Constraint:`) is quoted text and is not banked as a live marker. (#39)
- `ctxpack lessons suggest` contract patches validate under `TaskContract.from_mapping`. Bare filenames such as `README.md` and `drop.sql` are path globs. Alias codes that are not contract blocking codes map to `CONTRACT_RULE_VIOLATION`. (#39)

### Added
- `ctxpack verify --record-findings` / `--findings-log` appends one JSONL row per finding to `.ctx/findings.jsonl` (or the path given). Omitting both flags writes nothing. `ctxpack lessons suggest` groups that log by a stable `(code, pattern)` key and prints copy-pasteable task-contract proposals for groups at or above `--min-count` (default 3). It reports `count` and `distinct_heads`, and it does not edit the contract. (#38)
- `ctxpack verify` task contracts accept `require_verifier_evidence`, `verifier_command`, and `one_way_paths`. A verifier attestation must be a same-line `verifier: <command> | pass | <head-sha>` (or the documented equivalents) whose SHA is a 7+ hex prefix of head; a missing, short, or mismatched SHA emits `VERIFIER_EVIDENCE_MISSING` (severity error). `verifier_command` matches whole shell tokens, so `verify` does not match `notverify` or `my-verify-fake`. A merge-base diff that touches `one_way_paths` emits `ONE_WAY_PATH_TOUCHED` (severity error) and blocks even in report-only mode unless the PR body has a same-line non-placeholder `one-way-ack:` and a matching `verified-sha:`. `ctxpack onboard` appends an idempotent attestation block to `.github/pull_request_template.md`. (#37)

## [1.0.0] - 2026-11-26

### Added
- Offline deterministic replay benchmark (`python -m ctxpack.benchmarks.replay`) with synthetic fixture + pinned baseline report for CTX Legions L1 acceptance testing.
- `ctxpack brief` / `ctxpack.brief()` / MCP `ctx/brief`: one budgeted briefing shared with the SessionStart hook. Default cap is 12000 characters. Priority is conflicts, open constraints, decisions, dead ends, plan progress, then file names (overridable in `ctxpack.toml` `[brief]`). Facts are kept whole; a budget drop is named per kind on the last line. `ctxpack brief --ack` and `ctxpack ack check --token T` record whether the delivery token was echoed. (#30)
- `ctxpack verify` ledger-to-PR gate (issue #16): deterministic findings for unrecorded markers, stale identifiers, superseded identifiers still in the diff, and constraint conflicts, plus a per-task contract (`ctxpack/agent/contract.py`) and an optional advisory `ctxpack[jev]` extra that does not change verify's exit code. See `docs/verify-ci.md`. (#33)

### Fixed
- Gist and brief budgets use one offline counter (`chars`, or `max(1, (len + 3) // 4)` tokens after newline normalization). They no longer call tiktoken or switch counters when that extra is missing. `count_bpe_tokens` fails instead of silently estimating when a caller asks for the optional tokenizer. (#30)
- Ledger capture ignores harness briefings and probe exchanges, banks sentence-start `Rejected:` / `Dead end:` lines as `FAILED-APPROACH` (`marker_stated`), and strips leading markdown bullets from banked marker lines without changing unbulleted fact ids (extractor `tp/1.5`). (#29)
- One live set feeds the project gist, the session gist, and the brief: superseded, retracted, and milestone-stale facts drop; replacements render under `Changed choices`; unresolved forks render as conflicts. `Supersedes:` accepts exact 16-hex and 64-hex ids and flags an ambiguous mixed-ledger match instead of guessing. (#29)
- Hook and MCP launches use `sys.executable` (`-P` only on Python 3.11+). Ledger, gist, and events rewrites are atomic. A sanitized or over-long session id gets a hash suffix so distinct ids cannot share a filename. A corrupt session ledger is reported and skipped. When the brief budget can hold them, up to two live dead ends are considered before decisions. SessionStart redacts, then shrinks the brief to the budget. Shared path and write helpers live in `ctxpack/agent/ledger.py`. (#34)
- `ctxpack verify` emits `UNVERIFIED_CLAIM` when required test evidence is an explicit not-run admission, and diffs `--range` from the merge-base so files added only on the base after the branch point are not blamed on the PR. (#35)

### Changed
- CI locks the current quality floor: ruff pyflakes on `ctxpack/` (benchmarks excluded) at zero, a mypy error-count ratchet, import-linter contracts (`ctxpack.core` does not import agent/cli/modules/mcp/benchmarks; layers descend cli → agent → core), `tests/code` on every OS/Python cell, and a product-code line-coverage floor. `pyproject.toml` version must match `ctxpack.__version__`, and a tag must name that version. The `mcp` extra is capped below 2 (mcp 2.x removes `Server.list_tools` and renames `Tool.inputSchema`). The telemetry JSON schema is included in the wheel. The supported v1.0 surface is declared in `SUPPORTED.md`. (#31)
- `export_claude_md` keeps hand-written CLAUDE.md text and refreshes one generated codebase-map block. `build_hydration_tool_schema` is defined once. `_annotate_authority` is annotated with the journal dict it returns. (#31)
- Package version is `1.0.0`. The project classifier is `Development Status :: 5 - Production/Stable`.

## [0.5.0] - 2026-03-16

### Added
- **Opt-in modules** (`ctxpack/modules/`): grounding, keywords, guard, catalog_queries, analytics
- Grounding wrapper: sandwich prompt with auto-generated few-shot examples and entity count reminder
- Keyword index: word-boundary matching (`\bmarket\b`), one-to-many resolution, auto-generated from entity names
- Context guard: post-response hallucination detection with warn/retry/new_session recommendations
- Catalog-wide query detection: "how many?" / "list all" intent classifier with grouped summary builder
- Analytics domain pack compiler: parses YAML domain packs into unified IR with cross-domain deduplication
- TOML parser (stdlib `tomllib` with 3.10 fallback) and CSV parser (entity-per-row + entity-per-file layouts)
- Hydration telemetry: append-only JSONL logging with CLI dashboard (`ctxpack telemetry`)
- Entity relationship graph: BFS traversal, shortest path, multi-hop discovery
- Multi-hop re-hydration: low-confidence detection triggers second retrieval pass
- RAG baseline comparison in eval framework
- Prose serializer V2: dense notation converted to readable Markdown
- Integration guides for pharma team and analytics teams

### Changed
- **ctx/hydrate defaults to Markdown prose** (not .ctx notation) — LLMs cannot reliably consume .ctx format
- `--raw` flag for machine-use .ctx notation output
- 770 tests (up from 461 in v0.3.0)

### Fixed
- Production hallucination: .ctx notation caused Claude to ignore context and generate from training data
- Word-boundary matching: "market" no longer matches "marketing"
- One-to-many keywords: "patient services" now matches both value streams

## [0.4.0] - 2026-03-14

### Added
- Progressive hydration architecture: L3 directory index + LLM-as-router + section-level injection
- `ctxpack hydrate` CLI command (--section, --query, --list)
- Variable bitrate compression presets (conservative, balanced, aggressive)
- Must-preserve contracts: boolean/identifier/enum fields never dropped
- MCP server with 5 tools (ctx/pack, ctx/parse, ctx/validate, ctx/format, ctx/hydrate)
- Enterprise-scale evaluation corpus (37 entities, 11 runbooks, 5 rule files, 30 questions, 92K BPE)
- Cross-model judging (GPT-4o grades other models' answers)
- Retry logic with exponential backoff for API calls (handles 429, 500, 502, 503, 504)
- Judge error detection (judge_error flag, judge_failures counter)
- 7 CI-gated metric sanity tests (BPE/word ratio, compression divergence, L3 budget, etc.)
- Model spread evaluation (Opus, Haiku, GPT-4o-mini)
- Whitepaper v3 with clean empirical results

### Changed
- **BPE tokens as primary metric** — all reporting uses tiktoken BPE, not word count
- Removed space-to-hyphen encoding in compressor values (was inflating word-count compression)
- L3 system prompt rewritten as ultra-lean directory index (304 BPE, down from 3,888)
- max_tokens increased from 200 to 512 for answer generation
- Evaluation pipeline: inter-call delays, cross-model judging, error detection
- Version bumped from 0.3.0 to 0.4.0

### Removed
- Old evaluation results (ablation, structured_prompt, tokenizer_mapping) — replaced with clean BPE-primary results
- Old whitepaper v2 — replaced with v3 using corrected methodology

### Fixed
- Word-count compression metric was being gamed by hyphenated encoding (8.4x words vs 1.2x BPE)
- Rate-limited judge calls were silently scored as INCORRECT
- L3 system prompt was larger than the L2 document it indexed (103% of L2)

## [0.3.0] - 2026-03-13

### Added
- Cross-ecosystem evaluation: 12 models from 3 ecosystems (Anthropic, OpenAI, Google)
- Trust layer: certainty tiers, field-level provenance, L3 gist generation
- JSON source parser for entity extraction
- Relationship modeling (has_many, has_one, references, depends_on)
- `ctxpack diff` command for AST-level .ctx comparison
- Streaming serializer (`serialize_iter()`)
- GitHub Actions CI (3 OS x 4 Python versions)
- CONTRIBUTING.md, issue templates, PR template

### Changed
- License changed from AGPL-3.0 to Apache-2.0

## [0.2.0] - 2026-02-22

### Added
- Domain knowledge packer pipeline (YAML, Markdown sources)
- Evaluation framework with golden set (25 questions, dual grading)
- Baselines: raw stuffing, naive truncation, LLM summary
- Scaling corpus generator (690 to 37K tokens)
- `ctxpack pack` and `ctxpack eval` CLI commands
- Parser hardening (depth markers, inline lists, unclosed brackets)

## [0.1.0] - 2026-02-21

### Added
- Deterministic .ctx parser (recursive descent, zero dependencies)
- Serializer (default, canonical, ASCII modes)
- Validator (E001-E010 errors, W001-W003 warnings)
- Operator extraction (Level 3)
- JSON export
- CLI: `ctxpack parse`, `ctxpack validate`, `ctxpack fmt`
- CTXPACK-SPEC v1.0 with PEG grammar
