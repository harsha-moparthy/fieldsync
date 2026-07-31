# Schema-version negotiation: three app versions, one backend

Crews update when they happen to have signal, so a fleet is always running a mix of
versions. Here: tablets on app v1, v2 and v3 all syncing into a v3
server, plus two ops the server cannot interpret at all. Regenerate with
`fieldsync migration-study --write`.

| | |
|---|---|
| ops created by devices | 11 |
| uninterpretable ops added (future schema, unknown field) | 2 |
| **ops durable in the log** | **13** |
| of those, deferred (stored, awaiting a build that understands them) | 2 |

## The three silent failures, each checked

| # | failure it would cause | check | result |
|---|---|---|---|
| 1 | a v1 field rename (`remarks`→`notes`) drops the old entry | the 1998 remark is in the merged notes | **True** |
| 2 | a legacy `severity=3` (that scale's **maximum**) reads as "moderate" on the new 1--5 scale | merged severity is 5 | **True** |
| 3 | a migrated GPS fix with *unknown* accuracy beats a measured 4 m fix | the 4 m fix wins | **True** |

Failure 2 is the one worth dwelling on. Nothing errors, no type is violated, and the
record still validates — a critical defect has simply been downgraded to moderate by
a schema change. The only thing that catches it is asserting the *value*, which is why
the negative control below exists.

## Forward compatibility: the server never refuses data

| situation | expected | result |
|---|---|---|
| a crew updated ahead of the backend and sends v4 ops | stored | **True** |
| | deferred, not rejected | **True** |
| | kept out of projection until understood | **True** |
| an op names a field this build has never heard of | deferred | **True** |
| | reason recorded | `unknown-field: "unknown field 'thermal_delta_c' in schema v3"` |

A 400 here would be unrecoverable: the device has already cleared that op from its
outbox on the strength of the response.

## Backward compatibility: an old client must not delete what it cannot read

| | |
|---|---|
| the v1 tablet holds every op, including v3-only ones | **True** |
| it *shows* a partial record (no `defect_tags`) | **True** |
| it still forwards the ops it cannot read | **True** |
| it is shown severity on **its own** 1--3 scale, not the server's 1--5 | **True** (=3) |
| it ignores severity ops written on newer scales | **True** |

The last two rows matter as much as the others: handing a v1 tablet a `5` on a scale
whose maximum is `3` would put an out-of-range value in front of an inspector.

How that is achieved is worth being precise about, because it is a *restriction*, not
a clever mapping. Migrations run **forward only**. A v1 device migrates the ops it can
(v1 ops, into v1) and simply does not display the rest — there is no defensible way to
translate a v3 grade of 5 onto a scale it was never written for, so the system does not
guess. The v1 tablet therefore shows a *partial* record: its own grades, correctly, and
nothing it cannot interpret. The ops it hides are still on its disk and still forwarded
on, which is the difference between a partial view and data loss.

## Negative control: the same log folded with migration off

| | severity |
|---|---|
| migrated (correct) | **5** |
| no migration | 3 |
| control produced a **wrong** value | **True** |

If turning migration off changed nothing, this study would be asserting a tautology.
It changes the answer, so the assertion has teeth.

## Reproject is idempotent

`reproject` examined 2 deferred op(s) and recovered
0 — correct, because this build's understanding did not
change. On a real deploy that adds the field or raises the version, those same ops
become part of state with no action from the devices, which may still be offline.

**Verdict: PASS**
