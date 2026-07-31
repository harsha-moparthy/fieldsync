"""Run the CI workflow's steps locally, verbatim from the YAML.

Nothing here restates what CI does. It parses ``.github/workflows/sync-gate.yml``,
takes each step's ``run`` block as written, and executes it — so "it passes locally" is
a statement about the real workflow rather than about a retyped copy of it. A
hand-transcribed checklist tests your memory of CI, not CI.

``uv run X`` is rewritten to ``.venv/bin/X`` since the venv already exists; that
substitution and skipping ``uv sync`` are the only changes.

    python scripts/ci_local.py            # every run step, in order
    python scripts/ci_local.py --list     # what would run
    python scripts/ci_local.py --from 6   # resume at step 6
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
WORKFLOW = REPO / ".github/workflows/sync-gate.yml"
VENV_BIN = REPO / ".venv/bin"


def parse_steps(text: str) -> list[tuple[str, str]]:
    """Extract (name, run) for every step that has a ``run`` block.

    Deliberately a text parse rather than a YAML load: the point is to execute the exact
    characters the workflow contains, and a YAML round-trip could normalise something
    (block scalars, escapes) so that what runs locally is subtly not what runs in CI.
    """
    steps: list[tuple[str, str]] = []
    body = text.split("    steps:\n", 1)[1]
    for block in re.split(r"\n      - ", body):
        if "run:" not in block:
            continue  # `uses:` steps have nothing to run
        m = re.search(r"^\s*name:\s*(.+)$", block, re.M)
        name = m.group(1).strip() if m else "(unnamed)"
        raw = block.split("run:", 1)[1]
        if raw.lstrip().startswith("|"):
            lines = raw.lstrip()[1:].split("\n")
            indents = [len(ln) - len(ln.lstrip()) for ln in lines if ln.strip()]
            pad = min(indents) if indents else 0
            cmd = "\n".join(ln[pad:] if len(ln) >= pad else ln for ln in lines).strip("\n")
        else:
            cmd = raw.strip()
        steps.append((name, cmd))
    return steps


def localize(cmd: str) -> str:
    """Point `uv run X` at the existing venv. The only rewrite applied."""
    if cmd.strip().startswith("uv sync"):
        return "true  # already synced locally"
    # `uv run pytest` -> `<venv>/bin/pytest`. The trailing space is consumed so the
    # binary path and its name join without one.
    return re.sub(r"\buv run\s+", f"{VENV_BIN}/", cmd)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--list", action="store_true", help="print the steps and exit")
    ap.add_argument("--from", dest="start", type=int, default=1, help="resume at this step")
    args = ap.parse_args()

    if not WORKFLOW.exists():
        print(f"no workflow at {WORKFLOW}", file=sys.stderr)
        return 2
    steps = parse_steps(WORKFLOW.read_text())
    if not steps:
        # An empty parse would make this script exit 0 having run nothing, which reads
        # as a pass. Fail instead.
        print("parsed zero run steps from the workflow — the parser is broken", file=sys.stderr)
        return 2

    if args.list:
        for i, (name, cmd) in enumerate(steps, 1):
            print(f"{i:2d}. {name}")
            print("      " + localize(cmd).replace("\n", "\n      "))
        return 0

    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    failed: list[str] = []
    for i, (name, cmd) in enumerate(steps, 1):
        if i < args.start:
            print(f"[{i:2d}/{len(steps)}] SKIP  {name}")
            continue
        print(f"\n[{i:2d}/{len(steps)}] {name}\n{'-' * 72}", flush=True)
        proc = subprocess.run(localize(cmd), shell=True, cwd=REPO, env=env)
        if proc.returncode != 0:
            print(f"\n>>> step {i} FAILED (exit {proc.returncode}): {name}", file=sys.stderr)
            failed.append(f"{i}. {name}")
            break  # CI stops at the first failure; so does this

    print()
    if failed:
        print("FAILED: " + "; ".join(failed), file=sys.stderr)
        return 1
    print(f"all {len(steps) - args.start + 1} step(s) passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
