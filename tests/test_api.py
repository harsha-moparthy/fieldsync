"""The HTTP surface, and the sync loop's retry semantics over a link that fails.

The most important test here is ``test_http_and_direct_sync_agree``. Everything else in
the suite — the properties, the arm study — syncs in-process for speed, and that is only
legitimate if the in-process path is the same path. This test runs one schedule both
ways and asserts identical state, which is what licenses the rest.
"""

from __future__ import annotations

import contextlib
import tempfile
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from fieldsync.client import Device
from fieldsync.ops import Op
from fieldsync.schema import CURRENT_VERSION
from fieldsync.server import create_app
from fieldsync.simulate import generate, run
from fieldsync.store import Store
from fieldsync.transport import FaultPlan, LinkDown, SyncClient

REC = "R1"


@pytest.fixture
def api(tmp_path):
    app = create_app(tmp_path / "server.db", tmp_path / "media")
    with TestClient(app) as c:
        yield c


@pytest.fixture
def device(tmp_path, clock_box):
    def now() -> int:
        clock_box[0] += 1000
        return clock_box[0]

    d = Device("tablet-01", tmp_path / "dev.db", physical_now=now)
    yield d
    d.close()


def _sc(api, device, fault=None) -> SyncClient:
    return SyncClient(device, "http://testserver", transport=api._transport, fault=fault)


def test_health_and_schema(api) -> None:
    assert api.get("/health").json() == {"ok": True, "schema_version": CURRENT_VERSION}
    body = api.get("/schema").json()
    assert body["version"] == CURRENT_VERSION
    assert len(body["fields"]) == 9
    # The rationale is served, so a client can show *why* a field merges as it does.
    assert all(f["rationale"] for f in body["fields"])


def test_a_full_round_trip(api, device) -> None:
    device.edit(REC, "asset_id", "BR-1")
    device.edit(REC, "notes", "first note")
    with _sc(api, device) as c:
        out = c.sync()
    assert out["pushed"] == 2
    assert out["accepted"] == 2
    assert device.pending() == 0
    r = api.get(f"/record/{REC}").json()
    assert r["values"]["asset_id"] == "BR-1"


def test_two_devices_converge_over_http(api, tmp_path, clock_box) -> None:
    def now(skew: int):
        def f() -> int:
            clock_box[0] += 1000
            return clock_box[0] + skew

        return f

    a = Device("a", tmp_path / "a.db", physical_now=now(0))
    b = Device("b", tmp_path / "b.db", physical_now=now(5 * 60_000))
    try:
        a.edit(REC, "notes", "from a")
        b.edit(REC, "notes", "from b")
        for _ in range(2):
            for d in (a, b):
                with _sc(api, d) as c:
                    c.sync()
        assert a.project(REC)["values"] == b.project(REC)["values"]
        assert len(a.project(REC)["values"]["notes"]) == 2
    finally:
        a.close()
        b.close()


def test_a_failed_post_leaves_the_outbox_intact(api, device) -> None:
    """The retry contract: a dropped link costs a round trip, never an edit."""
    device.edit(REC, "notes", "will not send")
    plan = FaultPlan(fail_on_request=frozenset({1}))
    with _sc(api, device, plan) as c:
        with pytest.raises(LinkDown):
            c.sync()
    assert device.pending() == 1
    # And the retry works, producing exactly one op on the server.
    with _sc(api, device) as c:
        c.sync()
    assert device.pending() == 0
    assert api.get("/stats").json()["ops_total"] == 1


def test_a_lost_response_does_not_duplicate(api, device) -> None:
    """The ops landed; the ack never arrived. The retry must collapse, not duplicate.

    An append-policy field makes this visible: a duplicated note appears twice in the
    inspection report, which is a data-integrity bug a count-based check would miss.
    """
    device.edit(REC, "notes", "exactly once")
    payload = {
        "device_id": device.device_id,
        "cursor": 0,
        "ops": [o.to_json() for o in device.outbox()],
    }
    api.post("/sync", json=payload)  # landed, but pretend the response was lost
    assert device.pending() == 1
    with _sc(api, device) as c:
        out = c.sync()
    assert out["duplicates"] == 1
    assert out["accepted"] == 0
    assert device.pending() == 0
    assert len(api.get(f"/record/{REC}").json()["values"]["notes"]) == 1


def test_a_future_schema_op_is_a_200_and_deferred(api, device) -> None:
    """The door never refuses data. A 400 here is unrecoverable for the device."""
    future = Op(
        record_id=REC,
        field="severity",
        kind="set",
        value=4,
        hlc="000001722000000009.000000.tablet-01",
        device_id="tablet-01",
        schema_version=CURRENT_VERSION + 1,
    )
    r = api.post("/sync", json={"device_id": "tablet-01", "cursor": 0, "ops": [future.to_json()]})
    assert r.status_code == 200
    body = r.json()
    assert body["accepted"] == []
    assert len(body["deferred"]) == 1
    assert api.get("/stats").json()["ops_deferred"] == 1


def test_a_malformed_envelope_is_reported_not_stored(api) -> None:
    """The one thing reported rather than stored: an op with no computable identity.

    A payload whose id does not match its content cannot be deduplicated, so there is
    nothing to be idempotent about. Distinct from an op the server merely cannot
    *interpret*, which is stored and deferred.
    """
    r = api.post(
        "/sync",
        json={
            "device_id": "x",
            "cursor": 0,
            "ops": [
                {
                    "id": "deadbeef",
                    "record_id": REC,
                    "field": "notes",
                    "kind": "append",
                    "value": "tampered",
                    "hlc": "000001722000000001.000000.x",
                    "device_id": "x",
                    "schema_version": CURRENT_VERSION,
                }
            ],
        },
    )
    assert r.status_code == 200
    assert len(r.json()["malformed"]) == 1
    assert api.get("/stats").json()["ops_total"] == 0


def test_missing_fields_in_an_op_are_reported_not_a_500(api) -> None:
    r = api.post("/sync", json={"device_id": "x", "cursor": 0, "ops": [{"field": "notes"}]})
    assert r.status_code == 200
    assert len(r.json()["malformed"]) == 1


def test_conflicts_are_served_and_resolvable(api, tmp_path, clock_box) -> None:
    def now(skew: int):
        def f() -> int:
            clock_box[0] += 1000
            return clock_box[0] + skew

        return f

    a = Device("a", tmp_path / "a.db", physical_now=now(0))
    b = Device("b", tmp_path / "b.db", physical_now=now(0))
    try:
        a.edit(REC, "status", "pass")
        b.edit(REC, "status", "fail")
        for d in (a, b):
            with _sc(api, d) as c:
                c.sync()

        cs = api.get("/conflicts").json()["conflicts"]
        assert len(cs) == 1
        chosen = next(x for x in cs[0]["candidates"] if x["value"] == "fail")
        r = api.post(
            "/resolve",
            json={
                "record_id": REC,
                "field": "status",
                "op_id": chosen["op_id"],
                "resolver": "supervisor",
            },
        )
        assert r.status_code == 200
        after = api.get(f"/record/{REC}").json()
        assert after["values"]["status"] == "fail"
        assert after["conflicts"] == []
    finally:
        a.close()
        b.close()


def test_resolving_a_non_manual_review_field_is_refused(api, device) -> None:
    op = device.edit(REC, "severity", 3)
    with _sc(api, device) as c:
        c.sync()
    r = api.post(
        "/resolve",
        json={"record_id": REC, "field": "severity", "op_id": op.id, "resolver": "x"},
    )
    assert r.status_code == 400
    assert "not a manual-review field" in r.json()["detail"]


def test_resolving_with_an_op_that_is_not_a_candidate_is_refused(api, tmp_path, clock_box) -> None:
    a = Device("a", tmp_path / "a.db", physical_now=lambda: clock_box[0])
    b = Device("b", tmp_path / "b.db", physical_now=lambda: clock_box[0] + 1)
    try:
        a.edit(REC, "status", "pass")
        b.edit(REC, "status", "fail")
        for d in (a, b):
            with _sc(api, d) as c:
                c.sync()
        r = api.post(
            "/resolve",
            json={"record_id": REC, "field": "status", "op_id": "0" * 32, "resolver": "x"},
        )
        assert r.status_code == 400
        assert "not among the open candidates" in r.json()["detail"]
    finally:
        a.close()
        b.close()


def test_an_upload_survives_an_interruption_over_http(api, device) -> None:
    data = bytes(range(256)) * 400
    plan = FaultPlan(fail_after_chunks=2)
    with _sc(api, device, plan) as c:
        with pytest.raises(LinkDown):
            c.upload_photo("u1", REC, "IMG_1", data, chunk_size=16_384)
    mid = api.get("/upload/u1").json()
    assert not mid["complete"]
    assert mid["missing"]
    with _sc(api, device) as c:
        out = c.upload_photo("u1", REC, "IMG_1", data, chunk_size=16_384)
    assert out["complete"]
    assert out["missing"] == []


def test_upload_status_404s_for_an_unknown_id(api) -> None:
    assert api.get("/upload/nope").status_code == 404


def test_finalising_an_incomplete_upload_is_a_409(api) -> None:
    data = b"x" * 5000
    import hashlib

    api.post(
        "/upload",
        json={
            "upload_id": "u9",
            "record_id": REC,
            "photo_id": "IMG_9",
            "total_size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "chunk_size": 1024,
            "device_id": "x",
        },
    )
    r = api.post("/upload/u9/finalise")
    assert r.status_code == 409
    assert "missing" in r.json()["detail"]


def test_a_bad_chunk_index_is_a_400(api) -> None:
    import hashlib

    data = b"y" * 100
    api.post(
        "/upload",
        json={
            "upload_id": "u8",
            "record_id": REC,
            "photo_id": "IMG_8",
            "total_size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "chunk_size": 1024,
            "device_id": "x",
        },
    )
    assert api.put("/upload/u8/5", content=b"y").status_code == 400


def test_pull_paginates_over_http(api, device) -> None:
    for i in range(12):
        device.edit(REC, "notes", f"note {i}")
    with _sc(api, device) as c:
        c.sync()
    page = api.get("/pull", params={"cursor": 0, "limit": 5}).json()
    assert len(page["ops"]) == 5
    assert page["more"] is True
    seen = len(page["ops"])
    guard = 0
    while page["more"] and guard < 20:
        guard += 1
        page = api.get("/pull", params={"cursor": page["cursor"], "limit": 5}).json()
        seen += len(page["ops"])
    assert seen == 12


def test_sync_until_drained_reports_progress(api, device) -> None:
    for i in range(30):
        device.edit(REC, "notes", f"n{i}")
    with _sc(api, device) as c:
        out = c.sync_until_drained(batch=7)
    assert out["drained"] is True
    assert out["pushed"] == 30
    assert device.pending() == 0


def test_the_pwa_is_served(api) -> None:
    """The service worker must be at the root, or its scope cannot cover the app."""
    assert api.get("/").status_code == 200
    sw = api.get("/sw.js")
    assert sw.status_code == 200
    assert "javascript" in sw.headers["content-type"]
    assert api.get("/app.js").status_code == 200
    assert api.get("/manifest.webmanifest").status_code == 200


def test_http_and_direct_sync_agree(tmp_path) -> None:
    """The in-process sync path must produce identical state to the HTTP one.

    Every property test and the whole arm study sync in-process for speed. That is
    only sound if the two paths are the same path — otherwise the suite is validating a
    shortcut and the deployed server is untested. So one schedule is replayed both
    ways and the resulting state must match exactly.
    """
    sched = generate(4242, n_devices=3, n_steps=40)

    with tempfile.TemporaryDirectory() as td:
        direct = run(sched, Path(td) / "direct")

    http_dir = tmp_path / "http"
    http_dir.mkdir()
    app = create_app(http_dir / "server.db", http_dir / "media")
    shared = [1_700_000_000_000]

    class _FakeClock:
        def __init__(self, skew: int) -> None:
            self.skew = skew

        def __call__(self) -> int:
            return shared[0] + self.skew

    with TestClient(app) as api:
        devs = {
            d: Device(d, http_dir / f"{d}.db", physical_now=_FakeClock(sched.skew_ms[d]))
            for d in sched.device_ids
        }
        try:
            for step in sched.steps:
                shared[0] += 1000
                dev = devs[step.device]
                if step.kind == "edit":
                    dev.edit(sched.record_id, step.field, step.value)
                elif step.kind == "remove_tag":
                    # A tag not present on this device is a no-op, exactly as the UI
                    # would be: you cannot un-tick a box that is not ticked.
                    with contextlib.suppress(ValueError):
                        dev.remove_tag(sched.record_id, step.field, step.value)
                elif step.kind == "sync":
                    with SyncClient(dev, "http://testserver", transport=api._transport) as c:
                        c.sync()
            for _ in range(2):
                for d in sched.device_ids:
                    with SyncClient(
                        devs[d], "http://testserver", transport=api._transport
                    ) as c:
                        c.sync()
            with Store(http_dir / "server.db") as s:
                http_state = s.project(sched.record_id)
        finally:
            for d in devs.values():
                d.close()

    assert http_state["values"] == direct.server_state["values"], (
        "the HTTP sync path and the in-process one produced different state, so the "
        "property suite is not testing the deployed server"
    )
    key = lambda c: (c.field, tuple(sorted(str(x["value"]) for x in c.candidates)))  # noqa: E731
    assert sorted(map(key, http_state["conflicts"])) == sorted(
        map(key, direct.conflicts)
    )


def test_concurrent_posts_do_not_reuse_a_sequence(tmp_path) -> None:
    """The write lock's reason for existing, checked under real threads.

    ``ingest`` allocates seq with a read-then-write. Without serialisation, two
    simultaneous batches read the same value and the pull cursor then skips ops —
    devices would silently never receive them.
    """
    from concurrent.futures import ThreadPoolExecutor

    app = create_app(tmp_path / "s.db", tmp_path / "media")
    with TestClient(app) as api:

        def push(i: int) -> int:
            d = Device(f"d{i}", tmp_path / f"d{i}.db", physical_now=lambda: 1_722_000_000_000 + i)
            try:
                for k in range(5):
                    d.edit(REC, "notes", f"dev{i} note{k}")
                with SyncClient(d, "http://testserver", transport=api._transport) as c:
                    c.sync_until_drained()
                return d.pending()
            finally:
                d.close()

        with ThreadPoolExecutor(max_workers=8) as pool:
            pending = list(pool.map(push, range(8)))

    assert sum(pending) == 0
    with Store(tmp_path / "s.db") as s:
        seqs = [r["seq"] for r in s._conn.execute("SELECT seq FROM op")]
        assert len(seqs) == 40
        assert len(set(seqs)) == 40, "a sequence number was reused under concurrency"
        assert len(s.project(REC)["values"]["notes"]) == 40


def test_httpx_errors_propagate_rather_than_silently_clearing(api, device) -> None:
    """A 500 must not look like a success to the outbox."""
    device.edit(REC, "notes", "keep me")

    class Boom(httpx.BaseTransport):
        def handle_request(self, request):
            return httpx.Response(500, json={"detail": "server exploded"})

    with SyncClient(device, "http://testserver", transport=Boom()) as c:
        with pytest.raises(httpx.HTTPStatusError):
            c.sync()
    assert device.pending() == 1
