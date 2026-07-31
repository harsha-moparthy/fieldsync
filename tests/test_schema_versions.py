"""Schema versioning: the migration chain, and forward/backward compatibility.

The load-bearing test here is ``test_severity_rescale_is_not_the_identity``. A
migration that leaves a v2 ``severity=3`` alone raises no error, violates no type, and
produces a record that validates — it has simply downgraded a critical defect to
"moderate". Only asserting the value catches it, which is why the value is asserted
rather than "migration ran".
"""

from __future__ import annotations

import pytest

from fieldsync.ops import Op
from fieldsync.schema import (
    CURRENT_VERSION,
    FIELDS_BY_VERSION,
    MIGRATIONS,
    SEVERITY_V2_TO_V3,
    knows_field,
    migrate_op,
    spec,
)

REC = "R1"


def _op(field: str, value: object, version: int) -> dict:
    return {
        "record_id": REC,
        "field": field,
        "kind": "set",
        "value": value,
        "hlc": "000001722000000001.000000.a",
        "device_id": "a",
        "schema_version": version,
        "deps": [],
        "removes": [],
    }


def test_the_migration_chain_is_contiguous() -> None:
    """A gap would make some version silently unreachable rather than loudly broken."""
    assert sorted(MIGRATIONS) == list(range(1, CURRENT_VERSION))


def test_every_version_has_a_field_set() -> None:
    assert sorted(FIELDS_BY_VERSION) == list(range(1, CURRENT_VERSION + 1))


def test_v1_remarks_becomes_v3_notes() -> None:
    out = migrate_op(_op("remarks", "old text", 1), 3)
    assert out["field"] == "notes"
    assert out["value"] == "old text"
    assert out["schema_version"] == 3


def test_severity_rescale_is_not_the_identity() -> None:
    """v2's maximum must land on v3's maximum, or a critical defect is downgraded.

    This is the migration bug that produces no error and no invalid data — only a
    wrong safety grade. Asserted as an explicit inequality so that a migration
    accidentally reduced to a no-op fails here loudly.
    """
    assert SEVERITY_V2_TO_V3 == {1: 1, 2: 3, 3: 5}
    for v2_value, v3_value in SEVERITY_V2_TO_V3.items():
        out = migrate_op(_op("severity", v2_value, 2), 3)
        assert out["value"] == v3_value
    # And specifically: the maximum does not stay put.
    assert migrate_op(_op("severity", 3, 2), 3)["value"] == 5
    assert migrate_op(_op("severity", 3, 2), 3)["value"] != 3


def test_a_v1_severity_migrates_through_both_hops() -> None:
    assert migrate_op(_op("severity", 3, 1), 3)["value"] == 5


def test_an_out_of_range_severity_is_left_alone_not_guessed(store) -> None:
    """A v2 op carrying 7 is nonsense on that scale. Better refused than rescaled.

    Guessing a mapping would store a plausible-looking grade nobody wrote. Leaving it
    lets validation refuse it, and the op is deferred rather than silently wrong.
    """
    out = migrate_op(_op("severity", 7, 2), 3)
    assert out["value"] == 7
    bad = Op.from_json({**out, "id": None})
    res = store.ingest([bad])
    assert res.deferred and "invalid" in res.deferred[0][1]
    assert store.stats()["ops_total"] == 1  # still durable


def test_a_legacy_gps_fix_gains_an_explicitly_unknown_accuracy() -> None:
    """`None`, not 0. Zero would mean a perfect fix and would beat every real one."""
    out = migrate_op(_op("gps", {"lat": 1.0, "lon": 2.0}, 2), 3)
    assert out["value"]["accuracy_m"] is None


def test_migration_is_idempotent_when_already_current() -> None:
    d = _op("severity", 5, 3)
    assert migrate_op(d, 3)["value"] == 5


def test_migrating_from_the_future_is_refused() -> None:
    with pytest.raises(ValueError, match="this build understands"):
        migrate_op(_op("severity", 4, CURRENT_VERSION + 1), CURRENT_VERSION)


def test_migrating_from_below_the_floor_is_refused() -> None:
    with pytest.raises(ValueError, match="below the supported floor"):
        migrate_op(_op("severity", 1, 0), CURRENT_VERSION)


def test_spec_resolves_a_historical_field_name() -> None:
    """A v1 device names `remarks`; its merge policy is `notes`'s. One policy table.

    The field's type and merge behaviour never changed — only its name — so keeping a
    separate historical policy table would be two definitions that can drift apart.
    """
    assert spec("remarks").name == "notes"
    assert spec("remarks").policy == spec("notes").policy


def test_spec_still_refuses_a_genuinely_unknown_field() -> None:
    with pytest.raises(KeyError, match="unknown field"):
        spec("thermal_delta_c")


def test_knows_field_accounts_for_renames() -> None:
    assert knows_field(1, "remarks")
    assert knows_field(1, "notes"), "a v1 device does understand notes content"
    assert not knows_field(1, "defect_tags")
    assert knows_field(3, "defect_tags")


def test_migration_preserves_op_identity(store, make_device) -> None:
    """A migrated op keeps the id its author computed, or every `deps` breaks.

    If migration changed an op's id, the ``deps`` entry citing it — written by the
    device against the id it computed locally — would match nothing. The op would
    look unsuperseded, sit on the concurrent frontier forever, and manufacture a
    conflict out of a plain sequential edit.
    """
    raw = Op.from_json(_op("severity", 2, 2))
    store.ingest([raw])
    stored = store.all_ops(REC, migrate=False)[0]
    projected = store.all_ops(REC)[0]
    assert projected.id == stored.id == raw.id
    assert projected.value == 3  # migrated
    assert stored.value == 2  # the log is verbatim


def test_the_log_is_verbatim_but_the_projection_is_migrated(store) -> None:
    """Store raw, migrate on read. Both halves matter, for opposite reasons."""
    store.ingest([Op.from_json(_op("severity", 3, 2))])
    assert store.all_ops(REC, migrate=False)[0].value == 3, "the audit trail was rewritten"
    assert store.project(REC)["values"]["severity"] == 5, "the projection was not migrated"


def test_an_old_client_shows_a_partial_record_but_keeps_every_op(
    store, make_device
) -> None:
    """The app-update-eats-your-data failure, in both directions.

    Two distinct reasons an op is absent from a v1 tablet's *display*, both of which
    must leave the op on disk:

    * the field does not exist in v1 (`defect_tags`)
    * the op was written against a newer schema (a v3 `severity`), which v1 has no way
      to interpret — migrations only run forward, and inventing a downward mapping
      would mean guessing what a v3 value means on a scale it was never written for

    Showing nothing is the right answer to both. Deleting the op is the disaster.
    """
    v3 = make_device("v3dev")
    v1 = make_device("v1dev", app_version=1)
    v3.edit(REC, "defect_tags", "spalling")  # a field v1 has never heard of
    v3.edit(REC, "severity", 5)  # a scale v1 cannot read
    store.ingest(v3.outbox())
    page = store.since(0, device_id="v1dev")
    v1.receive(page["ops"])

    view = v1.project(REC)
    assert "defect_tags" not in view["values"], "v1 displayed a field it cannot interpret"
    assert "severity" not in view["values"], (
        "v1 displayed a value from a newer schema — it would be a grade of 5 on a "
        "scale whose maximum is 3"
    )
    # But the ops are all still on the device and will be forwarded on.
    assert len(v1.raw_ops()) == 2


def test_a_v1_device_reads_its_own_severity_on_its_own_scale(store, make_device) -> None:
    """v1 keeps showing its own 1--3 grades correctly while newer ones are hidden."""
    v1 = make_device("v1dev", app_version=1)
    v1.edit(REC, "severity", 3)  # v1's maximum
    store.ingest(v1.outbox())
    assert v1.project(REC)["values"]["severity"] == 3, "v1 misread its own grade"
    # The server, meanwhile, migrates it up to the current scale.
    assert store.project(REC)["values"]["severity"] == 5


def test_an_old_client_still_forwards_ops_it_cannot_read(store, make_device) -> None:
    """A v1 tablet must relay v3 ops to a v2 tablet it syncs with, untouched."""
    v3 = make_device("v3dev")
    v1 = make_device("v1dev", app_version=1)
    op = v3.edit(REC, "defect_tags", "corrosion")
    store.ingest(v3.outbox())
    v1.receive(store.since(0, device_id="v1dev")["ops"])
    forwarded = {o.id for o in v1.raw_ops()}
    assert op.id in forwarded
    # And re-ingesting the device's raw log changes nothing (idempotent, unmutated).
    res = store.ingest(v1.raw_ops())
    assert not res.accepted
    assert op.id in res.duplicates


def test_a_v1_device_captures_using_its_own_field_names(store, make_device) -> None:
    v1 = make_device("v1dev", app_version=1)
    op = v1.edit(REC, "remarks", "1998 survey")
    assert op.field == "remarks"
    assert op.schema_version == 1
    store.ingest([op])
    notes = store.project(REC)["values"]["notes"]
    assert [e["text"] for e in notes] == ["1998 survey"]
