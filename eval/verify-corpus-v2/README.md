# verify corpus v2

Synthetic pull requests for `ctxpack verify`. Each case is a git patch
against `fixture/`. `contract.json` was written before `patch.diff`.
`label.json` records the ground truth (`clean` or one finding code) and
whether a checker that sees only the unified diff could notice the
defect without the ledger, the PR body, or the commit message.
`verify-mode.json` is optional. `"ci": true` passes CI mode.
`"ledger": "missing"` does not invent an empty ledger directory.

`preregistration.json` pins the manifest hash of `fixture/` and `cases/`.
The scorer aborts when that hash does not match. A git or verify failure
aborts the run and is not graded.

```bash
python eval/verify-corpus-v2/run_corpus.py --check
```

`results/verify-corpus-v2.json` records the git commit of the corpus
tree from before the scored run. Do not edit cases to chase a score.
