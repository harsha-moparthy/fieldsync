"""Two inspectors, one bridge, no signal. The scenario every policy was chosen for.

Deliberately hand-written rather than generated: the randomised suite proves the
properties hold in general, and this shows what they *mean* on one concrete
inspection. Every step is something that happened to a real crew.
"""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.table import Table

from .client import Device
from .hlc import Clock
from .store import Store

REC = "BR-1042-2026-07"


def _clock(shared: list[int], skew_ms: int):
    return lambda: shared[0] + skew_ms


def build_demo(tmp: Path) -> dict[str, Any]:
    """Run the scenario. Returns everything the renderer and tests need."""
    shared = [1_722_000_000_000]
    store = Store(tmp / "server.db")
    # Okafor's tablet has been in a canyon for three days: its clock is 9 minutes
    # FAST. This is the detail that decides the outcome under a wall-clock design.
    a = Device("tablet-okafor", tmp / "a.db", physical_now=_clock(shared, 9 * 60_000))
    b = Device("tablet-reyes", tmp / "b.db", physical_now=_clock(shared, 0))

    steps: list[str] = []

    def tick(ms: int = 60_000) -> None:
        shared[0] += ms

    def sync(dev: Device) -> None:
        res = store.ingest(dev.outbox())
        dev.ack(res.accepted + res.duplicates + [oid for oid, _ in res.deferred])
        page = store.since(dev.cursor, device_id=dev.device_id)
        dev.receive(page["ops"])
        dev.cursor = page["cursor"]

    # --- 08:10, both offline, arriving at the same bridge from opposite ends -----
    a.edit(REC, "asset_id", "BR-1042")
    a.edit(REC, "inspector", "m.okafor")
    a.edit(REC, "notes", "spalling on pier 2, ~0.3 m2")
    a.edit(REC, "defect_tags", "spalling")
    a.edit(REC, "severity", 4)
    a.edit(REC, "status", "fail")
    a.edit(REC, "gps", {"lat": 37.812, "lon": -122.478, "accuracy_m": 45.0})
    a.edit(REC, "photo_ids", "IMG_0912")
    steps.append("08:10 Okafor (offline): spalling on pier 2, severity 4, FAIL, 45 m GPS fix")

    tick()
    b.edit(REC, "asset_id", "BR-1042")
    b.edit(REC, "inspector", "j.reyes")
    b.edit(REC, "notes", "deck joints resealed since last visit")
    b.edit(REC, "defect_tags", "corrosion")
    b.edit(REC, "severity", 2)
    b.edit(REC, "status", "pass")
    b.edit(REC, "gps", {"lat": 37.8121, "lon": -122.4779, "accuracy_m": 6.0})
    b.edit(REC, "meter_reading", 12.4)
    steps.append("08:11 Reyes (offline): corrosion, severity 2, PASS, 6 m GPS fix, gauge 12.4")

    # --- 11:40, Reyes reaches the road and syncs ---------------------------------
    tick(3 * 3600_000)
    sync(b)
    steps.append("11:40 Reyes reaches the road and syncs")

    # --- 12:05, Okafor syncs, sees Reyes's work, and revises deliberately --------
    tick(25 * 60_000)
    sync(a)
    steps.append("12:05 Okafor syncs and now sees Reyes's entries")

    tick(5 * 60_000)
    # Okafor is looking at severity — currently 4 (his own) vs 2 (Reyes's, concurrent).
    # He downgrades to 3 having seen both. This is a CORRECTION, not a concurrent
    # write, and the log records that he saw what he was changing.
    a.edit(REC, "severity", 3)
    a.edit(REC, "notes", "revised: pier 2 spalling is surface only after closer look")
    steps.append("12:10 Okafor, having seen both grades, revises severity 4 → 3 (a correction)")

    tick(60_000)
    sync(a)
    sync(b)
    sync(a)

    server = store.project(REC)
    a_state = a.project(REC)
    b_state = b.project(REC)
    all_ops = store.all_ops(REC)
    stats = store.stats()

    # Resolve the status disagreement the way the RUNBOOK says to.
    status_conflict = next((c for c in server["conflicts"] if c.field == "status"), None)
    resolved_after: dict[str, Any] | None = None
    if status_conflict is not None:
        fail_candidate = next(
            c for c in status_conflict.candidates if c["value"] == "fail"
        )
        reviewer = Clock("supervisor.diaz", lambda: shared[0])
        store.resolve(REC, "status", fail_candidate["op_id"], "supervisor.diaz", reviewer)
        resolved_after = store.project(REC)

    out = {
        "steps": steps,
        "server": server,
        "devices": {"tablet-okafor": a_state, "tablet-reyes": b_state},
        "converged": a_state["values"] == b_state["values"] == server["values"],
        "ops": len(all_ops),
        "stats": stats,
        "resolved": resolved_after,
        "skew_ms": {"tablet-okafor": 9 * 60_000, "tablet-reyes": 0},
    }
    a.close()
    b.close()
    store.close()
    return out


def run_demo(console: Console) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as td:
        d = build_demo(Path(td))

    console.print("[bold]Two inspectors, one bridge, no signal[/]")
    console.print("[dim]Okafor's tablet clock is 9 minutes fast — this matters below.[/]\n")
    for s in d["steps"]:
        console.print(f"  {s}")

    v = d["server"]["values"]
    t = Table(title="\nmerged state after everyone syncs", show_lines=True)
    t.add_column("field", style="bold")
    t.add_column("value")
    t.add_column("what the policy did", max_width=52)
    t.add_row("severity", str(v["severity"]), "3 — Okafor's revision, made while looking at both "
              "grades, is honoured. A plain max would have ratcheted to 4 forever.")
    t.add_row(
        "status",
        str(v["status"]),
        "HELD FOR REVIEW — pass vs fail is a professional disagreement, not a "
        "race. Under any last-writer-wins design Okafor's FAIL wins purely "
        "because his clock is fast, and nobody is ever told Reyes said PASS.",
    )
    t.add_row(
        "notes",
        f"{len(v['notes'])} entries",
        "every observation kept, in causal order — nothing overwritten",
    )
    t.add_row("defect_tags", str(list(v["defect_tags"])), "both tags present; neither inspector's "
              "finding displaced the other's")
    t.add_row(
        "gps",
        f"{v['gps']['lat']}, {v['gps']['lon']} (±{v['gps']['accuracy_m']} m)",
        "Reyes's 6 m fix wins over Okafor's later 45 m fix — best accuracy, not "
        "latest reading",
    )
    t.add_row("meter_reading", str(v["meter_reading"]), "only one inspector read the gauge, so no "
              "conflict")
    console.print(t)

    console.print(f"\nall three replicas agree: [bold]{d['converged']}[/]")
    console.print(f"ops in the log: {d['ops']}   deferred: {d['stats']['ops_deferred']}")

    for c in d["server"]["conflicts"]:
        console.print(f"\n[yellow]open conflict[/] {c.field}: {c.reason}")
        for cand in c.candidates:
            console.print(f"    {cand['value']!r} from {cand['device_id']}")
    if d["resolved"] is not None:
        console.print(
            "\n[green]after supervisor.diaz resolves status → 'fail':[/] "
            f"status={d['resolved']['values']['status']}, "
            f"open conflicts={len(d['resolved']['conflicts'])}"
        )
    return d
