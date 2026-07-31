"""Per-field merge functions. Each is a pure fold over the ops for one field.

Every function here takes the *complete, unordered* set of ops for a single field
and returns that field's value. That signature is the whole design:

* **Unordered** — it sorts internally by causal time. The server may receive ops
  in any order across any number of reconnects, so a merge that depends on arrival
  order would give different answers to different sync interleavings of the same
  edits. The property suite (`properties/test_convergence.py`) shuffles the op set
  and asserts the result is identical, which is the only real check on this.
* **Complete** — it re-folds from the full log rather than mutating a running
  value. Incremental merge is faster and is how the *client* projects state, but
  the authoritative value is always a fold from scratch, so a late-arriving op
  from a device that was offline for three weeks lands in its causally correct
  position instead of being applied as if it were newest.
* **Pure** — no clock reads, no I/O. Two servers folding the same log agree.

The interesting cases are ``max_wins`` and ``or_set``, both of which need to know
whether two ops were *concurrent* or *sequential*, which is what ``deps`` is for.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from .hlc import HLC
from .ops import Op
from .schema import Policy, spec


@dataclass(frozen=True)
class Conflict:
    """A disagreement a human has to settle. Emitted, never resolved silently."""

    record_id: str
    field: str
    candidates: tuple[dict[str, Any], ...]  # {value, device_id, hlc, op_id}
    reason: str


@dataclass(frozen=True)
class FieldResult:
    value: Any
    conflict: Conflict | None = None
    # Ids of the ops that produced `value` — the deps a client should cite when it
    # next edits this field. Without this the client cannot express "I saw this",
    # and every subsequent edit looks concurrent.
    tips: tuple[str, ...] = ()
    # Ids of the ops whose content is actually visible in `value`. Distinct from
    # `tips`: on a max_wins field the frontier is the tip set (all of it must be
    # cited by the next edit) but only the winning op is *represented*.
    #
    # This exists because every correctness check in this project has to be keyed on
    # op identity, never on value equality. The fields draw from small vocabularies
    # — severity is 1..5, status is one of three strings — so a concurrent op
    # writing the same value as a superseded one is routine. A checker asking "is
    # the old value still showing?" then reports a revert that never happened, and
    # (worse, in the other direction) misses a real one whenever the correction
    # happens to pick a value some other op also wrote.
    represented: tuple[str, ...] = ()


def _by_causal(ops: Iterable[Op]) -> list[Op]:
    """Total causal order. Ties broken inside HLC by device_id, so this is stable."""
    return sorted(ops, key=lambda o: HLC.decode(o.hlc))


def _observed(a: Op, b: Op) -> bool:
    """Did ``a`` observe ``b``? True iff b's id is in a's declared deps."""
    return b.id in a.deps


def _concurrent_maximals(ops: list[Op]) -> list[Op]:
    """The ops nobody superseded: the frontier of the field's history.

    An op is superseded if some *other* op names it in ``deps``. What is left is
    the set of mutually-concurrent latest values — one element if editing was
    sequential, several if devices edited without seeing each other. This is the
    single primitive that lets a policy tell a considered correction apart from a
    coincidence, and it is derived from declared causality rather than inferred
    from timestamps.
    """
    superseded: set[str] = set()
    for op in ops:
        superseded.update(op.deps)
    frontier = [o for o in ops if o.id not in superseded]
    # A cycle or a log where every op is superseded would leave this empty; fall
    # back to the causally-latest op so a merge can never return "no value" for a
    # field that demonstrably has writes. Reached only on a malformed log.
    return frontier or _by_causal(ops)[-1:]


# --- the policies ---------------------------------------------------------------


def lww(ops: list[Op]) -> FieldResult:
    """Latest causal write wins.

    Note this is *causal*, not wall-clock: HLC guarantees a write that observed
    another sorts after it, so a correction can never lose to the value it
    corrected. Concurrent writes still tiebreak on the physical component, which
    is a real limitation — it is exactly why ``status`` and ``meter_reading`` are
    not lww. See docs/MERGE_POLICIES.md.
    """
    winner = _by_causal(ops)[-1]
    return FieldResult(winner.value, tips=(winner.id,), represented=(winner.id,))


def max_wins(ops: list[Op]) -> FieldResult:
    """Max over *concurrent* writes; a sequential write is honoured as-is.

    The subtlety that makes this worth its own policy: a plain "max over all ops"
    makes the field a ratchet — once anyone records severity 5, nobody can ever
    correct it down, because the fold keeps rediscovering the 5. Inspectors would
    have no way to fix a mistyped grade, which is a worse failure than the one the
    ratchet was protecting against.

    So the max is taken only across the concurrent frontier. An inspector who saw
    5 and wrote 3 supersedes it, and 3 stands. Two inspectors who never saw each
    other, writing 5 and 3, resolve to 5.
    """
    frontier = _concurrent_maximals(ops)
    winner = max(frontier, key=lambda o: (o.value, HLC.decode(o.hlc)))
    return FieldResult(
        winner.value,
        tips=tuple(sorted(o.id for o in frontier)),
        represented=(winner.id,),
    )


def append(ops: list[Op]) -> FieldResult:
    """Append-only log, ordered by causal time. Nothing is ever dropped.

    Duplicate suppression is by op id, not by text: two inspectors independently
    writing "spalling on pier 2" are two observations and both are kept. The same
    op arriving twice through a retry is one entry, because its id is its content
    hash.
    """
    seen: set[str] = set()
    entries = []
    for op in _by_causal(ops):
        if op.id in seen:
            continue
        seen.add(op.id)
        entries.append({"text": op.value, "device_id": op.device_id, "hlc": op.hlc})
    return FieldResult(
        tuple(entries),
        tips=tuple(sorted(o.id for o in ops)),
        represented=tuple(sorted(seen)),
    )


def g_set(ops: list[Op]) -> FieldResult:
    """Grow-only set. No op can remove an element, so nothing is ever orphaned."""
    return FieldResult(
        tuple(sorted({o.value for o in ops})),
        tips=tuple(sorted(o.id for o in ops)),
        represented=tuple(sorted(o.id for o in ops)),
    )


def or_set(ops: list[Op]) -> FieldResult:
    """Observed-remove set: a remove takes off exactly the adds it observed.

    The concurrent add/remove case is the one that matters and the one a naive
    implementation gets wrong. With a plain "removed set" of *values*, a removal
    of tag ``T`` also cancels an add of ``T`` made concurrently on another device —
    the second inspector's observation vanishes because someone else, who never saw
    it, removed a different instance of the same tag. For defect tags that means
    losing a reported defect, which is the exact failure this system exists to
    prevent.

    Tracking add *op ids* instead makes the removal precise: it retracts the
    additions its author actually saw, and a concurrent re-add survives.
    """
    adds = {o.id: o for o in ops if o.kind == "add"}
    removed_ids: set[str] = set()
    for o in ops:
        if o.kind == "remove":
            removed_ids.update(o.removes)
    live = [o for oid, o in adds.items() if oid not in removed_ids]
    return FieldResult(
        tuple(sorted({o.value for o in live})),
        tips=tuple(sorted(o.id for o in ops)),
        represented=tuple(sorted(o.id for o in live)),
    )


def best_accuracy(ops: list[Op]) -> FieldResult:
    """Smallest accuracy radius wins; unknown accuracy is worst-case; ties by HLC.

    ``accuracy_m`` of None sorts as +inf rather than 0, so a migrated legacy fix
    with no recorded radius loses to any measured one instead of beating all of
    them — the opposite of what a ``None or 0`` idiom would do.
    """

    def key(o: Op) -> tuple[float, HLC]:
        acc = (o.value or {}).get("accuracy_m")
        return (float("inf") if acc is None else float(acc), HLC.decode(o.hlc))

    frontier = _concurrent_maximals(ops)
    winner = min(frontier, key=key)
    return FieldResult(
        winner.value,
        tips=tuple(sorted(o.id for o in frontier)),
        represented=(winner.id,),
    )


def manual_review(ops: list[Op], record_id: str, field: str) -> FieldResult:
    """Hold every concurrent value and flag for a human. Never picks.

    The value returned is the causally-latest candidate so the UI has something to
    show, but the conflict is attached, and ``store.conflicts`` is what the report
    and the RUNBOOK key off. Deciding by clock here would be the silent-loss
    failure mode this project is about.
    """
    frontier = _concurrent_maximals(ops)
    ordered = _by_causal(frontier)
    distinct = {_hashable(o.value) for o in ordered}
    if len(distinct) <= 1:
        # Every concurrent op agrees, so all of them are represented by the value.
        return FieldResult(
            ordered[-1].value,
            tips=tuple(sorted(o.id for o in frontier)),
            represented=tuple(sorted(o.id for o in frontier)),
        )
    return FieldResult(
        ordered[-1].value,
        conflict=Conflict(
            record_id=record_id,
            field=field,
            candidates=tuple(
                {"value": o.value, "device_id": o.device_id, "hlc": o.hlc, "op_id": o.id}
                for o in ordered
            ),
            reason=f"{len(distinct)} concurrent values on a manual-review field",
        ),
        tips=tuple(sorted(o.id for o in frontier)),
        # Only the displayed candidate is represented; the others are held in the
        # conflict. `disagreements_swallowed` checks they reached a human.
        represented=(ordered[-1].id,),
    )


def _hashable(v: Any) -> Any:
    if isinstance(v, dict):
        return tuple(sorted((k, _hashable(x)) for k, x in v.items()))
    if isinstance(v, list):
        return tuple(_hashable(x) for x in v)
    return v


def merge_field(record_id: str, field: str, ops: list[Op]) -> FieldResult:
    """Dispatch to the field's declared policy. The only entry point callers use."""
    if not ops:
        raise ValueError(f"merge_field called with no ops for {field}")
    policy = spec(field).policy
    if policy == Policy.LWW:
        return lww(ops)
    if policy == Policy.MAX_WINS:
        return max_wins(ops)
    if policy == Policy.APPEND:
        return append(ops)
    if policy == Policy.G_SET:
        return g_set(ops)
    if policy == Policy.OR_SET:
        return or_set(ops)
    if policy == Policy.BEST_ACCURACY:
        return best_accuracy(ops)
    if policy == Policy.MANUAL_REVIEW:
        return manual_review(ops, record_id, field)
    raise AssertionError(f"no merge implemented for policy {policy!r}")
