"""AI Knowledge Platform — ETL worker logic.

Handles document chunking, Workers AI embedding, Vectorize upsert, and D1
status updates. Designed to be invoked from a Cloudflare Queues consumer with
bounded retries and a dead-letter queue.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import re
from typing import Any

MAX_CHUNK_CHARS = 800
MAX_CHUNKS_PER_DOCUMENT = 25

def _rows(result: Any) -> list[Any]:
    if isinstance(result, dict):
        return list(result.get("results") or [])
    rows = getattr(result, "results", None)
    if rows is not None:
        return list(rows)
    return list(result or [])


async def _db_all(stmt: Any) -> list[Any]:
    res = stmt.all()
    if inspect.isawaitable(res):
        res = await res
    return _rows(res)


def _changes(result: Any) -> int | None:
    meta = result.get("meta") if isinstance(result, dict) else getattr(result, "meta", None)
    value = meta.get("changes") if isinstance(meta, dict) else getattr(meta, "changes", None)
    return int(value) if value is not None else None


async def _document_is_current(env: Any, document_id: str, tenant_id: str,
                               version: int) -> bool:
    row = await env.DB.prepare(
        "SELECT id, version, status FROM documents "
        "WHERE id = ? AND tenant_id = ? AND version = ? AND status != 'deleting'"
    ).bind(document_id, tenant_id, version).first()
    return row is not None


MAX_RETRIES = 3


def coerce_payload(body: Any) -> dict[str, Any]:
    """Normalize a queue message body (Python dict/str or a JS proxy)."""
    if isinstance(body, dict):
        return body
    if isinstance(body, (bytes, bytearray)):
        body = body.decode("utf-8")
    if isinstance(body, str):
        return json.loads(body)
    try:
        from js import JSON as JSJSON  # type: ignore[import-not-found]
        return json.loads(JSJSON.stringify(body))
    except Exception:
        return json.loads(str(body))


def chunk_text(text: str, max_chars: int = MAX_CHUNK_CHARS) -> list[str]:
    text = re.sub(r"\s+", " ", text or "").strip()
    if not text:
        return []
    chunks: list[str] = []
    while len(text) > max_chars:
        cut = text.rfind(" ", 0, max_chars)
        if cut <= 0:
            cut = max_chars
        chunks.append(text[:cut])
        text = text[cut:].strip()
    if text:
        chunks.append(text)
    return chunks[:MAX_CHUNKS_PER_DOCUMENT]


async def embed_texts(env: Any, texts: list[str]) -> list[list[float] | None]:
    """Embed a batch of texts via Workers AI. Returns one vector per text."""
    if not texts:
        return []
    try:
        result = await env.ai.run(
            "@cf/qwen/qwen3-embedding-0.6b",
            {"text": texts},
        )
        raw_vectors = None
        if isinstance(result, dict):
            raw_vectors = result.get("vectors") or result.get("data")
        if raw_vectors:
            vectors: list[list[float]] = []
            for item in raw_vectors:
                if isinstance(item, dict):  # newer schema: {"embedding": [...]}
                    item = item.get("embedding") or item.get("vector") or item.get("data")
                vectors.append([float(x) for x in item])
            return vectors
    except Exception:
        pass
    return [None] * len(texts)


async def _delete_vectors_for_document(env: Any, document_id: str, tenant_id: str,
                                       version: int) -> list[str]:
    """Delete existing vectors before a reindex, propagating failures for retry.

    Returns the list of vector ids that were requested for deletion.
    """
    vector_ids: list[str] = []
    try:
        rows = await _db_all(env.DB.prepare(
            "SELECT vector_id FROM chunks WHERE document_id = ? AND tenant_id = ? AND version < ?"
        ).bind(document_id, tenant_id, version))
    except Exception as exc:
        raise RuntimeError("Could not load existing document vectors") from exc
    for r in rows or []:
        vid = r[1] if not isinstance(r, dict) else r.get("vector_id")
        if vid:
            vector_ids.append(vid)
    if vector_ids:
        last_exc = None
        for _attempt in range(3):  # Vectorize API returns transient errors while
            try:                   # its async mutation backlog is processing.
                _delete_by = getattr(env.VECTORIZE_INDEX, "deleteByIds", None)
                if _delete_by is not None:
                    await _delete_by(vector_ids)
                else:
                    await env.VECTORIZE_INDEX.delete(ids=vector_ids)
                break
            except Exception as exc:
                last_exc = exc
                await asyncio.sleep(2 * (_attempt + 1))
        else:
            raise last_exc if last_exc else RuntimeError("vectorize delete failed")
    return vector_ids


async def _cleanup_generation(env: Any, document_id: str, tenant_id: str,
                              version: int, vector_ids: list[str] | None = None) -> None:
    ids = list(vector_ids or [])
    if not ids:
        rows = await _db_all(env.DB.prepare(
            "SELECT vector_id FROM chunks WHERE document_id = ? AND tenant_id = ? AND version = ?"
        ).bind(document_id, tenant_id, version))
        ids = [
            row.get("vector_id") if isinstance(row, dict) else row[0]
            for row in rows
            if (row.get("vector_id") if isinstance(row, dict) else row[0])
        ]
    if ids:
        delete_by_ids = getattr(env.VECTORIZE_INDEX, "deleteByIds", None)
        if delete_by_ids is not None:
            await delete_by_ids(ids)
        else:
            await env.VECTORIZE_INDEX.delete(ids=ids)
    await env.DB.prepare(
        "DELETE FROM chunks WHERE document_id = ? AND tenant_id = ? AND version = ?"
    ).bind(document_id, tenant_id, version).run()


async def process_document(env: Any, document_id: str, tenant_id: str,
                           content: str, filename: str,
                           version: int = 1, attempt: int = 0,
                           reindex: bool = False) -> dict[str, Any]:
    """Process a single document end-to-end.

    Returns a status dict: {"status": "ok"|"retry"|"dlq", "chunks": n}.
    """
    try:
        if not await _document_is_current(env, document_id, tenant_id, version):
            return {"status": "stale", "chunks": 0}
    except Exception:
        return {
            "status": "retry" if attempt < MAX_RETRIES else "dlq",
            "chunks": 0,
            "reason": "generation_check_failed",
        }

    if reindex:
        try:
            await _delete_vectors_for_document(env, document_id, tenant_id, version)
        except Exception:
            return {
                "status": "retry" if attempt < MAX_RETRIES else "dlq",
                "chunks": 0,
                "reason": "vector_cleanup_failed",
            }

    chunks = chunk_text(content)
    if not chunks:
        try:
            updated = await env.DB.prepare(
                "UPDATE documents SET status = 'processed', processed_at = ?, error = NULL "
                "WHERE id = ? AND tenant_id = ? AND version = ? AND status != 'deleting'"
            ).bind(int(__import__("time").time() * 1000), document_id, tenant_id, version).run()
        except Exception:
            return {
                "status": "retry" if attempt < MAX_RETRIES else "dlq",
                "chunks": 0,
                "reason": "document_status_update_failed",
            }
        if _changes(updated) == 0:
            return {"status": "stale", "chunks": 0}
        return {"status": "ok", "chunks": 0}

    # DR-drill failure injection: when the deployment sets ETL_TEST_FAIL_EMBEDDING,
    # embeddings are reported as missing so the retry->DLQ path can be exercised
    # end-to-end (document ends in status 'failed', message lands in the DLQ).
    if str(getattr(env, "ETL_TEST_FAIL_EMBEDDING", "") or "").strip().lower() in ("1", "true", "yes"):
        vectors: list[Any | None] = [None] * len(chunks)
    else:
        vectors = await embed_texts(env, chunks)
    if len(vectors) != len(chunks) or any(vector is None for vector in vectors):
        reason = "embedding_incomplete"
        return {
            "status": "retry" if attempt < MAX_RETRIES else "dlq",
            "chunks": 0,
            "reason": reason,
        }

    try:
        if not await _document_is_current(env, document_id, tenant_id, version):
            return {"status": "stale", "chunks": 0}
    except Exception:
        return {
            "status": "retry" if attempt < MAX_RETRIES else "dlq",
            "chunks": 0,
            "reason": "generation_check_failed",
        }

    # Build Vectorize points with versioned ids.
    points: list[dict[str, Any]] = []
    db_rows: list[tuple] = []
    for i, (chunk, vector) in enumerate(zip(chunks, vectors)):
        point_id = f"{document_id}-v{version}-{i}"
        points.append({
            "id": point_id,
            "values": vector,
            "namespace": tenant_id,
            "metadata": {
                "document_id": document_id,
                "tenant_id": tenant_id,
                "chunk_id": point_id,
                "content": chunk,
                "filename": filename,
            },
        })
        db_rows.append((point_id, document_id, tenant_id, chunk, point_id, version))

    # Upsert to Vectorize.
    if points:
        try:
            await env.VECTORIZE_INDEX.upsert(points)
        except Exception as exc:
            if attempt < MAX_RETRIES:
                return {"status": "retry", "chunks": 0, "reason": str(exc)}
            return {"status": "dlq", "chunks": 0, "reason": str(exc)}

    try:
        if not await _document_is_current(env, document_id, tenant_id, version):
            await _cleanup_generation(
                env, document_id, tenant_id, version,
                [point["id"] for point in points],
            )
            return {"status": "stale", "chunks": 0}
    except Exception:
        return {
            "status": "retry" if attempt < MAX_RETRIES else "dlq",
            "chunks": len(points),
            "reason": "generation_check_failed",
        }

    # Persist chunk metadata to D1 and mark document processed.
    try:
        for row in db_rows:
            await env.DB.prepare(
                "INSERT INTO chunks (id, document_id, tenant_id, content, vector_id, version, created_at) "
                "SELECT ?, ?, ?, ?, ?, ?, ? WHERE EXISTS ("
                "SELECT 1 FROM documents WHERE id = ? AND tenant_id = ? AND version = ? AND status != 'deleting') "
                "ON CONFLICT(id) DO UPDATE SET content = excluded.content, "
                "vector_id = excluded.vector_id, version = excluded.version, created_at = excluded.created_at "
                "WHERE EXISTS (SELECT 1 FROM documents WHERE id = ? AND tenant_id = ? "
                "AND version = ? AND status != 'deleting')"
            ).bind(
                *row, int(__import__("time").time() * 1000),
                document_id, tenant_id, version, document_id, tenant_id, version,
            ).run()
        updated = await env.DB.prepare(
            "UPDATE documents SET status = 'processed', processed_at = ?, error = NULL "
            "WHERE id = ? AND tenant_id = ? AND version = ? AND status != 'deleting'"
        ).bind(int(__import__("time").time() * 1000), document_id, tenant_id, version).run()
    except Exception as exc:
        if attempt < MAX_RETRIES:
            return {"status": "retry", "chunks": len(points), "reason": str(exc)}
        return {"status": "dlq", "chunks": len(points), "reason": str(exc)}

    if _changes(updated) == 0:
        try:
            await _cleanup_generation(
                env, document_id, tenant_id, version,
                [point["id"] for point in points],
            )
        except Exception:
            return {
                "status": "retry" if attempt < MAX_RETRIES else "dlq",
                "chunks": 0,
                "reason": "stale_generation_cleanup_failed",
            }
        return {"status": "stale", "chunks": 0}

    return {"status": "ok", "chunks": len(points)}


async def handle_queue_message(env: Any, message: Any) -> None:
    """Cloudflare Queues consumer entry point.

    Parses the message body, runs ETL, and acks / retries / DLQs accordingly.
    """
    body = message.body
    payload = coerce_payload(body)

    job = payload.get("job")
    if job != "etl.process":
        message.ack()
        return

    document_id = payload.get("document_id")
    tenant_id = payload.get("tenant_id")
    attempt = int(payload.get("attempt", 0))
    requested_version = payload.get("version")
    reindex = bool(payload.get("reindex", False))

    # Fetch document content from D1.
    try:
        row = await env.DB.prepare(
            "SELECT id, tenant_id, content, filename, status, version FROM documents WHERE id = ? AND tenant_id = ?"
        ).bind(document_id, tenant_id).first()
    except Exception:
        # Retry on transient DB errors.
        await _retry_message(message)
        return

    if not row:
        message.ack()
        return

    content = row[2] if not isinstance(row, dict) else row["content"]
    filename = row[3] if not isinstance(row, dict) else row["filename"]
    row_version = row[5] if not isinstance(row, dict) else row.get("version", 1)
    row_status = row[4] if not isinstance(row, dict) else row.get("status")
    current_version = int(row_version)
    if row_status == "deleting":
        message.ack()
        return
    version = current_version if requested_version is None else int(requested_version)
    if version != current_version:
        try:
            await _cleanup_generation(env, document_id, tenant_id, version)
        except Exception:
            await _retry_message(message)
            return
        message.ack()
        return

    result = await process_document(env, document_id, tenant_id, content, filename,
                                    version=version, attempt=attempt, reindex=reindex)

    if result["status"] == "ok":
        message.ack()
        return

    if result["status"] == "stale":
        message.ack()
        return

    if result["status"] == "retry" and attempt < MAX_RETRIES:
        # Re-enqueue with incremented attempt for retry.
        try:
            await env.ETL_QUEUE.send(json.dumps({
                "job": "etl.process",
                "document_id": document_id,
                "tenant_id": tenant_id,
                "version": version,
                "reindex": reindex,
                "attempt": attempt + 1,
            }))
        except Exception:
            await _retry_message(message)
        else:
            message.ack()
        return

    # Dead-letter: mark document failed and send to DLQ.
    try:
        await env.DB.prepare(
            "UPDATE documents SET status = 'failed', error = ? "
            "WHERE id = ? AND tenant_id = ? AND version = ? AND status != 'deleting'"
        ).bind(result.get("reason", "etl_failed")[:500], document_id, tenant_id, version).run()
    except Exception:
        await _retry_message(message)
        return
    try:
        await env.ETL_DLQ.send(json.dumps({
            "job": "etl.process",
            "document_id": document_id,
            "tenant_id": tenant_id,
            "attempt": attempt,
            "reason": result.get("reason"),
        }))
    except Exception:
        await _retry_message(message)
        return
    message.ack()


async def _retry_message(message: Any) -> None:
    """Leave failed work unacknowledged so the queue can retry or dead-letter it."""
    try:
        retried = message.retry()
        if inspect.isawaitable(retried):
            await retried
    except Exception:
        # The platform owns retrying an unacknowledged message when retry() itself fails.
        pass
