"""The device: a local oplog, an outbox, and a projection — all usable offline.

A field device is not a thin client. It holds the same oplog and runs the same
merge functions as the server, so the inspector sees merged state immediately after
a sync and identical state to everyone else once the logs agree. Sharing
``policies.merge_field`` between client and server is not code reuse for its own
sake — if the two sides folded differently, the tablet would show one value and the
report another, and nobody would be able to say which was right.

The outbox is the piece that makes "never lose data" true on the *device* side.
An op is appended to the local log and the outbox in the same commit as the user's
edit, and it leaves the outbox only after the server has acknowledged that exact op
id. Everything else — connectivity, retries, batching, a tablet that dies mid-POST
— is a consequence of that rule and cannot lose an edit:

* A POST that succeeds but whose response is lost re-sends the same content hash,
  which the server collapses. No duplicate.
* A POST that fails leaves the outbox untouched. Retried on next sync.
* A device that dies between the edit and the POST has the edit on disk. Retried.

``pending()`` is the number a field supervisor actually watches: unsynced edits.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from .hlc import HLC, Clock
from .ops import Op, OpBuilder
from .policies import merge_field
from .schema import CURRENT_VERSION, POLICIES_USING_DEPS, knows_field, migrate_op, spec

CLIENT_SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=FULL;

CREATE TABLE IF NOT EXISTS local_op (
    id             TEXT PRIMARY KEY,
    record_id      TEXT NOT NULL,
    field          TEXT NOT NULL,
    kind           TEXT NOT NULL,
    value_json     TEXT NOT NULL,
    hlc            TEXT NOT NULL,
    device_id      TEXT NOT NULL,
    schema_version INTEGER NOT NULL,
    deps_json      TEXT NOT NULL,
    removes_json   TEXT NOT NULL,
    -- 1 while this op still needs to reach the server. Cleared only on an ack
    -- naming this exact id.
    outbox         INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS local_outbox ON local_op(outbox) WHERE outbox = 1;

CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT NOT NULL);
"""


class Device:
    """One field device. ``app_version`` is the schema version it was built against.

    A device running an old ``app_version`` keeps working: it emits ops tagged with
    its version (the server migrates them forward) and it *ignores* incoming ops
    naming fields it has never heard of, rather than crashing on them. That
    forward-compatibility is what lets a backend deploy roll out before the crews
    come back for their app update.
    """

    def __init__(
        self,
        device_id: str,
        path: str | Path,
        *,
        physical_now: object = None,
        app_version: int = CURRENT_VERSION,
    ) -> None:
        self.device_id = device_id
        self.app_version = app_version
        self.clock = Clock(device_id, physical_now)
        self._conn = sqlite3.connect(str(path), isolation_level=None, timeout=30.0)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(CLIENT_SCHEMA)
        self.builder = OpBuilder(device_id, self.clock, schema_version=app_version)
        # Restore the clock so a device that restarts cannot re-issue timestamps it
        # already used. Without this, a reboot resets the logical counter and the
        # device emits ops that sort *before* its own earlier edits.
        row = self._conn.execute(
            "SELECT MAX(hlc) AS m FROM local_op WHERE device_id = ?", (device_id,)
        ).fetchone()
        if row and row["m"]:
            self.clock.last = HLC.decode(row["m"])

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> Device:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # --- capture ----------------------------------------------------------------

    def edit(
        self,
        record_id: str,
        field: str,
        value: Any,
        *,
        kind: str | None = None,
        removes: tuple[str, ...] = (),
    ) -> Op:
        """Record an edit. Works offline; this is the only write path the UI uses.

        ``deps`` is filled in from the device's *current projection* of the field —
        i.e. what the inspector was looking at when they typed. This is where the
        causality that every policy depends on actually comes from, and it is why
        it is computed here rather than passed in: the UI cannot forget to do it.

        Only supersede-style fields carry deps; see ``POLICIES_USING_DEPS`` for why
        an accumulating field must not.
        """
        deps = ()
        if spec(field).policy in POLICIES_USING_DEPS:
            deps = self.tips(record_id, field)
        op = self.builder.make(
            record_id, field, value, kind=kind, deps=deps, removes=removes
        )
        self._append(op, outbox=True)
        return op

    def remove_tag(self, record_id: str, field: str, value: str) -> Op:
        """OR-Set removal: retract exactly the adds this device can currently see."""
        live = [
            o
            for o in self.ops(record_id)
            if o.field == field and o.kind == "add" and o.value == value
        ]
        removed = self._removed_add_ids(record_id, field)
        observed = tuple(sorted(o.id for o in live if o.id not in removed))
        if not observed:
            raise ValueError(f"{value!r} is not currently present in {field}")
        return self.edit(record_id, field, value, kind="remove", removes=observed)

    def _removed_add_ids(self, record_id: str, field: str) -> set[str]:
        out: set[str] = set()
        for o in self.ops(record_id):
            if o.field == field and o.kind == "remove":
                out.update(o.removes)
        return out

    def _append(self, op: Op, *, outbox: bool) -> bool:
        """Insert into the local log. Returns False if already present (idempotent)."""
        cur = self._conn.execute(
            "INSERT OR IGNORE INTO local_op (id, record_id, field, kind, value_json, hlc, "
            "device_id, schema_version, deps_json, removes_json, outbox) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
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
                1 if outbox else 0,
            ),
        )
        return cur.rowcount > 0

    # --- read -------------------------------------------------------------------

    def ops(self, record_id: str | None = None) -> list[Op]:
        """The device's view of the log, migrated into *its* schema version.

        A device on app_version 2 cannot interpret a v3 op, so those are dropped
        from its projection — deliberately, and only on this side: the ops are
        still in its local log and still forwarded on. An old tablet showing a
        partial record is correct behaviour; an old tablet that *deletes* fields it
        does not understand when it next syncs is the disaster this avoids.
        """
        q = "SELECT * FROM local_op"
        params: list[Any] = []
        if record_id is not None:
            q += " WHERE record_id = ?"
            params.append(record_id)
        out: list[Op] = []
        for r in self._conn.execute(q, params):
            op = _row_to_op(r)
            if op.schema_version > self.app_version:
                continue
            d = migrate_op(op.to_json(), self.app_version)
            # Checked on the *migrated* field name, not the raw one. A v1 op names
            # `remarks`, which no v2+ schema lists — testing before migration would
            # make every v3 device silently discard the entire v1 history of that
            # field, which is the "app update ate the old inspections" bug.
            if not knows_field(self.app_version, d["field"]):
                continue
            out.append(
                Op(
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
            )
        return out

    def raw_ops(self) -> list[Op]:
        """Every op on disk, verbatim — including ones this build cannot read."""
        return [_row_to_op(r) for r in self._conn.execute("SELECT * FROM local_op")]

    def project(self, record_id: str) -> dict[str, Any]:
        by_field: dict[str, list[Op]] = {}
        for op in self.ops(record_id):
            by_field.setdefault(op.field, []).append(op)
        values, conflicts, tips = {}, [], {}
        for field, field_ops in sorted(by_field.items()):
            res = merge_field(record_id, field, field_ops)
            values[field] = res.value
            tips[field] = res.tips
            if res.conflict is not None:
                conflicts.append(res.conflict)
        return {"record_id": record_id, "values": values, "tips": tips, "conflicts": conflicts}

    def tips(self, record_id: str, field: str) -> tuple[str, ...]:
        field_ops = [o for o in self.ops(record_id) if o.field == field]
        if not field_ops:
            return ()
        return merge_field(record_id, field, field_ops).tips

    # --- sync -------------------------------------------------------------------

    def outbox(self, limit: int | None = None) -> list[Op]:
        q = "SELECT * FROM local_op WHERE outbox = 1 ORDER BY hlc"
        if limit is not None:
            q += f" LIMIT {int(limit)}"
        return [_row_to_op(r) for r in self._conn.execute(q)]

    def pending(self) -> int:
        return self._conn.execute(
            "SELECT COUNT(*) AS n FROM local_op WHERE outbox = 1"
        ).fetchone()["n"]

    def ack(self, op_ids: Iterable[str]) -> int:
        """Clear acked ops from the outbox. Only ids the server named.

        A blanket "clear the outbox after a successful POST" is the bug this
        signature exists to prevent: if the server accepted 40 of 50 ops and the
        response says so, clearing all 50 loses ten edits with a 200 OK on the wire.
        """
        ids = list(op_ids)
        if not ids:
            return 0
        marks = ",".join("?" * len(ids))
        cur = self._conn.execute(
            f"UPDATE local_op SET outbox = 0 WHERE outbox = 1 AND id IN ({marks})", ids
        )
        return cur.rowcount

    def receive(self, ops: Iterable[Op]) -> int:
        """Fold in ops pulled from the server.

        Every received timestamp is observed by the local clock, so the next edit
        this device makes sorts strictly after everything it has seen. Skipping this
        is the subtle way to break causality: the device would keep issuing
        timestamps from its own (possibly slow) clock and its corrections would lose
        to the values they were correcting.
        """
        n = 0
        for op in ops:
            if self._append(op, outbox=False):
                n += 1
            self.clock.observe(op.hlc_key)
        return n

    @property
    def cursor(self) -> int:
        row = self._conn.execute("SELECT v FROM meta WHERE k = 'cursor'").fetchone()
        return int(row["v"]) if row else 0

    @cursor.setter
    def cursor(self, seq: int) -> None:
        self._conn.execute(
            "INSERT INTO meta (k, v) VALUES ('cursor', ?) "
            "ON CONFLICT(k) DO UPDATE SET v = excluded.v",
            (str(seq),),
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
