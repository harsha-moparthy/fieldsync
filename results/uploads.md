# Interrupted upload: recovery at every chunk boundary

One 716,800-byte photo, 131,072-byte chunks (**6 chunks**, the last one short on purpose — short final
chunks are where off-by-one length arithmetic surfaces). The link is killed after
*every* possible number of successful chunks, 0 through 6, then
resumed. Regenerate with `fieldsync upload-study --write`.

Two failure modes are covered at every boundary, because they are genuinely
different problems:

- **before_send** — the link died between chunks; the pending chunk never landed.
- **lost_ack** — the chunk *did* land and its response was lost. The client cannot
  tell the two apart, and only the server's bitmap can. This is the mode that costs
  one wasted chunk, and the mode a client trusting its own progress skips.

| mode | interrupted after | server had | resent on resume | wasted | byte-exact |
|---|---|---|---|---|---|
| `before_send` | 0 chunk(s) | 0 | 6 | 0 | yes |
| `before_send` | 1 chunk(s) | 1 | 5 | 0 | yes |
| `before_send` | 2 chunk(s) | 2 | 4 | 0 | yes |
| `before_send` | 3 chunk(s) | 3 | 3 | 0 | yes |
| `before_send` | 4 chunk(s) | 4 | 2 | 0 | yes |
| `before_send` | 5 chunk(s) | 5 | 1 | 0 | yes |
| `before_send` | 6 chunk(s) | 6 | 0 | 0 | yes |
| `lost_ack` | 0 chunk(s) | 1 | 5 | 0 | yes |
| `lost_ack` | 1 chunk(s) | 2 | 4 | 0 | yes |
| `lost_ack` | 2 chunk(s) | 3 | 3 | 0 | yes |
| `lost_ack` | 3 chunk(s) | 4 | 2 | 0 | yes |
| `lost_ack` | 4 chunk(s) | 5 | 1 | 0 | yes |
| `lost_ack` | 5 chunk(s) | 6 | 0 | 0 | yes |

**13/13 interruption points resumed to a SHA-256-identical file, with **0 chunks of wasted transfer** across every case.**

## Why the resume asks the server

Zero waste in the `lost_ack` mode is the result worth pausing on. There, the chunk
reached the server and the acknowledgement did not, so the client has no way to know
whether its write landed. Because the resume reads the server's `missing` list rather
than reasoning from its own last-sent index, it does not have to know: the chunk is
recorded as present and simply is not resent. A client-owned progress record cannot
reach zero here — it must either resend the ambiguous chunk (one wasted) or assume it
landed (a hole in the file, which is the negative control below).

## Negative control: a client that trusts its own progress

This is the design most people write first — resume from `last_sent + 1`. It skips
exactly the chunk that was in flight, and the resulting file is **the right length**
with a hole in it, so every length check passes.

| | |
|---|---|
| chunk it skipped | 3 |
| server refused to finalise | True |
| refusal | `upload up-trust-local is missing 1 chunk(s): [3]` |
| produced a good file | False |
| **correctly prevented** | **True** |

The refusal is what makes the rest of this table mean anything: if the naive client
could also produce a good file, the study would not be testing resumption at all.

## Negative control: a chunk corrupted in flight

| | |
|---|---|
| rejected at the door | True |
| names the index | True |
| left unrecorded, so the resume refetches it | True |
| detail | `chunk 0 digest mismatch` |

Caught by its per-chunk digest on arrival, so the client learns *which* chunk to
resend. Without per-chunk digests the same corruption surfaces only as a whole-file
mismatch after the last byte, with no way to know what to retry but everything.

**Verdict: PASS**
