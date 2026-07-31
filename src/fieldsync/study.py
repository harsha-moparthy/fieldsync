"""The arm comparison: N random schedules, four merge designs, three oracles.

This produces the headline table. Its structure is the argument:

* The **oplog** arm must score zero on all three oracles. Not "low" — zero. A single
  lost note is a failed run.
* Every **control** arm must score non-zero on the oracle it is designed to fail. If
  one ever reaches zero, the harness has stopped discriminating and CI fails on that
  instead of quietly reporting a tie. This is the positive control: a comparison in
  which nothing fails proves nothing about the winner.

The three oracles partition the failure space and none subsumes another:

    content_lost             an accumulating field dropped content (no policy allows it)
    causal_violations        a correction was reverted to the value it corrected
    disagreements_swallowed  a professional disagreement never reached a human

All three key on op *identity*, never on value equality — the form's vocabularies are
small enough that two ops writing the same value is routine, and value-keyed checks
both invent failures and hide real ones.
"""

from __future__ import annotations

import tempfile
from collections import Counter
from typing import Any

from .arms import ARM_DESCRIPTIONS, ARMS
from .simulate import check_arm, generate, replay_arms, run

# Which oracle each control arm exists to fail. Asserted, so an arm that silently
# stops failing is a CI failure rather than a suspiciously clean table.
EXPECTED_FAILURES = {
    "record_lww": ("content_lost", "disagreements_swallowed"),
    "field_wallclock": ("content_lost", "causal_violations", "disagreements_swallowed"),
    "field_hlc_lww_everywhere": ("content_lost", "disagreements_swallowed"),
}


def arm_study(*, schedules: int = 200, devices: int = 3, steps: int = 40) -> dict[str, Any]:
    totals: dict[str, dict[str, int]] = {
        a: {"content_lost": 0, "causal_violations": 0, "disagreements_swallowed": 0} for a in ARMS
    }
    per_field_loss: dict[str, Counter[str]] = {a: Counter() for a in ARMS}
    schedules_with_failure: dict[str, int] = dict.fromkeys(ARMS, 0)
    ops_created = ops_stored = unsynced = 0
    conflicts_surfaced = 0
    not_converged: list[int] = []
    examples: dict[str, dict[str, Any]] = {}

    for seed in range(schedules):
        with tempfile.TemporaryDirectory() as td:
            r = run(generate(seed, n_devices=devices, n_steps=steps), td)
            ops_created += r.ops_created
            ops_stored += r.ops_stored
            unsynced += r.ops_in_outboxes
            conflicts_surfaced += len(r.conflicts)
            if not r.converged:
                not_converged.append(seed)
            for arm, state in replay_arms(r).items():
                c = check_arm(r, arm, state)
                totals[arm]["content_lost"] += c["content_lost_n"]
                totals[arm]["causal_violations"] += len(c["causal_violations"])
                totals[arm]["disagreements_swallowed"] += len(c["disagreements_swallowed"])
                for field, vals in c["content_lost"].items():
                    per_field_loss[arm][field] += len(vals)
                if (
                    c["content_lost_n"]
                    or c["causal_violations"]
                    or c["disagreements_swallowed"]
                ):
                    schedules_with_failure[arm] += 1
                # Keep one concrete example per arm for the write-up: a claim like
                # "the wallclock arm reverts corrections" is worth more with an
                # actual reverted value attached.
                if arm not in examples and c["causal_violations"]:
                    examples[arm] = {"seed": seed, **c["causal_violations"][0]}

    return {
        "schedules": schedules,
        "devices": devices,
        "steps_per_schedule": steps,
        "ops_created": ops_created,
        "ops_stored": ops_stored,
        "ops_unsynced_at_end": unsynced,
        "conflicts_surfaced": conflicts_surfaced,
        "schedules_not_converged": not_converged,
        "totals": totals,
        "per_field_loss": {a: dict(c) for a, c in per_field_loss.items()},
        "schedules_with_failure": schedules_with_failure,
        "examples": examples,
        "expectations_held": _expectations_held(totals),
    }


def _expectations_held(totals: dict[str, dict[str, int]]) -> dict[str, Any]:
    """Is the comparison still discriminating? Checked in both directions."""
    problems: list[str] = []
    for oracle, n in totals["oplog"].items():
        if n:
            problems.append(f"oplog arm failed {oracle} {n} times — that is a real bug")
    for arm, oracles in EXPECTED_FAILURES.items():
        for oracle in oracles:
            if totals[arm][oracle] == 0:
                problems.append(
                    f"{arm} no longer fails {oracle}: the harness has stopped "
                    "discriminating, or the arm was accidentally fixed"
                )
    return {"ok": not problems, "problems": problems}


def render_arm_study(res: dict[str, Any], *, plain: bool) -> str:
    """One renderer for terminal and file so the committed doc is what you saw."""
    lines: list[str] = []
    if plain:
        lines += [
            "# Arm comparison: four sync designs, the same offline edit schedules",
            "",
            f"{res['schedules']} pseudorandom schedules, {res['devices']} devices each with a",
            f"fixed clock skew, {res['steps_per_schedule']} interleaved edit/sync steps per",
            "schedule. Every arm folds the **same** op log, so the only variable is the merge",
            "design. Regenerate with `fieldsync arms --schedules "
            f"{res['schedules']} --write`.",
            "",
            "## Durability (independent of arm)",
            "",
            f"- ops created by devices: **{res['ops_created']}**",
            f"- ops durable on the server: **{res['ops_stored']}**",
            f"- still unsynced at end of schedule: **{res['ops_unsynced_at_end']}**",
            f"- schedules that failed to converge: **{len(res['schedules_not_converged'])}**",
            f"- conflicts surfaced to a human: **{res['conflicts_surfaced']}**",
            "",
            "## The three oracles",
            "",
            "| oracle | what it catches |",
            "|---|---|",
            "| `content_lost` | an accumulating field (notes, tags, photos) dropped content — "
            "no policy in this system permits it |",
            "| `causal_violations` | a correction was reverted: the value someone deliberately "
            "changed is what the field shows |",
            "| `disagreements_swallowed` | two inspectors disagreed on a manual-review field and "
            "nobody was told |",
            "",
            "All three key on op **identity**, not value equality. The form's vocabularies are "
            "small (severity 1--5, three statuses), so two ops writing the same value is routine; "
            "a value-keyed oracle would both invent failures and hide real ones.",
            "",
            "## Results",
            "",
            "| arm | content lost | causal violations | disagreements swallowed | "
            "schedules with ≥1 failure |",
            "|---|---|---|---|---|",
        ]
        for arm in ARMS:
            t = res["totals"][arm]
            name = f"**{arm}**" if arm == "oplog" else arm
            lines.append(
                f"| {name} | {t['content_lost']} | {t['causal_violations']} | "
                f"{t['disagreements_swallowed']} | "
                f"{res['schedules_with_failure'][arm]}/{res['schedules']} |"
            )
        lines += ["", "## What each arm is", "", "| arm | design |", "|---|---|"]
        for arm in ARMS:
            lines.append(f"| `{arm}` | {ARM_DESCRIPTIONS[arm]} |")

        lines += ["", "## Where the loss lands, per field", "", "| arm | fields |", "|---|---|"]
        for arm in ARMS:
            pf = res["per_field_loss"][arm]
            cell = ", ".join(f"{k} ×{v}" for k, v in sorted(pf.items(), key=lambda x: -x[1]))
            lines.append(f"| `{arm}` | {cell or '—'} |")

        if res["examples"]:
            lines += ["", "## A concrete reverted correction", ""]
            for arm, ex in sorted(res["examples"].items()):
                lines.append(
                    f"- `{arm}` (seed {ex['seed']}): field `{ex['field']}` shows "
                    f"`{ex['reverted_to']}`, but `{ex['corrected_by']}` had already changed it "
                    f"to `{ex['correction']}` while looking at that exact value."
                )
        lines += [
            "",
            "## Is the comparison still discriminating?",
            "",
            "A table where nothing fails proves nothing about the winner, so each control",
            "arm is",
            "asserted to *still fail* the oracle it exists to fail. If an arm were",
            "accidentally",
            "fixed — or an oracle went blind — this check fails instead of quietly",
            "reporting a tie.",
            "",
            f"**{'holds' if res['expectations_held']['ok'] else 'BROKEN'}**",
        ]
        for p in res["expectations_held"]["problems"]:
            lines.append(f"- {p}")
        return "\n".join(lines) + "\n"

    # terminal
    lines.append(
        f"{res['schedules']} schedules · {res['devices']} devices · "
        f"{res['ops_created']} ops created, {res['ops_stored']} durable, "
        f"{res['ops_unsynced_at_end']} unsynced"
    )
    lines.append(f"{'arm':34s} {'lost':>6s} {'causal':>8s} {'swallowed':>11s}")
    for arm in ARMS:
        t = res["totals"][arm]
        lines.append(
            f"{arm:34s} {t['content_lost']:>6d} {t['causal_violations']:>8d} "
            f"{t['disagreements_swallowed']:>11d}"
        )
    lines.append("")
    lines.append(
        "discriminating: " + ("yes" if res["expectations_held"]["ok"] else "NO — see problems")
    )
    for p in res["expectations_held"]["problems"]:
        lines.append(f"  ! {p}")
    return "\n".join(lines)
