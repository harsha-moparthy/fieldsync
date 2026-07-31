"""Each merge policy's contract, and specifically the case it was chosen to survive.

Written as scenarios rather than as unit tests of the fold, because a policy's
correctness is a claim about inspector behaviour: "an inspector who saw the higher
grade may lower it" is the requirement, and `max_wins` is the implementation.
"""

from __future__ import annotations

import pytest

from fieldsync.hlc import Clock
from fieldsync.policies import merge_field
from fieldsync.schema import ALL_POLICIES, FIELDS_V3, POLICY_KINDS, Policy, spec

REC = "R1"


def test_every_policy_is_used_by_at_least_one_field() -> None:
    """A policy nothing uses is untested code that looks tested."""
    used = {f.policy for f in FIELDS_V3}
    unused = set(ALL_POLICIES) - used
    assert not unused, f"policies defined but unused: {sorted(unused)}"


def test_every_field_declares_a_rationale() -> None:
    """The rationale is the deliverable, not decoration.

    A field whose merge policy has no stated reason is a field whose conflict
    behaviour was defaulted rather than decided — which is the failure mode this
    whole design exists to prevent.
    """
    for f in FIELDS_V3:
        assert len(f.rationale) > 40, f"{f.name} has no real rationale"
        assert f.policy in ALL_POLICIES


def test_every_policy_declares_its_accepted_kinds() -> None:
    assert set(POLICY_KINDS) == set(ALL_POLICIES)


# --- lww ------------------------------------------------------------------------


def test_lww_takes_the_latest_causal_write(make_device, sync_pair) -> None:
    a = make_device("a")
    b = make_device("b")
    a.edit(REC, "inspector", "okafor")
    sync_pair(a)
    sync_pair(b)
    b.edit(REC, "inspector", "reyes")  # b saw okafor and changed it
    sync_pair(b)
    sync_pair(a)
    assert a.project(REC)["values"]["inspector"] == "reyes"


def test_lww_correction_beats_a_fast_clock(make_device, sync_pair) -> None:
    """The point of HLC. A correction wins even against a device 10 minutes ahead.

    Under wall-clock ordering `fast`'s value would win: it carries a larger physical
    timestamp despite having been written *first* and then deliberately overwritten.
    """
    fast = make_device("fast", skew_ms=10 * 60_000)
    slow = make_device("slow", skew_ms=0)
    fast.edit(REC, "inspector", "wrong-name")
    sync_pair(fast)
    sync_pair(slow)
    slow.edit(REC, "inspector", "corrected-name")  # sees it, corrects it
    sync_pair(slow)
    sync_pair(fast)
    assert fast.project(REC)["values"]["inspector"] == "corrected-name"


# --- max_wins -------------------------------------------------------------------


def test_max_wins_takes_the_worse_grade_when_concurrent(make_device, sync_pair) -> None:
    a = make_device("a")
    b = make_device("b")
    a.edit(REC, "severity", 2)
    b.edit(REC, "severity", 5)  # neither saw the other
    sync_pair(a)
    sync_pair(b)
    sync_pair(a)
    assert a.project(REC)["values"]["severity"] == 5


def test_max_wins_honours_a_sequential_downgrade(make_device, sync_pair) -> None:
    """The non-obvious half: max_wins must NOT be a ratchet.

    A plain "max over every op ever" would make severity impossible to correct
    downward — the fold keeps rediscovering the 5 — so an inspector who mistyped a
    grade could never fix it. That is a worse failure than the one the ratchet
    protects against, and it is why the max is taken over the concurrent frontier.
    """
    a = make_device("a")
    b = make_device("b")
    a.edit(REC, "severity", 5)
    sync_pair(a)
    sync_pair(b)
    b.edit(REC, "severity", 3)  # b saw the 5 and deliberately lowered it
    sync_pair(b)
    sync_pair(a)
    assert a.project(REC)["values"]["severity"] == 3


# --- append ---------------------------------------------------------------------


def test_append_keeps_every_note_including_identical_text(make_device, sync_pair) -> None:
    """Two inspectors writing the same words are two observations."""
    a = make_device("a")
    b = make_device("b")
    a.edit(REC, "notes", "spalling on pier 2")
    b.edit(REC, "notes", "spalling on pier 2")
    sync_pair(a)
    sync_pair(b)
    sync_pair(a)
    notes = a.project(REC)["values"]["notes"]
    assert len(notes) == 2
    assert {n["device_id"] for n in notes} == {"a", "b"}


def test_append_collapses_a_retransmitted_note(store, make_device) -> None:
    """The same op sent twice is one entry — content addressing, not text matching."""
    a = make_device("a")
    op = a.edit(REC, "notes", "handrail loose")
    store.ingest([op])
    store.ingest([op])  # a retry after a lost response
    store.ingest([op])
    assert len(store.project(REC)["values"]["notes"]) == 1
    assert store.stats()["ops_total"] == 1


# --- or_set ---------------------------------------------------------------------


def test_or_set_concurrent_readd_survives_a_removal(make_device, sync_pair) -> None:
    """The case a value-keyed 'removed set' gets wrong, losing a reported defect.

    A removes the tag; B, who never saw A's removal, adds it again. With a removed-set
    of *values* the removal cancels B's addition too — B's observation vanishes
    because of a decision B never saw. Observed-remove keeps it.
    """
    a = make_device("a")
    b = make_device("b")
    a.edit(REC, "defect_tags", "corrosion")
    sync_pair(a)
    sync_pair(b)
    a.remove_tag(REC, "defect_tags", "corrosion")  # a retracts its own
    b.edit(REC, "defect_tags", "corrosion")  # b, unaware, adds it independently
    sync_pair(a)
    sync_pair(b)
    sync_pair(a)
    assert "corrosion" in a.project(REC)["values"]["defect_tags"]


def test_or_set_sequential_removal_actually_removes(make_device, sync_pair) -> None:
    """Observed-remove must still remove, or the policy is just a grow-only set."""
    a = make_device("a")
    b = make_device("b")
    a.edit(REC, "defect_tags", "scour")
    sync_pair(a)
    sync_pair(b)
    b.remove_tag(REC, "defect_tags", "scour")  # b saw the add and removes it
    sync_pair(b)
    sync_pair(a)
    assert "scour" not in a.project(REC)["values"]["defect_tags"]


def test_removing_an_absent_tag_is_refused(make_device) -> None:
    a = make_device("a")
    with pytest.raises(ValueError, match="not currently present"):
        a.remove_tag(REC, "defect_tags", "never-added")


# --- g_set ----------------------------------------------------------------------


def test_photos_can_never_be_removed_by_a_merge(make_device, sync_pair) -> None:
    """No op exists that can orphan an uploaded attachment."""
    a = make_device("a")
    b = make_device("b")
    a.edit(REC, "photo_ids", "IMG_1")
    b.edit(REC, "photo_ids", "IMG_2")
    sync_pair(a)
    sync_pair(b)
    sync_pair(a)
    assert set(a.project(REC)["values"]["photo_ids"]) == {"IMG_1", "IMG_2"}
    assert spec("photo_ids").policy == Policy.G_SET
    assert "remove" not in POLICY_KINDS[Policy.G_SET]


# --- best_accuracy --------------------------------------------------------------


def test_best_gps_fix_wins_over_the_latest(make_device, sync_pair) -> None:
    a = make_device("a")
    b = make_device("b")
    a.edit(REC, "gps", {"lat": 1.0, "lon": 2.0, "accuracy_m": 4.0})
    b.edit(REC, "gps", {"lat": 9.0, "lon": 9.0, "accuracy_m": 60.0})
    sync_pair(a)
    sync_pair(b)
    sync_pair(a)
    assert a.project(REC)["values"]["gps"]["accuracy_m"] == 4.0


def test_unknown_gps_accuracy_is_treated_as_worst_case(make_device, sync_pair) -> None:
    """`None` must sort as +inf, not 0. A `None or 0` idiom inverts this."""
    a = make_device("a")
    b = make_device("b")
    a.edit(REC, "gps", {"lat": 1.0, "lon": 2.0, "accuracy_m": None})
    b.edit(REC, "gps", {"lat": 3.0, "lon": 4.0, "accuracy_m": 30.0})
    sync_pair(a)
    sync_pair(b)
    sync_pair(a)
    assert a.project(REC)["values"]["gps"]["accuracy_m"] == 30.0


def test_gps_ties_on_accuracy_break_deterministically(make_device, sync_pair) -> None:
    a = make_device("a")
    b = make_device("b")
    a.edit(REC, "gps", {"lat": 1.0, "lon": 1.0, "accuracy_m": 5.0})
    b.edit(REC, "gps", {"lat": 2.0, "lon": 2.0, "accuracy_m": 5.0})
    sync_pair(a)
    sync_pair(b)
    sync_pair(a)
    sync_pair(b)
    assert a.project(REC)["values"]["gps"] == b.project(REC)["values"]["gps"]


# --- manual_review --------------------------------------------------------------


def test_concurrent_verdicts_are_held_not_resolved(make_device, sync_pair, store) -> None:
    a = make_device("a")
    b = make_device("b")
    a.edit(REC, "status", "fail")
    b.edit(REC, "status", "pass")
    sync_pair(a)
    sync_pair(b)
    p = store.project(REC)
    conflict = next(c for c in p["conflicts"] if c.field == "status")
    assert {c["value"] for c in conflict.candidates} == {"pass", "fail"}


def test_agreeing_concurrent_verdicts_are_not_a_conflict(make_device, sync_pair, store) -> None:
    """Two inspectors independently reaching the same verdict is not a disagreement."""
    a = make_device("a")
    b = make_device("b")
    a.edit(REC, "status", "fail")
    b.edit(REC, "status", "fail")
    sync_pair(a)
    sync_pair(b)
    p = store.project(REC)
    assert not [c for c in p["conflicts"] if c.field == "status"]
    assert p["values"]["status"] == "fail"


def test_a_sequential_verdict_change_is_not_a_conflict(make_device, sync_pair, store) -> None:
    a = make_device("a")
    b = make_device("b")
    a.edit(REC, "status", "pass")
    sync_pair(a)
    sync_pair(b)
    b.edit(REC, "status", "fail")  # b saw pass and overruled it
    sync_pair(b)
    p = store.project(REC)
    assert not p["conflicts"]
    assert p["values"]["status"] == "fail"


def test_merge_field_refuses_an_empty_op_list() -> None:
    with pytest.raises(ValueError, match="no ops"):
        merge_field(REC, "status", [])


def test_a_resolution_reopens_when_a_new_candidate_arrives(store, make_device) -> None:
    """A reviewer's decision binds only over what they were shown.

    A resolution is written as an **op** that supersedes every candidate, so it settles
    the conflict by the ordinary frontier rule. The consequence that matters is what
    happens next: when a third inspector's concurrent verdict arrives, the frontier has
    two members again — the reviewer's decision and the new verdict — and the conflict
    reopens with exactly that pair.

    That is the correct pair. The reviewer never saw `needs_followup`, so their choice
    cannot stand over it; and the two verdicts they *did* adjudicate are settled and
    stay settled. A design that held the resolution in a side table would instead have
    the reviewer's pick keep applying, and the third inspector's finding would vanish
    with nobody told.
    """
    a = make_device("a")
    b = make_device("b")
    c = make_device("c")
    a.edit(REC, "status", "pass")
    b.edit(REC, "status", "fail")
    store.ingest(a.outbox())
    store.ingest(b.outbox())

    conflict = next(x for x in store.project(REC)["conflicts"] if x.field == "status")
    chosen = next(x for x in conflict.candidates if x["value"] == "fail")
    reviewer = Clock("supervisor", lambda: 1_722_000_100_000)
    decision = store.resolve(REC, "status", chosen["op_id"], "supervisor", reviewer)
    assert store.project(REC)["values"]["status"] == "fail"
    assert not store.project(REC)["conflicts"], "the resolution did not settle it"
    # The decision is an op in the log, attributed to the person who made it.
    assert decision.device_id == "review:supervisor"
    assert set(decision.deps) == {x["op_id"] for x in conflict.candidates}
    # And it sorts after both verdicts, or it would not supersede them.
    assert all(decision.hlc > x["hlc"] for x in conflict.candidates)

    # A third inspector, who saw neither of the first two, files needs_followup.
    c.edit(REC, "status", "needs_followup")
    store.ingest(c.outbox())
    reopened = [x for x in store.project(REC)["conflicts"] if x.field == "status"]
    assert reopened, "a new concurrent verdict was swallowed by a prior resolution"
    assert {x["value"] for x in reopened[0].candidates} == {"fail", "needs_followup"}, (
        "the reopened conflict should be the reviewer's decision vs the new verdict — "
        "the two verdicts already adjudicated stay settled"
    )


def test_a_resolution_reaches_the_devices(store, make_device, sync_pair) -> None:
    """A resolution must sync to the tablets, or the field never sees the decision.

    This is why a resolution is an op rather than server-side state. Held in a side
    table it is invisible to every device: the supervisor resolves the conflict, the
    server looks settled, and each tablet keeps showing "needs a human" forever with no
    way to clear it. Found by driving the actual PWA, not the API.
    """
    a = make_device("a")
    b = make_device("b")
    a.edit(REC, "status", "pass")
    b.edit(REC, "status", "fail")
    sync_pair(a)
    sync_pair(b)
    sync_pair(a)
    assert a.project(REC)["conflicts"], "the device should see the conflict first"

    conflict = next(x for x in store.project(REC)["conflicts"] if x.field == "status")
    chosen = next(x for x in conflict.candidates if x["value"] == "fail")
    store.resolve(
        REC, "status", chosen["op_id"], "supervisor", Clock("supervisor", lambda: 1_722_000_100_000)
    )

    sync_pair(a)
    sync_pair(b)
    assert not a.project(REC)["conflicts"], "the device never learned about the resolution"
    assert a.project(REC)["values"]["status"] == "fail"
    assert b.project(REC)["values"]["status"] == "fail"


def test_deps_are_not_cited_on_accumulating_fields(make_device) -> None:
    """An append field must not accumulate dependency ids.

    Nothing on an accumulating field is ever superseded, so deps carry no information
    there — but they would carry weight: the 200th note in a long inspection would name
    the 199 before it, the payload would grow quadratically, and it would do so on
    exactly the connection least able to carry it.
    """
    a = make_device("a")
    ops = [a.edit(REC, "notes", f"note {i}") for i in range(12)]
    assert all(o.deps == () for o in ops), "an accumulating field cited deps"
    tags = [a.edit(REC, "defect_tags", t) for t in ("spalling", "corrosion", "scour")]
    assert all(o.deps == () for o in tags)
    photos = [a.edit(REC, "photo_ids", f"IMG_{i}") for i in range(3)]
    assert all(o.deps == () for o in photos)
    # But a supersede-style field must cite them, or causality is lost.
    a.edit(REC, "severity", 2)
    second = a.edit(REC, "severity", 4)
    assert second.deps, "a supersede-style field did not cite what it superseded"


def test_the_resolver_receives_its_own_resolution(store, make_device, sync_pair) -> None:
    """The reviewer's own device must see the resolution it triggered.

    `since()` excludes the caller's own ops, because a device already holds what it
    authored. That is sound for edits and wrong for a resolution, which the *server*
    creates on the reviewer's behalf — so attributing it to the reviewer's bare device id
    makes the pull filter hide it from exactly the one device that needs it. Every other
    tablet clears the conflict and the reviewer's shows it forever.

    Namespacing the author as `review:<resolver>` fixes it. This test pins the bug, not
    the mechanism: what matters is that the resolving device converges too.
    """
    a = make_device("a")
    b = make_device("b")
    a.edit(REC, "status", "pass")
    b.edit(REC, "status", "fail")
    sync_pair(a)
    sync_pair(b)
    sync_pair(a)

    conflict = next(x for x in store.project(REC)["conflicts"] if x.field == "status")
    chosen = next(x for x in conflict.candidates if x["value"] == "fail")
    # The reviewer is sitting at device "a" — the same device id that authored an op.
    store.resolve(REC, "status", chosen["op_id"], "a", Clock("a", lambda: 1_722_000_100_000))

    sync_pair(a)
    assert not a.project(REC)["conflicts"], (
        "the resolving device did not receive its own resolution — the pull filter hid it"
    )
    assert a.project(REC)["values"]["status"] == "fail"


def test_a_resolution_outranks_a_candidate_from_a_fast_clock(store, make_device) -> None:
    """A resolution must sort after every candidate, even one from a skewed device.

    The server's own clock has no idea what the tablets stamped. A tablet whose clock runs
    an hour fast produces a verdict with a timestamp far in the future, so a resolution
    stamped from the server's honest clock would sort *before* it — and `manual_review`
    would keep showing that verdict as an unsettled candidate. The supervisor's decision
    would appear to do nothing.

    Fixed by folding every candidate into the resolver's clock before stamping. This test
    pins the ordering directly rather than inferring it from the conflict clearing, so a
    regression names the cause.
    """
    fast = make_device("fast", skew_ms=60 * 60_000)  # an hour ahead
    ok = make_device("ok", skew_ms=0)
    ok.edit(REC, "status", "pass")
    fast.edit(REC, "status", "fail")
    store.ingest(ok.outbox())
    store.ingest(fast.outbox())

    conflict = next(x for x in store.project(REC)["conflicts"] if x.field == "status")
    chosen = next(x for x in conflict.candidates if x["value"] == "pass")
    # The reviewer's clock is honest, and behind the fast tablet's stamps.
    reviewer = Clock("supervisor", lambda: 1_722_000_000_000)
    decision = store.resolve(REC, "status", chosen["op_id"], "supervisor", reviewer)

    for cand in conflict.candidates:
        assert decision.hlc > cand["hlc"], (
            f"the resolution sorts before a candidate from {cand['device_id']} — a device "
            "with a fast clock would keep its verdict showing as unsettled"
        )
    assert store.project(REC)["values"]["status"] == "pass"
    assert not store.project(REC)["conflicts"]
