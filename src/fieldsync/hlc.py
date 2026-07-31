"""Hybrid logical clocks — the ordering key for every field write.

Why not wall-clock timestamps? Because field devices have bad clocks. A tablet
whose clock is ten minutes fast wins every last-writer-wins comparison it enters,
including against edits made *after* it, by someone who was looking at its value
and deliberately changing it. That is not a tie broken unluckily; it is a
correction silently reverted. The `wallclock` control arm in `arms.py` exists to
measure exactly how often that happens.

An HLC pairs a physical component (so ordering still tracks real time well enough
for humans to read) with a logical counter that is bumped on every send and on
every receive of a higher timestamp. The property that matters:

    if op A observed op B, then hlc(A) > hlc(B) — always, regardless of skew.

Concurrent ops (neither observed the other) still tiebreak on the physical
component, so a fast clock still wins those. HLC does not fix that and this
project does not pretend it does — it is why fields whose concurrent-loser value
must not be discarded are declared ``manual_review`` rather than ``lww``. See
``policies.py``.
"""

from __future__ import annotations

from typing import NamedTuple


class HLC(NamedTuple):
    """A hybrid logical timestamp. Ordered by (physical_ms, logical, device_id).

    ``device_id`` is part of the key only to make the order total, so that two
    devices that produce the same (physical, logical) pair still compare
    deterministically on every machine that evaluates the comparison. Without it
    a merge could depend on dict iteration order.
    """

    physical_ms: int
    logical: int
    device_id: str

    def encode(self) -> str:
        # Fixed-width physical and logical parts so the string form sorts
        # identically to the tuple form. Anything that persists or transmits an
        # HLC uses this, and `tests/test_hlc.py` asserts the two orders agree —
        # a sort that disagrees with the merge comparator would make the server's
        # replay order differ from the devices'.
        return f"{self.physical_ms:015d}.{self.logical:06d}.{self.device_id}"

    @classmethod
    def decode(cls, s: str) -> HLC:
        phys, logical, device = s.split(".", 2)
        return cls(int(phys), int(logical), device)

    @classmethod
    def zero(cls, device_id: str) -> HLC:
        return cls(0, 0, device_id)


class Clock:
    """A device's HLC. One per device; not thread-safe by design.

    ``physical_now`` is injected rather than read from the system so that skew is
    an explicit, reproducible input to every simulation. A device with a broken
    clock is modelled by handing it a broken ``physical_now``.
    """

    def __init__(self, device_id: str, physical_now: object = None) -> None:
        self.device_id = device_id
        self._now = physical_now  # callable[[], int] returning ms
        self.last = HLC.zero(device_id)

    def _phys(self) -> int:
        if self._now is None:  # pragma: no cover - real-time path
            import time

            return int(time.time() * 1000)
        return int(self._now())  # type: ignore[operator]

    def tick(self) -> HLC:
        """Timestamp a locally-created event."""
        pt = self._phys()
        if pt > self.last.physical_ms:
            self.last = HLC(pt, 0, self.device_id)
        else:
            # Physical time did not advance (coarse clock, or it went backwards).
            # The logical counter carries the ordering instead, so two events in
            # the same millisecond — or after an NTP step backwards — never
            # collide and never appear to move back in time.
            self.last = HLC(self.last.physical_ms, self.last.logical + 1, self.device_id)
        return self.last

    def observe(self, remote: HLC) -> HLC:
        """Fold a received timestamp in, then return this device's new local time.

        This is the half that buys causality: after observing ``remote``, every
        timestamp this device issues is strictly greater than ``remote``, so an
        edit made in response to what ``remote`` wrote can never lose to it.
        """
        pt = self._phys()
        p_new = max(self.last.physical_ms, remote.physical_ms, pt)
        if p_new == self.last.physical_ms == remote.physical_ms:
            logical = max(self.last.logical, remote.logical) + 1
        elif p_new == self.last.physical_ms:
            logical = self.last.logical + 1
        elif p_new == remote.physical_ms:
            logical = remote.logical + 1
        else:
            logical = 0
        self.last = HLC(p_new, logical, self.device_id)
        return self.last
