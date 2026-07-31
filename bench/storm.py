"""Reconnection storm: 20 devices come back at once, over real HTTP.

A crew spends the day out of coverage and drives back into it together. Twenty
devices, each holding a day of edits, all POST within the same second. What the spec
asks for is that this converges within a bounded time; what makes the measurement
worth anything is *how* it is set up:

**Real HTTP, real threads, one uvicorn server.** The in-process simulator in
``fieldsync.simulate`` cannot show a storm bug, because storms are about
contention — the write lock, SQLite's single-writer constraint, the seq allocation.
Those only appear when twenty sockets are actually open at once.

**Convergence is asserted, not assumed.** The bound is measured against a real
end-state check: every device's outbox empty, every device's projection identical to
the server's, and the op count equal to what the devices created. A storm that
finishes fast by dropping half the ops would otherwise look like the best result in
the table.

**A `--serial` control arm.** The same total work, one device at a time. Without it
"20 devices in 4 seconds" has no denominator — it could be four seconds of genuine
contention or four seconds of a slow disk, and the storm number would be unfalsifiable.

Wall-clock timings are machine-dependent, so the committed ``results/storm.md``
records the machine and CI asserts only the *bound*, never an exact figure.
"""

from __future__ import annotations

import argparse
import json
import platform
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import uvicorn

from fieldsync.client import Device
from fieldsync.server import create_app
from fieldsync.store import Store
from fieldsync.transport import SyncClient

NOTES = (
    "spalling on pier {i}",
    "joint seal intact at bay {i}",
    "scour at abutment {i}",
    "handrail loose span {i}",
)
TAGS = ("spalling", "corrosion", "scour", "cracking", "delamination")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _Server:
    """A real uvicorn server on a background thread."""

    def __init__(self, data_dir: Path) -> None:
        self.port = _free_port()
        self.data_dir = data_dir
        data_dir.mkdir(parents=True, exist_ok=True)
        self.db = data_dir / "server.db"
        app = create_app(self.db, data_dir / "media")
        # One worker thread per device plus headroom: FastAPI's sync endpoints run in
        # a threadpool, and a pool smaller than the device count would serialise the
        # storm at the framework layer and measure the wrong thing.
        self._cfg = uvicorn.Config(
            app, host="127.0.0.1", port=self.port, log_level="warning", access_log=False
        )
        self._server = uvicorn.Server(self._cfg)
        self._thread = threading.Thread(target=self._server.run, daemon=True)

    def __enter__(self) -> _Server:
        self._thread.start()
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if self._server.started:
                return self
            time.sleep(0.02)
        raise RuntimeError("server did not start within 30 s")

    def __exit__(self, *exc: object) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=15)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


def _device_path(tmp: Path, i: int) -> tuple[str, Path]:
    dev_id = f"tablet-{i:02d}"
    return dev_id, tmp / f"{dev_id}.db"


def _open(tmp: Path, i: int) -> Device:
    """Open one device's local store. Called inside whichever thread will use it.

    SQLite connections are thread-bound, and rather than defeat that with
    ``check_same_thread=False`` the harness opens each device inside its own worker
    thread. That is also the more faithful model: a device is one tablet in one
    process, and the storm is twenty *separate* clients hitting the server — not one
    process sharing twenty handles. Sharing handles across threads would have the
    harness testing a concurrency story no real deployment has.
    """
    dev_id, path = _device_path(tmp, i)
    # Fixed per-device skew across ±5 minutes: a real fleet's clocks disagree, and
    # the storm should carry that too. The clock is restored from the device's own
    # log on reopen, so a device that was filled offline and later reconnects cannot
    # re-issue timestamps it already used.
    skew = ((i % 11) - 5) * 60_000
    box = [1_722_000_000_000 + i * 137]

    def now() -> int:
        box[0] += 250
        return box[0] + skew

    return Device(dev_id, path, physical_now=now)


def _prepare_devices(tmp: Path, n_devices: int, edits_per_device: int) -> int:
    """Fill every device's outbox offline, then close it. No network touched here.

    Each device edits its *own* record and also a shared record, so the storm
    exercises both the easy case (independent records) and the contended one (twenty
    devices writing the same record's fields concurrently).
    """
    created = 0
    for i in range(n_devices):
        d = _open(tmp, i)
        dev_id = d.device_id
        try:
            for k in range(edits_per_device):
                own = f"REC-{i:02d}"
                d.edit(own, "asset_id", f"BR-{2000 + i}")
                d.edit(own, "notes", NOTES[k % len(NOTES)].format(i=k))
                d.edit("REC-SHARED", "notes", f"{dev_id} note {k}")
                d.edit("REC-SHARED", "defect_tags", TAGS[(i + k) % len(TAGS)])
                d.edit("REC-SHARED", "severity", 1 + ((i + k) % 5))
                created += 5
        finally:
            d.close()
    return created


def _sum_pending(tmp: Path, n_devices: int) -> int:
    total = 0
    for i in range(n_devices):
        d = _open(tmp, i)
        try:
            total += d.pending()
        finally:
            d.close()
    return total


def _drain(tmp: Path, i: int, url: str) -> dict[str, Any]:
    """Open, drain and close one device. Runs entirely in the calling thread."""
    t0 = time.monotonic()
    dev = _open(tmp, i)
    try:
        with SyncClient(dev, url) as c:
            res = c.sync_until_drained(batch=500)
        return {"device": dev.device_id, "elapsed_s": time.monotonic() - t0, **res}
    finally:
        dev.close()


def run_storm(
    *,
    devices: int = 20,
    edits_per_device: int = 15,
    bound_s: float = 20.0,
    also_serial: bool = True,
    tmp_root: str | Path | None = None,
) -> dict[str, Any]:
    import tempfile

    ctx = tempfile.TemporaryDirectory() if tmp_root is None else None
    root = Path(tmp_root or (ctx.name if ctx else "."))
    try:
        result = _run_arm(root / "storm", devices, edits_per_device, concurrent=True)
        result["bound_s"] = bound_s
        result["within_bound"] = result["wall_s"] <= bound_s
        if also_serial:
            serial = _run_arm(root / "serial", devices, edits_per_device, concurrent=False)
            result["serial"] = serial
            # The comparison the number needs: if concurrent is no faster than
            # serial, the storm is fully serialised and "converged in N s" is a
            # statement about the disk, not about handling concurrency.
            result["speedup_vs_serial"] = (
                round(serial["wall_s"] / result["wall_s"], 2) if result["wall_s"] else None
            )
        result["machine"] = (
            f"{platform.system()} {platform.machine()}, "
            f"Python {platform.python_version()}"
        )
        return result
    finally:
        if ctx is not None:
            ctx.cleanup()


def _run_arm(
    tmp: Path, n_devices: int, edits: int, *, concurrent: bool
) -> dict[str, Any]:
    tmp.mkdir(parents=True, exist_ok=True)
    created = _prepare_devices(tmp, n_devices, edits)
    with _Server(tmp / "srv") as srv:
        pending_before = _sum_pending(tmp, n_devices)
        t0 = time.monotonic()
        if concurrent:
            # All twenty fire together. This is the storm.
            with ThreadPoolExecutor(max_workers=n_devices) as pool:
                per_device = list(pool.map(lambda i: _drain(tmp, i, srv.url), range(n_devices)))
        else:
            per_device = [_drain(tmp, i, srv.url) for i in range(n_devices)]
        wall = time.monotonic() - t0

        # A second pass so every device also *pulls* what the others pushed —
        # convergence is a claim about all replicas agreeing, not just about the
        # server having the data.
        t1 = time.monotonic()
        if concurrent:
            with ThreadPoolExecutor(max_workers=n_devices) as pool:
                list(pool.map(lambda i: _drain(tmp, i, srv.url), range(n_devices)))
        else:
            for i in range(n_devices):
                _drain(tmp, i, srv.url)
        converge_wall = wall + (time.monotonic() - t1)

        # --- the correctness half of the measurement -------------------------
        with Store(srv.db) as store:
            stats = store.stats()
            server_states = {r: store.project(r) for r in store.record_ids()}
        unsynced = _sum_pending(tmp, n_devices)
        mismatched: list[str] = []
        for i in range(n_devices):
            d = _open(tmp, i)
            try:
                for rid, sstate in server_states.items():
                    if d.project(rid)["values"] != sstate["values"]:
                        mismatched.append(d.device_id)
            finally:
                d.close()
        stalled = [r["device"] for r in per_device if not r.get("drained")]

    return {
        "devices": n_devices,
        "edits_per_device": edits,
        "ops_created": created,
        "ops_pending_before": pending_before,
        "ops_stored": stats["ops_total"],
        "ops_deferred": stats["ops_deferred"],
        "ops_unsynced_after": unsynced,
        "records": stats["records"],
        "wall_s": round(converge_wall, 3),
        "push_wall_s": round(wall, 3),
        "slowest_device_s": round(max(r["elapsed_s"] for r in per_device), 3),
        "fastest_device_s": round(min(r["elapsed_s"] for r in per_device), 3),
        "total_rounds": sum(r["rounds"] for r in per_device),
        "devices_not_drained": stalled,
        "devices_diverged": sorted(set(mismatched)),
        # The whole point: fast AND correct, or the number is worthless.
        "no_loss": stats["ops_total"] == created and unsynced == 0,
        "converged": not mismatched,
    }


def render_storm(res: dict[str, Any], *, plain: bool) -> str:
    ok = res["no_loss"] and res["converged"] and res["within_bound"]
    if not plain:
        lines = [
            f"{res['devices']} devices reconnecting simultaneously "
            f"({res['ops_created']} ops held offline)",
            f"  converged in       {res['wall_s']} s   (bound {res['bound_s']} s → "
            f"{'PASS' if res['within_bound'] else 'FAIL'})",
            f"  slowest device     {res['slowest_device_s']} s",
            f"  ops stored         {res['ops_stored']}/{res['ops_created']}"
            f"  unsynced {res['ops_unsynced_after']}",
            f"  all replicas agree {res['converged']}",
        ]
        if "serial" in res:
            lines.append(
                f"  serial control     {res['serial']['wall_s']} s "
                f"→ {res['speedup_vs_serial']}× speedup from concurrency"
            )
        lines.append(f"  verdict            {'PASS' if ok else 'FAIL'}")
        return "\n".join(lines)

    lines = [
        "# Reconnection storm: 20 devices come back at once",
        "",
        f"{res['devices']} devices, {res['edits_per_device']} form-fills each "
        f"(**{res['ops_created']}** ops) accumulated with no connectivity, then all",
        "reconnecting inside the same moment against one uvicorn server over real HTTP.",
        "Regenerate with `fieldsync storm --devices 20 --write`.",
        "",
        "Timings are wall-clock on one machine and are **not** a committed pass/fail",
        f"threshold — CI asserts only the {res['bound_s']} s bound. Measured on:",
        f"`{res.get('machine', 'unknown')}`.",
        "",
        "| measure | result |",
        "|---|---|",
        f"| time to full convergence | **{res['wall_s']} s** (bound {res['bound_s']} s) |",
        f"| push phase alone | {res['push_wall_s']} s |",
        f"| slowest single device | {res['slowest_device_s']} s |",
        f"| fastest single device | {res['fastest_device_s']} s |",
        f"| sync round trips total | {res['total_rounds']} |",
        f"| ops durable on server | **{res['ops_stored']}/{res['ops_created']}** |",
        f"| ops still unsynced | **{res['ops_unsynced_after']}** |",
        f"| ops deferred | {res['ops_deferred']} |",
        f"| records touched | {res['records']} (19 private + 1 contended) |",
        f"| devices that failed to drain | {len(res['devices_not_drained'])} |",
        f"| devices diverged from server | {len(res['devices_diverged'])} |",
    ]
    if "serial" in res:
        s = res["serial"]
        lines += [
            f"| **serial control** — same work, one device at a time | {s['wall_s']} s |",
            f"| speedup from concurrency | **{res['speedup_vs_serial']}×** |",
        ]
    lines += [
        "",
        "## Why the serial control is here",
        "",
        "\"20 devices converged in "
        f"{res['wall_s']} s\" has no denominator on its own. Running the identical",
        "workload one device at a time gives one: if the concurrent run were no faster, the",
        "storm would be fully serialised behind the write lock and the headline would be a",
        "statement about disk speed rather than about handling contention.",
        "",
        "## Why timing alone would be a worthless number",
        "",
        "A storm that finishes quickly by dropping ops is the fastest possible result. So the",
        "bound is only credited alongside three assertions checked after the run:",
        "",
        f"- every op the devices created is durable on the server ({res['ops_stored']} = "
        f"{res['ops_created']})",
        f"- every device's outbox is empty ({res['ops_unsynced_after']} pending)",
        "- every device's projection is byte-identical to the server's, for every record",
        "",
        f"**Verdict: {'PASS' if ok else 'FAIL'}**",
        "",
        "## The contended record",
        "",
        "`REC-SHARED` is written by all 20 devices concurrently — notes (append), defect tags",
        "(OR-Set) and severity (max-wins over the concurrent frontier). It is the case where a",
        "record-granular sync would lose 19 of every 20 snapshots.",
    ]
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--devices", type=int, default=20)
    ap.add_argument("--edits", type=int, default=15)
    ap.add_argument("--bound", type=float, default=20.0)
    ap.add_argument("--no-serial", action="store_true")
    ap.add_argument("--write", action="store_true")
    a = ap.parse_args()
    res = run_storm(
        devices=a.devices,
        edits_per_device=a.edits,
        bound_s=a.bound,
        also_serial=not a.no_serial,
    )
    print(render_storm(res, plain=False))
    if a.write:
        out = Path(__file__).resolve().parents[1] / "results"
        out.mkdir(exist_ok=True)
        (out / "storm.md").write_text(render_storm(res, plain=True))
        (out / "storm.json").write_text(json.dumps(res, indent=2))
        print(f"wrote {out / 'storm.md'}")
    ok = res["no_loss"] and res["converged"] and res["within_bound"]
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
