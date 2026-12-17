---
name: pr-followup
description: Performs an independent full review of an updated pull request, then reconciles earlier open findings against the current head and reports all remaining or newly discovered issues.
---

# Follow up on a reviewed pull request

1. First, perform a fresh, independent full review of the entire PR diff against its base branch without anchoring on earlier review comments or limiting yourself to recent commits.
2. Then, in the reconciliation step, inspect the code at the new head for every open earlier finding and decide: resolved (the problem is gone; name the commit that fixed it), partly addressed (say what remains), or still open. Keep its id (`F1`, `F2`, ...) so the service updates the right thread.
3. Deduplicate your independent findings against the open earlier findings and apply convergence discipline: keep every non-duplicate `critical`/`major` issue (both regressions from new commits and real bugs missed in earlier reviews) and any real issue introduced by the new commits, numbered after the highest earlier id; drop pre-existing `minor`/`nit` or stylistic suggestions from unchanged areas so follow-ups converge instead of piling new nits onto every push.
4. End with the status of each open earlier finding, the kept new findings, a summary of what changed and whether the PR is ready, and the recommendation (Ready whenever no `critical`/`major` finding remains open).
