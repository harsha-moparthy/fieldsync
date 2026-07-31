"""Hybrid logical clock invariants. The ordering everything else depends on."""

from __future__ import annotations

from fieldsync.hlc import HLC, Clock


def test_encoded_order_matches_tuple_order() -> None:
    """The string form must sort like the tuple form.

    Anything that persists or transmits an HLC uses ``encode()``, and the server's
    ``MAX(hlc)`` and ``ORDER BY hlc`` are string comparisons. If the two orders
    disagreed, the server's idea of "latest" would differ from the merge comparator's
    — the same log would fold two different ways depending on which was consulted.
    """
    stamps = [
        HLC(1, 0, "a"),
        HLC(1, 1, "a"),
        HLC(1, 1, "b"),
        HLC(2, 0, "a"),
        HLC(999_999_999_999, 999_999, "z"),
        HLC(1_722_000_000_000, 5, "dev-10"),
    ]
    assert sorted(s.encode() for s in stamps) == [s.encode() for s in sorted(stamps)]


def test_encode_decode_round_trips() -> None:
    for s in (HLC(0, 0, "a"), HLC(1_722_000_000_000, 42, "tablet-okafor")):
        assert HLC.decode(s.encode()) == s


def test_decode_handles_a_device_id_containing_dots() -> None:
    """`split('.', 2)` not `split('.')`: device ids are not guaranteed dot-free."""
    s = HLC(5, 6, "tablet.okafor.v2")
    assert HLC.decode(s.encode()) == s


def test_tick_advances_even_when_physical_time_does_not() -> None:
    """A coarse clock must not produce colliding timestamps."""
    c = Clock("a", lambda: 1000)
    stamps = [c.tick() for _ in range(5)]
    assert [s.logical for s in stamps] == [0, 1, 2, 3, 4]
    assert len(set(stamps)) == 5


def test_tick_never_goes_backwards_when_the_clock_does() -> None:
    """An NTP step backwards must not make a device appear to move back in time."""
    t = [5000]
    c = Clock("a", lambda: t[0])
    first = c.tick()
    t[0] = 1000  # the clock jumps 4 seconds into the past
    second = c.tick()
    assert second > first
    assert second.physical_ms == first.physical_ms


def test_observe_makes_the_next_stamp_beat_the_observed_one() -> None:
    """The core causality guarantee, regardless of skew.

    A device with a slow clock that *sees* a remote stamp must still issue later
    stamps than it — otherwise its corrections would lose to the values it corrected.
    """
    slow = Clock("slow", lambda: 1_000)
    remote = HLC(9_000_000, 3, "fast")
    slow.observe(remote)
    assert slow.tick() > remote


def test_observe_is_monotonic_across_many_remotes() -> None:
    c = Clock("a", lambda: 1_000)
    last = c.tick()
    for i in range(20):
        remote = HLC(2_000 + (i % 3) * 500, i, f"d{i % 4}")
        c.observe(remote)
        nxt = c.tick()
        assert nxt > last
        assert nxt > remote
        last = nxt


def test_observe_at_equal_physical_times_bumps_past_both() -> None:
    c = Clock("a", lambda: 5_000)
    local = c.tick()
    remote = HLC(5_000, 7, "b")
    merged = c.observe(remote)
    assert merged.physical_ms == 5_000
    assert merged.logical > max(local.logical, remote.logical)


def test_device_id_makes_the_order_total() -> None:
    """Two devices producing identical (physical, logical) must still compare.

    Without a deterministic final tiebreak, a merge could depend on dict or set
    iteration order and give different answers on different machines.
    """
    a = HLC(100, 2, "dev-a")
    b = HLC(100, 2, "dev-b")
    assert a < b
    assert sorted([b, a]) == [a, b]
