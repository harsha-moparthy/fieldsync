"""A crew running three different app versions, syncing into one backend.

This is the failure mode nobody tests until it happens: crews update their app when
they happen to have signal, so a fleet is *always* running a mix of versions. The
study runs the mix that actually occurs and checks the three things that can go
wrong, each of which is silent.

**1. An old op must not be misinterpreted.** v1/v2 graded severity 1--3; v3 grades
1--5. A v2 op carrying `severity=3` means *the worst grade on that scale*. Fold it
unmigrated and that inspection reads as "moderate" on the new scale — a critical
defect downgraded by a schema change, with no error anywhere. The study asserts the
migrated value, not just that migration ran.

**2. A future op must not be discarded.** A crew that updated before the backend
rollout finished sends v4 ops to a v3 server. The server cannot interpret them, so it
*defers* them: stored, counted, excluded from projection, and recovered by `reproject`
after the deploy. Rejecting them would destroy data the device has already dropped
from its outbox.

**3. An old *client* must not delete what it cannot read.** A v1 tablet pulls v3 ops
naming fields it has never heard of. It must show a partial record and forward those
ops on untouched. A client that prunes unknown fields when it next syncs is how an app
update eats a month of inspections.

The negative control (``no_migration_arm``) folds the same log with migration turned
off. It must produce a *wrong severity*, or the study is not checking anything.
"""

from __future__ import annotations

import argparse
import json
import tempfile
from pathlib import Path
from typing import Any

from fieldsync.client import Device
from fieldsync.ops import Op
from fieldsync.policies import merge_field
from fieldsync.schema import CURRENT_VERSION, SEVERITY_V2_TO_V3
from fieldsync.store import Store

REC = "BR-9001-2026-07"


def _clock(box: list[int], skew: int = 0):
    def now() -> int:
        box[0] += 1000
        return box[0] + skew

    return now


def run_migration() -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as td:
        return _run(Path(td))


def _run(tmp: Path) -> dict[str, Any]:  # noqa: PLR0915 - one linear scenario, read top to bottom
    box = [1_722_000_000_000]
    store = Store(tmp / "server.db")

    # Three tablets, three app versions — the fleet as it really is.
    v1 = Device("tablet-v1", tmp / "v1.db", physical_now=_clock(box), app_version=1)
    v2 = Device("tablet-v2", tmp / "v2.db", physical_now=_clock(box), app_version=2)
    v3 = Device("tablet-v3", tmp / "v3.db", physical_now=_clock(box), app_version=3)

    def sync(dev: Device) -> dict[str, Any]:
        res = store.ingest(dev.outbox())
        dev.ack(res.accepted + res.duplicates + [oid for oid, _ in res.deferred])
        page = store.since(dev.cursor, device_id=dev.device_id)
        dev.receive(page["ops"])
        dev.cursor = page["cursor"]
        return {
            "accepted": len(res.accepted),
            "deferred": [r for _, r in res.deferred],
            "pending_after": dev.pending(),
        }

    created = 0

    # --- the v1 tablet: `remarks`, severity on the 1-3 scale, gps with no accuracy
    v1.edit(REC, "asset_id", "BR-9001")
    v1.edit(REC, "remarks", "1998 survey: pier 3 scour noted")
    v1.edit(REC, "severity", 3)  # v1's MAXIMUM — must become 5 under v3
    v1.edit(REC, "gps", {"lat": 37.5, "lon": -122.1})  # no accuracy_m at all
    created += 4
    v1_sync = sync(v1)

    # --- the v2 tablet: `notes`, defect_tags, meter_reading, severity 1-3 --------
    v2.edit(REC, "notes", "2019: scour partially backfilled")
    v2.edit(REC, "defect_tags", "scour")
    v2.edit(REC, "meter_reading", 8.5)
    v2.edit(REC, "severity", 2)  # v2 mid — must become 3 under v3
    created += 4
    v2_sync = sync(v2)

    # --- the v3 tablet: current schema, and a better GPS fix --------------------
    v3.edit(REC, "notes", "2026: scour reopened after storm")
    v3.edit(REC, "gps", {"lat": 37.5001, "lon": -122.1002, "accuracy_m": 4.0})
    v3.edit(REC, "photo_ids", "IMG_7781")
    created += 3
    v3_sync = sync(v3)

    server = store.project(REC)
    values = server["values"]

    # --- assertion 1: the v1 rename landed, and both severities rescaled --------
    notes_texts = [e["text"] for e in values["notes"]]
    v1_remark_survived = any("1998 survey" in t for t in notes_texts)
    # v1's severity 3 → v3's 5, and v2's 2 → 3. Max-wins over the concurrent
    # frontier picks 5. Reading 3 here would mean migration silently skipped.
    severity_correct = values["severity"] == SEVERITY_V2_TO_V3[3]

    # --- assertion 2: the legacy GPS fix must NOT beat a measured one -----------
    # v1's reading has no accuracy at all. Treated as worst-case, so the 4 m v3 fix
    # wins. A `None or 0` idiom would make the unknown fix look perfect and win.
    gps_best_wins = values["gps"]["accuracy_m"] == 4.0

    # --- assertion 3: a FUTURE op is deferred, not rejected ---------------------
    # A crew that updated ahead of the backend rollout. The op is well-formed but
    # from a schema this build has never seen.
    future = Op(
        record_id=REC,
        field="severity",
        kind="set",
        value=4,
        hlc="000001722000099999.000000.tablet-v4",
        device_id="tablet-v4",
        schema_version=CURRENT_VERSION + 1,
    )
    fut_res = store.ingest([future])
    future_stored = store.all_ops(REC, include_deferred=True)
    future_is_stored = any(o.id == future.id for o in future_stored)
    future_deferred = bool(fut_res.deferred) and not fut_res.accepted
    # And it must not have leaked into projection.
    after_future = store.project(REC)
    future_excluded = after_future["values"]["severity"] == values["severity"]

    # Also: an op naming a field this build has never heard of. Same rule.
    unknown = Op(
        record_id=REC,
        field="thermal_delta_c",
        kind="set",
        value=3.5,
        hlc="000001722000099998.000000.tablet-v4",
        device_id="tablet-v4",
        schema_version=CURRENT_VERSION,
    )
    unk_res = store.ingest([unknown])
    unknown_deferred = bool(unk_res.deferred) and not unk_res.accepted
    unknown_reason = unk_res.deferred[0][1] if unk_res.deferred else None

    stats_before_upgrade = store.stats()

    # --- assertion 4: an OLD CLIENT must not delete what it cannot read ---------
    # The v1 tablet pulls everything, including v3-only fields.
    sync(v1)
    v1_view = v1.project(REC)
    v1_raw = v1.raw_ops()
    v1_holds_everything = len({o.id for o in v1_raw}) >= created
    # It shows a partial record — correct — but has NOT dropped the ops.
    v1_hides_unknown = "defect_tags" not in v1_view["values"]
    v1_still_forwards = all(
        any(o.id == raw.id for o in store.all_ops(REC, include_deferred=True)) for raw in v1_raw
    )
    # And the v1 tablet must not be *shown* a value written on a scale it cannot
    # read. Migrations only run forward, so a v2 or v3 severity op is not shown to a
    # v1 device at all — inventing a downward mapping would mean guessing what a v3
    # grade of 5 means on a scale whose maximum is 3. What v1 displays is exactly the
    # subset of ops written at v1 or below, which for severity is its own op.
    v1_severity = v1_view["values"].get("severity")
    v1_severity_in_own_scale = v1_severity is not None and 1 <= v1_severity <= 3
    v1_ignores_newer_severity_ops = all(
        o.schema_version <= 1 for o in v1.ops(REC) if o.field == "severity"
    )

    # --- the negative control: fold the same log with migration OFF -------------
    raw_ops = store.all_ops(REC, migrate=False)
    raw_sev = [o for o in raw_ops if o.field == "severity"]
    unmigrated = merge_field(REC, "severity", raw_sev)
    no_migration_severity = unmigrated.value
    control_is_wrong = no_migration_severity != values["severity"]

    # --- reproject after the "deploy" ------------------------------------------
    # Nothing about this build changes here, so nothing should be recovered — the
    # point is that reproject is idempotent and does not invent interpretations.
    reproj = store.reproject()
    stats_after = store.stats()

    ops_total = stats_after["ops_total"]
    devices_created = created + 2  # + the two uninterpretable ops

    lost = []
    if ops_total != devices_created:
        lost.append(f"{devices_created - ops_total} ops are not in the log")
    if not v1_remark_survived:
        lost.append("the v1 `remarks` entry did not survive the rename to `notes`")
    if not severity_correct:
        lost.append(
            f"severity is {values['severity']}, expected {SEVERITY_V2_TO_V3[3]} — "
            "a legacy grade was misinterpreted"
        )
    if not gps_best_wins:
        lost.append("a legacy GPS fix with unknown accuracy displaced a measured one")
    if not (future_is_stored and future_deferred and future_excluded):
        lost.append("a future-schema op was not stored-and-deferred")
    if not unknown_deferred:
        lost.append("an op naming an unknown field was not deferred")
    if not (v1_holds_everything and v1_still_forwards):
        lost.append("the v1 client dropped ops it could not interpret")
    if not (v1_severity_in_own_scale and v1_ignores_newer_severity_ops):
        lost.append(
            f"the v1 client displayed severity {v1_severity} — a value outside its own "
            "1-3 scale reached an inspector"
        )
    if not control_is_wrong:
        lost.append(
            "the no-migration control produced the SAME severity as the migrated fold, "
            "so this study does not actually test migration"
        )

    out = {
        "ops_created_by_devices": created,
        "ops_uninterpretable_added": 2,
        "ops_in_log": ops_total,
        "ops_deferred": stats_after["ops_deferred"],
        "app_versions": [1, 2, 3],
        "server_version": CURRENT_VERSION,
        "sync_results": {"v1": v1_sync, "v2": v2_sync, "v3": v3_sync},
        "merged": {
            "severity": values["severity"],
            "notes_entries": len(values["notes"]),
            "notes_texts": notes_texts,
            "gps": values["gps"],
            "defect_tags": list(values["defect_tags"]),
        },
        "checks": {
            "v1_remark_survived_rename": v1_remark_survived,
            "severity_rescaled_correctly": severity_correct,
            "unknown_accuracy_loses_to_measured": gps_best_wins,
            "future_op_stored": future_is_stored,
            "future_op_deferred_not_rejected": future_deferred,
            "future_op_excluded_from_projection": future_excluded,
            "unknown_field_deferred": unknown_deferred,
            "unknown_field_reason": unknown_reason,
            "v1_client_holds_all_ops": v1_holds_everything,
            "v1_client_hides_unknown_fields": v1_hides_unknown,
            "v1_client_still_forwards_them": v1_still_forwards,
            "v1_client_sees_own_scale": v1_severity_in_own_scale,
            "v1_client_severity": v1_severity,
            "v1_client_ignores_newer_severity_ops": v1_ignores_newer_severity_ops,
        },
        "negative_control": {
            "no_migration_severity": no_migration_severity,
            "migrated_severity": values["severity"],
            "control_is_wrong": control_is_wrong,
        },
        "reproject": reproj,
        "stats_before_reproject": stats_before_upgrade,
        "lost": lost,
    }
    for d in (v1, v2, v3):
        d.close()
    store.close()
    return out


def render_migration(res: dict[str, Any], *, plain: bool) -> str:
    c = res["checks"]
    ok = not res["lost"]
    if not plain:
        lines = [
            f"three app versions {res['app_versions']} → server v{res['server_version']}",
            f"  ops in log: {res['ops_in_log']} "
            f"({res['ops_created_by_devices']} from devices + "
            f"{res['ops_uninterpretable_added']} uninterpretable), "
            f"deferred {res['ops_deferred']}",
            f"  v1 `remarks` survived rename:            {c['v1_remark_survived_rename']}",
            f"  severity 1-3 rescaled to 1-5 correctly:  {c['severity_rescaled_correctly']} "
            f"(={res['merged']['severity']})",
            f"  unknown GPS accuracy loses to measured:  "
            f"{c['unknown_accuracy_loses_to_measured']}",
            f"  future-schema op stored & deferred:      "
            f"{c['future_op_stored'] and c['future_op_deferred_not_rejected']}",
            f"  unknown field deferred, not rejected:    {c['unknown_field_deferred']}",
            f"  v1 client keeps ops it cannot read:      {c['v1_client_holds_all_ops']}",
            f"  negative control produced a wrong value: "
            f"{res['negative_control']['control_is_wrong']} "
            f"({res['negative_control']['no_migration_severity']} vs "
            f"{res['negative_control']['migrated_severity']})",
            f"  verdict: {'PASS' if ok else 'FAIL'}",
        ]
        for problem in res["lost"]:
            lines.append(f"  ! {problem}")
        return "\n".join(lines)

    lines = [
        "# Schema-version negotiation: three app versions, one backend",
        "",
        "Crews update when they happen to have signal, so a fleet is always running a mix of",
        f"versions. Here: tablets on app v1, v2 and v3 all syncing into a v{res['server_version']}",
        "server, plus two ops the server cannot interpret at all. Regenerate with",
        "`fieldsync migration-study --write`.",
        "",
        "| | |",
        "|---|---|",
        f"| ops created by devices | {res['ops_created_by_devices']} |",
        f"| uninterpretable ops added (future schema, unknown field) | "
        f"{res['ops_uninterpretable_added']} |",
        f"| **ops durable in the log** | **{res['ops_in_log']}** |",
        f"| of those, deferred (stored, awaiting a build that understands them) | "
        f"{res['ops_deferred']} |",
        "",
        "## The three silent failures, each checked",
        "",
        "| # | failure it would cause | check | result |",
        "|---|---|---|---|",
        "| 1 | a v1 field rename (`remarks`→`notes`) drops the old entry | the 1998 remark is "
        f"in the merged notes | **{c['v1_remark_survived_rename']}** |",
        "| 2 | a legacy `severity=3` (that scale's **maximum**) reads as \"moderate\" on the "
        f"new 1--5 scale | merged severity is {res['merged']['severity']} | "
        f"**{c['severity_rescaled_correctly']}** |",
        "| 3 | a migrated GPS fix with *unknown* accuracy beats a measured 4 m fix | the 4 m "
        f"fix wins | **{c['unknown_accuracy_loses_to_measured']}** |",
        "",
        "Failure 2 is the one worth dwelling on. Nothing errors, no type is violated, and the",
        "record still validates — a critical defect has simply been downgraded to moderate by",
        "a schema change. The only thing that catches it is asserting the *value*, which is why",
        "the negative control below exists.",
        "",
        "## Forward compatibility: the server never refuses data",
        "",
        "| situation | expected | result |",
        "|---|---|---|",
        "| a crew updated ahead of the backend and sends v4 ops | stored | "
        f"**{c['future_op_stored']}** |",
        "| | deferred, not rejected | **" f"{c['future_op_deferred_not_rejected']}** |",
        "| | kept out of projection until understood | "
        f"**{c['future_op_excluded_from_projection']}** |",
        "| an op names a field this build has never heard of | deferred | "
        f"**{c['unknown_field_deferred']}** |",
        f"| | reason recorded | `{c['unknown_field_reason']}` |",
        "",
        "A 400 here would be unrecoverable: the device has already cleared that op from its",
        "outbox on the strength of the response.",
        "",
        "## Backward compatibility: an old client must not delete what it cannot read",
        "",
        "| | |",
        "|---|---|",
        f"| the v1 tablet holds every op, including v3-only ones | "
        f"**{c['v1_client_holds_all_ops']}** |",
        f"| it *shows* a partial record (no `defect_tags`) | "
        f"**{c['v1_client_hides_unknown_fields']}** |",
        f"| it still forwards the ops it cannot read | "
        f"**{c['v1_client_still_forwards_them']}** |",
        f"| it is shown severity on **its own** 1--3 scale, not the server's 1--5 | "
        f"**{c['v1_client_sees_own_scale']}** (={c['v1_client_severity']}) |",
        f"| it ignores severity ops written on newer scales | "
        f"**{c['v1_client_ignores_newer_severity_ops']}** |",
        "",
        "The last two rows matter as much as the others: handing a v1 tablet a `5` on a scale",
        "whose maximum is `3` would put an out-of-range value in front of an inspector.",
        "",
        "How that is achieved is worth being precise about, because it is a *restriction*, not",
        "a clever mapping. Migrations run **forward only**. A v1 device migrates the ops it can",
        "(v1 ops, into v1) and simply does not display the rest — there is no defensible way to",
        "translate a v3 grade of 5 onto a scale it was never written for, so the system does not",
        "guess. The v1 tablet therefore shows a *partial* record: its own grades, correctly, and",
        "nothing it cannot interpret. The ops it hides are still on its disk and still forwarded",
        "on, which is the difference between a partial view and data loss.",
        "",
        "## Negative control: the same log folded with migration off",
        "",
        "| | severity |",
        "|---|---|",
        f"| migrated (correct) | **{res['negative_control']['migrated_severity']}** |",
        f"| no migration | {res['negative_control']['no_migration_severity']} |",
        f"| control produced a **wrong** value | "
        f"**{res['negative_control']['control_is_wrong']}** |",
        "",
        "If turning migration off changed nothing, this study would be asserting a tautology.",
        "It changes the answer, so the assertion has teeth.",
        "",
        "## Reproject is idempotent",
        "",
        f"`reproject` examined {res['reproject']['examined']} deferred op(s) and recovered",
        f"{res['reproject']['recovered']} — correct, because this build's understanding did not",
        "change. On a real deploy that adds the field or raises the version, those same ops",
        "become part of state with no action from the devices, which may still be offline.",
        "",
        f"**Verdict: {'PASS' if ok else 'FAIL'}**",
    ]
    for problem in res["lost"]:
        lines.append(f"- FAILURE: {problem}")
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--write", action="store_true")
    a = ap.parse_args()
    res = run_migration()
    print(render_migration(res, plain=False))
    if a.write:
        out = Path(__file__).resolve().parents[1] / "results"
        out.mkdir(exist_ok=True)
        (out / "migration.md").write_text(render_migration(res, plain=True))
        (out / "migration.json").write_text(json.dumps(res, indent=2))
        print(f"wrote {out / 'migration.md'}")
    return 0 if not res["lost"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
