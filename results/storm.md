# Reconnection storm: 20 devices come back at once

20 devices, 15 form-fills each (**1500** ops) accumulated with no connectivity, then all
reconnecting inside the same moment against one uvicorn server over real HTTP.
Regenerate with `fieldsync storm --devices 20 --write`.

Timings are wall-clock on one machine and are **not** a committed pass/fail
threshold — CI asserts only the 60.0 s bound. Measured on:
`Darwin arm64, Python 3.12.13`.

| measure | result |
|---|---|
| time to full convergence | **1.535 s** (bound 60.0 s) |
| push phase alone | 0.845 s |
| slowest single device | 0.839 s |
| fastest single device | 0.197 s |
| sync round trips total | 20 |
| ops durable on server | **1500/1500** |
| ops still unsynced | **0** |
| ops deferred | 0 |
| records touched | 21 (19 private + 1 contended) |
| devices that failed to drain | 0 |
| devices diverged from server | 0 |
| **serial control** — same work, one device at a time | 2.159 s |
| speedup from concurrency | **1.41×** |

## Why the serial control is here

"20 devices converged in 1.535 s" has no denominator on its own. Running the identical
workload one device at a time gives one: if the concurrent run were no faster, the
storm would be fully serialised behind the write lock and the headline would be a
statement about disk speed rather than about handling contention.

## Why timing alone would be a worthless number

A storm that finishes quickly by dropping ops is the fastest possible result. So the
bound is only credited alongside three assertions checked after the run:

- every op the devices created is durable on the server (1500 = 1500)
- every device's outbox is empty (0 pending)
- every device's projection is byte-identical to the server's, for every record

**Verdict: PASS**

## The contended record

`REC-SHARED` is written by all 20 devices concurrently — notes (append), defect tags
(OR-Set) and severity (max-wins over the concurrent frontier). It is the case where a
record-granular sync would lose 19 of every 20 snapshots.
