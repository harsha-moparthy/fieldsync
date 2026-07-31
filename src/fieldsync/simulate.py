"""Randomised offline-edit schedules, replayed in-process against every arm.

A *schedule* is a list of steps — an edit on some device, or a sync of some device —
plus each device's clock skew. Given a seed, the schedule is fully determined, so a
failure is a seed, and a seed is a bug report anyone can rerun. This is what the
property suite (`properties/`) generates over, and what the arm comparison replays.

Two things this simulator does deliberately that a simpler one would not:

**Devices are given wall-clocks that disagree.** Skew is drawn per device and stays
fixed, in the range a fleet of field tablets actually shows (minutes, not
milliseconds — nobody NTP-syncs a tablet in a canyon). Without skew, the
``field_wallclock`` control arm would pass every property, and the harness would
report that causal ordering buys nothing.

**Syncs are interleaved arbitrarily, including mid-edit-sequence.** A device may
sync after every edit, after twenty, or never until the end. Convergence has to hold
across all of those, and the interesting bugs — an op applied as if it were newest
because it arrived last — only appear when one device is quiet for a long stretch
while others exchange freely.

The simulator runs entirely in memory against ``Store``/``Device`` objects over
temp SQLite files; the HTTP path is exercised separately in ``tests/test_api.py`` and
``bench/storm.py`` so that a property run does not pay for 20 uvicorn workers.
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from dataclasses import field as dc_field
from pathlib import Path
from typing import Any

from .arms import merge_all
from .client import Device
from .ops import Op
from .schema import FIELDS_V3, Policy, spec
from .store import Store

# Values the generator draws from. Small pools on purpose: collisions between
# devices are where conflicts come from, and a large pool would make genuine
# concurrent disagreement vanishingly rare — the harness would pass by never
# testing anything.
ASSETS = ("BR-1042", "BR-1043", "CV-88")
INSPECTORS = ("m.okafor", "j.reyes", "l.chen")
STATUSES = ("pass", "fail", "needs_followup")
NOTES = (
    "spalling on pier 2",
    "deck joint sealed",
    "scour visible at abutment",
    "handrail loose",
    "no change since last visit",
)
TAGS = ("spalling", "corrosion", "scour", "cracking", "delamination")
PHOTOS = ("p-001", "p-002", "p-003", "p-004")

EDITABLE = tuple(f.name for f in FIELDS_V3)


@dataclass
class Step:
    kind: str  # "edit" | "sync" | "remove_tag"
    device: str
    field: str | None = None
    value: Any = None


@dataclass
class Schedule:
    seed: int
    record_id: str
    device_ids: tuple[str, ...]
    skew_ms: dict[str, int]
    steps: list[Step] = dc_field(default_factory=list)

    def describe(self) -> str:
        return (
            f"seed={self.seed} devices={len(self.device_ids)} steps={len(self.steps)} "
            f"skew={self.skew_ms}"
        )


def generate(
    seed: int,
    *,
    n_devices: int = 3,
    n_steps: int = 30,
    max_skew_ms: int = 600_000,
    record_id: str = "REC-1",
) -> Schedule:
    rng = random.Random(seed)
    devices = tuple(f"dev-{i}" for i in range(n_devices))
    # One device is always well-synced so a failure can be attributed: if every
    # device were skewed, "the wallclock arm lost an edit" would not tell you
    # whether skew or interleaving caused it.
    skew = {devices[0]: 0}
    for d in devices[1:]:
        skew[d] = rng.randint(-max_skew_ms, max_skew_ms)

    steps: list[Step] = []
    for _ in range(n_steps):
        d = rng.choice(devices)
        roll = rng.random()
        if roll < 0.25:
            steps.append(Step("sync", d))
            continue
        field = rng.choice(EDITABLE)
        if field == "defect_tags" and roll > 0.93:
            steps.append(Step("remove_tag", d, field, rng.choice(TAGS)))
            continue
        steps.append(Step("edit", d, field, _draw(rng, field)))
    return Schedule(seed, record_id, devices, skew, steps)


def _draw(rng: random.Random, field: str) -> Any:
    s = spec(field)
    if field == "asset_id":
        return rng.choice(ASSETS)
    if field == "inspector":
        return rng.choice(INSPECTORS)
    if field == "status":
        return rng.choice(STATUSES)
    if field == "severity":
        return rng.randint(1, 5)
    if field == "meter_reading":
        return round(rng.uniform(0.0, 100.0), 2)
    if field == "notes":
        return rng.choice(NOTES)
    if field == "defect_tags":
        return rng.choice(TAGS)
    if field == "photo_ids":
        return rng.choice(PHOTOS)
    if field == "gps":
        return {
            "lat": round(rng.uniform(37.0, 38.0), 6),
            "lon": round(rng.uniform(-123.0, -122.0), 6),
            # Sometimes None, to exercise the migrated-legacy-fix path where
            # accuracy is unknown and must be treated as worst-case.
            "accuracy_m": None if rng.random() < 0.1 else round(rng.uniform(3.0, 80.0), 1),
        }
    raise AssertionError(f"no generator for field {field!r} of kind {s.kind!r}")


class _FakeClock:
    """A device's wall-clock: a shared logical tick plus this device's fixed skew.

    Advancing a *shared* counter is what makes the simulation meaningful — real time
    moves forward for everyone, and each device merely misreads it by its own offset.
    Giving each device an independent counter would model devices in separate
    universes, and no clock-skew bug could be constructed.
    """

    def __init__(self, shared: list[int], skew_ms: int) -> None:
        self._shared = shared
        self.skew = skew_ms

    def __call__(self) -> int:
        return self._shared[0] + self.skew


@dataclass
class RunResult:
    schedule: Schedule
    ops_created: int
    ops_stored: int
    ops_in_outboxes: int
    server_state: dict[str, Any]
    device_states: dict[str, dict[str, Any]]
    conflicts: list[Any]
    all_ops: list[Op]

    @property
    def converged(self) -> bool:
        """Every device that finished sync agrees with the server, field by field."""
        target = self.server_state["values"]
        return all(st["values"] == target for st in self.device_states.values())


def run(schedule: Schedule, tmpdir: str | Path, *, final_sync: bool = True) -> RunResult:
    """Replay a schedule. In-process, no HTTP; the sync step moves ops directly.

    The direct-call sync is a faithful stand-in for the HTTP one because it uses the
    same ``Store.ingest`` / ``Store.since`` / ``Device.ack`` / ``Device.receive``
    calls in the same order, including acking by id. ``tests/test_api.py`` pins that
    equivalence by running one schedule both ways and asserting identical state.
    """
    tmp = Path(tmpdir)
    tmp.mkdir(parents=True, exist_ok=True)
    shared = [1_700_000_000_000]
    store = Store(tmp / "server.db")
    devices: dict[str, Device] = {}
    for d in schedule.device_ids:
        devices[d] = Device(
            d, tmp / f"{d}.db", physical_now=_FakeClock(shared, schedule.skew_ms[d])
        )

    created = 0
    for step in schedule.steps:
        shared[0] += 1000  # real time advances between steps for everyone
        dev = devices[step.device]
        if step.kind == "edit":
            dev.edit(schedule.record_id, step.field, step.value)  # type: ignore[arg-type]
            created += 1
        elif step.kind == "remove_tag":
            try:
                dev.remove_tag(schedule.record_id, step.field, step.value)  # type: ignore[arg-type]
                created += 1
            except ValueError:
                # The tag is not present on this device yet. A no-op, exactly as the
                # UI would be: you cannot un-tick a box that is not ticked.
                pass
        elif step.kind == "sync":
            created += _sync_one(store, dev, schedule.device_ids)
        else:
            raise AssertionError(f"unknown step kind {step.kind!r}")

    if final_sync:
        # Two full passes: the first pushes everything, the second lets every device
        # pull what the first pass revealed. One pass is not enough for the last
        # device to see the second-to-last device's ops, and asserting convergence
        # after a single pass would fail for a reason that is not a bug.
        for _ in range(2):
            for d in schedule.device_ids:
                _sync_one(store, devices[d], schedule.device_ids)

    server_state = store.project(schedule.record_id)
    device_states = {d: devices[d].project(schedule.record_id) for d in schedule.device_ids}
    outbox_total = sum(devices[d].pending() for d in schedule.device_ids)
    all_ops = store.all_ops(schedule.record_id, include_deferred=True)
    stats = store.stats()

    for d in devices.values():
        d.close()
    store.close()

    return RunResult(
        schedule=schedule,
        ops_created=created,
        ops_stored=stats["ops_total"],
        ops_in_outboxes=outbox_total,
        server_state=server_state,
        device_states=device_states,
        conflicts=server_state["conflicts"],
        all_ops=all_ops,
    )


def _sync_one(store: Store, dev: Device, all_devices: tuple[str, ...]) -> int:
    outbox = dev.outbox()
    res = store.ingest(outbox)
    dev.ack(res.accepted + res.duplicates + [oid for oid, _ in res.deferred])
    page = store.since(dev.cursor, device_id=dev.device_id)
    dev.receive(page["ops"])
    dev.cursor = page["cursor"]
    return 0


def replay_arms(result: RunResult) -> dict[str, Any]:
    """Fold the same op log under every arm. Same input, four merge designs."""
    from .arms import ARMS

    return {arm: merge_all(result.all_ops, arm, result.schedule.record_id) for arm in ARMS}


def check_arm(result: RunResult, arm: str, state: Any) -> dict[str, Any]:
    """Run all three oracles against one arm's merged state.

    Conflicts are only credited to the arm that actually produces them: the three
    control arms have no conflict concept at all, which is the point — they present a
    silently-resolved disagreement as settled fact. Passing the oplog arm's conflict
    list to them would launder that failure and make every arm look equally safe.
    """
    conflicts = result.conflicts if arm == "oplog" else []
    lost = content_lost(result.all_ops, state.represented)
    return {
        "content_lost": lost,
        "content_lost_n": sum(len(v) for v in lost.values()),
        "causal_violations": causal_violations(result.all_ops, state.represented),
        "disagreements_swallowed": disagreements_swallowed(
            result.all_ops, state.represented, conflicts
        ),
    }


def content_lost(ops: list[Op], represented: dict[str, set[str]]) -> dict[str, list[Any]]:
    """Ops on an accumulating field whose content is not visible in merged state.

    Keyed on **op id**, not on value. Value-keyed loss checking is unsound in both
    directions here: the form draws from small vocabularies, so two inspectors write
    the same note text often, and "is this text present?" would count one entry as
    covering both — under-reporting real loss on exactly the field type where loss
    matters most. Identity has no such ambiguity.

    This is deliberately **not** "every value ever written that is not in current
    state". On a supersede-style field (`lww`, `max_wins`, `best_accuracy`) a
    concurrent loser is *supposed* to be absent — the field holds one value, that is
    what the policy says, and counting it as loss would report the intended design
    as a bug. Those fields are covered instead by ``causal_violations`` (a
    correction must never be reverted) and, where a concurrent loser genuinely must
    not be discarded, by declaring the field ``manual_review`` and checking
    ``disagreements_swallowed``. The three oracles partition the failure space; none
    of them subsumes another.

    What this measures is the loss class no policy in this system permits: content on
    an accumulating field going missing. A note, a defect tag or a photo id an
    inspector recorded is either visible or was explicitly observed-removed.
    """
    by_field: dict[str, list[Op]] = {}
    for op in ops:
        by_field.setdefault(op.field, []).append(op)

    lost: dict[str, list[Any]] = {}
    for field, field_ops in by_field.items():
        s = spec(field)
        if s.policy not in ACCUMULATING:
            continue
        shown = represented.get(field, set())
        removed: set[str] = set()
        for op in field_ops:
            if op.kind == "remove":
                removed.update(op.removes)
        missing = [
            op.value
            for op in field_ops
            if op.kind != "remove" and op.id not in removed and op.id not in shown
        ]
        if missing:
            lost[field] = missing
    return lost


ACCUMULATING = frozenset({Policy.APPEND, Policy.G_SET, Policy.OR_SET})


def causal_violations(ops: list[Op], represented: dict[str, set[str]]) -> list[dict[str, Any]]:
    """Corrections that got reverted: a superseded op showing instead of its successor.

    If op B names op A in ``deps``, its author was looking at A's value and changed
    it. A merge that then shows A has thrown away a deliberate human correction and
    resurrected the thing being corrected. On an inspection form that is the worst
    outcome available — worse than a flagged conflict, because it is silent and looks
    like an ordinary value.

    Keyed on op identity, which is the only sound key. Two things make value
    comparison wrong here, and they pull in opposite directions: a *different*
    concurrent op writing the same value as A reads as a revert that never happened,
    and a correction B that happens to pick a value some other op also wrote hides a
    revert that did. With `represented` there is no ambiguity — either A's op is what
    the field is showing, or it is not.

    This is the property that isolates what causal ordering buys. It cannot be
    checked from timestamps at all, because under wall-clock ordering a correction
    made later can carry an earlier timestamp — which is precisely the bug.
    """
    by_field: dict[str, list[Op]] = {}
    for op in ops:
        by_field.setdefault(op.field, []).append(op)

    out: list[dict[str, Any]] = []
    for field, field_ops in by_field.items():
        s = spec(field)
        if s.policy in ACCUMULATING:
            continue  # nothing supersedes anything; not applicable
        shown = represented.get(field, set())
        by_id = {o.id: o for o in field_ops}
        for op in field_ops:
            for dep in op.deps:
                superseded = by_id.get(dep)
                if superseded is None:
                    continue
                if superseded.id in shown and op.id not in shown:
                    out.append(
                        {
                            "field": field,
                            "policy": s.policy,
                            "reverted_to": superseded.value,
                            "correction": op.value,
                            "corrected_by": op.device_id,
                        }
                    )
    return out


def disagreements_swallowed(
    ops: list[Op], represented: dict[str, set[str]], conflicts: list[Any]
) -> list[dict[str, Any]]:
    """Concurrent values on a manual-review field that no human was told about.

    A manual-review field's contract: a professional disagreement reaches a person.
    Satisfied if a concurrent op is either what the field shows or is listed as a
    conflict candidate. Violated if it simply vanished — which is the arms'
    characteristic failure, resolving a pass/fail disagreement by microseconds and
    presenting the result as settled fact.

    Candidates are matched by op id for the same reason as everywhere else: two
    inspectors independently recording "fail" are two ops, and a value-keyed check
    would treat surfacing one as having surfaced both.
    """
    surfaced: dict[str, set[str]] = {}
    for c in conflicts:
        field = c.field if hasattr(c, "field") else c["field"]
        cands = c.candidates if hasattr(c, "candidates") else c["candidates"]
        surfaced.setdefault(field, set()).update(x["op_id"] for x in cands)

    by_field: dict[str, list[Op]] = {}
    for op in ops:
        by_field.setdefault(op.field, []).append(op)

    out: list[dict[str, Any]] = []
    for field, field_ops in by_field.items():
        if spec(field).policy != Policy.MANUAL_REVIEW:
            continue
        superseded: set[str] = set()
        for op in field_ops:
            superseded.update(op.deps)
        shown = represented.get(field, set())
        for op in field_ops:
            if op.id in superseded:
                continue  # someone saw it and changed it; not a live disagreement
            if op.id in shown or op.id in surfaced.get(field, set()):
                continue
            out.append(
                {
                    "field": field,
                    "value": op.value,
                    "device_id": op.device_id,
                    "why": "concurrent value neither shown nor flagged for review",
                }
            )
    return out


def _hashable(v: Any) -> Any:
    if isinstance(v, dict):
        return tuple(sorted((k, _hashable(x)) for k, x in v.items()))
    if isinstance(v, (list, tuple)):
        return tuple(_hashable(x) for x in v)
    return v


def _contains(policy: str, present: Any, value: Any) -> bool:
    """Is ``value`` represented in the merged field?

    Accumulating fields must *contain* the value; supersede-style fields need only
    have it as the winner. Getting this distinction wrong in either direction makes
    the loss count meaningless, so the two cases are written out rather than
    collapsed into one membership test.
    """
    if present is None:
        return False
    if policy in (Policy.APPEND, Policy.G_SET, Policy.OR_SET):
        if isinstance(present, (list, tuple)):
            return value in present
        return present == value
    if isinstance(present, dict) and isinstance(value, dict):
        # GPS: compare position, not the accuracy annotation, since migration may
        # have added an accuracy_m the original op did not carry.
        return present.get("lat") == value.get("lat") and present.get("lon") == value.get("lon")
    if isinstance(present, (list, tuple)):
        return value in present
    return present == value
