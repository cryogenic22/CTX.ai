# Supported surface (v1.0)

This file is the compatibility contract for CtxPack 1.0. Anything not
listed here is internal: it can change or disappear in a minor release
without a deprecation cycle. The machine-checked classification of every
module is [`docs/capability-registry.md`](docs/capability-registry.md).
This document says which of those modules callers may depend on.

The package version is [`ctxpack.__version__`](ctxpack/__init__.py), and
it is the same string as `[project].version` in `pyproject.toml`
(`scripts/check_version.py` fails the build when they diverge, and when
a git tag does not name that version).

## Semver and the ledger format

Package versions follow semver. Before 1.0, a minor bump may add
supported surface. It does not stop an existing ledger from loading.

Two version stamps travel with the data, and they are not the package
version:

| Stamp | Current value | What a bump means |
|---|---|---|
| Ledger event schema `EVENTS_SCHEMA` | `ctx-events/v1` | The on-disk event row (`events.jsonl` and the checkpoint journal). Readers of `ctx-events/v1` keep working across package releases that still declare that schema. A move to `ctx-events/v2` is a ledger break: it ships as a package major, with an explicit migration, and this file changes in the same release. |
| Extractor `EXTRACTOR_VERSION` | `tp/1.7` | Provenance stamped on each fact. A bump means newly stored fact text may differ. Fact ids stay content-addressed. Unbulleted sentences keep their ids across a tp bump; bulleted sentences hash the stripped sentence, and a sentence that an earlier version cut short gets a new id when it is stored whole (see `ctxpack/core/factid.py`). A tp bump is named in `CHANGELOG.md`. It is not, by itself, a package major. |
| `.ctx` header | `§CTX v1.0` | The packer grammar (`spec/CTXPACK-SPEC.md`). A breaking grammar change bumps this header version. |
| Rank policy | `rank/v1-event-fold` | Recorded on checkpoint journal rows so later folds can be compared. A new policy is additive; old rows stay readable. |

`ctxpack.benchmarks` is research and eval infrastructure. It is not part
of the stable library API, not covered by this semver promise, and not
imported by `ctxpack.core`. Result files under
`ctxpack/benchmarks/**/results/` are immutable evidence, not a supported
programming interface.

Names that start with `_`, and modules the capability registry marks
`experimental`, `eval`, or `legacy-deprecation-candidate`, are not
supported. Today that includes `ctxpack.modules` (the opt-in prototypes),
`ctxpack.core.confidence`, `ctxpack.agent.session` (legacy rolling
merge), and `ctxpack.agent.state_parser` (eval-tier trace parser behind
`compress_state`).

## Supported CLI

These commands are the session-memory product. Flags not listed here can
change; the command names and the jobs below do not, inside a major
version.

| Command | Job |
|---|---|
| `ctxpack checkpoint` | Pack the live transcript into the ledger (`.claude/ctx` by default). |
| `ctxpack hook pre-compact\|session-start\|session-end\|stop` | Hook entry points. Claude Code uses the default harness. `--harness cursor` prints `additional_context` and reads Cursor payload fields. |
| `ctxpack install-hooks` | Write Claude Code hooks into `.claude/settings.json`. `--harness cursor` writes `.cursor/hooks.json` instead. `--uninstall` removes the ctxpack commands for that harness. |
| `ctxpack install` | Same installer as `install-hooks`. `--harness cursor` is the Cursor IDE, CLI, and self-hosted worker install. |
| `ctxpack onboard` | Hooks, MCP server entry, CLAUDE.md conventions block, ledger directory. Idempotent. `--portable` writes hooks and an MCP entry with no path from this machine. |
| `ctxpack identity` | Print the running package version and root. This is what `onboard --check` executes. |
| `ctxpack session resume` | One-call resume: gist, decisions, constraints, literals. |
| `ctxpack session recall` | Index, then hydrate. |
| `ctxpack session why` | Provenance and supersession for one key. Cross-session by default; `--session` scopes to one. |
| `ctxpack session literals` | Every verbatim identifier in the ledger. |
| `ctxpack session decisions` | Decisions, constraints, failed approaches. |
| `ctxpack session timeline` | Ledger events, filterable by `--kinds`. |
| `ctxpack session stats` | Adoption and capture metrics. |
| `ctxpack session graph` | Entity-graph query over the ledger. |
| `ctxpack lessons` | The curated cross-repo lessons registry. `ctxpack lessons suggest` prints contract proposals from a findings log and does not edit the contract. |
| `ctxpack backfill` | Pack transcripts the hooks missed. Archive mode: does not touch `latest-gist`. |
| `ctxpack retention` | Plan (default) or apply deletion of old per-session artifacts. `--apply` requires the plan hash. |

### Verify

Verification is read-only and fail-loud. These are supported:

- `ctxpack onboard --check` — hooks and MCP resolve to one ctxpack, and the CLAUDE.md block is current. It accepts the absolute-path form `onboard` writes, the short portable form (`python3 -P -m ...`, with an optional `|| true` or single-quoted `|| echo` tail) and the exact hooks `onboard --portable` writes, and launches whichever it finds to compare the imported ctxpack.
- `ctxpack lessons --check` — the lessons registry is internally valid.
- `ctxpack scorecard --check` — `scorecard-latest.json` still matches the inputs it recorded.
- `ctxpack identity` — the probe `onboard --check` runs.

`ctxpack session ratify` records a local intent marker. It is bookkeeping
by an unauthenticated local actor. It is not owner approval, and it is
not a verify command.

`ctxpack verify` compares a commit range with the ledger and an optional
task contract. The CLI default blocking list is empty.
`ONE_WAY_PATH_TOUCHED` still exits 1 unless the pull-request body
acknowledges it. Exit 2 means the command could not run.
`--report-only` reports the same findings, marks those that would block,
and exits 0; exit 2 is unchanged. On this
repository, `.ctx/contract.json` blocks `CONSTRAINT_CONFLICT`,
`SUPERSEDED_STILL_IN_CODE`, `STALE_IDENTIFIER`,
`ATTESTATION_SHA_MISMATCH`, `VERIFIER_EVIDENCE_MISSING`, and
`LEDGER_UNAVAILABLE`.
`SUPERSEDED_REASSERTED`, `UNRECORDED_MARKER`, `UNVERIFIED_CLAIM`,
`CONTRACT_RULE_VIOLATION`, `RETIREMENT_UNPROVEN`, and `VERSION_PIN_DRIFT`
stay non-blocking.
`SUPERSEDED_REASSERTED` stays non-blocking because its matcher ignores
negation and has no waiver. Each reason is in
[`docs/verify-ci.md`](docs/verify-ci.md).
`.github/workflows/ctx-verify.yml` runs the published 1.4.0 wheel on pull
requests to `main`. It checks sha256
`280aeb7ea571533ba6afd1f48acc7f68b3188b4bc2a0d9038d5069331d37fc19`,
passes `--ci`, and fails the job when the process exits non-zero. The check name is `CTX Verify / verify`.

### Brief

The supported v1.0 briefing API is `ctxpack.agent.brief`, live on this
tree:

- CLI `ctxpack brief` (`--budget`, `--unit`, `--format`, `--ack`, `--no-code-map`, `--code-map-share`, `--code-map-floor`)
- Python `ctxpack.brief(...)`, which calls `ctxpack.agent.brief.brief`
- MCP `ctx/brief`
- CLI `ctxpack ack check --token T` for the delivery acknowledgement
- CLI `ctxpack prompt-wrap` for the orchestrator block (brief, omission
  ids, ledger head). The code map is off in that block.
- CLI `ctxpack commit-ledger` to commit the ledger directory
- CLI `ctxpack status` to list recent hook failures

Cloud-agent launch and reply injection is the orchestrator's job.
`docs/orchestrator.md` is the protocol.

The same ledger and the same arguments produce the same markdown from
the CLI, the Python function, and the MCP tool when ack is off. The
composer is supported product surface.

### Knowledge packer

Still supported, still zero-dependency:

| Command | Job |
|---|---|
| `ctxpack pack` | Pack a corpus to `.ctx`. |
| `ctxpack hydrate` | Hydrate sections by name or query. |
| `ctxpack parse` | Parse a `.ctx` file. |
| `ctxpack validate` | Validate a `.ctx` file. |
| `ctxpack fmt` | Format a `.ctx` file. |
| `ctxpack diff` | AST-level diff of two `.ctx` files. |
| `ctxpack telemetry` | Summarize the hydration log. |

### Experimental and legacy commands

These run real code and are not supported. They can change or disappear
without a deprecation cycle. Several drive modules the registry marks
experimental:

| Command | Why it is not supported |
|---|---|
| `ctxpack codebase` (`analyze`, `export`, `harness`) | Codebase map and harness generator. `export --format claude-md` writes a supplementary map; hand-written CLAUDE.md text passed into `export_claude_md` is preserved in the returned string and is not a supported integration. |
| `ctxpack dream` | Consolidation prototype. |
| `ctxpack elicit` | Expert-elicitation capture. |
| `ctxpack eval` | Eval runner. Research only. |
| `ctxpack bench` | Latency benchmark. Research only. |
| `ctxpack scaling` | Scaling-curve experiment. Research only. |

`ctxpack scorecard` (without `--check`) aggregates cohort telemetry. The
`--check` mode is the supported verify. The HTML/Markdown renderers are
not a stable document format.

## Supported Python API

Import these. Do not import private helpers, `ctxpack.benchmarks`, or
`ctxpack.modules` from product code.

| Entrypoint | Role |
|---|---|
| `ctxpack.__version__` | Package version. Single source, matched to `pyproject.toml`. |
| `ctxpack.brief(...)` | Budgeted briefing (`ctxpack.agent.brief.brief`). Same bytes as the CLI and `ctx/brief` for the same ledger and arguments, with ack off. |
| `ctxpack.core.parser.parse` | Parse `.ctx` text. |
| `ctxpack.core.serializer.serialize` | Serialize a document. `serialize_section` for one section. |
| `ctxpack.core.validator.validate` | Validate a document. |
| `ctxpack.core.packer.pack` | Pack a corpus directory. Returns `PackResult`. |
| `ctxpack.core.hydrator.hydrate_by_name` | Hydrate named sections. |
| `ctxpack.core.hydrator.hydrate_by_query` | Hydrate by query string. |
| `ctxpack.core.hydrator.list_sections` | Section index. |
| `ctxpack.core.entity_graph.EntityGraph` | Parents, BFS, path, `query`. |
| `ctxpack.core.factid.EVENTS_SCHEMA` | Ledger event schema stamp (`ctx-events/v1`). |
| `ctxpack.core.factid.EXTRACTOR_VERSION` | Extractor stamp (`tp/1.7`). |
| `ctxpack.agent.checkpoint.run_checkpoint` | Pack a transcript into the ledger. |
| `ctxpack.agent.checkpoint.read_startup_context` | Text the SessionStart hook injects. |
| `ctxpack.agent.session_reader.session_resume` | One-call resume. |
| `ctxpack.agent.session_reader.session_recall` | Single-session recall. |
| `ctxpack.agent.session_reader.session_recall_across` | Recall that goes on to the other sessions after a miss (the CLI default). |
| `ctxpack.agent.session_reader.session_why` | Single-session why. |
| `ctxpack.agent.session_reader.session_why_across` | Cross-session why (the CLI default). |
| `ctxpack.agent.session_reader.session_literals` | Verbatim identifiers. |
| `ctxpack.agent.session_reader.session_decisions` | Decisions and constraints. |
| `ctxpack.agent.session_reader.session_timeline` | Timeline. |
| `ctxpack.agent.session_reader.session_stats` | Adoption metrics. |

`ctxpack.agent.compress_state` is an eval-tier trace compressor. It is
not the session-memory product path.

The core and agent trees stay zero-dependency. Optional extras are
`mcp` (pinned `mcp>=1.0,<2`), `code` (tree-sitter and tiktoken), and
`analytics` (PyYAML). The server uses the mcp 1.x `list_tools` /
`inputSchema` API. An mcp 2.x install does not satisfy the extra.

## Supported MCP tools

The server is `python -m ctxpack.integrations.mcp_server` and needs the
`mcp` extra. The default agent-facing surface is five tools. The others
are supported but not the default advertisement.

| Group | Tools |
|---|---|
| Default surface | `ctx/resume`, `ctx/session_recall`, `ctx/why`, `ctx/session_literals`, `ctx/checkpoint` |
| Brief | `ctx/brief` |
| Advanced session | `ctx/session_timeline`, `ctx/session_decisions`, `ctx/graph_query` |
| Documents | `ctx/pack`, `ctx/parse`, `ctx/validate`, `ctx/format`, `ctx/hydrate` |
| Code packer (`[code]` extra) | `ctx/code_pack`, `ctx/code_version`, `ctx/code_list_symbols`, `ctx/code_hydrate_symbol`, `ctx/code_search_symbols`, `ctx/code_raw_file`, `ctx/code_telemetry` |

Session-read tool results pass the egress scan before they leave the
process. A scanner failure returns the stable `egress_scan_failed` code
and does not return unscanned bytes.

Tool description text has a committed character budget enforced by
`tests/test_mcp_tool_budget.py`. Adding a tool to the default surface,
or raising that budget, is a reviewed change to this file and that test.
