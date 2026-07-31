"""The sync loop, and a link that can be told to fail.

``SyncClient`` is the only thing on the device that talks to the network, and it is
written so that every failure it can experience is a *retry*, never a loss:

1. Read the outbox (nothing is removed).
2. POST it.
3. On any error at all — connection refused, timeout, 500, a response that never
   arrives — return. The outbox is untouched; the next sync sends the same ops with
   the same content hashes.
4. On success, clear from the outbox exactly the ids the server named.
5. Fold in the returned page and advance the cursor.

Step 4 is the one that has to be exact. `ack(response["accepted"] + duplicates)`
rather than "clear the outbox" is what makes a partial success safe.

Step 5's ordering matters too: the cursor advances only after the received ops are
committed to the local log. Advancing first and folding second means a crash in
between skips those ops forever — the device would never ask for them again and
would silently diverge from the server with no error anywhere.

``FaultyTransport`` is how interruption becomes a measurement rather than an
anecdote. It wraps the real HTTP client and fails on a schedule the test chooses:
after N bytes, on the k-th request, or with a fixed probability from a seeded RNG.
Every reported upload-interruption and storm number comes from it.
"""

from __future__ import annotations

import hashlib
import random
from collections.abc import Callable
from dataclasses import dataclass
from dataclasses import field as dc_field
from typing import Any

import httpx

from .client import Device
from .media import DEFAULT_CHUNK, chunk_count
from .ops import Op


class LinkDown(Exception):
    """The link failed. Indistinguishable, to the caller, from a real drop."""


@dataclass
class FaultPlan:
    """A reproducible connectivity failure schedule.

    Everything is seeded and counted rather than timed, so a run on a fast laptop
    and a run in CI inject the *same* faults at the same points. A wall-clock-based
    fault injector would make the interrupted-upload result unreproducible, which
    would make the recovery claim unfalsifiable.
    """

    fail_on_request: frozenset[int] = frozenset()
    fail_probability: float = 0.0
    seed: int = 0
    # Fail *before* sending chunk number `fail_after_chunks` — the link went down
    # between two chunks, so the server never saw the pending one.
    fail_after_chunks: int | None = None
    # Fail *after* the chunk reached the server but before its response arrived.
    # This is the harder and more common case, and the only one that distinguishes a
    # server-owned progress bitmap from a client-owned one: the client cannot know
    # whether the write landed. A harness with only the before-send mode would report
    # zero wasted transfer and would never exercise the ambiguity the design exists
    # to resolve.
    lose_response_after_chunks: int | None = None
    _rng: random.Random | None = dc_field(default=None, repr=False)
    _requests: int = dc_field(default=0, repr=False)
    _chunks: int = dc_field(default=0, repr=False)

    def __post_init__(self) -> None:
        self._rng = random.Random(self.seed)

    def check_request(self) -> None:
        self._requests += 1
        if self._requests in self.fail_on_request:
            raise LinkDown(f"link down on request {self._requests}")
        if self.fail_probability and self._rng.random() < self.fail_probability:  # type: ignore[union-attr]
            raise LinkDown(f"link down (probabilistic) on request {self._requests}")

    def check_chunk(self) -> None:
        """Called before sending a chunk. Raises if the link is down at that point."""
        if self.fail_after_chunks is not None and self._chunks >= self.fail_after_chunks:
            raise LinkDown(f"link down before chunk {self._chunks}")
        self._chunks += 1

    def check_chunk_response(self) -> None:
        """Called after a chunk was written server-side. Raises if the ack is lost."""
        if (
            self.lose_response_after_chunks is not None
            and self._chunks > self.lose_response_after_chunks
        ):
            raise LinkDown(
                f"chunk {self._chunks - 1} was written but its response never arrived"
            )

    @property
    def requests_made(self) -> int:
        return self._requests

    @property
    def chunks_sent(self) -> int:
        return self._chunks


class SyncClient:
    """Drives one device's sync against a base URL (or an httpx transport)."""

    def __init__(
        self,
        device: Device,
        base_url: str = "http://testserver",
        *,
        transport: httpx.BaseTransport | None = None,
        fault: FaultPlan | None = None,
        timeout: float = 30.0,
    ) -> None:
        self.device = device
        self.fault = fault
        self._http = httpx.Client(base_url=base_url, transport=transport, timeout=timeout)

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> SyncClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _request(self, method: str, url: str, **kw: Any) -> httpx.Response:
        if self.fault is not None:
            self.fault.check_request()
        return self._http.request(method, url, **kw)

    # --- op sync -----------------------------------------------------------------

    def sync(self, *, batch: int | None = None) -> dict[str, Any]:
        """One push/pull round trip. Safe to call after any failure.

        Returns a summary; raises ``LinkDown`` or ``httpx.HTTPError`` on failure
        *without having modified the outbox*, which is what makes the retry sound.
        """
        outbox = self.device.outbox(limit=batch)
        payload = {
            "device_id": self.device.device_id,
            "cursor": self.device.cursor,
            "ops": [o.to_json() for o in outbox],
        }
        r = self._request("POST", "/sync", json=payload)
        r.raise_for_status()
        body = r.json()

        # Clear by id. `accepted + duplicates` is the exact set the server is now
        # holding; `deferred` ops are also stored (and so also safe to clear), but
        # they are surfaced separately because a device with deferred ops is a
        # device on the wrong app version, and the operator wants to know.
        acked = list(body["accepted"]) + list(body["duplicates"])
        acked += [d["op"] for d in body.get("deferred", [])]
        cleared = self.device.ack(acked)

        # Fold BEFORE advancing the cursor. See the module docstring: the reverse
        # order loses ops silently on a crash in between.
        received = self.device.receive(Op.from_json(d) for d in body["ops"])
        self.device.cursor = int(body["cursor"])

        return {
            "pushed": len(outbox),
            "accepted": len(body["accepted"]),
            "duplicates": len(body["duplicates"]),
            "deferred": len(body.get("deferred", [])),
            "malformed": len(body.get("malformed", [])),
            "cleared": cleared,
            "received": received,
            "cursor": self.device.cursor,
            "more": bool(body.get("more")),
        }

    def sync_until_drained(self, *, batch: int = 500, max_rounds: int = 100) -> dict[str, Any]:
        """Sync repeatedly until the outbox is empty and no more ops are pending.

        Bounded rather than `while True`: a server bug that never acks would
        otherwise hang the harness instead of failing it. If the bound is hit, that
        is reported, not swallowed.
        """
        totals = {"rounds": 0, "pushed": 0, "received": 0, "deferred": 0}
        for _ in range(max_rounds):
            before = self.device.pending()
            s = self.sync(batch=batch)
            totals["rounds"] += 1
            totals["pushed"] += s["pushed"]
            totals["received"] += s["received"]
            totals["deferred"] += s["deferred"]
            if self.device.pending() == 0 and not s["more"]:
                return {**totals, "drained": True}
            if self.device.pending() >= before and s["pushed"] and not s["more"]:
                # No forward progress: the server is acking nothing. Stop rather
                # than spin, and say so.
                return {**totals, "drained": False, "stalled": True}
        return {**totals, "drained": False, "stalled": False}

    # --- media -------------------------------------------------------------------

    def upload_photo(
        self,
        upload_id: str,
        record_id: str,
        photo_id: str,
        data: bytes,
        *,
        chunk_size: int = DEFAULT_CHUNK,
        on_chunk: Callable[[int], None] | None = None,
    ) -> dict[str, Any]:
        """Upload (or resume) a photo. Idempotent; call again after any failure.

        The resume decision is made from the server's ``missing`` list, never from
        local state. That single choice is what makes an interrupted upload resume
        correctly: the client has no reliable knowledge of whether the chunk in
        flight when the link died actually landed, and guessing either way is a bug
        (skip it → a hole; assume it failed → harmless re-send, but only if you also
        know about every *other* gap).
        """
        sha = hashlib.sha256(data).hexdigest()
        total = chunk_count(len(data), chunk_size)
        r = self._request(
            "POST",
            "/upload",
            json={
                "upload_id": upload_id,
                "record_id": record_id,
                "photo_id": photo_id,
                "total_size": len(data),
                "sha256": sha,
                "chunk_size": chunk_size,
                "device_id": self.device.device_id,
            },
        )
        r.raise_for_status()
        state = r.json()

        sent = 0
        for index in state["missing"]:
            if self.fault is not None:
                self.fault.check_chunk()
            start = index * chunk_size
            blob = data[start : start + chunk_size]
            cr = self._request(
                "PUT",
                f"/upload/{upload_id}/{index}",
                content=blob,
                headers={"x-chunk-sha256": hashlib.sha256(blob).hexdigest()},
            )
            cr.raise_for_status()
            sent += 1
            # The chunk is now durable server-side. A fault raised here models the
            # ack being lost on the way back: the client is left genuinely unable to
            # tell whether the write happened, which is why the resume asks the
            # server rather than reasoning about its own last-sent index.
            if self.fault is not None:
                self.fault.check_chunk_response()
            if on_chunk is not None:
                on_chunk(index)

        fr = self._request("POST", f"/upload/{upload_id}/finalise")
        fr.raise_for_status()
        return {"chunks_sent": sent, "total_chunks": total, **fr.json()}

    def upload_status(self, upload_id: str) -> dict[str, Any]:
        r = self._request("GET", f"/upload/{upload_id}")
        r.raise_for_status()
        return r.json()
