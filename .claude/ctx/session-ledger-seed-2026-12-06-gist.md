# Session memory (session ledger-seed-2026-12-06, 2 turns)

Deterministic ledger recovered from the session transcript. Full detail: `ctxpack hydrate` on the session .ctx, or grep the raw transcript.

_Decision lint armed: 264 comparisons over 24 decisions — 264 constraint pairs (168 turn-gated), 0 protected-subject checks; 0 unresolved._

## Constraints (verbatim — do not violate)
- Constraint: no rules-file generation until marker-only capture ships. (turn 1, fact b9d4151592cf1c44)
- Constraint: every pull request on the tracked plan carries Decision and Constraint lines and banks its session. (turn 1, fact b446d9d4fb6e92be)
- Constraint: each pull request gets at most two review rounds, and the reviewer merges once it is approved and green. (turn 1, fact 5b00d600c317b3b4)
- Constraint: for Stage 0 work, verify stays report-only. (turn 1, fact 10f633cc3d039172)
- Constraint: CTX.ai is the only codebase; behaviour changes ship as a CTX.ai release, and other repositories pin a hash-checked wheel. (turn 1, fact d3c068546a7aa7d4)
- Constraint: LEDGER_TAMPERED becomes blocking only after Phase 1 exit criterion 2 is met and then 2 clean weeks pass. (turn 1, fact a109fac10137e67d)
- Constraint: CTX.ai is public, so nothing committed there (ledger, docs, pull request descriptions) may contain local paths, private repository names, private project details or session links. (turn 1, fact 92ba5214bc39818e)

## Decisions
- Decision: CTX no longer competes with agent harnesses on in-session memory; it is the cross-harness record and merge-time fact-checker under whichever harness and AI reviewer is in use. (turn 1, fact 7eb406090a421e04)
- Decision: CTX has three jobs: keep the reviewer rules file current, check agent claims against hard evidence at merge, and keep a tamper-evident decision record. (turn 1, fact c019edc7e789bde6)
- Decision: the kill test has two independent exits, one for the memory and rules layer and one for the merge-time evidence checker. (turn 1, fact a15f533a039c41a7)
- Decision: the memory and rules layer is killed if the decision-marker rate on merged pilot pull requests stays below a threshold set before the clock starts, or if the generated rules file does no better than a hand-kept CONSTRAINTS.md on the same reviewer and cases, held-out cases included. (turn 1, fact aa093d20911342aa)
- Decision: the merge-time evidence checker is judged on its own, by real overclaims caught that reviewers missed against false stops, and it stays if its catches are real and its noise is tolerable, whatever happens to the memory layer. (turn 1, fact 5d4e1e9e0677010f)
- Decision: the 4-week kill-test clock starts only after CI-backed verifier evidence ships and the pilot repository's switch-over merges. (turn 1, fact ae65efb3426e2bc1)
- Decision: while verify is report-only, every finding is tagged weekly as useful or noise, and a false stop is a finding a reviewer tagged as noise. (turn 1, fact 37e9b8b57114d06f)
- Decision: CTX.ai and its tracking repository use CTX as their own decision ledger, with verify in CI in report-only mode, before any wider rollout. (turn 1, fact 351be29c4005c1d1)
- Decision: Stage 0 ships one pull request per item: the public-hygiene check, bringing CTX.ai's ledger current from a committed seed transcript, portable hooks, a ledger for the tracking repository, and a weekly metrics Action. (turn 1, fact 3c0e4111c95a49e5)
- Decision: the weekly metrics run as a scheduled GitHub Action with a read-only token, writing only to a metrics branch, not as a local routine. (turn 1, fact d1caad46e31ad654)
- Decision: retiring the older ledger files that contain local paths is tested later and separately, by retention receipt, without rewriting public history. (turn 1, fact 26064c94d1f09492)
- Decision: after Stage 0 the build order is GitHub-confirmed verifier evidence first, then a fix for ledger collisions across parallel branches, then merge-time decision recording with a Decision section in the pull request template, then a finding when CTX is off, then small items, then a Stop-hook reminder as a backup only, and LEDGER_TAMPERED blocking last. (turn 1, fact 16289f28e230a3be)
- Decision: rules-file generation and silent-rule-change detection are parked. (turn 1, fact 3ac53348d9feabb5)
- Decision: the decision-against-decision conflict lint is to be replaced, after Stage 0, by subject-keyed decisions with a supersession check. (turn 1, fact 38684d522a5fc5f8)
- Decision: the Phase 1 exit criteria and bars are approved as proposed. (turn 1, fact 0882fb1b83894c8e)
- Decision: Phase 1 exit criterion 1 is byte-identical checkpoint, briefing and verify output across 3 operating systems, Python 3.10 and 3.13, and PYTHONHASHSEED 0, 1 and random. (turn 1, fact a755a71c168c283b)
- Decision: Phase 1 exit criterion 2 is zero false LEDGER_TAMPERED with 3 parallel branches merged in all 6 orders, with every real-tamper fixture still caught. (turn 1, fact d719198d871e7562)
- Decision: Phase 1 exit criterion 3 is a finding when a code-changing agent pull request banks no session. (turn 1, fact 1c8fc3cc3e31b10f)
- Decision: Phase 1 exit criterion 4 is an install proven in a real Claude cloud session. (turn 1, fact 031510f710818849)
- Decision: Phase 1 exit criterion 5 is 100% of marked lines banked at merge over 20 consecutive pull requests. (turn 1, fact 720ae79774ecd105)
- Decision: Phase 1 exit criterion 6 is false alarms measured on at least 50 pull requests, with a finding code allowed to block only at 10% or less over at least 20 labelled findings. (turn 1, fact 5f874783b8bc7c35)
- Decision: Phase 1 exit criterion 7 is the evidence checker working on live CI, where a green run exits 0 and a failed job gives VERIFIER_EVIDENCE_MISSING. (turn 1, fact d66411ecfdf57210)
- Decision: Phase 1 exit criterion 8 is the public-hygiene gate required on CTX.ai main. (turn 1, fact 877206e33c57bc18)
- Decision: Phase 1 exit criterion 9 is every committed seed reproducing byte for byte. (turn 1, fact 6f4622c24c8901cd)

## Exact identifiers (verbatim)
- 100% [number_unit] (turn 1, fact 52cc95a1c0366f77)
- 10% [number_unit] (turn 1, fact ae2281969da76145)

## What was asked
- Seed transcript for CTX.ai's own ledger: the owner-approved decisions and constraints of 6 December 2026, recorded from the tracking issue in public-safe wording. (turn 0, fact 2d9a37042d0e9458)