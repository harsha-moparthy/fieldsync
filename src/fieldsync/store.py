"""The server's durable oplog and the projection over it.

The invariant the whole project rests on, stated once:

    **An accepted op is durable before it is interpreted.**

``ingest`` writes to SQLite and commits, and only then tries to migrate, validate
and project. Every failure mode after the commit — an op from a schema this build
cannot read, a field it has never heard of, a value that fails validation — is
recorded as a *deferral*, not a rejection. The op stays in the log and gets another
chance every time the server is upgraded and ``reproject`` runs.

This ordering is the difference between "we lost the crew's afternoon" and "three
of their ops are pending a backend deploy". The tempting implementation validates
first and returns 400, which throws away data the device has already deleted from
its outbox, and is unrecoverable. `properties/test_no_loss.py` asserts the count
of stored ops equals the count of ops any device ever created, across randomised
crash and interleaving schedules.

SQLite in WAL mode is the durability substrate: one file, no server, `fsync` on
commit, and a `PRIMARY KEY` on the content-addressed op id that makes replayed
retransmissions collapse without a dedupe pass.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .hlc import HLC, Clock
from .ops import Op, ValidationError, validate
from .policies import Conflict, merge_field
from .schema import CURRENT_VERSION, migrate_op, spec

SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=FULL;

-- The oplog. Append-only: nothing in this table is ever UPDATEd or DELETEd, which
-- is what makes "no data loss" a property of the schema rather than of the code
-- that happens to touch it.
CREATE TABLE IF NOT EXISTS op (
    id              TEXT PRIMARY KEY,   -- content hash; makes retries idempotent
    record_id       TEXT NOT NULL,
    field           TEXT NOT NULL,
    kind            TEXT NOT NULL,
    value_json      TEXT NOT NULL,
    hlc             TEXT NOT NULL,
    device_id       TEXT NOT NULL,
    schema_version  INTEGER NOT NULL,
    deps_json       TEXT NOT NULL,
    removes_json    TEXT NOT NULL,
    -- Server arrival order. Used ONLY as the cursor for incremental pull; never
    -- for merge, which orders by hlc. Conflating the two would make a device's
    -- view depend on when other devices happened to reconnect.
    seq             INTEGER NOT NULL,
    -- Set when this build could not interpret the op. NULL means projected.
    deferred_reason TEXT
);
CREATE INDEX IF NOT EXISTS op_record ON op(record_id);
CREATE INDEX IF NOT EXISTS op_seq ON op(seq);
CREATE INDEX IF NOT EXISTS op_deferred ON op(deferred_reason) WHERE deferred_reason IS NOT NULL;

-- Monotonic server sequence, allocated under the same transaction as the insert.
CREATE TABLE IF NOT EXISTS seq_counter (
    id   INTEGER PRIMARY KEY CHECK (id = 1),
    next INTEGER NOT NULL
);
INSERT OR IGNORE INTO seq_counter(id, next) VALUES (1, 1);

-- Resumable media uploads. `received_mask` is the authoritative record of which
-- chunks landed, so a resume never trusts the client's idea of its own progress.
CREATE TABLE IF NOT EXISTS upload (
    upload_id     TEXT PRIMARY KEY,
    record_id     TEXT NOT NULL,
    photo_id      TEXT NOT NULL,
    total_size    INTEGER NOT NULL,
    chunk_size    INTEGER NOT NULL,
    total_chunks  INTEGER NOT NULL,
    sha256        TEXT NOT NULL,       -- expected digest of the WHOLE file
    received_mask TEXT NOT NULL,       -- '0'/'1' per chunk
    complete      INTEGER NOT NULL DEFAULT 0,
    device_id     TEXT NOT NULL
);

"""


@dataclass
class IngestResult:
    accepted: list[str]
    duplicates: list[str]
    deferred: list[tuple[str, str]]  # (op_id, reason)

    @property
    def stored(self) -> int:
        return len(self.accepted) + len(self.deferred)


class Store:
    """The server's oplog. One connection per thread, opened on first use.

    A single shared connection would be simpler, and would work right up until the
    storm: FastAPI runs sync endpoints in a threadpool, so with 20 devices
    reconnecting at once the store is entered from a dozen different threads and
    SQLite refuses (``SQLite objects created in a thread can only be used in that
    same thread``). The two ways out of that are both worse:

    * ``check_same_thread=False`` on one connection — SQLite then permits the calls
      and the *transactions* interleave instead. ``ingest``'s ``BEGIN IMMEDIATE`` is
      per-connection, so two threads sharing one would nest into each other's
      transaction and one would roll back the other's committed work. That is silent
      data loss, produced by the fix for a loud error.
    * a connection pool — needs the same thread-affinity care and adds checkout
      semantics for no benefit here.

    Thread-local connections keep each thread's transaction genuinely its own, and
    WAL mode lets them proceed concurrently. Writers still serialise, which is what
    ``server.write_lock`` makes explicit rather than leaving to lock-timeout luck.
    """

    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        self._local = threading.local()
        # Initialise the schema once, from whichever thread constructs the Store.
        self._conn.executescript(SCHEMA_SQL)

    @property
    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, isolation_level=None, timeout=30.0)
            conn.row_factory = sqlite3.Row
            # Every connection needs this, not just the first: WAL is a property of
            # the database file, but `busy_timeout` and row factory are per-handle,
            # and a handle without a timeout raises `database is locked` under the
            # storm instead of waiting its turn.
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute("PRAGMA busy_timeout=30000")
            self._local.conn = conn
        return conn

    def close(self) -> None:
        """Close this thread's connection. Other threads' handles are unaffected.

        Worker threads are short-lived and their handles are closed by the GC when
        the thread ends; nothing here is holding a write lock at that point because
        every write commits before returning.
        """
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # --- ingest -----------------------------------------------------------------

    def ingest(self, ops: Iterable[Op]) -> IngestResult:
        """Store ops durably, then interpret. Never refuses a well-formed envelope.

        The two phases are separated by a commit on purpose; see the module
        docstring. `INSERT OR IGNORE` on the content-addressed id is the whole of
        the idempotency story: a duplicate is silently a no-op, and the caller
        learns it was a duplicate from `changes()` being 0.
        """
        ops = list(ops)
        res = IngestResult([], [], [])
        if not ops:
            return res

        # Phase 1 — durability. One transaction for the batch: a crew's batch is
        # all-or-nothing so a torn write cannot leave a half-applied record, and
        # the device's retry re-sends the whole batch to the same op ids anyway.
        interpret: list[Op] = []
        cur = self._conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        try:
            for op in ops:
                row = cur.execute("SELECT next FROM seq_counter WHERE id = 1").fetchone()
                seq = row["next"]
                cur.execute(
                    "INSERT OR IGNORE INTO op (id, record_id, field, kind, value_json, hlc, "
                    "device_id, schema_version, deps_json, removes_json, seq, deferred_reason) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        op.id,
                        op.record_id,
                        op.field,
                        op.kind,
                        json.dumps(op.value, sort_keys=True),
                        op.hlc,
                        op.device_id,
                        op.schema_version,
                        json.dumps(sorted(op.deps)),
                        json.dumps(sorted(op.removes)),
                        seq,
                        # Provisionally deferred. Cleared below once interpreted.
                        # Ordered this way so a crash between commit and
                        # interpretation leaves the op deferred (recoverable by
                        # reproject) rather than silently counted as projected.
                        "pending-interpretation",
                    ),
                )
                if cur.rowcount == 0:
                    res.duplicates.append(op.id)
                    continue
                cur.execute("UPDATE seq_counter SET next = ? WHERE id = 1", (seq + 1,))
                interpret.append(op)
            cur.execute("COMMIT")
        except Exception:
            cur.execute("ROLLBACK")
            raise

        # Phase 2 — interpretation. Everything from here can fail without losing
        # anything: the op is already on disk.
        for op in interpret:
            reason = self._interpret(op)
            if reason is None:
                self._conn.execute(
                    "UPDATE op SET deferred_reason = NULL WHERE id = ?", (op.id,)
                )
                res.accepted.append(op.id)
            else:
                self._conn.execute(
                    "UPDATE op SET deferred_reason = ? WHERE id = ?", (reason, op.id)
                )
                res.deferred.append((op.id, reason))
        return res

    @staticmethod
    def _interpret(op: Op) -> str | None:
        """Can this build project the op? Returns a deferral reason, or None.

        Deliberately the *same* migrate-then-validate path projection uses, so an
        op that passes here cannot fail during a fold. Two separate code paths
        would let an op be marked projected and then blow up in ``project``, taking
        the whole record's read with it.
        """
        try:
            migrated = _migrated(op)
        except ValueError as e:
            return f"schema: {e}"
        try:
            validate(migrated)
        except KeyError as e:
            return f"unknown-field: {e}"
        except ValidationError as e:
            return f"invalid: {e}"
        return None

    def reproject(self) -> dict[str, int]:
        """Re-examine every deferred op against the current build.

        This is what makes deferral honest rather than a euphemism for dropping:
        after a backend deploy that adds the field or raises the schema version,
        the previously-uninterpretable ops become part of state with no action from
        the devices, which may still be offline.
        """
        rows = self._conn.execute(
            "SELECT * FROM op WHERE deferred_reason IS NOT NULL"
        ).fetchall()
        recovered = 0
        for r in rows:
            op = _row_to_op(r)
            if self._interpret(op) is None:
                self._conn.execute("UPDATE op SET deferred_reason = NULL WHERE id = ?", (op.id,))
                recovered += 1
        return {"examined": len(rows), "recovered": recovered}

    # --- read -------------------------------------------------------------------

    def all_ops(
        self,
        record_id: str | None = None,
        *,
        include_deferred: bool = False,
        migrate: bool = True,
    ) -> list[Op]:
        """Read ops back out.

        ``migrate=True`` (the default, and what projection uses) replays each op
        forward to the current schema. ``migrate=False`` returns the log verbatim.

        Both are needed, and the split is the point. The oplog stores exactly what
        the device sent — migrating on the way *in* would rewrite the field's
        history and make the audit trail a record of the server's interpretation
        rather than of the inspector's action. But projecting the raw op is wrong
        for the opposite reason: a v2 op carrying ``severity=3`` means that scale's
        maximum, and folding it unmigrated silently downgrades a critical defect to
        "moderate" on the v3 scale. So: store raw, migrate on read.

        Migration is pure, cheap, and re-runnable, which is what makes reading
        through it affordable.

        ``include_deferred=True`` forces ``migrate=False``, and it has to: a deferred
        op is *by definition* one this build cannot migrate, so asking for both is a
        contradiction. Attempting it would raise out of the middle of a read — which
        is precisely how the "show me everything in the log" audit view would become
        the one view that crashes as soon as a crew updates ahead of the backend.
        """
        q = "SELECT * FROM op"
        params: list[Any] = []
        where = []
        if record_id is not None:
            where.append("record_id = ?")
            params.append(record_id)
        if not include_deferred:
            where.append("deferred_reason IS NULL")
        if where:
            q += " WHERE " + " AND ".join(where)
        q += " ORDER BY seq"
        ops = [_row_to_op(r) for r in self._conn.execute(q, params)]
        if not migrate or include_deferred:
            return ops
        return [_migrated(op) for op in ops]

    def since(self, seq: int, *, device_id: str | None = None, limit: int = 5000) -> dict[str, Any]:
        """Incremental pull. Excludes the caller's own ops — it already has them.

        ``limit`` bounds a single response so a device returning from a long
        outage cannot be handed a multi-hundred-megabyte body it will fail to
        parse on a phone. The cursor makes the continuation trivial.

        ``more`` is computed under **the same filter as the page**, including the
        ``device_id`` exclusion. Comparing the cursor against the global head instead
        looks equivalent and is not: a device that just pushed 30 of its own ops has a
        cursor far behind the global head with nothing left to fetch, so ``more``
        would stay true forever and a "sync until drained" loop would spin until it
        hit its round limit — on every sync, for the busiest device.
        """
        where = "seq > ? AND deferred_reason IS NULL"
        params: list[Any] = [seq]
        if device_id is not None:
            where += " AND device_id != ?"
            params.append(device_id)
        rows = list(
            self._conn.execute(
                f"SELECT * FROM op WHERE {where} ORDER BY seq LIMIT ?", [*params, limit]
            )
        )
        # Verbatim, NOT migrated: a peer receives the op as its author wrote it and
        # migrates on read, so an op's id is the same everywhere and a device on an
        # older build is not handed values from a schema it cannot interpret.
        ops = [_row_to_op(r) for r in rows]
        if rows:
            cursor = rows[-1]["seq"]
        else:
            # Nothing to send. Advance the cursor to the head of the *unfiltered* log
            # so the device stops re-scanning its own ops on every future pull. The
            # ops it skips over are its own, which it already has.
            head = self._conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS m FROM op WHERE deferred_reason IS NULL"
            ).fetchone()["m"]
            cursor = max(head, seq)
        # Same `where`, same params, but from the new cursor: is anything left that
        # this device would actually be sent?
        remaining = self._conn.execute(
            f"SELECT COUNT(*) AS n FROM op WHERE {where}", [cursor, *params[1:]]
        ).fetchone()["n"]
        return {"ops": ops, "cursor": cursor, "more": remaining > 0}

    def record_ids(self) -> list[str]:
        return [
            r["record_id"]
            for r in self._conn.execute(
                "SELECT DISTINCT record_id FROM op WHERE deferred_reason IS NULL "
                "ORDER BY record_id"
            )
        ]

    def project(self, record_id: str) -> dict[str, Any]:
        """Fold the record's ops into current state, per field, per policy."""
        ops = self.all_ops(record_id)
        by_field: dict[str, list[Op]] = {}
        for op in ops:
            by_field.setdefault(op.field, []).append(op)

        values: dict[str, Any] = {}
        conflicts: list[Conflict] = []
        tips: dict[str, tuple[str, ...]] = {}
        for field, field_ops in sorted(by_field.items()):
            result = merge_field(record_id, field, field_ops)
            tips[field] = result.tips
            if result.conflict is not None:
                conflicts.append(result.conflict)
            values[field] = result.value

        return {
            "record_id": record_id,
            "values": values,
            "tips": tips,
            "conflicts": conflicts,
            "schema_version": CURRENT_VERSION,
        }

    def conflicts(self) -> list[Conflict]:
        out: list[Conflict] = []
        for rid in self.record_ids():
            out.extend(self.project(rid)["conflicts"])
        return out

    def resolve(
        self, record_id: str, field: str, op_id: str, resolver: str, clock: Clock
    ) -> Op:
        """Settle a conflict by writing **an op** that supersedes every candidate.

        A resolution is an *edit*, not a side table, and making it one is what fixes
        three things at once:

        * **Devices learn about it.** A resolution held only in server-side state
          never reaches the tablets, so every device keeps showing the conflict
          forever — the reviewer resolves it and nothing changes in the field. This
          was a real bug, found by driving the actual PWA rather than the API.
        * **Reopening needs no special case.** The op cites every candidate in
          ``deps``, so they leave the concurrent frontier by the ordinary rule. If a
          *fourth* inspector's concurrent value arrives afterwards, the frontier has
          two members again and ``manual_review`` re-flags it — because the reviewer
          never saw that value, and settling it on their behalf is exactly the silent
          loss this field exists to prevent.
        * **It is auditable and replayable.** The decision is in the same append-only
          log as the readings it settled, attributed to whoever made it, and it
          survives a reproject like anything else.

        The author is recorded as ``review:<resolver>``, and the prefix is load-bearing
        rather than cosmetic. ``since()`` excludes the caller's own ops on the sound
        assumption that a device already holds what it authored — but this op is created
        *server-side*, so that assumption does not hold for it. Attributing it to the
        resolver's bare device id makes the pull filter hide the resolution from the one
        device that most needs it: the reviewer resolves the conflict, every other tablet
        clears, and theirs shows it forever. (Found by driving two real browsers; the
        API-level tests all passed.)

        Namespacing the author also makes provenance honest: a value in the log either
        came from a tablet, or from a named person adjudicating.

        Takes the caller's ``Clock`` rather than a pre-encoded timestamp string. The
        store then folds the candidates into it, which is the only way the resolution
        is guaranteed to sort after them — and it removes the chance to pass a
        placeholder timestamp, which is a mistake this signature previously invited.
        """
        if spec(field).policy != "manual_review":
            raise ValueError(f"{field} is not a manual-review field; nothing to resolve")
        open_conflict = next(
            (c for c in self.project(record_id)["conflicts"] if c.field == field), None
        )
        if open_conflict is None:
            raise ValueError(f"{record_id}.{field} has no open conflict to resolve")
        candidates = {c["op_id"]: c for c in open_conflict.candidates}
        if op_id not in candidates:
            raise ValueError(
                f"op {op_id} is not among the open candidates for {record_id}.{field}: "
                f"{sorted(candidates)}"
            )
        # The resolution must sort strictly after every candidate, or it does not
        # supersede them in causal order. Fold the candidates into the supplied clock
        # rather than trusting it: the server's own clock has no idea what the tablets
        # stamped, and a resolution that sorted *before* a verdict it settled would
        # leave the merge showing that verdict.
        for cand in candidates.values():
            clock.observe(HLC.decode(cand["hlc"]))
        op = Op(
            record_id=record_id,
            field=field,
            kind="set",
            value=candidates[op_id]["value"],
            hlc=clock.tick().encode(),
            device_id=f"review:{resolver}",
            schema_version=CURRENT_VERSION,
            # Every candidate, not just the chosen one: the reviewer saw them all, and
            # a dep on only the winner would leave the losers on the frontier and
            # immediately re-raise the conflict they just settled.
            deps=tuple(sorted(candidates)),
        )
        self.ingest([op])
        return op

    # --- stats ------------------------------------------------------------------

    def stats(self) -> dict[str, Any]:
        c = self._conn
        total = c.execute("SELECT COUNT(*) AS n FROM op").fetchone()["n"]
        deferred = c.execute(
            "SELECT COUNT(*) AS n FROM op WHERE deferred_reason IS NOT NULL"
        ).fetchone()["n"]
        return {
            "ops_total": total,
            "ops_projected": total - deferred,
            "ops_deferred": deferred,
            "records": len(self.record_ids()),
            "uploads": c.execute("SELECT COUNT(*) AS n FROM upload").fetchone()["n"],
            "uploads_complete": c.execute(
                "SELECT COUNT(*) AS n FROM upload WHERE complete = 1"
            ).fetchone()["n"],
        }


def _migrated(op: Op) -> Op:
    """Replay an op forward to the current schema, preserving its identity.

    ``origin_id`` is pinned to the id the op had as written, because that is the id
    every device's ``deps`` refers to. Without pinning, migrating an op changes its
    hash, its dependents stop matching it, and it looks permanently concurrent.
    """
    d = migrate_op(op.to_json(), CURRENT_VERSION)
    return Op(
        record_id=d["record_id"],
        field=d["field"],
        kind=d["kind"],
        value=d["value"],
        hlc=d["hlc"],
        device_id=d["device_id"],
        schema_version=d["schema_version"],
        deps=tuple(d.get("deps") or ()),
        removes=tuple(d.get("removes") or ()),
        origin_id=op.id,
    )


def _row_to_op(r: sqlite3.Row) -> Op:
    return Op(
        record_id=r["record_id"],
        field=r["field"],
        kind=r["kind"],
        value=json.loads(r["value_json"]),
        hlc=r["hlc"],
        device_id=r["device_id"],
        schema_version=r["schema_version"],
        deps=tuple(json.loads(r["deps_json"])),
        removes=tuple(json.loads(r["removes_json"])),
    )
