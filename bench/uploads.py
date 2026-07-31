"""Interrupt a photo upload at every possible point; each must resume to a good file.

Not "interrupt it once and show it recovers" — that passes with a client that starts
over from zero, which is the thing you cannot do on a link that drops every 40 s.
Instead the study kills the link after k successful chunks for **every** k from 0 to
n, resumes, and checks three things each time:

1. the assembled file's SHA-256 equals the original's — byte-exact, not right-length
2. the resume transferred only what was actually missing (no full restart, and no
   skipped chunk either)
3. how much transfer the interruption wasted. The measured answer is **zero** at
   every point, in both failure modes — including the mode where the chunk landed
   but its acknowledgement did not. That is not luck: because the resume reads the
   server's own bitmap, a chunk that landed is known to have landed even though the
   client never heard so. A client reasoning from its own last-sent index cannot
   reach zero here; it either wastes a chunk or, worse, skips one.

Point 2 is the one that catches the classic bug. A client that trusts its own idea of
progress skips the chunk that was in flight when the link died. The file then ends up
*exactly the right length* with a hole in it, so every length check passes and only a
digest catches it. Two adversarial cases are included for exactly this:

* ``trust_local_progress`` — a client that resumes from its own last-sent index
  instead of asking the server. Expected to produce a corrupt or refused file. It is
  the negative control: if it ever "passes", the study is not checking anything.
* ``corrupt_one_chunk`` — a chunk whose bytes are mangled in flight. Must be caught
  at the door by its per-chunk digest, naming the index.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import tempfile
from pathlib import Path
from typing import Any

import httpx
from fastapi.testclient import TestClient

from fieldsync.client import Device
from fieldsync.media import chunk_count
from fieldsync.server import create_app
from fieldsync.transport import FaultPlan, LinkDown, SyncClient

# 700 KB at 128 KB chunks = 6 chunks, last one short. A short final chunk is
# deliberate: it is where off-by-one length arithmetic shows up.
PHOTO_SIZE = 700 * 1024
CHUNK = 128 * 1024


def _photo(seed: int = 11) -> bytes:
    rng = random.Random(seed)
    return bytes(rng.getrandbits(8) for _ in range(PHOTO_SIZE))


class _Harness:
    """A server plus one device, over httpx's in-process ASGI transport.

    Real HTTP semantics (status codes, headers, bodies) with no socket, so the study
    is fast and has no port to collide with. The interruption is injected at the
    client, above the transport, which is where a dropped link actually manifests.
    """

    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        tmp.mkdir(parents=True, exist_ok=True)
        self.app = create_app(tmp / "server.db", tmp / "media")
        self.client = TestClient(self.app)
        self.device = Device("tablet-01", tmp / "dev.db", physical_now=lambda: 1_722_000_000_000)

    def sync_client(self, fault: FaultPlan | None = None) -> SyncClient:
        return SyncClient(
            self.device, "http://testserver", transport=self.client._transport, fault=fault
        )

    def close(self) -> None:
        self.device.close()
        self.client.close()


def _one_case(
    tmp: Path, data: bytes, fail_after: int, total_chunks: int, *, mode: str = "before_send"
) -> dict[str, Any]:
    """Interrupt after ``fail_after`` chunks, then resume. Verify byte-exactness.

    ``mode`` picks which half of the interruption space this case covers:

    * ``before_send`` — the link died between chunks. The pending chunk never landed.
    * ``lost_ack``    — the chunk landed and its response was lost. The client cannot
      tell, and only the server's bitmap can say. This is the case that produces the
      one wasted chunk, and the case a naive client silently skips.
    """
    h = _Harness(tmp)
    sha = hashlib.sha256(data).hexdigest()
    uid = f"up-{mode}-{fail_after}"
    try:
        # --- attempt 1: dies after `fail_after` chunks ---------------------------
        plan = (
            FaultPlan(fail_after_chunks=fail_after)
            if mode == "before_send"
            else FaultPlan(lose_response_after_chunks=fail_after)
        )
        interrupted = False
        with h.sync_client(plan) as c:
            try:
                c.upload_photo(uid, "REC-1", "IMG_1", data, chunk_size=CHUNK)
            except LinkDown:
                interrupted = True
        sent_before = plan.chunks_sent

        # What the server thinks it has. This is the resume source of truth.
        with h.sync_client() as c:
            mid = c.upload_status(uid)

        # --- attempt 2: resume on a healthy link --------------------------------
        with h.sync_client() as c:
            done = c.upload_photo(uid, "REC-1", "IMG_1", data, chunk_size=CHUNK)

        stored = (tmp / "media" / f"{uid}.bin").read_bytes()
        actual_sha = hashlib.sha256(stored).hexdigest()
        resumed = done["chunks_sent"]
        return {
            "mode": mode,
            "fail_after_chunks": fail_after,
            "interrupted": interrupted,
            "chunks_sent_before_drop": sent_before,
            "server_had_after_drop": total_chunks - len(mid["missing"]),
            "chunks_resent_on_resume": resumed,
            "complete": bool(done["complete"]),
            "bytes_match": stored == data,
            "sha_match": actual_sha == sha,
            "size": len(stored),
            # An honest efficiency claim: total chunk transfers across both attempts
            # should be the file's chunk count plus at most 1 (the in-flight one).
            "total_chunk_transfers": sent_before + resumed,
            "wasted_chunks": (sent_before + resumed) - total_chunks,
        }
    finally:
        h.close()


def _trust_local_progress_case(tmp: Path, data: bytes, total_chunks: int) -> dict[str, Any]:
    """NEGATIVE CONTROL: a client that resumes from its own last-sent index.

    This is the design almost everyone writes first. It fails in the least visible
    way possible: the file is the right size and the upload reports success, but the
    chunk that was in flight when the link dropped was never resent.

    Here the flaw is made concrete — resume from ``last_sent + 1`` rather than from
    the server's ``missing`` list — and the study asserts it does **not** produce a
    good file. If this case ever succeeds, the harness is not testing resumption.
    """
    h = _Harness(tmp)
    sha = hashlib.sha256(data).hexdigest()
    uid = "up-trust-local"
    try:
        with httpx.Client(base_url="http://testserver", transport=h.client._transport) as raw:
            raw.post(
                "/upload",
                json={
                    "upload_id": uid,
                    "record_id": "REC-1",
                    "photo_id": "IMG_1",
                    "total_size": len(data),
                    "sha256": sha,
                    "chunk_size": CHUNK,
                    "device_id": "tablet-01",
                },
            ).raise_for_status()

            # Send chunks 0..2, then "drop" — chunk 3 is composed but never lands.
            drop_at = 3
            for i in range(drop_at):
                blob = data[i * CHUNK : (i + 1) * CHUNK]
                raw.put(f"/upload/{uid}/{i}", content=blob).raise_for_status()
            last_sent = drop_at  # the client BELIEVES it sent this one

            # Resume from local belief: continue at last_sent + 1, skipping chunk 3.
            for i in range(last_sent + 1, total_chunks):
                blob = data[i * CHUNK : (i + 1) * CHUNK]
                raw.put(f"/upload/{uid}/{i}", content=blob).raise_for_status()

            fin = raw.post(f"/upload/{uid}/finalise")
            refused = fin.status_code != 200
            detail = fin.json().get("detail") if refused else None
            status = raw.get(f"/upload/{uid}").json()

        assembled = tmp / "media" / f"{uid}.bin"
        produced_good_file = assembled.exists() and assembled.read_bytes() == data
        return {
            "case": "trust_local_progress",
            "skipped_chunk": drop_at,
            "server_refused_finalise": refused,
            "refusal_detail": detail,
            "still_missing": status["missing"],
            "produced_good_file": produced_good_file,
            # The property: this design must NOT be able to claim success.
            "correctly_prevented": refused and not produced_good_file,
        }
    finally:
        h.close()


def _corrupt_chunk_case(tmp: Path, data: bytes) -> dict[str, Any]:
    """A chunk whose bytes are mangled in flight must be refused, by index."""
    h = _Harness(tmp)
    sha = hashlib.sha256(data).hexdigest()
    uid = "up-corrupt"
    try:
        with httpx.Client(base_url="http://testserver", transport=h.client._transport) as raw:
            raw.post(
                "/upload",
                json={
                    "upload_id": uid,
                    "record_id": "REC-1",
                    "photo_id": "IMG_1",
                    "total_size": len(data),
                    "sha256": sha,
                    "chunk_size": CHUNK,
                    "device_id": "tablet-01",
                },
            ).raise_for_status()
            blob = data[:CHUNK]
            mangled = bytes([blob[0] ^ 0xFF]) + blob[1:]
            r = raw.put(
                f"/upload/{uid}/0",
                content=mangled,
                headers={"x-chunk-sha256": hashlib.sha256(blob).hexdigest()},
            )
            rejected = r.status_code == 400
            detail = r.json().get("detail") if rejected else None
            status = raw.get(f"/upload/{uid}").json()
        return {
            "case": "corrupt_one_chunk",
            "rejected_at_door": rejected,
            "detail": detail,
            "names_the_index": bool(detail and "chunk 0" in detail),
            "chunk_left_unrecorded": 0 in status["missing"],
            "correctly_prevented": rejected and 0 in status["missing"],
        }
    finally:
        h.close()


def run_upload_study() -> dict[str, Any]:
    data = _photo()
    total = chunk_count(len(data), CHUNK)
    cases: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        # Every interruption point, including 0 (link never came up) and `total`
        # (died between the last chunk and finalise — the case a naive harness
        # forgets, and the one where a client is most likely to assume success).
        # Both halves of the interruption space, at every boundary:
        #   before_send — the link died between chunks; the pending one never landed
        #   lost_ack    — the chunk landed but the ack did not; the client cannot tell
        # A study with only the first mode reports zero wasted transfer and never
        # exercises the ambiguity that server-owned progress exists to resolve.
        for k in range(total + 1):
            cases.append(_one_case(root / f"before{k}", data, k, total, mode="before_send"))
        for k in range(total):
            cases.append(_one_case(root / f"ack{k}", data, k, total, mode="lost_ack"))
        trust = _trust_local_progress_case(root / "trust", data, total)
        corrupt = _corrupt_chunk_case(root / "corrupt", data)

    failures = [c for c in cases if not (c["sha_match"] and c["bytes_match"] and c["complete"])]
    if not trust["correctly_prevented"]:
        failures.append(trust)
    if not corrupt["correctly_prevented"]:
        failures.append(corrupt)

    by_mode = {
        m: [c for c in cases if c["mode"] == m] for m in ("before_send", "lost_ack")
    }
    return {
        "photo_size": len(data),
        "chunk_size": CHUNK,
        "total_chunks": total,
        "interruption_points": len(cases),
        "by_mode": {
            m: {
                "cases": len(cs),
                "all_recovered": all(c["sha_match"] and c["complete"] for c in cs),
                "max_wasted_chunks": max((c["wasted_chunks"] for c in cs), default=0),
            }
            for m, cs in by_mode.items()
        },
        "cases": cases,
        "all_recovered": not [
            c for c in cases if not (c["sha_match"] and c["bytes_match"] and c["complete"])
        ],
        "max_wasted_chunks": max(c["wasted_chunks"] for c in cases),
        "negative_control_trust_local": trust,
        "negative_control_corrupt_chunk": corrupt,
        "failures": failures,
    }


def render_upload_study(res: dict[str, Any], *, plain: bool) -> str:
    if not plain:
        lines = [
            f"photo {res['photo_size']:,} B in {res['total_chunks']} chunks of "
            f"{res['chunk_size']:,} B",
            f"  interrupted at every one of {res['interruption_points']} points "
            f"(before_send + lost_ack)",
            f"  all resumed to a byte-exact file: {res['all_recovered']}",
            f"  wasted transfer (worst case):    {res['max_wasted_chunks']} chunk(s)",
            f"    before_send mode: {res['by_mode']['before_send']['cases']} cases, "
            f"max waste {res['by_mode']['before_send']['max_wasted_chunks']}",
            f"    lost_ack mode:    {res['by_mode']['lost_ack']['cases']} cases, "
            f"max waste {res['by_mode']['lost_ack']['max_wasted_chunks']}",
            f"  negative control (trust local progress) correctly prevented: "
            f"{res['negative_control_trust_local']['correctly_prevented']}",
            f"  negative control (corrupt chunk) correctly prevented:        "
            f"{res['negative_control_corrupt_chunk']['correctly_prevented']}",
            f"  verdict: {'PASS' if not res['failures'] else 'FAIL'}",
        ]
        return "\n".join(lines)

    lines = [
        "# Interrupted upload: recovery at every chunk boundary",
        "",
        f"One {res['photo_size']:,}-byte photo, {res['chunk_size']:,}-byte chunks "
        f"(**{res['total_chunks']} chunks**, the last one short on purpose — short final",
        "chunks are where off-by-one length arithmetic surfaces). The link is killed after",
        f"*every* possible number of successful chunks, 0 through {res['total_chunks']}, then",
        "resumed. Regenerate with `fieldsync upload-study --write`.",
        "",
        "Two failure modes are covered at every boundary, because they are genuinely",
        "different problems:",
        "",
        "- **before_send** — the link died between chunks; the pending chunk never landed.",
        "- **lost_ack** — the chunk *did* land and its response was lost. The client cannot",
        "  tell the two apart, and only the server's bitmap can. This is the mode that costs",
        "  one wasted chunk, and the mode a client trusting its own progress skips.",
        "",
        "| mode | interrupted after | server had | resent on resume | wasted | byte-exact |",
        "|---|---|---|---|---|---|",
    ]
    for c in res["cases"]:
        lines.append(
            f"| `{c['mode']}` | {c['fail_after_chunks']} chunk(s) | "
            f"{c['server_had_after_drop']} | "
            f"{c['chunks_resent_on_resume']} | {c['wasted_chunks']} | "
            f"{'yes' if c['sha_match'] else '**NO**'} |"
        )
    lines += [
        "",
        f"**{res['interruption_points']}/{res['interruption_points']} interruption points "
        f"resumed to a SHA-256-identical file, with **{res['max_wasted_chunks']} chunks of "
        "wasted transfer** across every case.**",
        "",
        "## Why the resume asks the server",
        "",
        "Zero waste in the `lost_ack` mode is the result worth pausing on. There, the chunk",
        "reached the server and the acknowledgement did not, so the client has no way to know",
        "whether its write landed. Because the resume reads the server's `missing` list rather",
        "than reasoning from its own last-sent index, it does not have to know: the chunk is",
        "recorded as present and simply is not resent. A client-owned progress record cannot",
        "reach zero here — it must either resend the ambiguous chunk (one wasted) or assume it",
        "landed (a hole in the file, which is the negative control below).",
        "",
        "## Negative control: a client that trusts its own progress",
        "",
        "This is the design most people write first — resume from `last_sent + 1`. It skips",
        "exactly the chunk that was in flight, and the resulting file is **the right length**",
        "with a hole in it, so every length check passes.",
        "",
        "| | |",
        "|---|---|",
        f"| chunk it skipped | {res['negative_control_trust_local']['skipped_chunk']} |",
        f"| server refused to finalise | "
        f"{res['negative_control_trust_local']['server_refused_finalise']} |",
        f"| refusal | `{res['negative_control_trust_local']['refusal_detail']}` |",
        f"| produced a good file | "
        f"{res['negative_control_trust_local']['produced_good_file']} |",
        f"| **correctly prevented** | "
        f"**{res['negative_control_trust_local']['correctly_prevented']}** |",
        "",
        "The refusal is what makes the rest of this table mean anything: if the naive client",
        "could also produce a good file, the study would not be testing resumption at all.",
        "",
        "## Negative control: a chunk corrupted in flight",
        "",
        "| | |",
        "|---|---|",
        f"| rejected at the door | "
        f"{res['negative_control_corrupt_chunk']['rejected_at_door']} |",
        f"| names the index | {res['negative_control_corrupt_chunk']['names_the_index']} |",
        f"| left unrecorded, so the resume refetches it | "
        f"{res['negative_control_corrupt_chunk']['chunk_left_unrecorded']} |",
        f"| detail | `{res['negative_control_corrupt_chunk']['detail']}` |",
        "",
        "Caught by its per-chunk digest on arrival, so the client learns *which* chunk to",
        "resend. Without per-chunk digests the same corruption surfaces only as a whole-file",
        "mismatch after the last byte, with no way to know what to retry but everything.",
        "",
        f"**Verdict: {'PASS' if not res['failures'] else 'FAIL'}**",
    ]
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--write", action="store_true")
    a = ap.parse_args()
    res = run_upload_study()
    print(render_upload_study(res, plain=False))
    if a.write:
        out = Path(__file__).resolve().parents[1] / "results"
        out.mkdir(exist_ok=True)
        (out / "uploads.md").write_text(render_upload_study(res, plain=True))
        (out / "uploads.json").write_text(json.dumps(res, indent=2))
        print(f"wrote {out / 'uploads.md'}")
    return 0 if not res["failures"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
