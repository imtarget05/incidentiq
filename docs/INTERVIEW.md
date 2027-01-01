# Interview notes: generation-fenced document indexing

1. **Why are two stores a consistency problem?** D1 and Vectorize commit independently. Queue retries and document edits can interleave with either write.
2. **What is the fencing token?** The tenant-scoped document version, copied into queue work and Vectorize IDs.
3. **Where is the invariant enforced?** `api/src/etl.py` checks the current version around embedding/upsert, uses conditional D1 chunk/status writes, and cleans a stale generation.
4. **How is the race tested?** A deterministic fake changes the document version after the first chunk write; the test checks that no old-generation chunks or vectors remain and the new document stays unprocessed.
5. **What is not proven?** The suite uses fake D1 and Vectorize implementations. It does not measure live indexing latency, prove atomicity across Cloudflare services, or cover process death at every remote write boundary.
6. **What is the trade-off?** Extra version checks and cleanup reduce stale publication but add remote operations; a failed cleanup needs retry/reconciliation rather than a success-shaped response.

Use the reproducible local command from the repo root: `python3 -m pytest -q`.
