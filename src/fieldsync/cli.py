"""``fieldsync`` — the operator-facing commands. Every reported number comes from one.

    fieldsync serve                 run the sync backend + PWA
    fieldsync demo                  the two-inspector conflict walkthrough
    fieldsync arms                  replay N schedules through all four merge designs
    fieldsync conflicts             open manual-review conflicts
    fieldsync record REC-1          projected state of one record
    fieldsync storm --devices 20    the reconnection-storm measurement
    fieldsync upload-study          interrupted-upload recovery
    fieldsync migration-study       schema-version negotiation across app versions
    fieldsync report                regenerate every committed result file
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from .arms import ARM_DESCRIPTIONS, ARMS
from .schema import CURRENT_VERSION, FIELDS_V3
from .simulate import check_arm, generate, replay_arms, run
from .store import Store

app = typer.Typer(add_completion=False, help=__doc__)
console = Console()

REPO = Path(__file__).resolve().parents[2]
DATA = Path(os.environ.get("FIELDSYNC_DATA_DIR", REPO / "var"))
RESULTS = REPO / "results"

# The `bench` package lives at the repo root, not under src/, because it is a harness
# rather than part of the library — nothing the installed wheel ships should depend on
# it. But the `fieldsync` console script runs from an installed entry point with only
# site-packages on the path, so `bench` is not importable there.
#
# pytest hides this: `pythonpath = ["src", "."]` in pyproject puts the repo root on the
# path for tests, so `from bench.uploads import …` works in the suite and fails in the
# CLI. Adding the root here is what makes `fieldsync upload-study` work the same way the
# tests do — and it is why CI runs the CLI commands rather than only the tests.
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))


@app.command()
def serve(
    host: str = "127.0.0.1",
    port: int = int(os.environ.get("FIELDSYNC_PORT", 8412)),
    reset: bool = typer.Option(False, help="wipe the local data dir first"),
) -> None:
    """Run the sync backend and serve the PWA at http://host:port/."""
    import uvicorn

    if reset and DATA.exists():
        shutil.rmtree(DATA)
    DATA.mkdir(parents=True, exist_ok=True)
    from .server import create_app

    console.print(f"[bold]fieldsync[/] schema v{CURRENT_VERSION} → http://{host}:{port}/")
    uvicorn.run(create_app(DATA / "server.db", DATA / "media"), host=host, port=port)


@app.command()
def fields() -> None:
    """The form, each field's merge policy, and why that policy was chosen."""
    t = Table(title=f"inspection form, schema v{CURRENT_VERSION}", show_lines=True)
    t.add_column("field", style="bold")
    t.add_column("type")
    t.add_column("merge policy", style="cyan")
    t.add_column("why", max_width=60)
    for f in FIELDS_V3:
        t.add_row(f.name, f.kind, f.policy, f.rationale)
    console.print(t)


@app.command()
def demo() -> None:
    """Two inspectors, one bridge, no signal. The walkthrough from the README."""
    from .demo import run_demo

    run_demo(console)


@app.command()
def arms(
    schedules: int = typer.Option(200, help="how many random schedules to replay"),
    devices: int = 3,
    steps: int = 40,
    write: bool = typer.Option(False, help="write results/arm_comparison.md"),
) -> None:
    """Replay random offline-edit schedules through all four merge designs."""
    from .study import arm_study, render_arm_study

    res = arm_study(schedules=schedules, devices=devices, steps=steps)
    console.print(render_arm_study(res, plain=False))
    if write:
        RESULTS.mkdir(exist_ok=True)
        (RESULTS / "arm_comparison.md").write_text(render_arm_study(res, plain=True))
        (RESULTS / "arm_comparison.json").write_text(json.dumps(res, indent=2, default=str))
        console.print(f"[dim]wrote {RESULTS / 'arm_comparison.md'}[/]")


@app.command()
def storm(
    devices: int = 20,
    edits: int = 15,
    bound_s: float = typer.Option(20.0, help="the stated bound the storm must meet"),
    write: bool = False,
) -> None:
    """20 devices reconnect at once. Measures wall-clock to full convergence."""
    from bench.storm import render_storm, run_storm

    res = run_storm(devices=devices, edits_per_device=edits, bound_s=bound_s)
    console.print(render_storm(res, plain=False))
    if write:
        RESULTS.mkdir(exist_ok=True)
        (RESULTS / "storm.md").write_text(render_storm(res, plain=True))
        (RESULTS / "storm.json").write_text(json.dumps(res, indent=2))
    if not res["within_bound"]:
        raise typer.Exit(1)


@app.command("upload-study")
def upload_study(write: bool = False) -> None:
    """Interrupt an upload at every chunk boundary; each must resume to a good file."""
    from bench.uploads import render_upload_study, run_upload_study

    res = run_upload_study()
    console.print(render_upload_study(res, plain=False))
    if write:
        RESULTS.mkdir(exist_ok=True)
        (RESULTS / "uploads.md").write_text(render_upload_study(res, plain=True))
        (RESULTS / "uploads.json").write_text(json.dumps(res, indent=2))
    if res["failures"]:
        raise typer.Exit(1)


@app.command("migration-study")
def migration_study(write: bool = False) -> None:
    """A crew on v1, v2 and v3 syncing into one backend. Nothing may be lost."""
    from bench.migration import render_migration, run_migration

    res = run_migration()
    console.print(render_migration(res, plain=False))
    if write:
        RESULTS.mkdir(exist_ok=True)
        (RESULTS / "migration.md").write_text(render_migration(res, plain=True))
        (RESULTS / "migration.json").write_text(json.dumps(res, indent=2))
    if res["lost"]:
        raise typer.Exit(1)


@app.command()
def conflicts() -> None:
    """Open manual-review conflicts in the local server database."""
    db = DATA / "server.db"
    if not db.exists():
        console.print("[yellow]no local database yet — run `fieldsync serve` first[/]")
        raise typer.Exit(0)
    with Store(db) as s:
        cs = s.conflicts()
    if not cs:
        console.print("[green]no open conflicts[/]")
        return
    for c in cs:
        t = Table(title=f"{c.record_id}.{c.field} — {c.reason}")
        t.add_column("value")
        t.add_column("device")
        t.add_column("op id")
        for cand in c.candidates:
            t.add_row(str(cand["value"]), cand["device_id"], cand["op_id"][:12])
        console.print(t)


@app.command()
def record(record_id: str) -> None:
    """Projected state of one record, with its open conflicts."""
    db = DATA / "server.db"
    if not db.exists():
        console.print("[yellow]no local database yet[/]")
        raise typer.Exit(0)
    with Store(db) as s:
        p = s.project(record_id)
    console.print_json(json.dumps({"values": p["values"]}, default=str))
    for c in p["conflicts"]:
        console.print(f"[yellow]conflict[/] {c.field}: {c.reason}")


@app.command()
def report() -> None:
    """Regenerate every committed result file. What CI runs and diffs."""
    from bench.migration import render_migration, run_migration
    from bench.storm import render_storm, run_storm
    from bench.uploads import render_upload_study, run_upload_study

    from .study import arm_study, render_arm_study

    RESULTS.mkdir(exist_ok=True)
    console.print("[bold]arm comparison[/] (200 schedules)")
    a = arm_study(schedules=200)
    (RESULTS / "arm_comparison.md").write_text(render_arm_study(a, plain=True))
    (RESULTS / "arm_comparison.json").write_text(json.dumps(a, indent=2, default=str))

    console.print("[bold]interrupted uploads[/]")
    u = run_upload_study()
    (RESULTS / "uploads.md").write_text(render_upload_study(u, plain=True))
    (RESULTS / "uploads.json").write_text(json.dumps(u, indent=2))

    console.print("[bold]schema migration[/]")
    m = run_migration()
    (RESULTS / "migration.md").write_text(render_migration(m, plain=True))
    (RESULTS / "migration.json").write_text(json.dumps(m, indent=2))

    # The storm is last and its timing is NOT committed as a pass/fail number in the
    # markdown — see results/storm.md. Wall-clock on a shared CI runner is not
    # reproducible, so CI asserts the bound while the committed file records the
    # machine it was measured on.
    console.print("[bold]reconnection storm[/] (20 devices)")
    s = run_storm(devices=20, edits_per_device=15, bound_s=20.0)
    (RESULTS / "storm.md").write_text(render_storm(s, plain=True))
    (RESULTS / "storm.json").write_text(json.dumps(s, indent=2))

    console.print(f"[green]wrote 8 files to {RESULTS}[/]")


@app.command()
def check(seed: int = 0, devices: int = 3, steps: int = 40) -> None:
    """Replay one schedule and print every oracle's verdict. For debugging a seed."""
    with tempfile.TemporaryDirectory() as td:
        r = run(generate(seed, n_devices=devices, n_steps=steps), td)
        console.print(f"[bold]{r.schedule.describe()}[/]")
        console.print(
            f"ops created={r.ops_created} stored={r.ops_stored} "
            f"unsynced={r.ops_in_outboxes} converged={r.converged}"
        )
        t = Table(show_lines=False)
        t.add_column("arm")
        t.add_column("content lost", justify="right")
        t.add_column("causal violations", justify="right")
        t.add_column("disagreements swallowed", justify="right")
        for arm, st in replay_arms(r).items():
            c = check_arm(r, arm, st)
            style = "green" if arm == "oplog" else ""
            t.add_row(
                f"[{style}]{arm}[/]" if style else arm,
                str(c["content_lost_n"]),
                str(len(c["causal_violations"])),
                str(len(c["disagreements_swallowed"])),
            )
        console.print(t)
        for arm in ARMS:
            console.print(f"[dim]{arm}: {ARM_DESCRIPTIONS[arm]}[/]")


if __name__ == "__main__":  # pragma: no cover
    app()
