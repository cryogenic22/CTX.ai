# Capability Registry

Machine-checked classification of every module in `ctxpack/`
(gate: `scripts/check_capability_registry.py`, run in CI via
`tests/test_capability_registry.py`). Execution-plan task **W1-1**
(`docs/execution-plan-2026-07.md`).

**Why this exists:** the product story is deterministic session memory.
Everything else in the tree is either evidence infrastructure, an
experiment, or a deprecation candidate — and must not be mistaken for
validated product capability (directive T1).

## Classes

- **core** — the product. Supported, tested, documented; changes need
  tests and are held to the ground rules (zero deps, determinism,
  negation preservation).
- **eval** — evidence infrastructure (benchmarks, corpora, metrics,
  judges). Not product; may have optional deps (tiktoken, API clients);
  results it produces are immutable versioned files.
- **experimental** — runnable prototypes with real surface (some are
  CLI-exposed) but **no evidence behind them**. May change or disappear
  without deprecation. Never marketed as capability.
- **legacy-deprecation-candidate** — no callers, superseded, or
  explicitly banked as "do not revive as-is". Scheduled for the next
  deprecation review (with the ~2026-07-18 cohort report).

Rules: a row is an exact file or a directory prefix (trailing `/`);
the most specific match wins; every `ctxpack/**/*.py` **including
`__init__.py`/`__main__.py`** must be covered (package inits carry
public exports and are where classification contradictions hide —
reviewer finding Q2-5, 2026-07-11). Reclassification happens by PR to
this file; promotion **to core requires a claims-ledger row** with a
measured artifact. The `Aka` column lists public names the gate scans
for in `README.md` — an experimental/legacy name may only appear there
on a line carrying its label. **Dependency rule (gate-checked):** a
file classified core must not import a `legacy-deprecation-candidate`
file at module level — non-core access from core must be lazy (inside
a function), so importing the product never executes non-product code.

## Registry

| Path | Class | Aka | Notes |
|---|---|---|---|
| `ctxpack/core/` | core | — | .ctx model, parser/serializer/validator, packer pipeline, hydrator, entity graph, fact IDs, supersession DAG, rank, telemetry |
| `ctxpack/core/code/` | core | — | code packer (`[code]` extra: tree-sitter, tiktoken) |
| `ctxpack/core/confidence.py` | experimental | ConfidenceTracker | prototype confidence learning; only consumer is `modules/dream.py`; banked "prototype evidence, never revive as-is" |
| `ctxpack/__init__.py` | core | — | package root |
| `ctxpack/agent/` | core | — | session-memory substrate: transcript parser, checkpoint engine, read path, conflict lint, scorecard |
| `ctxpack/agent/contract.py` | core | — | per-task contract schema loaded by `ctxpack verify` (JSON/TOML, stdlib only) |
| `ctxpack/agent/verify.py` | core | — | deterministic ledger-to-PR verifier (`ctxpack verify`, issue #16); report-only unless a finding code is blocking, except `ONE_WAY_PATH_TOUCHED` which blocks unless the PR body acknowledges it, `LEDGER_UNAVAILABLE` under `--ci`, and `MILESTONE_UNRECORDED` when the contract requires milestone capture |
| `ctxpack/agent/verify_report_only.py` | core | — | presents a verify report for `ctxpack verify --report-only` (would-block marks, real and reported exit codes) and names an absent ledger or contract from the coverage rows |
| `ctxpack/agent/term_match.py` | core | — | distinctive-term matcher for superseded and retracted facts; casefold, fixed stopwords, no locale |
| `ctxpack/agent/reassert.py` | core | — | `SUPERSEDED_REASSERTED` hits from added lines, commit messages, and the PR body |
| `ctxpack/agent/diff_text.py` | core | — | added lines of a unified diff, grouped by destination path |
| `ctxpack/agent/event_proof.py` | core | — | `RETIREMENT_UNPROVEN`: whether a session file or the journal backs a withdrawal in `events.jsonl` |
| `ctxpack/agent/milestone.py` | core | — | opt-in milestone capture check (`Milestone:` or a contract pattern) |
| `ctxpack/agent/ledger_at.py` | core | — | read `.claude/ctx` from the named base commit for `ctxpack verify` |
| `ctxpack/agent/decided_removal.py` | core | — | which names a recorded decision itself orders removed, so `ctxpack verify` does not call them stale |
| `ctxpack/agent/ledger_root.py` | core | — | which directory a relative ledger path belongs to, for the hooks and the read commands |
| `ctxpack/agent/hook_command.py` | core | — | whether a hook command runs ctxpack or only mentions it, for the installers and the ledger root |
| `ctxpack/agent/findings_log.py` | core | — | append-only findings log and deterministic `ctxpack lessons suggest` proposals; never edits a task contract |
| `ctxpack/agent/jev_adapter.py` | core | — | optional advisory Jev client (`ctxpack[jev]`, stdlib urllib only); never writes the ledger and never sets verify's exit code |
| `ctxpack/agent/__init__.py` | core | — | package init; exports `compress_state` (eval-tier trace-compression API) via **lazy** import of `state_parser` — core imports must never execute eval code (reviewer finding Q2-5) |
| `ctxpack/agent/session.py` | legacy-deprecation-candidate | — | rolling merge+evict prototype; superseded by checkpoint/read-path architecture |
| `ctxpack/agent/state_parser.py` | eval | — | agent-trace step parser behind `compress_state`; imported by the agentic benchmark runners (`run_agentic_niah.py`, `run_graphwalks_eval.py`) — reclassified from legacy 2026-07-11 (the "no production callers" note was contradicted by the public export; reviewer finding Q2-5). Still not on the session-memory product path |
| `ctxpack/cli/` | core | — | `ctxpack` CLI (note: `dream`/`elicit`/`codebase` subcommands drive *experimental* modules) |
| `ctxpack/integrations/` | core | — | MCP server (21 tools; `ctx/brief` is the budgeted briefing) |
| `ctxpack/benchmarks/` | eval | — | eval framework, agentic NIAH/graph generators, CompactBench, baselines, metrics |
| `ctxpack/benchmarks/replay.py` | eval | — | CTX Legions L1 offline deterministic replay benchmark (capture/supersession/briefing acceptance harness) |
| `ctxpack/modules/` | experimental | — | opt-in library modules (grounding, keywords, analytics, catalog queries); no production callers today |
| `ctxpack/modules/guard.py` | legacy-deprecation-candidate | ContextGuard | phrase/regex heuristic; not a hallucination detector; never market as one (directive do-not-do list) |
| `ctxpack/modules/dream.py` | experimental | — | consolidation prototype; the ratified path is the deterministic dream-fold (`docs/consolidation-dream-fold-v0.md`), gated on real telemetry — this module is design evidence only |
| `ctxpack/modules/elicit.py` | experimental | — | expert-elicitation capture; CLI-exposed, unvalidated |
| `ctxpack/modules/codebase.py` | experimental | — | codebase harness generator; CLI-exposed, unvalidated |

## Open action items

- The `ctxpack dream` / `ctxpack elicit` / `ctxpack codebase` CLI
  subcommands run experimental modules without saying so — add an
  experimental-status line to their `--help` epilogs (small follow-up,
  not part of W1-1).
- Deprecation review of all `legacy-deprecation-candidate` rows at the
  ~2026-07-18 cohort report: delete, or archive under `prototypes/`.
