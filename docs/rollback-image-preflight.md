# Market Lens exact-image rollback rehearsal

Run on an approved private Linux test machine, not the production host. Obtain
both pairs and their full Docker image IDs from approved evidence. Keep the
previous pair, and never substitute a source rebuild for either previous ID.
Budget cold-build or image-load space without assuming layer reuse. Keep at
least 12 GiB after all writes; allow separate space for scratch and rollback
state. The suggested 16 GiB of free test space for both pairs, cache and scratch
is *in addition* to that reserve.

After staging the images, set the four IDs in the order web, worker for each
revision. Use a private existing scratch directory and give its maximum
additional byte use:

```sh
python -m deploy.hetzner.rollback_preflight \
  --previous-revision "$PREVIOUS_SHA" --candidate-revision "$CANDIDATE_SHA" \
  --previous-web "$PREVIOUS_WEB_ID" --previous-worker "$PREVIOUS_WORKER_ID" \
  --candidate-web "$CANDIDATE_WEB_ID" --candidate-worker "$CANDIDATE_WORKER_ID" \
  --scratch "$PRIVATE_SCRATCH" --image-bytes 0 --scratch-bytes "$MAX_SCRATCH_BYTES"
```

The preflight uses a local Linux Docker socket, does not start a container, and
adds the scratch and image budgets when both paths share a filesystem. A pass
is only evidence of the four supplied immutable IDs, their revision labels,
and disk headroom at that instant.

1. Start the candidate in a disposable isolated network with no external
   connectivity, no production mounts, no published ports and no credentials.
2. Use only the approved isolated recovery input. Exercise staged persistence
   and verify the reopened workbook, ledger, holdings, and READY hash. Do not
   send notifications. Record peak memory and available storage.
3. Rehearse a controlled failed switch and start the exact previous pair by
   ID. Verify private health, and verify that the current workbook and pending
   envelope are not replaced or resent. Do not attach an old writer to an
   unresolved envelope.
4. Keep the proof, then remove only disposable test resources. Never restore
   an older workbook over newer events as part of a code rollback.
