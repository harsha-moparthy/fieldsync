"""The sync backend. Small on purpose: the semantics live in store/policies/media.

Endpoints:

    POST /sync            push a batch of ops, get back acks + a pull page
    GET  /pull            incremental pull by cursor
    GET  /record/{id}     projected state, with open conflicts
    POST /resolve         a human settles a manual-review conflict
    POST /upload          declare a resumable upload
    GET  /upload/{id}     server-side progress (the resume source of truth)
    PUT  /upload/{id}/{n} one chunk
    POST /upload/{id}/finalise
    GET  /health, /stats
    GET  /               the PWA

Two design notes worth stating because they are the difference between this and a
sync endpoint that loses data under load:

**The response tells the client exactly which op ids were stored.** Not a count,
not 200-means-all. A device clears its outbox by id, so a partial success is
recoverable without either duplicating or losing an edit.

**A schema version the server cannot read is a 200, not a 400.** The ops are stored
and reported as ``deferred``. There is no code path in which a well-formed envelope
from a field device results in the server discarding its contents — that is the
whole premise, and `POST /sync` is where it would be violated.

Writes are serialised through one lock. SQLite in WAL mode allows concurrent
readers, but the sequence allocation in ``Store.ingest`` is a read-then-write that
must not interleave; with 20 devices reconnecting simultaneously it *will*
interleave without this. The storm bench measures what that costs.
"""

from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse

from .hlc import Clock
from .media import MediaStore, UploadError
from .ops import Op
from .schema import CURRENT_VERSION, FIELDS_V3
from .store import Store

PWA_DIR = Path(__file__).resolve().parents[2] / "pwa"


def create_app(db_path: str | Path, media_root: str | Path) -> FastAPI:
    app = FastAPI(title="fieldsync", version="0.1.0")
    store = Store(db_path)
    media = MediaStore(store, media_root)
    # One writer at a time. See the module docstring: the seq allocation is a
    # read-modify-write and 20 simultaneous reconnects would interleave it,
    # producing duplicate seq values and a pull cursor that skips ops.
    write_lock = threading.Lock()
    server_clock = Clock("server")

    app.state.store = store
    app.state.media = media

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"ok": True, "schema_version": CURRENT_VERSION}

    @app.get("/stats")
    def stats() -> dict[str, Any]:
        return store.stats()

    @app.get("/schema")
    def schema() -> dict[str, Any]:
        return {
            "version": CURRENT_VERSION,
            "fields": [
                {
                    "name": f.name,
                    "kind": f.kind,
                    "policy": f.policy,
                    "rationale": f.rationale,
                    "enum": list(f.enum) if f.enum else None,
                    "lo": f.lo,
                    "hi": f.hi,
                }
                for f in FIELDS_V3
            ],
        }

    @app.post("/sync")
    async def sync(req: Request) -> JSONResponse:
        body = await req.json()
        raw = body.get("ops") or []
        device_id = body.get("device_id")
        since = int(body.get("cursor") or 0)
        limit = int(body.get("limit") or 5000)

        parsed: list[Op] = []
        malformed: list[dict[str, Any]] = []
        for d in raw:
            try:
                parsed.append(Op.from_json(d))
            except (KeyError, ValueError, TypeError) as e:
                # A malformed *envelope* (missing field, id that does not match its
                # content) is the one thing reported per-op rather than stored: it
                # cannot be given an identity, so there is nothing to be idempotent
                # about. This is distinct from an op the server cannot *interpret*,
                # which is stored and deferred.
                malformed.append({"op": d.get("id"), "error": str(e)})

        with write_lock:
            res = store.ingest(parsed)
            page = store.since(since, device_id=device_id, limit=limit)

        return JSONResponse(
            {
                # `accepted` and `duplicates` are both safe for the device to clear:
                # a duplicate means the server already had that exact op.
                "accepted": res.accepted,
                "duplicates": res.duplicates,
                "deferred": [{"op": oid, "reason": r} for oid, r in res.deferred],
                "malformed": malformed,
                "ops": [o.to_json() for o in page["ops"]],
                "cursor": page["cursor"],
                "more": page["more"],
                "schema_version": CURRENT_VERSION,
            }
        )

    @app.get("/pull")
    def pull(cursor: int = 0, device_id: str | None = None, limit: int = 5000) -> dict[str, Any]:
        page = store.since(cursor, device_id=device_id, limit=limit)
        return {
            "ops": [o.to_json() for o in page["ops"]],
            "cursor": page["cursor"],
            "more": page["more"],
        }

    @app.get("/records")
    def records() -> dict[str, Any]:
        return {"record_ids": store.record_ids()}

    @app.get("/record/{record_id}")
    def record(record_id: str) -> dict[str, Any]:
        p = store.project(record_id)
        return {
            "record_id": record_id,
            "values": p["values"],
            "tips": {k: list(v) for k, v in p["tips"].items()},
            "conflicts": [
                {
                    "field": c.field,
                    "reason": c.reason,
                    "candidates": list(c.candidates),
                }
                for c in p["conflicts"]
            ],
        }

    @app.get("/conflicts")
    def conflicts() -> dict[str, Any]:
        return {
            "conflicts": [
                {
                    "record_id": c.record_id,
                    "field": c.field,
                    "reason": c.reason,
                    "candidates": list(c.candidates),
                }
                for c in store.conflicts()
            ]
        }

    @app.post("/resolve")
    async def resolve(req: Request) -> dict[str, Any]:
        b = await req.json()
        try:
            with write_lock:
                store.resolve(
                    b["record_id"],
                    b["field"],
                    b["op_id"],
                    b.get("resolver") or "unknown",
                    server_clock,
                )
        except (ValueError, KeyError) as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        return {"ok": True}

    # --- media -------------------------------------------------------------------

    @app.post("/upload")
    async def upload_begin(req: Request) -> dict[str, Any]:
        b = await req.json()
        try:
            with write_lock:
                st = media.begin(
                    b["upload_id"],
                    b["record_id"],
                    b["photo_id"],
                    int(b["total_size"]),
                    b["sha256"],
                    device_id=b.get("device_id") or "unknown",
                    chunk_size=int(b.get("chunk_size") or 262144),
                )
        except (UploadError, KeyError) as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        return _upload_json(st)

    @app.get("/upload/{upload_id}")
    def upload_status(upload_id: str) -> dict[str, Any]:
        st = media.state(upload_id)
        if st is None:
            raise HTTPException(status_code=404, detail=f"unknown upload {upload_id}")
        return _upload_json(st)

    @app.put("/upload/{upload_id}/{index}")
    async def upload_chunk(upload_id: str, index: int, req: Request) -> dict[str, Any]:
        data = await req.body()
        digest = req.headers.get("x-chunk-sha256")
        try:
            with write_lock:
                st = media.put_chunk(upload_id, index, data, chunk_sha256=digest)
        except UploadError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        return _upload_json(st)

    @app.post("/upload/{upload_id}/finalise")
    def upload_finalise(upload_id: str) -> dict[str, Any]:
        try:
            with write_lock:
                st = media.finalise(upload_id)
        except UploadError as e:
            raise HTTPException(status_code=409, detail=str(e)) from e
        return _upload_json(st)

    # --- PWA ---------------------------------------------------------------------

    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(PWA_DIR / "index.html")

    @app.get("/app.js")
    def app_js() -> FileResponse:
        return FileResponse(PWA_DIR / "app.js", media_type="application/javascript")

    @app.get("/sw.js")
    def sw_js() -> FileResponse:
        # Served from the root scope deliberately: a service worker registered at
        # /static/sw.js can only intercept /static/*, so the offline shell would
        # not cover the app itself.
        return FileResponse(PWA_DIR / "sw.js", media_type="application/javascript")

    @app.get("/manifest.webmanifest")
    def manifest() -> FileResponse:
        return FileResponse(
            PWA_DIR / "manifest.webmanifest", media_type="application/manifest+json"
        )

    return app


def _upload_json(st: Any) -> dict[str, Any]:
    return {
        "upload_id": st.upload_id,
        "record_id": st.record_id,
        "photo_id": st.photo_id,
        "total_size": st.total_size,
        "chunk_size": st.chunk_size,
        "total_chunks": st.total_chunks,
        "bytes_received": st.bytes_received,
        "missing": st.missing,
        "complete": st.complete,
    }


def default_app() -> FastAPI:  # pragma: no cover - uvicorn entrypoint
    data = Path(os.environ.get("FIELDSYNC_DATA_DIR", "var"))
    data.mkdir(parents=True, exist_ok=True)
    return create_app(data / "server.db", data / "media")
