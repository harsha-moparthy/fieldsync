"""The no-loss invariant, at each place it could be violated.

The properties in ``properties/`` show loss does not happen across random schedules.
These tests pin the specific mechanisms, so that when one breaks the failure names the
cause instead of just reporting "a seed lost an op".
"""

from __future__ import annotations

import sqlite3

import pytest

from fieldsync.client import Device
from fieldsync.ops import Op
from fieldsync.schema import CURRENT_VERSION
from fieldsync.store import Store

REC = "R1"


def test_an_op_is_durable_before_it_is_interpreted(store, make_device) -> None:
    """An op the server cannot interpret is still in the log, marked deferred.

    This is the invariant the whole design rests on. The tempting implementation
    validates first and returns 400 — which discards data the device has already
    cleared from its outbox on the strength of the response.
    """
    a = make_device("a")
    good = a.edit(REC, "notes", "fine")
    future = Op(
        record_id=REC,
        field="notes",
        kind="append",
        value="from a newer app",
        hlc="000001722000000001.000000.a",
        device_id="a",
        schema_version=CURRENT_VERSION + 1,
    )
    res = store.ingest([good, future])
    assert res.accepted == [good.id]
    assert [oid for oid, _ in res.deferred] == [future.id]
    # Both are on disk. That is the point.
    assert store.stats()["ops_total"] == 2
    ids = {o.id for o in store.all_ops(REC, include_deferred=True)}
    assert future.id in ids
    # But the deferred one is not in state, because it cannot be read correctly.
    assert len(store.project(REC)["values"]["notes"]) == 1


def test_reproject_recovers_deferred_ops_after_the_field_is_added(store, monkeypatch) -> None:
    """A deferred op becomes state after a deploy that understands it, with no device.

    This is what makes deferral honest rather than a euphemism for dropping. The
    "deploy" is simulated by teaching the schema the field, which is what a real one
    would do.
    """
    unknown = Op(
        record_id=REC,
        field="thermal_delta_c",
        kind="set",
        value=3.5,
        hlc="000001722000000001.000000.a",
        device_id="a",
    )
    res = store.ingest([unknown])
    assert res.deferred and not res.accepted
    assert store.stats()["ops_deferred"] == 1

    from fieldsync import schema

    new_field = schema.FieldSpec(
        "thermal_delta_c", "float", schema.Policy.LWW, "x" * 50
    )
    monkeypatch.setitem(schema.FIELD_MAP_V3, "thermal_delta_c", new_field)
    monkeypatch.setitem(
        schema.FIELDS_BY_VERSION,
        CURRENT_VERSION,
        schema.FIELDS_BY_VERSION[CURRENT_VERSION] | {"thermal_delta_c"},
    )

    out = store.reproject()
    assert out == {"examined": 1, "recovered": 1}
    assert store.stats()["ops_deferred"] == 0
    assert store.project(REC)["values"]["thermal_delta_c"] == 3.5


def test_retransmission_is_idempotent(store, make_device) -> None:
    """The same batch five times is one set of ops. Content addressing does this."""
    a = make_device("a")
    a.edit(REC, "notes", "one")
    a.edit(REC, "severity", 3)
    batch = a.outbox()
    first = store.ingest(batch)
    for _ in range(4):
        again = store.ingest(batch)
        assert again.accepted == []
        assert set(again.duplicates) == {o.id for o in batch}
    assert store.stats()["ops_total"] == len(first.accepted) == 2


def test_ack_only_clears_the_ids_the_server_named(store, make_device) -> None:
    """A partial success must not clear the whole outbox.

    "200 means everything landed" is the assumption that turns a partial write into
    silent loss. The device clears by id, so the ops the server did not name stay
    queued for the next attempt.
    """
    a = make_device("a")
    op1 = a.edit(REC, "notes", "first")
    op2 = a.edit(REC, "notes", "second")
    assert a.pending() == 2
    # The server accepted only op1 — the response says so.
    store.ingest([op1])
    a.ack([op1.id])
    assert a.pending() == 1
    assert a.outbox()[0].id == op2.id


def test_a_failed_sync_leaves_the_outbox_untouched(store, make_device) -> None:
    a = make_device("a")
    a.edit(REC, "notes", "unsent")
    before = {o.id for o in a.outbox()}
    a.ack([])  # nothing acked, as after a connection error
    assert {o.id for o in a.outbox()} == before


def test_a_device_that_restarts_does_not_reissue_timestamps(tmp_path, clock_box) -> None:
    """A reboot must not reset the logical counter.

    If it did, the device's next op could sort *before* its own earlier edits, and its
    own corrections would lose to the values they corrected.
    """
    path = tmp_path / "dev.db"

    def now() -> int:
        return clock_box[0]  # a coarse clock that does not advance

    d1 = Device("a", path, physical_now=now)
    ops1 = [d1.edit(REC, "notes", f"n{i}") for i in range(3)]
    last = max(o.hlc for o in ops1)
    d1.close()

    d2 = Device("a", path, physical_now=now)
    op4 = d2.edit(REC, "notes", "after reboot")
    d2.close()
    assert op4.hlc > last, "a restarted device re-issued a timestamp it had already used"


def test_the_oplog_is_append_only(store, make_device) -> None:
    """Nothing UPDATEs or DELETEs an op's content. Enforced structurally, not by habit.

    Deferred-state changes are the sole exception and touch only `deferred_reason`,
    never the op's content, which is what keeps the log an audit trail.
    """
    a = make_device("a")
    op = a.edit(REC, "notes", "original")
    store.ingest([op])
    row_before = store.all_ops(REC, migrate=False)[0]
    store.reproject()
    row_after = store.all_ops(REC, migrate=False)[0]
    assert row_before == row_after

    import inspect

    import fieldsync.store as mod

    src = inspect.getsource(mod)
    # Every UPDATE in the module must be to deferred_reason. A future UPDATE to any
    # other column would make the audit trail rewritable, so this fails loudly.
    for line in src.splitlines():
        s = line.strip()
        if s.startswith(('"', "'")) and "UPDATE op" in s:
            assert "SET deferred_reason" in s, f"an op's content is mutated: {s}"
        assert "DELETE FROM op" not in s, f"an op is deleted: {s}"


def test_pull_excludes_the_callers_own_ops(store, make_device) -> None:
    """A device does not need its own ops back, and re-receiving them wastes a link."""
    a = make_device("a")
    b = make_device("b")
    a.edit(REC, "notes", "from a")
    b.edit(REC, "notes", "from b")
    store.ingest(a.outbox())
    store.ingest(b.outbox())
    page = store.since(0, device_id="a")
    assert {o.device_id for o in page["ops"]} == {"b"}


def test_pull_is_paginated_and_the_cursor_resumes(store, make_device) -> None:
    """A device back from a long outage must not be handed one enormous body."""
    a = make_device("a")
    for i in range(25):
        a.edit(REC, "notes", f"note {i}")
    store.ingest(a.outbox())
    seen: list[str] = []
    cursor, guard = 0, 0
    while guard < 50:
        guard += 1
        page = store.since(cursor, limit=10)
        seen += [o.id for o in page["ops"]]
        cursor = page["cursor"]
        if not page["more"]:
            break
    assert len(seen) == 25
    assert len(set(seen)) == 25, "pagination returned an op twice"


def test_seq_is_never_reused(store, make_device) -> None:
    """The pull cursor depends on seq being unique and monotonic."""
    a = make_device("a")
    for i in range(10):
        a.edit(REC, "notes", f"n{i}")
    store.ingest(a.outbox())
    seqs = [r["seq"] for r in store._conn.execute("SELECT seq FROM op ORDER BY seq")]
    assert seqs == sorted(seqs)
    assert len(set(seqs)) == len(seqs)


def test_an_op_with_a_forged_id_is_refused(make_device) -> None:
    """A sender-supplied id that does not match its content breaks idempotency."""
    a = make_device("a")
    op = a.edit(REC, "notes", "hello")
    payload = op.to_json()
    payload["value"] = "tampered"
    with pytest.raises(ValueError, match="does not match its content hash"):
        Op.from_json(payload)


def test_wal_mode_is_actually_on(store) -> None:
    """Durability claim, checked rather than asserted in prose."""
    mode = store._conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert mode.lower() == "wal"


def test_store_survives_reopening(tmp_path, make_device) -> None:
    """A server restart loses nothing: state is a fold over a file on disk."""
    a = make_device("a")
    a.edit(REC, "notes", "before restart")
    a.edit(REC, "severity", 4)
    s1 = Store(tmp_path / "srv.db")
    s1.ingest(a.outbox())
    values_before = s1.project(REC)["values"]
    s1.close()

    s2 = Store(tmp_path / "srv.db")
    assert s2.project(REC)["values"] == values_before
    s2.close()


def test_a_crash_between_commit_and_interpretation_leaves_it_recoverable(
    tmp_path, make_device, monkeypatch
) -> None:
    """The provisional 'pending-interpretation' marker earns its keep here.

    Ops are written as deferred and cleared only after interpretation succeeds. If a
    crash lands in that window the op reads as deferred — recoverable by reproject —
    rather than as projected-but-actually-uninterpreted, which would be an op counted
    as state that no fold ever saw.
    """
    a = make_device("a")
    op = a.edit(REC, "notes", "mid-crash")
    s = Store(tmp_path / "srv.db")

    def boom(_self, _op):
        raise KeyboardInterrupt("power loss between commit and interpretation")

    monkeypatch.setattr(Store, "_interpret", boom)
    with pytest.raises(KeyboardInterrupt):
        s.ingest([op])
    s.close()

    monkeypatch.undo()
    s2 = Store(tmp_path / "srv.db")
    assert s2.stats()["ops_total"] == 1, "the commit did not survive"
    assert s2.stats()["ops_deferred"] == 1, "an uninterpreted op was counted as projected"
    assert s2.reproject() == {"examined": 1, "recovered": 1}
    assert len(s2.project(REC)["values"]["notes"]) == 1
    s2.close()


def test_ingest_rolls_back_a_torn_batch(tmp_path, make_device, monkeypatch) -> None:
    """A batch is all-or-nothing, so a torn write cannot half-apply a record.

    The fault is injected into the third row's value serialisation, which happens
    inside the transaction and after two rows have already been inserted. That is the
    window that matters: if the batch were not one transaction, those two rows would
    be committed and the record would be half-applied, with the device still holding
    all three and no way for anyone to tell which two landed.
    """
    a = make_device("a")
    ops = [a.edit(REC, "notes", f"n{i}") for i in range(3)]
    s = Store(tmp_path / "srv.db")

    import fieldsync.store as store_mod

    real_dumps = store_mod.json.dumps
    calls = {"n": 0}

    def flaky_dumps(obj, **kw):
        if isinstance(obj, str) and obj.startswith("n"):
            calls["n"] += 1
            if calls["n"] == 3:
                raise sqlite3.OperationalError("disk I/O error")
        return real_dumps(obj, **kw)

    monkeypatch.setattr(store_mod.json, "dumps", flaky_dumps)
    with pytest.raises(sqlite3.OperationalError):
        s.ingest(ops)
    monkeypatch.undo()
    assert s.stats()["ops_total"] == 0, "a partial batch was committed"
    # And the device still holds all three, so nothing was lost.
    assert a.pending() == 3
    s.close()


def test_the_cursor_advances_past_the_devices_own_ops(store, make_device) -> None:
    """A device that only pushed must not re-scan its own ops on every future pull.

    `since()` excludes the caller's own ops, so a device that has just pushed 30 edits
    gets an empty page. If the cursor stayed put, every subsequent pull would rescan
    those 30 rows to return nothing — and `more` computed against the unfiltered head
    would stay true forever, spinning a drain loop until it hit its round cap. On the
    busiest device, on every sync.
    """
    a = make_device("a")
    for i in range(30):
        a.edit(REC, "notes", f"n{i}")
    store.ingest(a.outbox())
    page = store.since(0, device_id="a")
    assert page["ops"] == [], "a device was sent its own ops back"
    assert page["cursor"] == 30, (
        f"cursor stalled at {page['cursor']} instead of advancing past the device's "
        "own ops — every future pull rescans them"
    )
    assert page["more"] is False, "nothing is deliverable, yet `more` says otherwise"


def test_more_is_computed_under_the_device_filter(store, make_device) -> None:
    """`more` must mean 'more for YOU', not 'more in the log'.

    With ops interleaved between two devices, a global `more` keeps a device asking for
    pages it will never be sent — one wasted round trip per sync, on the connection
    least able to spare it.
    """
    a = make_device("a")
    b = make_device("b")
    for i in range(5):
        b.edit(REC, "notes", f"b{i}")
    store.ingest(b.outbox())          # seq 1..5, from b
    for i in range(5):
        a.edit(REC, "notes", f"a{i}")
    store.ingest(a.outbox())          # seq 6..10, from a

    # a pulls b's five ops in pages of three.
    first = store.since(0, device_id="a", limit=3)
    assert len(first["ops"]) == 3
    assert first["more"] is True
    second = store.since(first["cursor"], device_id="a", limit=3)
    assert len(second["ops"]) == 2
    assert second["more"] is False, (
        "only a's own ops remain, so there is nothing more to send — a global `more` "
        "would cost an extra round trip here"
    )


def test_two_edits_differing_only_in_value_are_distinct_ops(store, make_device) -> None:
    """The op id must cover the value, or a real edit is swallowed as a duplicate.

    Same record, field, kind, device and HLC — differing only in what was typed. If the
    id did not hash the value, the second edit would collide with the first and
    `INSERT OR IGNORE` would discard it while reporting a successful sync. Content
    addressing is what makes retries free; it only works if the content is *in* the hash.
    """
    a = make_device("a")
    op1 = a.edit(REC, "notes", "pier 2 spalling")
    op2 = Op(
        record_id=op1.record_id,
        field=op1.field,
        kind=op1.kind,
        value="pier 3 scour",   # the only difference
        hlc=op1.hlc,
        device_id=op1.device_id,
        schema_version=op1.schema_version,
        deps=op1.deps,
        removes=op1.removes,
    )
    assert op1.id != op2.id, "two different edits hash to the same op id"
    res = store.ingest([op1, op2])
    assert len(res.accepted) == 2, f"an edit was swallowed as a duplicate: {res.duplicates}"
    texts = {e["text"] for e in store.project(REC)["values"]["notes"]}
    assert texts == {"pier 2 spalling", "pier 3 scour"}
