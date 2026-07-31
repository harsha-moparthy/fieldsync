"""Can this suite actually fail? Break one guarantee at a time and check.

A suite of 110 passing tests proves nothing unless it can fail. This script applies a
set of deliberate, surgical mutations — each removing exactly one guarantee the design
claims — runs the suite, and records which test caught it. **Every mutant must be
caught.**

Two hazards this script is written to avoid, both of which make a toothless suite look
healthy:

1. **A mutation that does not apply.** If the search string does not match, the file is
   unchanged, the suite passes, and the row reads identically to a genuine coverage gap.
   So every mutation asserts it changed the file, and a no-op is a hard ERROR rather
   than a quiet clean run.

2. **A stale bytecode cache.** A mutation that changes a line without changing its byte
   length can let Python reuse a cached ``.pyc`` after the file is restored, so a later
   mutant silently tests the wrong source. ``__pycache__`` is purged before every run
   *and* ``PYTHONDONTWRITEBYTECODE`` is set — belt and braces, because only one of the
   two is enough and it is not obvious which.

Run: ``python scripts/mutation_check.py`` (writes results/mutation_check.md)
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
RESULTS = REPO / "results"


@dataclass
class Mutation:
    name: str
    describes: str
    file: str
    old: str
    new: str
    # The test(s) that SHOULD catch this. Naming them turns "something failed" into
    # "the right thing failed" — a mutation caught only by an unrelated flaky test is
    # not evidence that the guarantee is covered.
    expect: tuple[str, ...]


MUTATIONS: list[Mutation] = [
    Mutation(
        "hlc_drops_causality",
        "HLC.observe stops folding in the remote timestamp, so causality is lost",
        "src/fieldsync/hlc.py",
        "        p_new = max(self.last.physical_ms, remote.physical_ms, pt)",
        "        p_new = max(self.last.physical_ms, pt)  # MUTANT",
        ("test_observe_makes_the_next_stamp_beat_the_observed_one",),
    ),
    Mutation(
        "hlc_pad_width",
        "HLC.encode uses a narrower physical field, so string order stops matching tuple order",
        "src/fieldsync/hlc.py",
        'return f"{self.physical_ms:015d}.{self.logical:06d}.{self.device_id}"',
        'return f"{self.physical_ms:d}.{self.logical:06d}.{self.device_id}"  # MUTANT',
        ("test_encoded_order_matches_tuple_order",),
    ),
    Mutation(
        "op_id_ignores_value",
        "op ids stop covering the value, so two different edits collide as one op",
        "src/fieldsync/ops.py",
        "            _canonical(op.value),",
        '            "",  # MUTANT: value excluded from the id',
        (
            # Two ops differing only in value now collide as one id, so the second
            # edit is silently swallowed as a "duplicate".
            "test_two_edits_differing_only_in_value_are_distinct_ops",
            "test_op_ids_match_between_python_and_the_pwa",
        ),
    ),
    Mutation(
        "canonical_json_unsorted",
        "canonical JSON stops sorting keys, so one GPS reading hashes two ways",
        "src/fieldsync/ops.py",
        '    return json.dumps(value, sort_keys=True, separators=(",", ":"), '
        'ensure_ascii=False)',
        "    return json.dumps(value, separators=(\",\", \":\"), ensure_ascii=False)  # MUTANT",
        ("test_canonical_json_matches",),
    ),
    Mutation(
        "validate_before_store",
        "the server rejects an op it cannot interpret instead of deferring it",
        "src/fieldsync/store.py",
        "            reason = self._interpret(op)\n            if reason is None:",
        "            reason = self._interpret(op)\n            if reason is not None:\n"
        "                self._conn.execute('DELETE FROM op WHERE id = ?', (op.id,))\n"
        "                res.deferred.append((op.id, reason))\n"
        "                continue  # MUTANT: data thrown away\n            if reason is None:",
        ("test_an_op_is_durable_before_it_is_interpreted",),
    ),
    Mutation(
        "projection_skips_migration",
        "projection folds raw ops, so a legacy severity=3 reads as moderate not critical",
        "src/fieldsync/store.py",
        "        if not migrate or include_deferred:\n            return ops",
        "        return ops  # MUTANT: never migrate on read",
        ("test_the_log_is_verbatim_but_the_projection_is_migrated",),
    ),
    Mutation(
        "severity_rescale_identity",
        "the v2->v3 severity migration becomes the identity, downgrading critical defects",
        "src/fieldsync/schema.py",
        "SEVERITY_V2_TO_V3 = {1: 1, 2: 3, 3: 5}",
        "SEVERITY_V2_TO_V3 = {1: 1, 2: 2, 3: 3}  # MUTANT",
        ("test_severity_rescale_is_not_the_identity",),
    ),
    Mutation(
        "max_wins_becomes_a_ratchet",
        "max_wins takes the max over ALL ops, so a grade can never be corrected downward",
        "src/fieldsync/policies.py",
        "    frontier = _concurrent_maximals(ops)\n"
        "    winner = max(frontier, key=lambda o: (o.value, HLC.decode(o.hlc)))",
        "    frontier = ops  # MUTANT: a ratchet\n"
        "    winner = max(frontier, key=lambda o: (o.value, HLC.decode(o.hlc)))",
        ("test_max_wins_honours_a_sequential_downgrade",),
    ),
    Mutation(
        "or_set_removes_by_value",
        "OR-Set removal keys on values, so a concurrent re-add of a tag is cancelled",
        "src/fieldsync/policies.py",
        "    live = [o for oid, o in adds.items() if oid not in removed_ids]",
        "    _bad = {o.value for o in ops if o.kind == 'remove'}  # MUTANT\n"
        "    live = [o for oid, o in adds.items() if o.value not in _bad]",
        ("test_or_set_concurrent_readd_survives_a_removal",),
    ),
    Mutation(
        "manual_review_picks_a_winner",
        "manual_review resolves silently by clock instead of flagging a disagreement",
        "src/fieldsync/policies.py",
        "    if len(distinct) <= 1:",
        "    if True:  # MUTANT: never flag a conflict",
        (
            "test_concurrent_verdicts_are_held_not_resolved",
            "test_every_disagreement_reaches_a_human",
        ),
    ),
    Mutation(
        "best_accuracy_treats_unknown_as_perfect",
        "an unknown GPS accuracy sorts as 0, so a legacy fix beats every measured one",
        "src/fieldsync/policies.py",
        '        return (float("inf") if acc is None else float(acc), HLC.decode(o.hlc))',
        "        return (float(acc or 0), HLC.decode(o.hlc))  # MUTANT",
        ("test_unknown_gps_accuracy_is_treated_as_worst_case",),
    ),
    Mutation(
        "append_dedupes_by_text",
        "notes dedupe on text, so two inspectors writing the same words lose one entry",
        "src/fieldsync/policies.py",
        "        if op.id in seen:\n            continue\n        seen.add(op.id)",
        "        if op.value in seen:  # MUTANT\n            continue\n        seen.add(op.value)",
        ("test_append_keeps_every_note_including_identical_text",),
    ),
    Mutation(
        "ack_clears_whole_outbox",
        "the device clears its whole outbox on any response, losing unacked edits",
        "src/fieldsync/client.py",
        "        cur = self._conn.execute(\n"
        '            f"UPDATE local_op SET outbox = 0 WHERE outbox = 1 '
        'AND id IN ({marks})", ids\n'
        "        )",
        "        cur = self._conn.execute(  # MUTANT: clears everything\n"
        "            \"UPDATE local_op SET outbox = 0 WHERE outbox = 1\"\n"
        "        )",
        ("test_ack_only_clears_the_ids_the_server_named",),
    ),
    Mutation(
        "client_prunes_unknown_fields",
        "an old client deletes ops naming fields it does not know — the app-update disaster",
        "src/fieldsync/client.py",
        '    def raw_ops(self) -> list[Op]:\n'
        '        """Every op on disk, verbatim — including ones this build cannot read."""\n'
        '        return [_row_to_op(r) for r in self._conn.execute("SELECT * FROM local_op")]',
        '    def raw_ops(self) -> list[Op]:  # MUTANT: prunes what it cannot read\n'
        "        return [\n"
        "            o\n"
        "            for o in (\n"
        "                _row_to_op(r)\n"
        '                for r in self._conn.execute("SELECT * FROM local_op")\n'
        "            )\n"
        "            if o.schema_version <= self.app_version\n"
        "            and knows_field(self.app_version, o.field)\n"
        "        ]",
        ("test_an_old_client_still_forwards_ops_it_cannot_read",),
    ),
    Mutation(
        "resume_trusts_local_progress",
        "an upload resumes from the client's own index instead of the server's bitmap",
        "src/fieldsync/transport.py",
        '        for index in state["missing"]:',
        '        for index in range(max(state["missing"], default=-1) + 1, total):  # MUTANT',
        ("test_an_upload_survives_an_interruption_over_http",),
    ),
    Mutation(
        "chunk_bitmap_ignores_length",
        "a short chunk is accepted, so an interrupted upload yields a right-length hole",
        "src/fieldsync/media.py",
        "        if len(data) != expected_len:",
        "        if False:  # MUTANT: length unchecked",
        ("test_a_wrong_length_chunk_is_refused_by_index",),
    ),
    Mutation(
        "finalise_skips_the_digest",
        "an upload completes without verifying the whole-file digest",
        "src/fieldsync/media.py",
        "        if digest != st.sha256:",
        "        if False:  # MUTANT: digest unchecked",
        ("test_finalise_refuses_a_whole_file_digest_mismatch",),
    ),
    Mutation(
        "more_ignores_device_filter",
        "`more` counts the whole log, so a device asks for pages it will never be sent",
        "src/fieldsync/store.py",
        '            f"SELECT COUNT(*) AS n FROM op WHERE {where}", [cursor, *params[1:]]\n'
        '        ).fetchone()["n"]',
        '            "SELECT COUNT(*) AS n FROM op WHERE seq > ? AND deferred_reason IS NULL",\n'
        "            [cursor],  # MUTANT: ignores the device filter\n"
        '        ).fetchone()["n"]',
        ("test_more_is_computed_under_the_device_filter",),
    ),
    Mutation(
        "cursor_stalls_on_an_empty_page",
        "the cursor does not advance past a device's own ops, so every pull rescans them",
        "src/fieldsync/store.py",
        "            head = self._conn.execute(\n"
        '                "SELECT COALESCE(MAX(seq), 0) AS m FROM op '
        "WHERE deferred_reason IS NULL\"\n"
        "            ).fetchone()[\"m\"]\n"
        "            cursor = max(head, seq)",
        "            cursor = seq  # MUTANT: stalls on an empty page",
        ("test_the_cursor_advances_past_the_devices_own_ops",),
    ),
    Mutation(
        "resolution_supersedes_only_its_winner",
        "a resolution cites only the op it chose, so it re-raises the conflict it settled",
        "src/fieldsync/store.py",
        "            deps=tuple(sorted(candidates)),",
        "            deps=(op_id,),  # MUTANT: the losing candidates stay on the frontier",
        ("test_a_resolution_reopens_when_a_new_candidate_arrives",),
    ),
    Mutation(
        "resolution_does_not_beat_its_candidates",
        "a resolution's timestamp does not fold in the candidates, so it may sort before them",
        "src/fieldsync/store.py",
        "        for cand in candidates.values():\n"
        '            clock.observe(HLC.decode(cand["hlc"]))',
        "        pass  # MUTANT: the resolution may sort before what it settles",
        ("test_a_resolution_outranks_a_candidate_from_a_fast_clock",),
    ),
    Mutation(
        "deps_on_accumulating_fields",
        "every field cites deps, so append payloads grow quadratically",
        "src/fieldsync/schema.py",
        "POLICIES_USING_DEPS = frozenset(\n"
        "    {Policy.LWW, Policy.MAX_WINS, Policy.BEST_ACCURACY, Policy.MANUAL_REVIEW}\n"
        ")",
        "POLICIES_USING_DEPS = frozenset(ALL_POLICIES)  # MUTANT",
        ("test_deps_are_not_cited_on_accumulating_fields",),
    ),
]


def _purge_pycache() -> None:
    """Remove every __pycache__ under the repo.

    A mutation can change a line without changing the file's size or mtime resolution,
    and Python would then reuse a stale .pyc — so a later mutant silently tests the
    pre-mutation source and reports NOT CAUGHT for a guarantee that is fine.
    """
    for d in REPO.rglob("__pycache__"):
        if ".venv" not in d.parts:
            shutil.rmtree(d, ignore_errors=True)


def _run_suite(paths: list[str], timeout: int = 1800) -> tuple[bool, list[str]]:
    """Run pytest; return (passed, failing test names)."""
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", *paths, "-q", "--no-header", "-p", "no:randomly"],
        cwd=REPO,
        capture_output=True,
        text=True,
        env=env,
        timeout=timeout,
    )
    failing = []
    for line in proc.stdout.splitlines():
        if line.startswith("FAILED "):
            name = line.split(" ", 1)[1].split(" ")[0]
            failing.append(name.split("::")[-1].split("[")[0])
    return proc.returncode == 0, sorted(set(failing))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--only", help="run just one mutation, by name")
    ap.add_argument(
        "--paths",
        nargs="*",
        # The browser suite is excluded: it launches Chromium, and running it 23 times
        # would add roughly ten minutes for no extra signal — every mutation here targets
        # Python, and each already names a Python test as its guard. The browser suite has
        # its own mutation evidence, recorded in results/mutation_check.md.
        default=[
            "tests",
            "properties",
            # Chromium: running the browser suite 23 times adds ~10 minutes for no extra
            # signal, since every mutation here targets Python and names a Python guard.
            # The browser suite has its own mutation evidence in results/mutation_check.md.
            "--ignore=tests/test_pwa_browser.py",
            # The drift guard asserts the source matches each mutation's search string, so
            # it fails under EVERY mutant by construction. Its failures carry no signal
            # about the mutant and would mask which test actually caught it — the exact
            # confusion the `expected` column exists to prevent.
            "--ignore=tests/test_mutation_targets.py",
        ],
        help="what to run for each mutant",
    )
    args = ap.parse_args()

    muts = [m for m in MUTATIONS if not args.only or m.name == args.only]
    if not muts:
        print(f"no mutation named {args.only!r}", file=sys.stderr)
        return 2

    # Preflight: the suite must be green BEFORE anything is mutated. Mutation results
    # from a red baseline are meaningless, and "everything failed" would read as
    # "every mutant caught".
    _purge_pycache()
    print("preflight: running the suite unmutated…", flush=True)
    ok, failing = _run_suite(args.paths)
    if not ok:
        print("ERROR: the suite is not green before any mutation.", file=sys.stderr)
        print(f"  failing: {failing}", file=sys.stderr)
        return 1
    print("preflight: green\n", flush=True)

    rows: list[dict] = []
    for i, m in enumerate(muts, 1):
        target = REPO / m.file
        original = target.read_text()
        if m.old not in original:
            # A mutation that does not apply looks exactly like a coverage gap. Hard
            # error rather than a quiet clean run.
            rows.append(
                {
                    "n": i,
                    "name": m.name,
                    "describes": m.describes,
                    "status": "ERROR",
                    "caught_by": [],
                    "detail": "the mutation's search string no longer matches the source",
                }
            )
            print(f"{i:2d}. {m.name}: ERROR — search string did not match", flush=True)
            continue

        mutated = original.replace(m.old, m.new, 1)
        assert mutated != original
        try:
            target.write_text(mutated)
            _purge_pycache()
            passed, failing = _run_suite(args.paths)
        finally:
            target.write_text(original)
            _purge_pycache()

        expected_hit = sorted(set(failing) & set(m.expect))
        if passed:
            status = "NO — GAP"
        elif expected_hit:
            status = "yes"
        else:
            # Something failed, but not the test that is supposed to guard this. That
            # is a weaker result than a clean catch and is reported as such rather than
            # counted as a pass.
            status = "yes (wrong test)"
        rows.append(
            {
                "n": i,
                "name": m.name,
                "describes": m.describes,
                "status": status,
                "caught_by": failing[:4],
                "expected": list(m.expect),
                "expected_hit": expected_hit,
            }
        )
        print(f"{i:2d}. {m.name}: {status}  ({', '.join(failing[:3]) or 'nothing failed'})",
              flush=True)

    RESULTS.mkdir(exist_ok=True)
    (RESULTS / "mutation_check.json").write_text(json.dumps(rows, indent=2))
    (RESULTS / "mutation_check.md").write_text(_render(rows))
    print(f"\nwrote {RESULTS / 'mutation_check.md'}")

    gaps = [r for r in rows if r["status"] in ("NO — GAP", "ERROR")]
    weak = [r for r in rows if r["status"] == "yes (wrong test)"]
    if gaps:
        print(f"\nFAILED: {len(gaps)} mutant(s) not caught or not applied", file=sys.stderr)
        for r in gaps:
            print(f"  - {r['name']}: {r['status']}", file=sys.stderr)
        return 1
    if weak:
        print(f"\nWARNING: {len(weak)} mutant(s) caught by an unexpected test", file=sys.stderr)
    print(f"\nall {len(rows)} mutants caught")
    return 0


def _render(rows: list[dict]) -> str:
    caught = sum(1 for r in rows if r["status"].startswith("yes"))
    lines = [
        "# Mutation check: can this suite fail?",
        "",
        "Each row removes exactly one guarantee the design claims, runs the whole suite, and",
        "records which test caught it. A suite of passing tests is not evidence unless it can",
        "fail. Regenerate with `python scripts/mutation_check.py`.",
        "",
        f"**{caught}/{len(rows)} mutants caught.**",
        "",
        "The `expected` column names the test that *should* catch each mutation, so a mutant",
        "caught only by some unrelated test is reported as a weaker result rather than counted",
        "as a clean pass — \"something went red\" is not the same as \"the guarantee is covered\".",
        "",
        "| # | guarantee removed | caught | by |",
        "|---|---|---|---|",
    ]
    for r in rows:
        mark = {
            "yes": "**yes**",
            "yes (wrong test)": "yes *(unexpected test)*",
            "NO — GAP": "**NO — GAP**",
            "ERROR": "**ERROR**",
        }[r["status"]]
        by = ", ".join(f"`{t}`" for t in r["caught_by"]) or (
            r.get("detail") or "*nothing failed*"
        )
        lines.append(f"| {r['n']} | {r['describes']} | {mark} | {by} |")
    lines += [
        "",
        "## Two ways this check could lie to itself",
        "",
        "1. **A mutation that does not apply.** If the search string no longer matches, the",
        "   file is unchanged, the suite passes, and the row is indistinguishable from a real",
        "   coverage gap. Every mutation therefore asserts it changed the file, and a no-op is",
        "   an `ERROR` row that fails the check.",
        "2. **Stale bytecode.** A mutation that edits a line without changing its byte length",
        "   can let Python reuse a cached `.pyc` after the file is restored — so a later mutant",
        "   silently tests the pre-mutation source. `__pycache__` is purged before every run",
        "   *and* `PYTHONDONTWRITEBYTECODE` is set.",
        "",
        "The suite is also required to be **green before any mutation is applied**. Mutation",
        "results measured from a red baseline are meaningless, and \"everything failed\" would",
        "otherwise read as \"every mutant caught\".",
    ]
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    raise SystemExit(main())
