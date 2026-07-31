"""Every mutation in scripts/mutation_check.py must still match its target source.

The mutation check itself reports a non-matching search string as an ERROR, but only
when someone runs it — which is after CI has already gone green on a refactor that
silently unhooked half the mutations. This test moves that detection into the ordinary
suite, so a rename breaks the build immediately instead of leaving the evidence stale.

The failure it prevents is specifically the misleading kind: a mutation that does not
apply leaves the file unchanged, the suite passes, and the row reads exactly like a
genuine coverage gap.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))

from mutation_check import MUTATIONS  # noqa: E402


def test_every_mutation_still_matches_its_target() -> None:
    stale = []
    for m in MUTATIONS:
        src = (REPO / m.file).read_text()
        if m.old not in src:
            stale.append(f"{m.name} → {m.file}")
    assert not stale, (
        "these mutations no longer match their target source, so they would silently "
        f"report a coverage gap: {stale}"
    )


def test_every_mutation_actually_changes_the_file() -> None:
    """A mutation whose `new` equals its `old` would be a no-op that always 'passes'."""
    for m in MUTATIONS:
        assert m.old != m.new, f"{m.name} is a no-op mutation"
        src = (REPO / m.file).read_text()
        assert src.replace(m.old, m.new, 1) != src, f"{m.name} does not change the file"


def test_every_mutation_names_the_test_that_should_catch_it() -> None:
    """"Something failed" is not evidence; the *right* thing must fail."""
    for m in MUTATIONS:
        assert m.expect, f"{m.name} does not name an expected test"


def test_the_expected_tests_exist() -> None:
    """A mutation expecting a renamed test would report 'caught by the wrong test'."""
    names = set()
    for d in ("tests", "properties"):
        for f in (REPO / d).glob("test_*.py"):
            for line in f.read_text().splitlines():
                if line.startswith("def test_"):
                    names.add(line[4:].split("(")[0])
    missing = {t for m in MUTATIONS for t in m.expect} - names
    assert not missing, f"mutations expect tests that do not exist: {sorted(missing)}"
