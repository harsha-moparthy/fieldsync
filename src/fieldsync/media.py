"""Chunked resumable upload for photos, and the integrity check that makes it safe.

A field photo is 2--8 MB over a link that drops. Three rules make the transfer
survive interruption without ever producing a corrupt file that looks fine:

**The server owns the progress record, not the client.** ``GET /upload/{id}``
returns the received-chunk bitmap from the server's own table. A resuming client
asks where to continue rather than assuming; a client that believed its own
last-sent offset would skip the chunk that was in flight when the link died — the
classic off-by-one that produces a file of exactly the right length with a hole in
it. That is the worst failure mode available here, because length checks pass.

**Chunks are addressed, not streamed.** Each PUT names its index. Re-sending a
chunk that already landed is idempotent, chunks may arrive out of order, and two
retries racing on the same index cannot interleave bytes.

**Completion is digest-gated.** The upload finalises only when every chunk is
present *and* the SHA-256 of the assembled bytes matches what the client declared
before the first chunk. Per-chunk digests are also verified on arrival, so a
corrupt chunk is rejected at the door with a precise index instead of surfacing as
an unexplained whole-file mismatch after 8 MB.

Only after a successful finalise does the ``photo_ids`` op become referenceable —
so state never cites an attachment whose bytes are not fully on disk.
"""

from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_CHUNK = 256 * 1024


class UploadError(Exception):
    pass


@dataclass
class UploadState:
    upload_id: str
    record_id: str
    photo_id: str
    total_size: int
    chunk_size: int
    total_chunks: int
    sha256: str
    received: list[bool]
    complete: bool

    @property
    def missing(self) -> list[int]:
        return [i for i, got in enumerate(self.received) if not got]

    @property
    def bytes_received(self) -> int:
        # The last chunk is short, so counting `received * chunk_size` overstates
        # progress and would let a UI show 100% before the file was whole.
        n = 0
        for i, got in enumerate(self.received):
            if got:
                n += self._len_of(i)
        return n

    def _len_of(self, index: int) -> int:
        start = index * self.chunk_size
        return min(self.chunk_size, self.total_size - start)


def chunk_count(total_size: int, chunk_size: int) -> int:
    if total_size <= 0:
        raise UploadError("total_size must be positive")
    return (total_size + chunk_size - 1) // chunk_size


class MediaStore:
    """Chunk storage on the filesystem plus the progress table in SQLite.

    Chunks land as individual files and are concatenated on finalise, rather than
    being written into a preallocated file at an offset. The reason is crash
    atomicity: a partially-written chunk is a partial *file*, which is detectably
    absent from the bitmap, whereas a partial write into a sparse file leaves bytes
    the bitmap claims are good.

    Takes the owning ``Store`` rather than a raw connection, because ``Store``
    resolves a connection per thread. Holding a captured handle instead would break
    the moment an upload arrived on a different worker thread from the one that
    constructed the app — which, under a storm, is every upload after the first.
    """

    def __init__(self, store: Any, root: str | Path) -> None:
        self._store = store
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    @property
    def _conn(self) -> sqlite3.Connection:
        return self._store._conn

    # --- lifecycle ---------------------------------------------------------------

    def begin(
        self,
        upload_id: str,
        record_id: str,
        photo_id: str,
        total_size: int,
        sha256: str,
        *,
        device_id: str,
        chunk_size: int = DEFAULT_CHUNK,
    ) -> UploadState:
        """Declare an upload. Idempotent: re-declaring returns existing progress.

        Idempotency here is what makes a device safe to restart mid-upload. A
        tablet that reboots re-declares the same upload_id and gets its partial
        progress back, rather than starting a second upload of the same photo or
        being told the id is taken.
        """
        existing = self.state(upload_id)
        if existing is not None:
            # A second declaration with different parameters means two different
            # files are competing for one id — a client bug that would otherwise
            # assemble a mixture of both. Refuse rather than merge.
            if (
                existing.total_size != total_size
                or existing.sha256 != sha256
                or existing.chunk_size != chunk_size
            ):
                raise UploadError(
                    f"upload {upload_id} already exists with different parameters "
                    "(size/digest/chunk-size mismatch)"
                )
            return existing
        total = chunk_count(total_size, chunk_size)
        self._conn.execute(
            "INSERT INTO upload (upload_id, record_id, photo_id, total_size, chunk_size, "
            "total_chunks, sha256, received_mask, complete, device_id) "
            "VALUES (?,?,?,?,?,?,?,?,0,?)",
            (
                upload_id,
                record_id,
                photo_id,
                total_size,
                chunk_size,
                total,
                sha256,
                "0" * total,
                device_id,
            ),
        )
        (self.root / upload_id).mkdir(parents=True, exist_ok=True)
        state = self.state(upload_id)
        assert state is not None
        return state

    def state(self, upload_id: str) -> UploadState | None:
        r = self._conn.execute(
            "SELECT * FROM upload WHERE upload_id = ?", (upload_id,)
        ).fetchone()
        if r is None:
            return None
        return UploadState(
            upload_id=r["upload_id"],
            record_id=r["record_id"],
            photo_id=r["photo_id"],
            total_size=r["total_size"],
            chunk_size=r["chunk_size"],
            total_chunks=r["total_chunks"],
            sha256=r["sha256"],
            received=[c == "1" for c in r["received_mask"]],
            complete=bool(r["complete"]),
        )

    def put_chunk(
        self, upload_id: str, index: int, data: bytes, *, chunk_sha256: str | None = None
    ) -> UploadState:
        """Store one chunk. Idempotent per index; verifies length and digest."""
        st = self.state(upload_id)
        if st is None:
            raise UploadError(f"unknown upload {upload_id}")
        if not (0 <= index < st.total_chunks):
            raise UploadError(f"chunk {index} out of range 0..{st.total_chunks - 1}")
        expected_len = st._len_of(index)
        if len(data) != expected_len:
            # A wrong-length chunk is the interruption artefact that matters: a
            # truncated final write. Rejected by index so the client knows exactly
            # what to resend, instead of discovering a digest mismatch at the end.
            raise UploadError(
                f"chunk {index} is {len(data)} bytes, expected {expected_len}"
            )
        if chunk_sha256 is not None:
            actual = hashlib.sha256(data).hexdigest()
            if actual != chunk_sha256:
                raise UploadError(f"chunk {index} digest mismatch")

        path = self.root / upload_id / f"{index:06d}"
        # Write to a temp name and rename: a crash mid-write leaves the temp file,
        # never a short chunk under the real name. The bitmap is only set after the
        # rename, so "present in the bitmap" implies "complete on disk".
        tmp = path.with_suffix(".part")
        tmp.write_bytes(data)
        tmp.replace(path)

        mask = list(self._conn.execute(
            "SELECT received_mask FROM upload WHERE upload_id = ?", (upload_id,)
        ).fetchone()["received_mask"])
        mask[index] = "1"
        self._conn.execute(
            "UPDATE upload SET received_mask = ? WHERE upload_id = ?",
            ("".join(mask), upload_id),
        )
        out = self.state(upload_id)
        assert out is not None
        return out

    def finalise(self, upload_id: str) -> UploadState:
        """Assemble and verify. Only here does the upload become complete."""
        st = self.state(upload_id)
        if st is None:
            raise UploadError(f"unknown upload {upload_id}")
        if st.complete:
            return st
        if st.missing:
            raise UploadError(
                f"upload {upload_id} is missing {len(st.missing)} chunk(s): "
                f"{st.missing[:10]}{'...' if len(st.missing) > 10 else ''}"
            )
        h = hashlib.sha256()
        assembled = self.root / f"{upload_id}.bin"
        with assembled.open("wb") as out:
            for i in range(st.total_chunks):
                data = (self.root / upload_id / f"{i:06d}").read_bytes()
                h.update(data)
                out.write(data)
        digest = h.hexdigest()
        if digest != st.sha256:
            # Every chunk was the right length and (if sent) matched its own digest,
            # yet the whole file does not. Keep the parts and refuse to complete —
            # deleting them here would destroy the only evidence of what went wrong
            # and force a full re-upload over the bad link.
            assembled.unlink(missing_ok=True)
            raise UploadError(
                f"assembled digest {digest[:12]} != declared {st.sha256[:12]}; "
                "upload left incomplete"
            )
        self._conn.execute(
            "UPDATE upload SET complete = 1 WHERE upload_id = ?", (upload_id,)
        )
        out_state = self.state(upload_id)
        assert out_state is not None
        return out_state

    def read(self, upload_id: str) -> bytes:
        st = self.state(upload_id)
        if st is None or not st.complete:
            raise UploadError(f"upload {upload_id} is not complete")
        return (self.root / f"{upload_id}.bin").read_bytes()
