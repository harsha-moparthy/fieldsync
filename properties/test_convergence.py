"""Property tests over random offline-edit schedules. Hypothesis picks the schedules.

These are the tests the spec's "property-style tests over random offline-edit
schedules produce zero data loss and deterministic conflict outcomes" asks for. Four
properties, each falsifiable and each with a concrete way it could fail:

``test_no_op_is_ever_lost``
    Every op any device created is durable on the server. Fails if ``ingest``
    validates before committing, or if a device clears its outbox on a partial ack.

``test_all_replicas_converge``
    After syncing, every device's projection equals the server's, field by field.
    Fails if merge depends on arrival order, or if a device's local fold differs from
    the server's.

``test_merge_is_order_independent``
    Shuffling the op log does not change the merged result. This is the strongest of
    the four and the one that would catch an accidental dependency on ``seq``: it
    reruns the fold on a permuted log, so a merge that sorts by arrival order instead
    of causal order fails here even though the other three pass.

``test_conflict_outcomes_are_deterministic``
    Replaying the same seed twice produces byte-identical state and the same conflict
    set. Fails on any hidden nondeterminism — dict ordering, set iteration, an
    unseeded tiebreak.

Hypothesis is set to a modest example count with a deadline disabled: each example
builds real SQLite databases for several devices, so these are slow tests by nature
and a per-example deadline would flake rather than find bugs.
"""

from __future__ import annotations

import random
import tempfile
from pathlib import Path

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from fieldsync.arms import merge_all
from fieldsync.simulate import (
    causal_violations,
    check_arm,
    content_lost,
    disagreements_swallowed,
    generate,
    run,
)

SLOW = settings(
    max_examples=25,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)

seeds = st.integers(min_value=0, max_value=10_000)
device_counts = st.integers(min_value=2, max_value=5)
step_counts = st.integers(min_value=5, max_value=60)


@SLOW
@given(seed=seeds, n_devices=device_counts, n_steps=step_counts)
def test_no_op_is_ever_lost(seed: int, n_devices: int, n_steps: int) -> None:
    """Every op a device created is durable on the server, and no outbox is stranded."""
    sched = generate(seed, n_devices=n_devices, n_steps=n_steps)
    with tempfile.TemporaryDirectory() as td:
        r = run(sched, td)
    assert r.ops_stored == r.ops_created, (
        f"{r.ops_created - r.ops_stored} ops vanished between device and server "
        f"({sched.describe()})"
    )
    assert r.ops_in_outboxes == 0, (
        f"{r.ops_in_outboxes} ops still unsynced after a full sync pass "
        f"({sched.describe()})"
    )
    assert r.server_state["schema_version"] is not None


@SLOW
@given(seed=seeds, n_devices=device_counts, n_steps=step_counts)
def test_all_replicas_converge(seed: int, n_devices: int, n_steps: int) -> None:
    """Every device's projection equals the server's, field by field."""
    sched = generate(seed, n_devices=n_devices, n_steps=n_steps)
    with tempfile.TemporaryDirectory() as td:
        r = run(sched, td)
    target = r.server_state["values"]
    for dev, state in r.device_states.items():
        assert state["values"] == target, (
            f"{dev} disagrees with the server ({sched.describe()}):\n"
            f"  device: {state['values']}\n  server: {target}"
        )


@SLOW
@given(seed=seeds, n_devices=device_counts, n_steps=step_counts, perm=st.integers(0, 10_000))
def test_merge_is_order_independent(
    seed: int, n_devices: int, n_steps: int, perm: int
) -> None:
    """Shuffling the log does not change the merge. Catches order-dependent folds.

    This is the property a merge that quietly sorts by arrival order fails while
    passing everything else — devices reconnect in arbitrary orders, so an
    order-dependent fold gives different answers to different interleavings of the
    *same* edits, and nobody can say which answer is right.
    """
    sched = generate(seed, n_devices=n_devices, n_steps=n_steps)
    with tempfile.TemporaryDirectory() as td:
        r = run(sched, td)
    ops = list(r.all_ops)
    baseline = merge_all(ops, "oplog", sched.record_id)
    shuffled = ops[:]
    random.Random(perm).shuffle(shuffled)
    other = merge_all(shuffled, "oplog", sched.record_id)
    assert other.values == baseline.values, (
        f"merge depends on op order ({sched.describe()}, perm={perm})"
    )
    assert other.represented == baseline.represented


@SLOW
@given(seed=seeds, n_devices=device_counts, n_steps=step_counts)
def test_conflict_outcomes_are_deterministic(seed: int, n_devices: int, n_steps: int) -> None:
    """The same schedule twice gives identical state and identical conflicts."""
    sched = generate(seed, n_devices=n_devices, n_steps=n_steps)
    with tempfile.TemporaryDirectory() as td:
        a = run(generate(seed, n_devices=n_devices, n_steps=n_steps), Path(td) / "a")
        b = run(generate(seed, n_devices=n_devices, n_steps=n_steps), Path(td) / "b")
    assert a.server_state["values"] == b.server_state["values"], sched.describe()
    key = lambda c: (c.field, tuple(sorted(str(x["value"]) for x in c.candidates)))  # noqa: E731
    assert sorted(map(key, a.conflicts)) == sorted(map(key, b.conflicts)), sched.describe()


@SLOW
@given(seed=seeds, n_devices=device_counts, n_steps=step_counts)
def test_no_content_loss_on_accumulating_fields(
    seed: int, n_devices: int, n_steps: int
) -> None:
    """Notes, defect tags and photo ids never lose content under any interleaving."""
    sched = generate(seed, n_devices=n_devices, n_steps=n_steps)
    with tempfile.TemporaryDirectory() as td:
        r = run(sched, td)
    state = merge_all(r.all_ops, "oplog", sched.record_id)
    lost = content_lost(r.all_ops, state.represented)
    assert not lost, f"content lost on accumulating fields: {lost} ({sched.describe()})"


@SLOW
@given(seed=seeds, n_devices=device_counts, n_steps=step_counts)
def test_no_correction_is_ever_reverted(seed: int, n_devices: int, n_steps: int) -> None:
    """An edit made while looking at a value always beats that value."""
    sched = generate(seed, n_devices=n_devices, n_steps=n_steps)
    with tempfile.TemporaryDirectory() as td:
        r = run(sched, td)
    state = merge_all(r.all_ops, "oplog", sched.record_id)
    violations = causal_violations(r.all_ops, state.represented)
    assert not violations, f"corrections reverted: {violations[:3]} ({sched.describe()})"


@SLOW
@given(seed=seeds, n_devices=device_counts, n_steps=step_counts)
def test_every_disagreement_reaches_a_human(seed: int, n_devices: int, n_steps: int) -> None:
    """A concurrent value on a manual-review field is shown or flagged. Never dropped."""
    sched = generate(seed, n_devices=n_devices, n_steps=n_steps)
    with tempfile.TemporaryDirectory() as td:
        r = run(sched, td)
    state = merge_all(r.all_ops, "oplog", sched.record_id)
    swallowed = disagreements_swallowed(r.all_ops, state.represented, r.conflicts)
    assert not swallowed, f"disagreements swallowed: {swallowed[:3]} ({sched.describe()})"


@SLOW
@given(seed=seeds, n_devices=device_counts, n_steps=step_counts)
def test_at_least_one_control_arm_fails_when_conflicts_exist(
    seed: int, n_devices: int, n_steps: int
) -> None:
    """POSITIVE CONTROL: when there is a real conflict, a naive arm must mishandle it.

    Without this, every property above could be passing because the generated
    schedules never actually produce concurrent edits — the suite would be green and
    testing nothing. So whenever the schedule *did* produce a genuine disagreement,
    at least one control arm is required to fail an oracle.

    Guarded on the oplog arm having surfaced a conflict, because on a schedule that
    happened to be entirely sequential there is nothing for a naive arm to get wrong,
    and demanding a failure there would be demanding a bug.
    """
    sched = generate(seed, n_devices=n_devices, n_steps=n_steps)
    with tempfile.TemporaryDirectory() as td:
        r = run(sched, td)
    if not r.conflicts:
        return  # nothing was concurrent; no arm can be blamed
    from fieldsync.arms import ARMS
    from fieldsync.simulate import replay_arms

    states = replay_arms(r)
    failed = []
    for arm in ARMS:
        if arm == "oplog":
            continue
        c = check_arm(r, arm, states[arm])
        if c["content_lost_n"] or c["causal_violations"] or c["disagreements_swallowed"]:
            failed.append(arm)
    assert failed, (
        f"the schedule produced {len(r.conflicts)} real conflict(s) but every naive arm "
        f"handled them correctly — the oracles are not discriminating ({sched.describe()})"
    )
