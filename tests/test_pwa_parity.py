"""The PWA and the Python client must agree on op identity and HLC encoding.

This is the highest-value test in the suite relative to its size, because the failure
it guards against is completely silent. `pwa/app.js` reimplements the HLC format and
the op-id hash in JavaScript, since a browser cannot import the Python module. If the
two drift — a different field order, a different canonical JSON, a different pad width
— then:

* every retry from a browser becomes a *new* op instead of a duplicate, so one note
  appears three times in an inspection report after a flaky reconnect, and
* the causal `deps` a browser cites match nothing on the server, so its sequential
  edits all look concurrent and manufacture conflicts.

Neither shows up in a test of either half alone. Both are caught here by running the
JS against Node and comparing digests byte-for-byte with Python's.

Skipped (not silently passed) if Node is unavailable. A skip is visible; a vacuous
pass is not — see the sibling lesson about grepping for failure output.
"""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from fieldsync.hlc import HLC
from fieldsync.ops import Op

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node is not installed")

# The cases are chosen to break a sloppy port: unicode, a nested object whose keys are
# out of order, an empty string, a float that formats differently in the two languages,
# multiple deps needing a sort, and a device id containing dots.
CASES = [
    {
        "record_id": "BR-1042",
        "field": "notes",
        "kind": "append",
        "value": "spalling on pier 2",
        "hlc": "000001722000000001.000000.pwa-abc123",
        "device_id": "pwa-abc123",
        "schema_version": 3,
        "deps": [],
        "removes": [],
    },
    {
        "record_id": "BR-1042",
        "field": "gps",
        "kind": "set",
        # Keys deliberately NOT in sorted order: canonicalisation must fix this, or the
        # same reading hashes two ways depending on which client sent it.
        "value": {"lon": -122.478, "accuracy_m": 45.5, "lat": 37.812},
        "hlc": "000001722000000002.000003.pwa-abc123",
        "device_id": "pwa-abc123",
        "schema_version": 3,
        "deps": ["ffff0000", "0000ffff", "aaaa1111"],  # unsorted, must be sorted
        "removes": [],
    },
    {
        "record_id": "CV-88",
        "field": "notes",
        "kind": "append",
        "value": "läsion an der brücke — 30% ✓",  # non-ascii, must not be escaped away
        "hlc": "000001722000000003.000000.tablet.okafor.v2",  # dots in the device id
        "device_id": "tablet.okafor.v2",
        "schema_version": 3,
        "deps": [],
        "removes": [],
    },
    {
        "record_id": "BR-1042",
        "field": "defect_tags",
        "kind": "remove",
        "value": "corrosion",
        "hlc": "000001722000000004.000012.pwa-abc123",
        "device_id": "pwa-abc123",
        "schema_version": 3,
        "deps": [],
        "removes": ["bbbb2222", "1111aaaa"],
        # A remove carrying `removes` — the OR-Set path, where a mismatch would make a
        # removal retract nothing on the server.
    },
    {
        "record_id": "BR-1042",
        "field": "severity",
        "kind": "set",
        "value": 5,
        "hlc": "000000000000000.000000.a",
        "device_id": "a",
        "schema_version": 1,
        "deps": [],
        "removes": [],
    },
    {
        "record_id": "BR-1042",
        "field": "meter_reading",
        "kind": "set",
        "value": 12.5,  # a float; JSON.stringify and json.dumps must agree
        "hlc": "000001722000000005.000000.a",
        "device_id": "a",
        "schema_version": 3,
        "deps": [],
        "removes": [],
    },
    {
        "record_id": "BR-1042",
        "field": "asset_id",
        "kind": "set",
        "value": "",  # empty string, not None
        "hlc": "000001722000000006.000000.a",
        "device_id": "a",
        "schema_version": 3,
        "deps": [],
        "removes": [],
    },
]

# Reuses `pwa/app.js`'s own `canonical` and `opId` by importing the file text and
# evaluating it in Node — so this tests the shipped code, not a retyped copy of it.
# (A hand-transcribed second implementation would be testing my memory of app.js.)
NODE_HARNESS = r"""
const fs = require('fs');
const crypto = require('crypto');
const src = fs.readFileSync(process.argv[2], 'utf8');

// app.js is written for the browser: it calls `boot()` at load and uses
// crypto.subtle / indexedDB / document. Rather than stub a DOM, extract the two pure
// functions under test by name and evaluate only those. If either is renamed or
// removed, this throws instead of silently testing nothing.
function extract(name) {
  // Matches `function f(` and `async function f(`. Capturing the `async` keyword
  // matters: opId awaits crypto.subtle, so dropping it yields a SyntaxError rather
  // than a wrong answer — loud, but only because it is matched deliberately.
  const re = new RegExp(`(async\\s+)?function ${name}\\(`);
  const m = re.exec(src);
  if (!m) throw new Error(`app.js no longer defines ${name}() — parity test is stale`);
  const start = m.index;
  let depth = 0, i = src.indexOf('{', start);
  for (; i < src.length; i++) {
    if (src[i] === '{') depth++;
    else if (src[i] === '}') { depth--; if (depth === 0) break; }
  }
  return src.slice(start, i + 1);
}

const canonicalSrc = extract('canonical');
const opIdSrc = extract('opId');
const encodeSrc = extract('encodeHLC');
const padSrc = extract('pad');

const mod = new Function(
  'crypto', 'TextEncoder',
  `${padSrc}\n${encodeSrc}\n${canonicalSrc}\n${opIdSrc}\n` +
  'return { canonical, opId, encodeHLC, pad };'
)({ subtle: crypto.webcrypto.subtle }, TextEncoder);

(async () => {
  const cases = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));
  const out = [];
  for (const c of cases) {
    out.push({
      id: await mod.opId(c),
      canonical_value: mod.canonical(c.value),
      hlc: mod.encodeHLC(
        parseInt(c.hlc.split('.')[0], 10),
        parseInt(c.hlc.split('.')[1], 10),
        c.device_id,
      ),
    });
  }
  process.stdout.write(JSON.stringify(out));
})().catch((e) => { process.stderr.write(String(e && e.stack || e)); process.exit(1); });
"""


@pytest.fixture(scope="module")
def js_results(tmp_path_factory) -> list[dict]:
    tmp = tmp_path_factory.mktemp("parity")
    harness = tmp / "harness.js"
    harness.write_text(NODE_HARNESS)
    cases_file = tmp / "cases.json"
    cases_file.write_text(json.dumps(CASES, ensure_ascii=False))
    app_js = __import__("pathlib").Path(__file__).resolve().parents[1] / "pwa" / "app.js"
    proc = subprocess.run(
        [NODE, str(harness), str(app_js), str(cases_file)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    # A non-zero exit must fail the test, not yield an empty list that vacuously passes.
    assert proc.returncode == 0, f"node harness failed:\n{proc.stderr}"
    results = json.loads(proc.stdout)
    assert len(results) == len(CASES), "the harness did not evaluate every case"
    return results


def test_op_ids_match_between_python_and_the_pwa(js_results) -> None:
    """The guarantee that makes retransmission from a browser idempotent."""
    for case, js in zip(CASES, js_results, strict=True):
        py = Op.from_json({**case, "id": None}).id
        assert py == js["id"], (
            f"op id mismatch on {case['field']}={case['value']!r}:\n"
            f"  python: {py}\n  pwa:    {js['id']}\n"
            "A browser's retry would be stored as a NEW op, duplicating the edit."
        )


def test_canonical_json_matches(js_results) -> None:
    """Same canonical form for the value, including key order and unicode."""
    from fieldsync.ops import _canonical

    for case, js in zip(CASES, js_results, strict=True):
        assert _canonical(case["value"]) == js["canonical_value"], (
            f"canonical JSON differs for {case['value']!r}"
        )


def test_hlc_encoding_matches(js_results) -> None:
    """Identical pad widths, so browser stamps sort correctly in the server's log."""
    for case, js in zip(CASES, js_results, strict=True):
        decoded = HLC.decode(case["hlc"])
        expected = HLC(decoded.physical_ms, decoded.logical, case["device_id"]).encode()
        assert expected == js["hlc"], f"HLC encoding differs: {expected} vs {js['hlc']}"


def test_the_pwa_declares_the_same_deps_policies() -> None:
    """The set of fields that carry `deps` must match, or causality diverges by client.

    If the PWA cited deps on an accumulating field, its payloads would grow
    quadratically; if it omitted them on a supersede field, its corrections would look
    concurrent and would stop winning. Compared as sets rather than by eyeballing both
    files.
    """
    import re
    from pathlib import Path

    from fieldsync.schema import POLICIES_USING_DEPS

    app_js = (Path(__file__).resolve().parents[1] / "pwa" / "app.js").read_text()
    m = re.search(r"const DEPS_POLICIES = new Set\(\[(.*?)\]\)", app_js, re.S)
    assert m, "pwa/app.js no longer declares DEPS_POLICIES — parity test is stale"
    js_policies = set(re.findall(r"'([a-z_]+)'", m.group(1)))
    assert js_policies == set(POLICIES_USING_DEPS), (
        f"deps policies diverged — python: {sorted(POLICIES_USING_DEPS)}, "
        f"pwa: {sorted(js_policies)}"
    )


def test_the_pwa_knows_every_policy_the_schema_defines() -> None:
    """A policy the PWA does not implement would render as a blank, uneditable field."""
    import re
    from pathlib import Path

    from fieldsync.schema import FIELDS_V3

    app_js = (Path(__file__).resolve().parents[1] / "pwa" / "app.js").read_text()
    handled = set(re.findall(r"case '([a-z_]+)':", app_js))
    needed = {f.policy for f in FIELDS_V3}
    missing = needed - handled
    assert not missing, f"pwa/app.js does not implement merge for: {sorted(missing)}"
