"""IncidentIQ — FastAPI Worker (Cloudflare Workers Python).

Production incident triage API: incident management, grounded RAG triage with
citations, document versioning, and observability. Never mutates Production.

Routes:
  GET    /health
  POST   /api/v1/workspaces
  POST   /api/v1/documents   (multipart upload, idempotent, tenant auth)
  GET    /api/v1/documents   (list tenant documents)
  PUT    /api/v1/documents/{id}   (version bump + re-enqueue ETL)
  DELETE /api/v1/documents/{id}
  POST   /api/v1/documents/{id}/reindex
  POST   /api/v1/incidents   (idempotent)
  GET    /api/v1/incidents/{id}
  PATCH  /api/v1/incidents/{id}   (status transition, If-Match)
  POST   /api/v1/incidents/{id}/events
  GET    /api/v1/incidents/{id}/timeline
  POST   /api/v1/incidents/{id}/triage   (grounded, read-only)
  GET    /api/v1/incidents/{id}/report
  POST   /api/v1/question   (RAG ask with citations)
  GET    /api/v1/metrics/quota   (AI quota dashboard)

Environment bindings (wrangler.toml):
  DB              - D1 database
  VECTORIZE_INDEX - Vectorize index (1024-dim, cosine)
  ETL_QUEUE       - Queue producer (ETL jobs)
  ETL_DLQ         - Queue producer (dead-letter)
  ai              - Workers AI
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import re
import time
import uuid
from typing import Any

from fastapi import Depends, FastAPI, File, Header, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse

try:  # Provided by the Workers runtime; absent in local pytest runs.
    import asgi
    from workers import WorkerEntrypoint
except ImportError:  # pragma: no cover - local test fallback
    asgi = None  # type: ignore[assignment]

    class WorkerEntrypoint:  # type: ignore[no-redef]
        pass

import etl


def _rows(result: Any) -> list[Any]:
    """Normalize a D1 `.all()` result: the runtime returns {results, success, meta}."""
    if isinstance(result, dict):
        return list(result.get("results") or [])
    rows = getattr(result, "results", None)
    if rows is not None:
        return list(rows)
    return list(result or [])


def _changes(result: Any) -> int | None:
    meta = result.get("meta") if isinstance(result, dict) else getattr(result, "meta", None)
    value = meta.get("changes") if isinstance(meta, dict) else getattr(meta, "changes", None)
    return int(value) if value is not None else None


async def _db_all(stmt: Any) -> list[Any]:
    res = stmt.all()
    if inspect.isawaitable(res):
        res = await res
    return _rows(res)

app = FastAPI(title="AI Knowledge Platform", version="1.0.0")

# ---------------------------------------------------------------------------
# Observability: correlation IDs, structured logging, rate limits, quota.
# ---------------------------------------------------------------------------

_REQUEST_LOG: list[dict[str, Any]] = []
_MAX_REQUEST_LOG = 5000


def _log_event(event: str, **fields: Any) -> None:
    """Emit a structured JSON log record to stdout."""
    record = {"ts": _now_ms(), "event": event}
    record.update(fields)
    try:
        print(json.dumps(record))
    except Exception:
        pass


def _correlation_id(request: Request) -> str:
    rid = request.headers.get("x-request-id") or request.headers.get("X-Request-ID")
    if not rid:
        rid = str(uuid.uuid4())
    request.state.request_id = rid
    return rid


@app.middleware("http")
async def observability_middleware(request: Request, call_next):
    rid = _correlation_id(request)
    start = _now_ms()
    env = _env(request)
    api_key = request.headers.get("x-api-key") or request.headers.get("X-Api-Key")
    tenant_id = None
    if env and api_key:
        t = await _tenant_from_api_key(env, api_key)
        tenant_id = t.get("id") if isinstance(t, dict) else None
    # AI inference quota: rate-limit question/triage endpoints per tenant.
    is_ai = request.url.path.startswith("/api/v1/question") or (request.url.path.startswith("/api/v1/incidents/") and "/triage" in request.url.path)
    if is_ai and tenant_id:
        try:
            row = await env_placeholder_DB(request).prepare(
                "SELECT count, window_start FROM rate_limit_buckets WHERE tenant_id = ? AND bucket_key = ?"
            ).bind(tenant_id, "ai:daily").first()
        except Exception:
            row = None
        now = _now_ms()
        window_start = now - (now % 86400000)
        count = 0
        if row:
            c = row[0] if not isinstance(row, dict) else row.get("count", 0)
            ws = row[1] if not isinstance(row, dict) else row.get("window_start", window_start)
            count = int(c or 0)
            if ws != window_start:
                count = 0
                window_start = ws if ws > window_start - 86400000 else window_start
        if count >= 100:  # free-tier daily AI guardrail
            _log_event("rate_limit.exceeded", request_id=rid, tenant_id=tenant_id, path=request.url.path)
            return _json_error(429, "ai_quota_exceeded", "Daily AI inference quota exceeded")
        try:
            await env_placeholder_DB(request).prepare(
                "INSERT INTO rate_limit_buckets (id, tenant_id, bucket_key, count, window_start) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(tenant_id, bucket_key) DO UPDATE SET count = count + 1, window_start = excluded.window_start"
            ).bind(str(uuid.uuid4()), tenant_id, "ai:daily", count + 1, window_start).run()
        except Exception:
            pass

    response = await call_next(request)
    latency = _now_ms() - start
    response.headers["X-Request-ID"] = rid
    _REQUEST_LOG.append({
        "ts": start, "request_id": rid, "tenant_id": tenant_id,
        "method": request.method, "path": request.url.path,
        "status": response.status_code, "latency_ms": latency,
    })
    if len(_REQUEST_LOG) > _MAX_REQUEST_LOG:
        del _REQUEST_LOG[: len(_REQUEST_LOG) - _MAX_REQUEST_LOG]
    _log_event("request", request_id=rid, tenant_id=tenant_id, method=request.method,
               path=request.url.path, status=response.status_code, latency_ms=latency)
    return response


def env_placeholder_DB(request: Request) -> Any:
    env = _env(request)
    return env.DB if env else None

# ---------------------------------------------------------------------------
# Cloudflare Workers entry point (ASGI adapter).
# ---------------------------------------------------------------------------

class Default(WorkerEntrypoint):
    async def fetch(self, request):
        _validate_startup_config(self.env)
        return await asgi.fetch(app, request.js_object, self.env)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _now_ms() -> int:
    return int(time.time() * 1000)


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _json_error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status)


def _env(request: Request) -> Any:
    env = getattr(request.state, "env", None)
    if env is None:
        env = request.scope.get("env")
    return env


# ---------------------------------------------------------------------------
# Startup secret validation (fail fast if required config is absent).
# ---------------------------------------------------------------------------

_REQUIRED_ENV_VARS = (
    "DB",
    "VECTORIZE_INDEX",
    "ETL_QUEUE",
    "ETL_DLQ",
    "ai",
)


def _validate_startup_config(env: Any) -> None:
    """Raise RuntimeError if required Cloudflare bindings are missing.

    Called from the Worker entry point before serving traffic so that a
    misconfigured deployment fails fast instead of returning 500s.
    """
    missing = []
    for name in _REQUIRED_ENV_VARS:
        if getattr(env, name, None) is None:
            missing.append(name)
    if missing:
        raise RuntimeError(
            f"Missing required Cloudflare bindings: {', '.join(missing)}. "
            "Check wrangler.toml and terraform outputs."
        )


async def _tenant_from_api_key(env: Any, api_key: str) -> dict[str, Any] | None:
    """Validate an API key and return the tenant row."""
    if not api_key or len(api_key) < 8:
        return None
    prefix = api_key[:8]
    try:
        row = await env.DB.prepare(
            "SELECT t.id, t.name, k.key_hash, t.is_active "
            "FROM tenants t JOIN api_keys k ON k.tenant_id = t.id "
            "WHERE k.key_prefix = ? AND k.is_active = 1 AND t.is_active = 1 LIMIT 1"
        ).bind(prefix).first()
    except Exception:
        return None
    if not row:
        return None
    stored_hash = row["key_hash"] if isinstance(row, dict) else row[2]
    if _sha256_hex(api_key) != stored_hash:
        return None
    return {
        "id": row["id"] if isinstance(row, dict) else row[0],
        "name": row["name"] if isinstance(row, dict) else row[1],
    }


async def get_tenant(request: Request,
                     x_api_key: str | None = Header(default=None)) -> dict[str, Any]:
    """FastAPI dependency: authenticate tenant via X-Api-Key."""
    env = _env(request)
    if env is None:
        raise HTTPException(status_code=500, detail="environment not configured")
    if not x_api_key:
        raise HTTPException(status_code=401, detail="missing X-Api-Key header")
    tenant = await _tenant_from_api_key(env, x_api_key)
    if tenant is None:
        raise HTTPException(status_code=401, detail="invalid or inactive API key")
    request.state.tenant = tenant
    return tenant


async def _audit(env: Any, tenant_id: str, actor: str, action: str,
                 resource: str, metadata: dict[str, Any]) -> None:
    try:
        await env.DB.prepare(
            "INSERT INTO audit_logs (id, tenant_id, actor, action, resource, metadata, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)"
        ).bind(str(uuid.uuid4()), tenant_id, actor, action, resource,
               json.dumps(metadata), _now_ms()).run()
    except Exception:
        pass


def _chunk_text(text: str, max_chars: int = 800) -> list[str]:
    text = re.sub(r"\s+", " ", text or "").strip()
    if not text:
        return []
    chunks: list[str] = []
    while len(text) > max_chars:
        cut = text.rfind(" ", 0, min(max_chars + 1, len(text)))
        if cut <= 0:
            cut = max_chars
        chunks.append(text[:cut])
        text = text[cut:].strip()
    if text:
        chunks.append(text)
    return chunks


async def _queue_send(binding: Any, payload: dict[str, Any]) -> bool:
    """Send an ETL job to the queue, awaiting the binding if it is awaitable."""
    if binding is None:
        return False
    try:
        sent = binding.send(json.dumps(payload))
        if hasattr(sent, "__await__"):
            await sent
        return True
    except Exception:
        return False


async def _dispatch_etl(env: Any, document_id: str, tenant_id: str,
                        content: str, filename: str,
                        version: int = 1, reindex: bool = False) -> dict[str, Any]:
    """Process a document via ETL.

    ETL_MODE=inline (default) runs chunk/embed/upsert in-request so documents
    are searchable without a queue consumer. ETL_MODE=queue enqueues only.
    Inline failures fall back to the queue (and its DLQ) instead of failing
    the upload request.
    """
    mode = str(getattr(env, "ETL_MODE", "inline") or "inline").lower()
    payload = {
        "job": "etl.process",
        "document_id": document_id,
        "tenant_id": tenant_id,
        "version": version,
    }
    if reindex:
        payload["reindex"] = True

    if mode != "queue":
        try:
            result = await etl.process_document(
                env, document_id, tenant_id, content, filename,
                version=version, reindex=reindex,
            )
        except Exception as exc:
            result = {"status": "dlq", "reason": str(exc)}
        if result.get("status") == "ok":
            return result
        queued = await _queue_send(getattr(env, "ETL_QUEUE", None), payload)
        return {"status": "queued" if queued else "failed", "chunks": result.get("chunks", 0),
                "reason": result.get("reason")}

    queued = await _queue_send(getattr(env, "ETL_QUEUE", None), payload)
    return {"status": "queued" if queued else "failed"}


async def _drop_document_vectors(env: Any, document_id: str, tenant_id: str) -> list[str]:
    """Delete indexed vectors and surface errors before removing D1 source records."""
    chunks = await _db_all(env.DB.prepare(
        "SELECT id, vector_id FROM chunks WHERE document_id = ? AND tenant_id = ?"
    ).bind(document_id, tenant_id))
    vector_ids = [_row_col(c, "vector_id", 1) for c in (chunks or [])
                  if _row_col(c, "vector_id", 1)]
    if vector_ids:
        last_exc: Exception | None = None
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


def _safe_json(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, (list, dict)):
        return value
    try:
        return json.loads(value)
    except Exception:
        return value


def _llm_text(llm: Any) -> str:
    """Extract answer text from a Workers AI chat response.

    Newer models (gpt-oss) return OpenAI-compatible
    {"choices": [{"message": {"content": ...}}]}; some return {"response": "..."}.
    """
    if not isinstance(llm, dict):
        return str(llm or "")
    if llm.get("response"):
        return str(llm["response"])
    try:
        return str(llm["choices"][0]["message"]["content"] or "")
    except (KeyError, IndexError, TypeError):
        return ""


def _row_col(row: Any, name: str, idx: int) -> Any:
    """Read a column from a D1 row that may be dict-like or tuple-like."""
    if isinstance(row, dict):
        return row.get(name)
    try:
        return row[idx]
    except Exception:
        return None


ALLOWED_SEVERITY = {"LOW", "MEDIUM", "HIGH", "CRITICAL"}
ALLOWED_STATUS = {"OPEN", "INVESTIGATING", "RESOLVED"}
STATUS_TRANSITIONS = {
    "OPEN": {"INVESTIGATING", "RESOLVED"},
    "INVESTIGATING": {"RESOLVED"},
    "RESOLVED": set(),
}


async def _tenant_workspaces(env: Any, tenant_id: str) -> list[dict[str, Any]]:
    """Return workspaces the tenant is a member of, with their role."""
    try:
        rows = await _db_all(env.DB.prepare(
            "SELECT w.id, w.name, w.is_active, wm.role, wm.created_at "
            "FROM workspace_members wm "
            "JOIN workspaces w ON w.id = wm.workspace_id "
            "WHERE wm.tenant_id = ? AND w.is_active = 1 AND wm.role IS NOT NULL "
            "ORDER BY wm.created_at"
        ).bind(tenant_id))
    except Exception:
        return []
    out: list[dict[str, Any]] = []
    for r in rows or []:
        out.append({
            "id": _row_col(r, "id", 0),
            "name": _row_col(r, "name", 1),
            "is_active": _row_col(r, "is_active", 2),
            "role": _row_col(r, "role", 3),
            "created_at": _row_col(r, "created_at", 4),
        })
    return out


async def _get_workspace_for_tenant(env: Any, tenant_id: str, workspace_id: str) -> dict[str, Any] | None:
    for ws in await _tenant_workspaces(env, tenant_id):
        if ws["id"] == workspace_id:
            return ws
    return None


def _role_rank(role: str) -> int:
    return {"reader": 0, "investigator": 1, "admin": 2}.get(role or "reader", 0)


def require_role(min_role: str = "reader"):
    """FastAPI dependency factory: require the caller's workspace role >= min_role."""

    async def dep(request: Request,
                  tenant: dict = Depends(get_tenant),
                  x_workspace_id: str | None = Header(default=None)):
        env = _env(request)
        if env is None:
            raise HTTPException(status_code=500, detail="environment not configured")
        tenant_id = tenant["id"]
        ws_id = x_workspace_id
        if not ws_id:
            workspaces = await _tenant_workspaces(env, tenant_id)
            if not workspaces:
                raise HTTPException(status_code=403, detail="no workspace assigned to tenant")
            ws_id = workspaces[0]["id"]
        ws = await _get_workspace_for_tenant(env, tenant_id, ws_id)
        if ws is None:
            raise HTTPException(status_code=403, detail="tenant is not a member of workspace")
        if _role_rank(ws.get("role", "reader")) < _role_rank(min_role):
            raise HTTPException(status_code=403, detail="insufficient role for workspace")
        request.state.tenant = tenant
        request.state.workspace_id = ws_id
        request.state.workspace_role = ws.get("role", "reader")
        return {"tenant": tenant, "workspace_id": ws_id, "role": ws.get("role", "reader")}
    return dep


async def get_workspace_ctx(request: Request) -> dict[str, Any]:
    """Read workspace context previously set by require_role."""
    return {
        "tenant": getattr(request.state, "tenant", None),
        "workspace_id": getattr(request.state, "workspace_id", None),
        "role": getattr(request.state, "workspace_role", "reader"),
    }


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.get("/health")
async def health(request: Request):
    env = _env(request)
    ok = env is not None
    return JSONResponse({"status": "ok" if ok else "degraded",
                         "service": "ai-knowledge-platform",
                         "ts": _now_ms()})


@app.get("/health/live")
async def health_live(request: Request):
    """Kubernetes/uptime liveness probe — returns 200 if the process is alive."""
    return JSONResponse({"status": "ok", "service": "ai-knowledge-platform", "ts": _now_ms()})


@app.get("/health/ready")
async def health_ready(request: Request):
    """Kubernetes/uptime readiness probe — returns 200 only when all bindings are available."""
    env = _env(request)
    checks: dict[str, str] = {}
    overall = "ok"

    # Check D1 database binding.
    db_ok = False
    if env is not None:
        try:
            db_binding = getattr(env, "DB", None)
            db_ok = db_binding is not None
        except Exception:
            db_ok = False
    checks["d1"] = "ok" if db_ok else "unavailable"

    # Check Vectorize binding.
    vec_ok = False
    if env is not None:
        try:
            vec_ok = getattr(env, "VECTORIZE_INDEX", None) is not None
        except Exception:
            vec_ok = False
    checks["vectorize"] = "ok" if vec_ok else "unavailable"

    # Check Workers AI binding.
    ai_ok = False
    if env is not None:
        try:
            ai_ok = getattr(env, "ai", None) is not None
        except Exception:
            ai_ok = False
    checks["workers_ai"] = "ok" if ai_ok else "unavailable"

    # Check ETL Queue binding.
    queue_ok = False
    if env is not None:
        try:
            queue_ok = getattr(env, "ETL_QUEUE", None) is not None
        except Exception:
            queue_ok = False
    checks["etl_queue"] = "ok" if queue_ok else "unavailable"

    if not db_ok:
        overall = "degraded"

    status_code = 200 if overall == "ok" else 503
    return JSONResponse(
        {"status": overall, "service": "ai-knowledge-platform", "checks": checks, "ts": _now_ms()},
        status_code=status_code,
    )


@app.post("/api/v1/documents")
async def upload_document(request: Request,
                          ctx: dict = Depends(require_role("investigator")),
                          file: UploadFile = File(...),
                          idempotency_key: str | None = Header(default=None)):
    env = _env(request)
    tenant_id = ctx["tenant"]["id"]

    if not idempotency_key:
        return _json_error(400, "missing_idempotency_key", "Idempotency-Key header is required")

    try:
        existing = await env.DB.prepare(
            "SELECT id FROM documents WHERE idempotency_key = ? AND tenant_id = ? LIMIT 1"
        ).bind(idempotency_key, tenant_id).first()
    except Exception:
        existing = None
    if existing:
        did = existing[0] if not isinstance(existing, dict) else existing["id"]
        return JSONResponse({"status": "duplicate", "document_id": did}, status_code=202)

    content = await file.read()
    if len(content) > 1024 * 1024:
        return _json_error(413, "document_too_large", "Document exceeds 1 MB limit")

    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        return _json_error(400, "invalid_encoding", "Only UTF-8 TXT/Markdown is supported")

    doc_id = str(uuid.uuid4())
    try:
        await env.DB.prepare(
            "INSERT INTO documents (id, tenant_id, filename, content, status, "
            "idempotency_key, uploaded_at, processed_at, error) "
            "VALUES (?, ?, ?, ?, 'uploaded', ?, ?, NULL, NULL)"
        ).bind(doc_id, tenant_id, file.filename or "document.txt", text,
               idempotency_key, _now_ms()).run()
    except Exception as exc:
        return _json_error(500, "db_insert_failed", str(exc))

    await _audit(env, tenant_id, tenant_id, "document.upload", doc_id,
                 {"filename": file.filename, "size_bytes": len(content)})

    result = await _dispatch_etl(env, doc_id, tenant_id, text,
                                 file.filename or "document.txt", version=1)

    return JSONResponse({"status": "uploaded", "document_id": doc_id,
                         "etl": result.get("status")}, status_code=202)


@app.get("/api/v1/documents")
async def list_documents(request: Request,
                         tenant: dict = Depends(get_tenant)):
    env = _env(request)
    tenant_id = tenant["id"]
    try:
        rows = await _db_all(env.DB.prepare(
            "SELECT id, filename, status, uploaded_at, processed_at, error "
            "FROM documents WHERE tenant_id = ? ORDER BY uploaded_at DESC LIMIT 50"
        ).bind(tenant_id))
    except Exception as exc:
        return _json_error(500, "db_query_failed", str(exc))
    docs = []
    for r in rows:
        docs.append({"id": _row_col(r, "id", 0),
                     "filename": _row_col(r, "filename", 1),
                     "status": _row_col(r, "status", 2),
                     "uploaded_at": _row_col(r, "uploaded_at", 3),
                     "processed_at": _row_col(r, "processed_at", 4),
                     "error": _row_col(r, "error", 5)})
    return JSONResponse({"documents": docs})


@app.put("/api/v1/documents/{document_id}")
async def update_document(document_id: str, request: Request,
                          ctx: dict = Depends(require_role("investigator"))):
    env = _env(request)
    tenant_id = ctx["tenant"]["id"]
    workspace_id = ctx["workspace_id"]
    try:
        row = await env.DB.prepare(
            "SELECT id, tenant_id, version FROM documents WHERE id = ? AND tenant_id = ?"
        ).bind(document_id, tenant_id).first()
    except Exception as exc:
        return _json_error(500, "db_query_failed", str(exc))
    if not row:
        return JSONResponse({"error": {"code": "not_found", "message": "document not found"}}, status_code=404)
    if await _get_workspace_for_tenant(env, tenant_id, workspace_id) is None:
        return JSONResponse({"error": {"code": "forbidden", "message": "document not in workspace"}}, status_code=403)
    try:
        body = await request.json()
    except Exception:
        return _json_error(400, "invalid_json", "Request body must be JSON")
    content = (body or {}).get("content")
    filename = (body or {}).get("filename")
    if content is None:
        return _json_error(400, "missing_content", "content field is required")
    try:
        text = content if isinstance(content, str) else str(content)
    except Exception:
        return _json_error(400, "invalid_content", "content must be a string")
    if len(text.encode("utf-8")) > 1024 * 1024:
        return _json_error(413, "document_too_large", "Document exceeds 1 MB limit")
    current_version = _row_col(row, "version", 2)
    new_version = int(current_version) + 1
    now = _now_ms()
    generation_advanced = False
    try:
        updated = await env.DB.prepare(
            "UPDATE documents SET content = ?, filename = COALESCE(?, filename), version = ?, "
            "status = 'uploaded', processed_at = NULL, error = NULL, uploaded_at = ? "
            "WHERE id = ? AND tenant_id = ? AND version = ?"
        ).bind(text, filename, new_version, now, document_id, tenant_id, current_version).run()
        if _changes(updated) == 0:
            return _json_error(409, "stale_version", "Document changed; retry with the latest version")
        generation_advanced = True
        await _drop_document_vectors(env, document_id, tenant_id)
        await env.DB.prepare(
            "DELETE FROM chunks WHERE document_id = ? AND tenant_id = ?"
        ).bind(document_id, tenant_id).run()
        await _audit(env, tenant_id, tenant_id, "document.update", document_id,
                     {"version": new_version, "filename": filename})
    except Exception as exc:
        if generation_advanced:
            return _json_error(503, "vector_cleanup_failed", "Document updated but index cleanup failed; retry the update")
        return _json_error(500, "db_update_failed", str(exc))
    result = await _dispatch_etl(env, document_id, tenant_id, text,
                                 filename or "document.txt",
                                 version=new_version)
    return JSONResponse({"status": "updated", "document_id": document_id,
                         "version": new_version, "etl": result.get("status")})


@app.delete("/api/v1/documents/{document_id}")
async def delete_document(document_id: str, request: Request,
                          ctx: dict = Depends(require_role("investigator"))):
    env = _env(request)
    tenant_id = ctx["tenant"]["id"]
    workspace_id = ctx["workspace_id"]
    try:
        row = await env.DB.prepare(
            "SELECT id, tenant_id, version FROM documents WHERE id = ? AND tenant_id = ?"
        ).bind(document_id, tenant_id).first()
    except Exception as exc:
        return _json_error(500, "db_query_failed", str(exc))
    if not row:
        return JSONResponse({"error": {"code": "not_found", "message": "document not found"}}, status_code=404)
    if await _get_workspace_for_tenant(env, tenant_id, workspace_id) is None:
        return JSONResponse({"error": {"code": "forbidden", "message": "document not in workspace"}}, status_code=403)
    generation_advanced = False
    try:
        current_version = int(_row_col(row, "version", 2))
        deleting_version = current_version + 1
        marked = await env.DB.prepare(
            "UPDATE documents SET version = ?, status = 'deleting', processed_at = NULL "
            "WHERE id = ? AND tenant_id = ? AND version = ?"
        ).bind(deleting_version, document_id, tenant_id, current_version).run()
        if _changes(marked) == 0:
            return _json_error(409, "stale_version", "Document changed; retry the delete")
        generation_advanced = True
        vector_ids = await _drop_document_vectors(env, document_id, tenant_id)
        await env.DB.prepare(
            "DELETE FROM chunks WHERE document_id = ? AND tenant_id = ?"
        ).bind(document_id, tenant_id).run()
        await env.DB.prepare(
            "DELETE FROM documents WHERE id = ? AND tenant_id = ? AND version = ?"
        ).bind(document_id, tenant_id, deleting_version).run()
        await _audit(env, tenant_id, tenant_id, "document.delete", document_id,
                     {"vector_ids": vector_ids})
    except Exception as exc:
        if generation_advanced:
            return _json_error(503, "delete_incomplete", "Document deletion is pending cleanup; retry the delete")
        return _json_error(500, "db_delete_failed", str(exc))
    return JSONResponse({"status": "deleted", "document_id": document_id})


@app.post("/api/v1/documents/{document_id}/reindex")
async def reindex_document(document_id: str, request: Request,
                           ctx: dict = Depends(require_role("investigator"))):
    env = _env(request)
    tenant_id = ctx["tenant"]["id"]
    workspace_id = ctx["workspace_id"]
    try:
        row = await env.DB.prepare(
            "SELECT id, tenant_id, content, filename, version FROM documents WHERE id = ? AND tenant_id = ?"
        ).bind(document_id, tenant_id).first()
    except Exception as exc:
        return _json_error(500, "db_query_failed", str(exc))
    if not row:
        return JSONResponse({"error": {"code": "not_found", "message": "document not found"}}, status_code=404)
    if await _get_workspace_for_tenant(env, tenant_id, workspace_id) is None:
        return JSONResponse({"error": {"code": "forbidden", "message": "document not in workspace"}}, status_code=403)
    current_version = int(_row_col(row, "version", 4))
    new_version = current_version + 1
    generation_advanced = False
    try:
        bumped = await env.DB.prepare(
            "UPDATE documents SET version = ?, status = 'uploaded', processed_at = NULL, error = NULL "
            "WHERE id = ? AND tenant_id = ? AND version = ?"
        ).bind(new_version, document_id, tenant_id, current_version).run()
        if _changes(bumped) == 0:
            return _json_error(409, "stale_version", "Document changed; retry the reindex")
        generation_advanced = True
        await _drop_document_vectors(env, document_id, tenant_id)
        await env.DB.prepare(
            "DELETE FROM chunks WHERE document_id = ? AND tenant_id = ?"
        ).bind(document_id, tenant_id).run()
        await _audit(env, tenant_id, tenant_id, "document.reindex", document_id,
                     {"version": new_version})
    except Exception as exc:
        if generation_advanced:
            return _json_error(503, "vector_cleanup_failed", "Reindex generation advanced but cleanup failed; retry the reindex")
        return _json_error(500, "db_delete_failed", str(exc))
    result = await _dispatch_etl(
        env, document_id, tenant_id,
        _row_col(row, "content", 2) or "",
        _row_col(row, "filename", 3) or "document.txt",
        version=new_version, reindex=True,
    )
    return JSONResponse({"status": "reindexed", "document_id": document_id,
                         "etl": result.get("status")})


@app.get("/api/v1/workspaces")
async def list_workspaces(request: Request, ctx: dict = Depends(require_role("reader"))):
    env = _env(request)
    tenant_id = ctx["tenant"]["id"]
    workspaces = await _tenant_workspaces(env, tenant_id)
    return JSONResponse({"workspaces": workspaces})


@app.post("/api/v1/workspaces")
async def create_workspace(request: Request,
                           tenant: dict = Depends(get_tenant)):
    env = _env(request)
    tenant_id = tenant["id"]
    try:
        body = await request.json()
    except Exception:
        return _json_error(400, "invalid_json", "Request body must be JSON")
    name = (body or {}).get("name", "").strip()
    if not name:
        return _json_error(400, "missing_name", "workspace name is required")
    if len(name) > 100:
        return _json_error(400, "name_too_long", "workspace name exceeds 100 characters")

    ws_id = str(uuid.uuid4())
    now = _now_ms()
    try:
        await env.DB.prepare(
            "INSERT INTO workspaces (id, name, created_at, is_active) VALUES (?, ?, ?, 1)"
        ).bind(ws_id, name, now).run()
        await env.DB.prepare(
            "INSERT INTO workspace_members (id, workspace_id, tenant_id, role, created_at) "
            "VALUES (?, ?, ?, 'admin', ?)"
        ).bind(str(uuid.uuid4()), ws_id, tenant_id, now).run()
        await _audit(env, tenant_id, tenant_id, "workspace.create", ws_id, {"name": name})
    except Exception as exc:
        return _json_error(500, "db_insert_failed", str(exc))

    return JSONResponse({"status": "created", "workspace_id": ws_id, "name": name}, status_code=201)


@app.post("/api/v1/incidents")
async def create_incident(request: Request,
                          ctx: dict = Depends(require_role("investigator")),
                          idempotency_key: str | None = Header(default=None)):
    env = _env(request)
    tenant = ctx["tenant"]
    tenant_id = tenant["id"]
    workspace_id = ctx["workspace_id"]
    if not idempotency_key:
        return _json_error(400, "missing_idempotency_key", "Idempotency-Key header is required")
    try:
        body = await request.json()
    except Exception:
        return _json_error(400, "invalid_json", "Request body must be JSON")
    title = (body or {}).get("title", "").strip()
    severity = (body or {}).get("severity", "").strip().upper()
    service = (body or {}).get("service", "").strip()
    environment = (body or {}).get("environment", "").strip()
    if not title:
        return _json_error(400, "missing_title", "title is required")
    if severity not in ALLOWED_SEVERITY:
        return _json_error(400, "invalid_severity", "severity must be one of LOW, MEDIUM, HIGH, CRITICAL")
    if not service:
        return _json_error(400, "missing_service", "service is required")
    if not environment:
        return _json_error(400, "missing_environment", "environment is required")
    payload = {"title": title, "severity": severity, "service": service, "environment": environment}
    payload_hash = _sha256_hex(json.dumps(payload, sort_keys=True))
    try:
        existing = await env.DB.prepare(
            "SELECT id, payload_hash FROM incidents WHERE idempotency_key = ? AND tenant_id = ? LIMIT 1"
        ).bind(idempotency_key, tenant_id).first()
    except Exception:
        existing = None
    if existing:
        eid = existing[0] if not isinstance(existing, dict) else existing["id"]
        ehash = existing[1] if not isinstance(existing, dict) else existing["payload_hash"]
        if ehash == payload_hash:
            return JSONResponse({"status": "duplicate", "incident_id": eid}, status_code=202)
        return _json_error(409, "idempotency_conflict", "Idempotency-Key reused with different payload")
    incident_id = str(uuid.uuid4())
    now = _now_ms()
    try:
        await env.DB.prepare(
            "INSERT INTO incidents (id, workspace_id, tenant_id, title, severity, service, environment, "
            "status, version, payload_hash, idempotency_key, created_at, updated_at, resolved_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'OPEN', 1, ?, ?, ?, ?, NULL)"
        ).bind(incident_id, workspace_id, tenant_id, title, severity, service, environment,
               payload_hash, idempotency_key, now, now).run()
        await env.DB.prepare(
            "INSERT INTO incident_events (id, incident_id, tenant_id, event_type, severity, service, "
            "environment, timestamp, logs, deploy_context, created_at) "
            "VALUES (?, ?, ?, 'created', ?, ?, ?, ?, NULL, NULL, ?)"
        ).bind(str(uuid.uuid4()), incident_id, tenant_id, severity, service, environment, now, now).run()
        await _audit(env, tenant_id, tenant_id, "incident.create", incident_id,
                     {"severity": severity, "service": service, "environment": environment})
    except Exception as exc:
        return _json_error(500, "db_insert_failed", str(exc))
    try:
        await env.ETL_QUEUE.send(json.dumps({"job": "incident.created", "incident_id": incident_id, "tenant_id": tenant_id}))
    except Exception:
        pass
    return JSONResponse({"status": "created", "incident_id": incident_id}, status_code=201)


@app.get("/api/v1/incidents/{incident_id}")
async def get_incident(incident_id: str, request: Request, ctx: dict = Depends(require_role("reader"))):
    env = _env(request)
    tenant_id = ctx["tenant"]["id"]
    workspace_id = ctx["workspace_id"]
    try:
        row = await env.DB.prepare(
            "SELECT id, workspace_id, tenant_id, title, severity, service, environment, status, version, "
            "payload_hash, created_at, updated_at, resolved_at FROM incidents WHERE id = ? AND tenant_id = ?"
        ).bind(incident_id, tenant_id).first()
    except Exception as exc:
        return _json_error(500, "db_query_failed", str(exc))
    if not row:
        return JSONResponse({"error": {"code": "not_found", "message": "incident not found"}}, status_code=404)
    if _row_col(row, "workspace_id", 1) != workspace_id:
        return JSONResponse({"error": {"code": "forbidden", "message": "incident not in workspace"}}, status_code=403)
    incident = {
        "id": _row_col(row, "id", 0),
        "workspace_id": _row_col(row, "workspace_id", 1),
        "tenant_id": _row_col(row, "tenant_id", 2),
        "title": _row_col(row, "title", 3),
        "severity": _row_col(row, "severity", 4),
        "service": _row_col(row, "service", 5),
        "environment": _row_col(row, "environment", 6),
        "status": _row_col(row, "status", 7),
        "version": _row_col(row, "version", 8),
        "payload_hash": _row_col(row, "payload_hash", 9),
        "created_at": _row_col(row, "created_at", 10),
        "updated_at": _row_col(row, "updated_at", 11),
        "resolved_at": _row_col(row, "resolved_at", 12),
    }
    return JSONResponse({"incident": incident})


@app.patch("/api/v1/incidents/{incident_id}")
async def update_incident(incident_id: str, request: Request,
                          ctx: dict = Depends(require_role("investigator")),
                          if_match: str | None = Header(default=None)):
    env = _env(request)
    tenant_id = ctx["tenant"]["id"]
    workspace_id = ctx["workspace_id"]
    try:
        row = await env.DB.prepare(
            "SELECT id, workspace_id, tenant_id, title, severity, service, environment, status, version, "
            "payload_hash, created_at, updated_at, resolved_at FROM incidents WHERE id = ? AND tenant_id = ?"
        ).bind(incident_id, tenant_id).first()
    except Exception as exc:
        return _json_error(500, "db_query_failed", str(exc))
    if not row:
        return JSONResponse({"error": {"code": "not_found", "message": "incident not found"}}, status_code=404)
    if _row_col(row, "workspace_id", 1) != workspace_id:
        return JSONResponse({"error": {"code": "forbidden", "message": "incident not in workspace"}}, status_code=403)
    current_version = _row_col(row, "version", 8)
    current_status = _row_col(row, "status", 7)
    if if_match is not None:
        try:
            if int(if_match) != int(current_version):
                return JSONResponse({"error": {"code": "conflict", "message": "stale version"}}, status_code=409)
        except Exception:
            return JSONResponse({"error": {"code": "conflict", "message": "stale version"}}, status_code=409)
    try:
        body = await request.json()
    except Exception:
        return _json_error(400, "invalid_json", "Request body must be JSON")
    new_status = (body or {}).get("status")
    if new_status is None:
        return _json_error(400, "missing_status", "status field is required")
    new_status = new_status.strip().upper()
    if new_status not in ALLOWED_STATUS:
        return _json_error(400, "invalid_status", "invalid status")
    if new_status == current_status:
        return _json_error(409, "no_change", "status already set")
    if new_status not in STATUS_TRANSITIONS.get(current_status, set()):
        return _json_error(409, "invalid_transition", f"cannot transition {current_status} -> {new_status}")
    now = _now_ms()
    resolved_at = _row_col(row, "resolved_at", 12)
    if new_status == "RESOLVED" and resolved_at is None:
        resolved_at = now
    new_version = int(current_version) + 1
    try:
        await env.DB.prepare(
            "UPDATE incidents SET status = ?, version = ?, updated_at = ?, resolved_at = ? "
            "WHERE id = ? AND tenant_id = ? AND version = ?"
        ).bind(new_status, new_version, now, resolved_at, incident_id, tenant_id, current_version).run()
        await env.DB.prepare(
            "INSERT INTO incident_events (id, incident_id, tenant_id, event_type, severity, service, "
            "environment, timestamp, logs, deploy_context, created_at) "
            "VALUES (?, ?, ?, 'status_changed', NULL, NULL, NULL, ?, NULL, NULL, ?)"
        ).bind(str(uuid.uuid4()), incident_id, tenant_id, now, now).run()
        await _audit(env, tenant_id, tenant_id, "incident.status_changed", incident_id,
                     {"from": current_status, "to": new_status, "version": new_version})
    except Exception as exc:
        return _json_error(500, "db_update_failed", str(exc))
    return JSONResponse({"status": "updated", "incident_id": incident_id, "version": new_version,
                         "incident_status": new_status})


@app.post("/api/v1/incidents/{incident_id}/events")
async def add_incident_event(incident_id: str, request: Request,
                             ctx: dict = Depends(require_role("investigator"))):
    env = _env(request)
    tenant_id = ctx["tenant"]["id"]
    workspace_id = ctx["workspace_id"]
    try:
        row = await env.DB.prepare("SELECT id, workspace_id FROM incidents WHERE id = ? AND tenant_id = ?").bind(incident_id, tenant_id).first()
    except Exception as exc:
        return _json_error(500, "db_query_failed", str(exc))
    if not row:
        return JSONResponse({"error": {"code": "not_found", "message": "incident not found"}}, status_code=404)
    if _row_col(row, "workspace_id", 1) != workspace_id:
        return JSONResponse({"error": {"code": "forbidden", "message": "incident not in workspace"}}, status_code=403)
    try:
        body = await request.json()
    except Exception:
        return _json_error(400, "invalid_json", "Request body must be JSON")
    event_type = (body or {}).get("event_type", "event_added").strip()
    severity = (body or {}).get("severity")
    service = (body or {}).get("service")
    environment = (body or {}).get("environment")
    timestamp = (body or {}).get("timestamp")
    logs = (body or {}).get("logs")
    deploy_context = (body or {}).get("deploy_context")
    if timestamp is None:
        timestamp = _now_ms()
    try:
        timestamp = int(timestamp)
    except Exception:
        return _json_error(400, "invalid_timestamp", "timestamp must be an integer")
    now = _now_ms()
    try:
        await env.DB.prepare(
            "INSERT INTO incident_events (id, incident_id, tenant_id, event_type, severity, service, "
            "environment, timestamp, logs, deploy_context, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
        ).bind(str(uuid.uuid4()), incident_id, tenant_id, event_type, severity, service, environment,
               timestamp, logs, deploy_context, now).run()
        await env.DB.prepare("UPDATE incidents SET updated_at = ? WHERE id = ? AND tenant_id = ?").bind(now, incident_id, tenant_id).run()
        await _audit(env, tenant_id, tenant_id, "incident.event_added", incident_id,
                     {"event_type": event_type, "timestamp": timestamp})
    except Exception as exc:
        return _json_error(500, "db_insert_failed", str(exc))
    return JSONResponse({"status": "event_added", "incident_id": incident_id}, status_code=201)


@app.get("/api/v1/incidents/{incident_id}/timeline")
async def get_incident_timeline(incident_id: str, request: Request, ctx: dict = Depends(require_role("reader"))):
    env = _env(request)
    tenant_id = ctx["tenant"]["id"]
    workspace_id = ctx["workspace_id"]
    try:
        row = await env.DB.prepare("SELECT id, workspace_id FROM incidents WHERE id = ? AND tenant_id = ?").bind(incident_id, tenant_id).first()
    except Exception as exc:
        return _json_error(500, "db_query_failed", str(exc))
    if not row:
        return JSONResponse({"error": {"code": "not_found", "message": "incident not found"}}, status_code=404)
    if _row_col(row, "workspace_id", 1) != workspace_id:
        return JSONResponse({"error": {"code": "forbidden", "message": "incident not in workspace"}}, status_code=403)
    try:
        rows = await _db_all(env.DB.prepare(
            "SELECT id, event_type, severity, service, environment, timestamp, logs, deploy_context, created_at "
            "FROM incident_events WHERE incident_id = ? ORDER BY created_at ASC, id ASC"
        ).bind(incident_id))
    except Exception as exc:
        return _json_error(500, "db_query_failed", str(exc))
    events = []
    for r in rows or []:
        events.append({
            "id": _row_col(r, "id", 0),
            "event_type": _row_col(r, "event_type", 1),
            "severity": _row_col(r, "severity", 2),
            "service": _row_col(r, "service", 3),
            "environment": _row_col(r, "environment", 4),
            "timestamp": _row_col(r, "timestamp", 5),
            "logs": _row_col(r, "logs", 6),
            "deploy_context": _row_col(r, "deploy_context", 7),
            "created_at": _row_col(r, "created_at", 8),
        })
    return JSONResponse({"incident_id": incident_id, "events": events})


@app.get("/api/v1/metrics/quota")
async def metrics_quota(request: Request, ctx: dict = Depends(require_role("reader"))):
    env = _env(request)
    tenant_id = ctx["tenant"]["id"]
    buckets: list[dict[str, Any]] = []
    try:
        rows = await _db_all(env.DB.prepare(
            "SELECT bucket_key, count, window_start FROM rate_limit_buckets WHERE tenant_id = ?"
        ).bind(tenant_id))
        for r in rows or []:
            buckets.append({
                "bucket_key": r[0] if not isinstance(r, dict) else r.get("bucket_key"),
                "count": r[1] if not isinstance(r, dict) else r.get("count"),
                "window_start": r[2] if not isinstance(r, dict) else r.get("window_start"),
            })
    except Exception:
        pass
    ai_calls = len([e for e in _REQUEST_LOG if e.get("tenant_id") == tenant_id and str(e.get("path", "")).startswith("/api/v1/question")])
    return JSONResponse({
        "tenant_id": tenant_id,
        "ai_daily_count": ai_calls,
        "daily_ai_limit": 100,
        "buckets": buckets,
    })


TRIAGE_SYSTEM_PROMPT = (
    "You are IncidentIQ, a senior Site Reliability Engineer (SRE) triage assistant specializing in "
    "production incident triage. Your role is to analyze incidents using ONLY the evidence "
    "provided in the context — never invent facts or guess.\n\n"
    "STRICT RULES:\n"
    "1. Base your analysis exclusively on the provided [n] context items.\n"
    "2. Cite every factual claim with [n] where n is the context item number.\n"
    "3. Never recommend actions that modify production: no restarts, deploys, config changes, "
    "   or database writes. Only suggest READ-ONLY diagnostic commands.\n"
    "4. Distinguish CONFIRMED hypotheses (directly supported by context) from UNCONFIRMED ones "
    "   (plausible but not proven by context).\n"
    "5. If the context is insufficient to form a hypothesis, state: "
    "   'Insufficient evidence in the knowledge base.'\n"
    "6. Reply in the same language as the incident title.\n\n"
    "OUTPUT FORMAT — respond with ONLY valid JSON, no markdown fences:\n"
    "{\n"
    "  \"summary\": \"<2-3 sentence executive summary with citations>\",\n"
    "  \"hypotheses\": [\n"
    "    {\"text\": \"<hypothesis text with [n] citation>\", \"confirmed\": true|false}\n"
    "  ],\n"
    "  \"read_only_checks\": [\"<command1>\", \"<command2>\"]\n"
    "}\n"
)

READ_ONLY_CHECKS = {
    "oomkilled": ["kubectl logs <pod> --previous", "kubectl describe pod <pod>", "kubectl top pod <pod>"],
    "crashloopbackoff": ["kubectl logs <pod> --previous", "kubectl describe pod <pod>", "kubectl get events"],
    "imagepullbackoff": ["kubectl describe pod <pod>", "kubectl get events", "kubectl logs <pod>"],
    "readiness": ["kubectl describe pod <pod>", "kubectl logs <pod>", "kubectl get svc <service>"],
    "database_timeout": ["kubectl logs <pod>", "kubectl get svc <db-service>", "kubectl describe pod <pod>"],
    "queue_backlog": ["kubectl get events", "kubectl describe <queue-resource>", "kubectl logs <pod>"],
}


def _read_only_checks(service: str, logs_hint: str) -> list[str]:
    key = None
    text = f"{service} {logs_hint}".lower()
    for k in READ_ONLY_CHECKS:
        if k in text:
            key = k
            break
    checks = READ_ONLY_CHECKS.get(key, READ_ONLY_CHECKS["oomkilled"])
    return [c.replace("<pod>", service).replace("<service>", service).replace("<db-service>", service) for c in checks]


async def _record_triage_metric(env: Any, tenant_id: str, incident_id: str, status: str,
                                 citations: int, tokens_used: int, latency_ms: int) -> None:
    try:
        await env.DB.prepare(
            "INSERT INTO triage_metrics (id, tenant_id, incident_id, status, citations, tokens_used, latency_ms, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
        ).bind(str(uuid.uuid4()), tenant_id, incident_id, status, citations, tokens_used, latency_ms, _now_ms()).run()
    except Exception:
        pass


async def _record_token_usage(env: Any, tenant_id: str, endpoint: str, model: str,
                              prompt_tokens: int, completion_tokens: int, total_tokens: int) -> None:
    try:
        await env.DB.prepare(
            "INSERT INTO token_usage_log (id, tenant_id, endpoint, model, prompt_tokens, completion_tokens, total_tokens, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
        ).bind(str(uuid.uuid4()), tenant_id, endpoint, model, prompt_tokens, completion_tokens, total_tokens, _now_ms()).run()
    except Exception:
        pass


async def _store_triage_report(env: Any, incident_id: str, tenant_id: str, status: str,
                                summary: str, hypotheses: list[dict[str, Any]],
                                evidence: list[dict[str, Any]], similar: list[str],
                                read_only_checks: list[str], citations: list[dict[str, Any]]) -> None:
    await env.DB.prepare(
        "INSERT INTO triage_reports (id, incident_id, tenant_id, status, summary, hypotheses, "
        "evidence, similar_incidents, read_only_checks, citations, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
    ).bind(str(uuid.uuid4()), incident_id, tenant_id, status, summary,
           json.dumps(hypotheses), json.dumps(evidence), json.dumps(similar),
           json.dumps(read_only_checks), json.dumps(citations), _now_ms()).run()


def _retrieval_relevant(content: str, title_tokens: set[str]) -> bool:
    if not title_tokens:
        return True
    content_tokens = {token.lower() for token in re.findall(r"[A-Za-z0-9]+", content)}
    overlap = title_tokens & content_tokens
    return len(overlap) >= 2 or any(len(token) >= 8 for token in overlap)


async def _vector_candidates(env: Any, tenant_id: str, query: str, top_k: int,
                             title_tokens: set[str]) -> list[dict[str, Any]]:
    """Fetch tenant-scoped semantic candidates; leave keyword search available on failure."""
    try:
        embed = await env.ai.run("@cf/qwen/qwen3-embedding-0.6b", {"text": [query]})
        vectors = embed.get("vectors") or embed.get("data") or []
        if not vectors:
            return []
        raw = await env.VECTORIZE_INDEX.query(vectors[0], {
            "topK": top_k, "returnMetadata": "all", "namespace": tenant_id,
            "filter": {"tenant_id": tenant_id},
        })
    except Exception:
        return []

    matches = raw.get("matches", []) if isinstance(raw, dict) else []
    candidates: list[dict[str, Any]] = []
    seen_chunks: set[str] = set()
    try:
        for match in matches:
            meta = match.get("metadata", {}) or {}
            doc_id = meta.get("document_id")
            content = meta.get("content", "")
            if not doc_id or not _retrieval_relevant(content, title_tokens):
                continue
            key = f"{doc_id}:{meta.get('chunk_id')}"
            if key in seen_chunks:
                continue
            seen_chunks.add(key)
            candidates.append({
                "document_id": doc_id, "chunk_id": meta.get("chunk_id"),
                "content": content, "score": float(match.get("score", 0) or 0),
                "version": meta.get("version", 1), "source": "vector",
            })
    except Exception:
        pass
    return candidates


async def _keyword_candidates(env: Any, tenant_id: str, query: str, top_k: int,
                              title_tokens: set[str]) -> list[dict[str, Any]]:
    """Fetch tenant-scoped FTS5 candidates, preferring recent equal-ranked copies."""
    try:
        fts_query = " OR ".join(f'"{token}"' for token in sorted(title_tokens)) if title_tokens else query
        rows = await _db_all(env.DB.prepare(
            "SELECT d.id, d.filename, d.content, bm25(documents_fts) AS rank "
            "FROM documents_fts JOIN documents d ON d.rowid = documents_fts.rowid "
            "WHERE documents_fts MATCH ? AND d.tenant_id = ? "
            "ORDER BY rank ASC, d.uploaded_at DESC LIMIT ?"
        ).bind(fts_query, tenant_id, top_k))
    except Exception:
        return []

    candidates: list[dict[str, Any]] = []
    seen_docs: set[str] = set()
    try:
        for row in rows or []:
            doc_id = row.get("id") if isinstance(row, dict) else row[0]
            content = row.get("content") if isinstance(row, dict) else row[2]
            if not doc_id or doc_id in seen_docs or not _retrieval_relevant(content or "", title_tokens):
                continue
            seen_docs.add(doc_id)
            rank = row.get("rank", 0) if isinstance(row, dict) else row[3]
            candidates.append({
                "document_id": doc_id, "chunk_id": None, "content": content,
                "score": -float(rank or 0), "version": 1, "source": "keyword",
            })
    except Exception:
        pass
    return candidates


async def _hybrid_search(env: Any, tenant_id: str, query: str, top_k: int = 5,
                         keyword_query: str | None = None) -> list[dict[str, Any]]:
    """Merge tenant-scoped Vectorize and FTS5 candidates, surviving either path failing."""
    title_tokens = {token.lower() for token in re.findall(r"[A-Za-z0-9]+", keyword_query or "")}
    results = await _vector_candidates(env, tenant_id, query, top_k, title_tokens)
    results += await _keyword_candidates(env, tenant_id, query, top_k, title_tokens)
    results.sort(key=lambda item: (0 if item["source"] == "keyword" else 1, -item["score"]))
    unique: list[dict[str, Any]] = []
    seen_docs: set[str] = set()
    for result in results:
        if result["document_id"] not in seen_docs:
            unique.append(result)
            seen_docs.add(result["document_id"])
    return unique[:top_k]


async def _similar_incidents(env: Any, tenant_id: str, incident_id: str,
                       service: str, limit: int = 5) -> list[str]:
    try:
        rows = await _db_all(env.DB.prepare(
            "SELECT id FROM incidents WHERE tenant_id = ? AND service = ? AND id != ? "
            "ORDER BY created_at DESC LIMIT ?"
        ).bind(tenant_id, service, incident_id, limit))
    except Exception:
        return []
    out: list[str] = []
    for r in rows or []:
        out.append(r[0] if not isinstance(r, dict) else r.get("id"))
    return out


@app.post("/api/v1/incidents/{incident_id}/triage")
async def triage_incident(incident_id: str, request: Request,
                          ctx: dict = Depends(require_role("investigator"))):
    """Grounded incident triage. Read-only: never modifies production."""
    env = _env(request)
    tenant_id = ctx["tenant"]["id"]
    workspace_id = ctx["workspace_id"]
    try:
        row = await env.DB.prepare(
            "SELECT id, workspace_id, tenant_id, title, severity, service, environment, status, version "
            "FROM incidents WHERE id = ? AND tenant_id = ?"
        ).bind(incident_id, tenant_id).first()
    except Exception as exc:
        return _json_error(500, "db_query_failed", str(exc))
    if not row:
        return JSONResponse({"error": {"code": "not_found", "message": "incident not found"}}, status_code=404)
    if _row_col(row, "workspace_id", 1) != workspace_id:
        return JSONResponse({"error": {"code": "forbidden", "message": "incident not in workspace"}}, status_code=403)
    title = _row_col(row, "title", 3)
    severity = _row_col(row, "severity", 4)
    service = _row_col(row, "service", 5)
    environment = _row_col(row, "environment", 6)

    # Latest event logs to enrich the search query.
    logs_hint = ""
    try:
        evs = await _db_all(env.DB.prepare(
            "SELECT logs, timestamp FROM incident_events WHERE incident_id = ? ORDER BY created_at DESC LIMIT 3"
        ).bind(incident_id))
        logs_hint = " ".join(
            (r[0] if not isinstance(r, dict) else r.get("logs", "") or "")
            for r in (evs or []) if (r[0] if not isinstance(r, dict) else r.get("logs"))
        )
    except Exception:
        logs_hint = ""
    query = f"{title} {service} {environment} {logs_hint}".strip()

    # Hybrid retrieval.
    context_chunks = await _hybrid_search(env, tenant_id, query, keyword_query=title)

    citations: list[dict[str, Any]] = []
    context_parts: list[str] = []
    evidence: list[dict[str, Any]] = []
    for idx, ch in enumerate(context_chunks, start=1):
        context_parts.append(f"[{idx}] {ch['content']}")
        citations.append({
            "id": idx, "document_id": ch["document_id"],
            "chunk_id": ch["chunk_id"], "score": ch["score"],
        })
        evidence.append({
            "document_id": ch["document_id"],
            "version": ch["version"],
            "section": ch["chunk_id"] or "document",
            "quote": ch["content"][:200],
        })
    context = "\n".join(context_parts)

    # Read-only enforcement: this handler performs no writes to production tables.
    read_only_checks = _read_only_checks(service, logs_hint)

    if not context_chunks:
        similar = await _similar_incidents(env, tenant_id, incident_id, service)
        try:
            await _store_triage_report(env, incident_id, tenant_id, "insufficient_evidence",
                                       "Không có bằng chứng từ tài liệu/kiến thức nào khớp với sự cố này.",
                                       [], [], similar, read_only_checks, [])
        except Exception as exc:
            _log_event("triage.report_persist_failed", request_id=getattr(request.state, "request_id", None),
                       incident_id=incident_id, error=type(exc).__name__)
            return _json_error(503, "report_persist_failed", "Triage report could not be persisted")
        await _record_triage_metric(env, tenant_id, incident_id, "insufficient_evidence", 0, 0, 0)
        await _audit(env, tenant_id, tenant_id, "incident.triage", incident_id,
                     {"status": "insufficient_evidence", "reason": "no_context"})
        return JSONResponse({
            "status": "insufficient_evidence",
            "incident_id": incident_id,
            "summary": "Không có bằng chứng từ tài liệu/kiến thức nào khớp với sự cố này.",
            "hypotheses": [],
            "evidence": [],
            "similar_incidents": similar,
            "read_only_checks": read_only_checks,
            "citations": [],
        })

    user_prompt = (f"Context:\n{context}\n\nIncident: service={service}, severity={severity}, "
                   f"environment={environment}, title={title}.\n"
                   f"Produce triage JSON in the same language as the incident.")

    # LLM answer (with graceful degradation -> abstention if AI unavailable).
    answer_text = ""
    tokens_used = 0
    ai_available = True
    try:
        llm = await env.ai.run("@cf/openai/gpt-oss-20b", {
            "messages": [
                {"role": "system", "content": TRIAGE_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            "max_tokens": 1536,
        })
        answer_text = _llm_text(llm)
        usage = llm.get("usage", {}) if isinstance(llm, dict) else {}
        tokens_used = usage.get("total_tokens", 0)
        if not answer_text.strip():
            ai_available = False
            _log_event("triage.empty_model_output", request_id=getattr(request.state, "request_id", None),
                       incident_id=incident_id, tokens_used=tokens_used)
    except Exception:
        answer_text = ""
        ai_available = False

    # Parse structured JSON from LLM; fall back gracefully.
    hypotheses: list[dict[str, Any]] = []
    summary = "Có bằng chứng nhưng không thể tổng hợp tự động."
    if answer_text.strip():
        raw = answer_text.strip()
        if raw.startswith("```"):
            raw = raw.lstrip("`").split("```")[0].strip()
            if raw.startswith("json"):
                raw = raw[4:].strip()
        try:
            parsed = json.loads(raw)
            summary = parsed.get("summary", summary) or summary
            for h in parsed.get("hypotheses", []):
                if isinstance(h, dict) and "text" in h:
                    hypotheses.append({
                        "text": str(h["text"]),
                        "confirmed": bool(h.get("confirmed", False)),
                    })
        except Exception:
            summary = answer_text.strip()
            for line in answer_text.splitlines():
                line = line.strip()
                if line.lower().startswith("hypothesis:"):
                    hyp_text = line.split(":", 1)[1].strip()
                    confirmed = "confirmed" in hyp_text.lower() or "yes" in hyp_text.lower()
                    hypotheses.append({"text": hyp_text, "confirmed": bool(confirmed)})
    if not hypotheses:
        hypotheses = [{"text": summary, "confirmed": False}]
    if not ai_available:
        summary = (
            f"AI inference did not return an answer. {len(context_chunks)} evidence item(s) were "
            f"retrieved from the knowledge base. Manual review recommended."
        )
        hypotheses = [{"text": "AI inference unavailable — review evidence items manually.", "confirmed": False}]
    similar = await _similar_incidents(env, tenant_id, incident_id, service)
    try:
        await _store_triage_report(env, incident_id, tenant_id, "ok" if ai_available else "ai_unavailable", summary, hypotheses,
                                   evidence, similar, read_only_checks, citations)
    except Exception as exc:
        _log_event("triage.report_persist_failed", request_id=getattr(request.state, "request_id", None),
                   incident_id=incident_id, error=type(exc).__name__)
        return _json_error(503, "report_persist_failed", "Triage report could not be persisted")
    await _record_triage_metric(env, tenant_id, incident_id, "ok" if ai_available else "ai_unavailable", len(citations), tokens_used, 0)
    await _record_token_usage(env, tenant_id, "triage", "@cf/openai/gpt-oss-20b", 0, 0, tokens_used)
    await _audit(env, tenant_id, tenant_id, "incident.triage", incident_id,
                 {"status": "ok" if ai_available else "ai_unavailable", "tokens": tokens_used,
                  "citations": [c["id"] for c in citations]})

    return JSONResponse({
        "status": "ok" if ai_available else "ai_unavailable",
        "incident_id": incident_id,
        "summary": summary,
        "hypotheses": hypotheses,
        "evidence": evidence,
        "similar_incidents": similar,
        "read_only_checks": read_only_checks,
        "citations": citations,
        "tokens_used": tokens_used,
    })


@app.get("/api/v1/incidents/{incident_id}/report")
async def get_incident_report(incident_id: str, request: Request,
                              ctx: dict = Depends(require_role("reader"))):
    env = _env(request)
    tenant_id = ctx["tenant"]["id"]
    try:
        row = await env.DB.prepare(
            "SELECT id, status, summary, hypotheses, evidence, similar_incidents, read_only_checks, citations, created_at "
            "FROM triage_reports WHERE incident_id = ? AND tenant_id = ? ORDER BY created_at DESC LIMIT 1"
        ).bind(incident_id, tenant_id).first()
    except Exception as exc:
        return _json_error(500, "db_query_failed", str(exc))
    if not row:
        return JSONResponse({"error": {"code": "not_found", "message": "no triage report for incident"}}, status_code=404)
    r = row
    return JSONResponse({
        "report_id": _row_col(r, "id", 0),
        "incident_id": incident_id,
        "status": _row_col(r, "status", 1),
        "summary": _row_col(r, "summary", 2),
        "hypotheses": _safe_json(_row_col(r, "hypotheses", 3)),
        "evidence": _safe_json(_row_col(r, "evidence", 4)),
        "similar_incidents": _safe_json(_row_col(r, "similar_incidents", 5)),
        "read_only_checks": _safe_json(_row_col(r, "read_only_checks", 6)),
        "citations": _safe_json(_row_col(r, "citations", 7)),
        "created_at": _row_col(r, "created_at", 8),
    })


@app.post("/api/v1/question")
async def ask_question(request: Request,
                       tenant: dict = Depends(get_tenant),
                       idempotency_key: str | None = Header(default=None)):
    env = _env(request)
    tenant_id = tenant["id"]

    if not idempotency_key:
        return _json_error(400, "missing_idempotency_key", "Idempotency-Key header is required")

    try:
        body = await request.json()
    except Exception:
        return _json_error(400, "invalid_json", "Request body must be JSON")

    question = (body or {}).get("question", "").strip()
    if not question:
        return _json_error(400, "missing_question", "question field is required")
    if len(question) > 1000:
        return _json_error(400, "question_too_long", "question exceeds 1000 characters")

    try:
        existing = await env.DB.prepare(
            "SELECT id FROM audit_logs WHERE tenant_id = ? AND action = 'question' "
            "AND metadata LIKE ? ORDER BY created_at DESC LIMIT 1"
        ).bind(tenant_id, f"%{idempotency_key}%").first()
    except Exception:
        existing = None
    if existing:
        return JSONResponse({"status": "duplicate"}, status_code=202)

    # 1. Embed the question.
    question_vector: list[float] | None = None
    try:
        embed = await env.ai.run("@cf/qwen/qwen3-embedding-0.6b", {"text": [question]})
        vectors = embed.get("vectors") or embed.get("data") or []
        question_vector = vectors[0] if vectors else None
    except Exception as _e:
        question_vector = None

    # 2. Vector search (tenant-isolated via metadata filter).
    context_chunks: list[dict[str, Any]] = []
    if question_vector:
        try:
            results = await env.VECTORIZE_INDEX.query(question_vector, {
                "topK": 5,
                "returnMetadata": "all",
                "namespace": tenant_id,
                "filter": {"tenant_id": tenant_id},
            })
            matches = results.get("matches", []) if isinstance(results, dict) else []
            vector_ids = list(dict.fromkeys(
                match.get("id")
                for match in matches
                if isinstance(match, dict) and isinstance(match.get("id"), str)
            ))
            current_chunks: dict[str, Any] = {}
            if vector_ids:
                placeholders = ", ".join("?" for _ in vector_ids)
                try:
                    rows = await _db_all(env.DB.prepare(
                        "SELECT c.vector_id, c.document_id, c.content "
                        "FROM chunks c INNER JOIN documents d "
                        "ON d.id = c.document_id AND d.tenant_id = c.tenant_id "
                        "WHERE c.tenant_id = ? AND d.status = 'processed' "
                        "AND c.version = d.version "
                        f"AND c.vector_id IN ({placeholders})"
                    ).bind(tenant_id, *vector_ids))
                except Exception:
                    return _json_error(
                        503,
                        "retrieval_verification_failed",
                        "Unable to verify current document generations",
                    )
                current_chunks = {
                    _row_col(row, "vector_id", 0): row
                    for row in rows
                }
            for m in matches:
                if not isinstance(m, dict):
                    continue
                row = current_chunks.get(m.get("id"))
                if row is None:
                    continue
                context_chunks.append({
                    "id": _row_col(row, "vector_id", 0),
                    "document_id": _row_col(row, "document_id", 1),
                    "chunk_id": _row_col(row, "vector_id", 0),
                    "content": _row_col(row, "content", 2),
                    "score": m.get("score", 0),
                })
        except Exception as _e:
            context_chunks = []

    # 3. Build cited context.
    context_parts: list[str] = []
    citations: list[dict[str, Any]] = []
    for idx, ch in enumerate(context_chunks, start=1):
        context_parts.append(f"[{idx}] {ch['content']}")
        citations.append({"id": idx, "document_id": ch["document_id"],
                          "chunk_id": ch["chunk_id"], "score": ch["score"]})
    context = "\n".join(context_parts)

    system_prompt = (
        "You are a helpful assistant answering questions using only the provided context. "
        "Always cite sources using [n] where n matches the context item number. "
        "If the answer cannot be found in the context, say you don't have enough information. "
        "Answer in the same language as the question."
    )
    user_prompt = (f"Context:\n{context}\n\nQuestion: {question}" if context
                   else f"Question: {question}")

    # 4. LLM answer.
    answer = ""
    tokens_used = 0
    try:
        llm = await env.ai.run("@cf/openai/gpt-oss-20b", {
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "max_tokens": 512,
        })
        answer = _llm_text(llm)
        usage = llm.get("usage", {}) if isinstance(llm, dict) else {}
        tokens_used = usage.get("total_tokens", 0)
    except Exception:
        answer = "Xin loi, toi hien khong the tao cau tra loi. Vui long thu lai sau."

    await _record_token_usage(env, tenant_id, "question", "@cf/openai/gpt-oss-20b", 0, 0, tokens_used)
    await _audit(env, tenant_id, tenant_id, "question", question,
                 {"idempotency_key": idempotency_key, "tokens": tokens_used,
                  "citations": [c["id"] for c in citations]})

    return JSONResponse({
        "answer": answer,
        "citations": citations,
        "tokens_used": tokens_used,
        "ts": _now_ms(),
    })


# ---------------------------------------------------------------------------
# API v2 — load versioned router.
# ---------------------------------------------------------------------------
try:
    from v2 import _v2
    app.include_router(_v2)
except ImportError:
    pass  # v2 module not available in test harness — skip gracefully.
