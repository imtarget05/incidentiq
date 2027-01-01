# Repository contribution guidance

- Preserve the current API and tenant boundaries. Every document operation must remain scoped by both document ID and tenant ID.
- Treat `documents.version` as the ETL generation. Queue retries must retain the requested version; writes to chunks and status must remain conditional on that exact current generation.
- D1 and Vectorize do not share a transaction. Keep vector IDs generation-specific, clean up only the stale generation, and surface cleanup failures for retry or dead-letter handling.
- Add failure tests for out-of-order work, edits/deletes during external calls, and partial writes. Fake-backed tests do not establish live Cloudflare behavior.
- Run `python3 -m pytest -q` for API changes. Run the existing MCP checks when TypeScript tools change.
- Do not add a Cloudflare resource, incur a paid operation, deploy, publish private data, or claim production readiness without separate approval and evidence.
- Preserve existing OSS attribution and licenses. No upstream dependency is required for the generation-fencing case.
