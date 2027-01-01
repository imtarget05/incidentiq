# The Two-Store Consistency Problem in Incident Retrieval

## Problem

Document metadata and chunks live in D1 while embeddings live in Vectorize. These stores cannot participate in one transaction. A queued job for an older document revision can finish after an edit or delete and otherwise publish stale chunks or mark the new revision processed.

## Design and trade-offs

```text
upload/update -> D1 document(version N) -> ETL queue(version N)
                                       -> embed
                                       -> Vectorize IDs document-vN-chunk
                                       -> conditional D1 chunk/status writes for version N
```

The worker checks the tenant-scoped document version before and after embedding and vector upsert. D1 chunk writes and the final processed transition also require the same version and a non-deleting status. If the generation becomes stale after an external write, cleanup targets only that document/version's vector IDs and chunks.

This is a fencing strategy, not a distributed transaction. It favors correctness over pretending both stores commit atomically. Cleanup can fail and must retry; a process crash can leave an orphaned generation until reconciliation. Reindex behavior remains bounded by the queue retry/DLQ policy.

## Verification

At commit `3930deb2405426aba5219d7f7c22f503461c87f1`, `python3 -m pytest -q` passed **133 tests**. The targeted race test `test_generation_change_during_chunk_writes_cleans_stale_points_and_rows` verifies a revision change after one chunk write: the old generation remains unprocessed, all its rows and vector IDs are cleaned, and the new revision is untouched.

Related tests cover stale queue messages, revision changes during embedding, deletion during Vectorize upsert, failed cleanup, and retry/DLQ behavior. All are deterministic fake-backed tests. They do not prove deployed D1/Vectorize consistency, live tenant isolation, or crash recovery against Cloudflare services.

## Source map and attribution

- `api/src/etl.py`: generation check, versioned vector IDs, conditional chunk/status writes, stale generation cleanup.
- `api/src/main.py`: upload/update/delete/reindex version and tenant handling.
- `tests/api/test_etl_modes.py`, `tests/api/test_etl_failure.py`, `tests/api/test_ingestion.py`: failure and retry regressions.
- The implementation and tests were AI-assisted in this session and require repository-owner review. No upstream code or dependency was added for this change.
