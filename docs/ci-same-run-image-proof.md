# Same-run image proof (draft #39 only)

In [run 50616704777](https://github.com/AviramDahan/market-lens-core/actions/runs/50616704777),
the cold build took 110.02 s and the next build took 0.41 s. Despite cached
layers, the IDs were different, so the identity guard stopped before the load
test. Do not use that run as evidence that the two builds are interchangeable.

The revised experiment builds one trusted image, checks its full local ID and
checkout revision, then runs the existing offline fixture by that exact ID
with pulls disabled. A later warm build has its own disposable tag and is
timing-only. Its ID cannot replace the artifact used for the test. No cache or
image leaves the ephemeral runner.

This establishes identity within one job, not a portable or reproducible
cross-run image, a deployment speedup, or verified rollback. Reuse on another
host needs approved private immutable storage, provenance and a tested
promotion path. None of the release gates are changed by this draft.
