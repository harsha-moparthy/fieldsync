from __future__ import annotations

from pathlib import Path

import pytest

from fieldsync.client import Device
from fieldsync.store import Store


@pytest.fixture
def clock_box() -> list[int]:
    """A shared, injectable wall-clock. Advanced explicitly by tests.

    Deliberately not the system clock: a test that depends on real time is a test
    whose failures depend on how fast the machine is, and clock skew is the thing
    under test here — it has to be an input, not an accident.
    """
    return [1_722_000_000_000]


@pytest.fixture
def store(tmp_path: Path) -> Store:
    s = Store(tmp_path / "server.db")
    yield s
    s.close()


@pytest.fixture
def make_device(tmp_path: Path, clock_box: list[int]):
    created: list[Device] = []

    def _make(device_id: str, *, skew_ms: int = 0, app_version: int | None = None) -> Device:
        def now() -> int:
            clock_box[0] += 1000
            return clock_box[0] + skew_ms

        kw = {} if app_version is None else {"app_version": app_version}
        d = Device(device_id, tmp_path / f"{device_id}.db", physical_now=now, **kw)
        created.append(d)
        return d

    yield _make
    for d in created:
        d.close()


@pytest.fixture
def sync_pair(store: Store):
    """Move a device's outbox to the server and pull back, the way transport does.

    Mirrors ``transport.SyncClient.sync`` exactly — ack by id, fold before advancing
    the cursor — so a test using this is testing the same ordering the HTTP path uses.
    ``tests/test_api.py::test_http_and_direct_sync_agree`` pins that equivalence.
    """

    def _sync(dev: Device) -> dict[str, int]:
        outbox = dev.outbox()
        res = store.ingest(outbox)
        cleared = dev.ack(res.accepted + res.duplicates + [oid for oid, _ in res.deferred])
        page = store.since(dev.cursor, device_id=dev.device_id)
        received = dev.receive(page["ops"])
        dev.cursor = page["cursor"]
        return {
            "pushed": len(outbox),
            "accepted": len(res.accepted),
            "deferred": len(res.deferred),
            "cleared": cleared,
            "received": received,
        }

    return _sync
