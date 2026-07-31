"""Control arms: the three sync designs this project is arguing against.

A claim like "per-field merge over a causal oplog loses no data" is unfalsifiable on
its own — a system that never loses data and a system whose tests are too weak to
notice look identical. So the same randomised edit schedules are replayed through
four merge implementations, and the arms are expected to *fail specific properties*.
If an arm ever stops failing, the harness has gone blind and CI says so.

None of these arms is a strawman. Each is a real design that ships:

* ``record_lww`` — sync whole records, newest wins. What every "just add a
  ``updated_at`` column and take the max" backend does. Loses concurrent edits to
  *different* fields of the same record, which is the single most common
  offline-sync bug in production.
* ``field_wallclock`` — per-field merge, but ordered by device wall-clock instead of
  a causal clock. Fixes the granularity bug and keeps a real one: a device with a
  skewed clock wins comparisons against edits made *after* it, reverting
  corrections. This is the arm that isolates the value of HLC specifically, because
  everything else about it is identical to the real design.
* ``field_hlc_lww_everywhere`` — per-field, causal ordering, but *every* field is
  last-writer-wins. The strongest arm: it loses nothing to granularity and nothing
  to clock skew. It loses things to *policy* — a note overwritten instead of
  appended, a defect tag dropped, a pass/fail verdict silently resolved by
  microseconds. This is the arm that shows why per-field policy is the point and
  causal ordering alone is not enough.

The last one matters most for honesty: it is what a careful engineer builds, and it still
drops inspection data. Each arm is given every advantage except the one under test — a
manufactured margin over a handicapped baseline would be worth less than the smaller,
defensible one these produce.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .hlc import HLC
from .ops import Op
from .policies import FieldResult, merge_field
from .schema import spec

ARMS = ("oplog", "record_lww", "field_wallclock", "field_hlc_lww_everywhere")

ARM_DESCRIPTIONS = {
    "oplog": "per-field ops, causal (HLC) order, declared per-field merge policy",
    "record_lww": "whole-record sync, newest record wins",
    "field_wallclock": "per-field, ordered by device wall-clock",
    "field_hlc_lww_everywhere": "per-field, causal order, but last-writer-wins on every field",
}


@dataclass
class ArmState:
    """One arm's merged view of a record.

    ``represented`` — which op ids the merged value actually shows — is carried
    alongside the values because every oracle in this project keys on op identity
    rather than value equality (see ``policies.FieldResult.represented`` for why).
    An arm that only reported values could not be checked soundly: with severity in
    1..5 and status in a three-way enum, two distinct ops writing the same value is
    routine, and a value-keyed oracle would both invent reverts and miss real ones.
    """

    values: dict[str, Any]
    represented: dict[str, set[str]]


def merge_all(ops: list[Op], arm: str, record_id: str) -> ArmState:
    """Fold one record's ops under the given arm."""
    if arm == "oplog":
        return _oplog(ops, record_id)
    if arm == "record_lww":
        return _record_lww(ops)
    if arm == "field_wallclock":
        return _field_wallclock(ops)
    if arm == "field_hlc_lww_everywhere":
        return _field_hlc_lww(ops)
    raise ValueError(f"unknown arm {arm!r}")


def _by_field(ops: list[Op]) -> dict[str, list[Op]]:
    out: dict[str, list[Op]] = {}
    for op in ops:
        out.setdefault(op.field, []).append(op)
    return out


def _oplog(ops: list[Op], record_id: str) -> ArmState:
    values: dict[str, Any] = {}
    represented: dict[str, set[str]] = {}
    for field, field_ops in _by_field(ops).items():
        res = merge_field(record_id, field, field_ops)
        values[field] = _normalise(res)
        represented[field] = set(res.represented)
    return ArmState(values, represented)


def _record_lww(ops: list[Op]) -> ArmState:
    """Whole-record last-writer-wins.

    Reconstructs what a record-granular sync does: each device, at the moment it
    syncs, sends a snapshot of the record as it knows it, and the newest snapshot
    replaces the stored one wholesale. Modelled faithfully by replaying each
    device's ops into its own snapshot and letting the causally-latest snapshot win.

    The failure is not subtle once you see it, and completely invisible if you only
    look at the field you edited: device A sets severity, device B (which never saw
    that) adds a note, B syncs last, and A's severity is gone — replaced by B's
    snapshot, in which severity was never set.
    """
    # Which op ids wrote which value, per field — so a value-keyed `remove` can be
    # modelled as removing every add of that value. Built once from the whole log
    # rather than kept as module state, which would leak between records and runs.
    value_index: dict[tuple[str, Any], set[str]] = {}
    for op in ops:
        if op.kind == "add":
            value_index.setdefault((op.field, op.value), set()).add(op.id)

    per_device: dict[str, dict[str, Any]] = {}
    per_device_ids: dict[str, dict[str, set[str]]] = {}
    last_hlc: dict[str, HLC] = {}
    for op in sorted(ops, key=lambda o: HLC.decode(o.hlc)):
        snap = per_device.setdefault(op.device_id, {})
        ids = per_device_ids.setdefault(op.device_id, {})
        _apply_flat(snap, op, ids, value_index)
        last_hlc[op.device_id] = HLC.decode(op.hlc)
    if not per_device:
        return ArmState({}, {})
    winner = max(last_hlc, key=lambda d: last_hlc[d])
    return ArmState(per_device[winner], per_device_ids[winner])


def _field_wallclock(ops: list[Op]) -> ArmState:
    """Per-field, but ordered by the device's wall-clock reading.

    The HLC's physical component is that wall-clock reading, so taking it alone —
    and dropping the logical counter that carries causality — is exactly this arm.
    A device whose clock is ten minutes fast wins against edits made after it,
    including edits made by someone looking at its value.
    """
    values: dict[str, Any] = {}
    represented: dict[str, set[str]] = {}
    for field, field_ops in _by_field(ops).items():
        # Ties on the physical millisecond broken by device_id, so the arm is
        # deterministic and its failures are reproducible rather than flaky.
        winner = max(field_ops, key=lambda o: (HLC.decode(o.hlc).physical_ms, o.device_id))
        values[field] = _flatten_value(winner)
        represented[field] = {winner.id} if winner.kind != "remove" else set()
    return ArmState(values, represented)


def _field_hlc_lww(ops: list[Op]) -> ArmState:
    """Per-field, causal order, last-writer-wins everywhere. The strongest arm."""
    values: dict[str, Any] = {}
    represented: dict[str, set[str]] = {}
    for field, field_ops in _by_field(ops).items():
        winner = max(field_ops, key=lambda o: HLC.decode(o.hlc))
        values[field] = _flatten_value(winner)
        represented[field] = {winner.id} if winner.kind != "remove" else set()
    return ArmState(values, represented)


def _apply_flat(
    snap: dict[str, Any],
    op: Op,
    ids: dict[str, set[str]],
    value_index: dict[tuple[str, Any], set[str]],
) -> None:
    """A record-granular client's local state, and which ops its value represents.

    Even here the arm is given the benefit of the doubt — its *local* handling of
    appends and sets is as good as the real design's. It fails only at the
    record-snapshot boundary, which is the thing under test.

    ``ids`` tracks, per field, the op ids whose content the snapshot still shows.
    A ``set`` clears the bucket (the previous value is gone), an ``append``/``add``
    grows it, and a ``remove`` drops every add of that *value* — which is what a
    value-keyed removal does, including to a concurrent add the remover never saw.
    That over-removal is a faithful property of this arm, not a modelling shortcut.
    """
    bucket = ids.setdefault(op.field, set())
    if op.kind == "set":
        snap[op.field] = op.value
        bucket.clear()
        bucket.add(op.id)
    elif op.kind == "append":
        snap.setdefault(op.field, [])
        snap[op.field] = [*snap[op.field], op.value]
        bucket.add(op.id)
    elif op.kind == "add":
        cur = set(snap.get(op.field) or ())
        cur.add(op.value)
        snap[op.field] = sorted(cur)
        bucket.add(op.id)
    elif op.kind == "remove":
        cur = set(snap.get(op.field) or ())
        cur.discard(op.value)
        snap[op.field] = sorted(cur)
        bucket -= value_index.get((op.field, op.value), set())


def _flatten_value(op: Op) -> Any:
    """One op's value in the same shape the oplog arm reports, so arms compare.

    A set-valued field under an LWW arm collapses to whatever single element the
    winning op named — which is the data loss, rendered as the arm would actually
    render it. Presenting it as a set of one is not a distortion; it is what the
    field contains after that arm merges.
    """
    if op.kind in ("add", "remove"):
        return [op.value] if op.kind == "add" else []
    if op.kind == "append":
        return [op.value]
    return op.value


def _normalise(res: FieldResult) -> Any:
    """Comparable shape: append entries become their texts, sets become lists.

    Comparison across arms must go through one projection of "what the record now says",
    or an equality check quietly compares shapes instead of content — a tuple-vs-list
    difference makes two identical records look different, and, worse, a nested dict can
    make two different ones look the same.
    """
    v = res.value
    if isinstance(v, tuple):
        if v and isinstance(v[0], dict) and "text" in v[0]:
            return [e["text"] for e in v]
        return list(v)
    return v


def expected_content(ops: list[Op], record_id: str) -> dict[str, set[Any]]:
    """Everything any inspector ever recorded, per field — the loss oracle.

    Deliberately policy-free: it is the union of every value ever written, with no
    merge applied. An arm "lost" a datum if a value in here is neither present in
    the arm's merged output nor legitimately superseded by a *later causal write to
    that field by someone who saw it*.

    Being independent of the merge implementations is the whole point — an oracle
    derived from the code under test cannot catch that code being wrong.
    """
    out: dict[str, set[Any]] = {}
    for field, field_ops in _by_field(ops).items():
        s = spec(field)
        vals: set[Any] = set()
        for op in field_ops:
            if s.kind == "geo":
                vals.add((op.value["lat"], op.value["lon"]))
            else:
                vals.add(op.value)
        out[field] = vals
    return out
