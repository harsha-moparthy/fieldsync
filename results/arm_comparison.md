# Arm comparison: four sync designs, the same offline edit schedules

200 pseudorandom schedules, 3 devices each with a
fixed clock skew, 40 interleaved edit/sync steps per
schedule. Every arm folds the **same** op log, so the only variable is the merge
design. Regenerate with `fieldsync arms --schedules 200 --write`.

## Durability (independent of arm)

- ops created by devices: **5942**
- ops durable on the server: **5942**
- still unsynced at end of schedule: **0**
- schedules that failed to converge: **0**
- conflicts surfaced to a human: **200**

## The three oracles

| oracle | what it catches |
|---|---|
| `content_lost` | an accumulating field (notes, tags, photos) dropped content — no policy in this system permits it |
| `causal_violations` | a correction was reverted: the value someone deliberately changed is what the field shows |
| `disagreements_swallowed` | two inspectors disagreed on a manual-review field and nobody was told |

All three key on op **identity**, not value equality. The form's vocabularies are small (severity 1--5, three statuses), so two ops writing the same value is routine; a value-keyed oracle would both invent failures and hide real ones.

## Results

| arm | content lost | causal violations | disagreements swallowed | schedules with ≥1 failure |
|---|---|---|---|---|
| **oplog** | 0 | 0 | 0 | 0/200 |
| record_lww | 1255 | 125 | 436 | 200/200 |
| field_wallclock | 1340 | 86 | 308 | 200/200 |
| field_hlc_lww_everywhere | 1338 | 0 | 279 | 200/200 |

## What each arm is

| arm | design |
|---|---|
| `oplog` | per-field ops, causal (HLC) order, declared per-field merge policy |
| `record_lww` | whole-record sync, newest record wins |
| `field_wallclock` | per-field, ordered by device wall-clock |
| `field_hlc_lww_everywhere` | per-field, causal order, but last-writer-wins on every field |

## Where the loss lands, per field

| arm | fields |
|---|---|
| `oplog` | — |
| `record_lww` | photo_ids ×445, notes ×423, defect_tags ×387 |
| `field_wallclock` | photo_ids ×483, notes ×446, defect_tags ×411 |
| `field_hlc_lww_everywhere` | photo_ids ×483, notes ×446, defect_tags ×409 |

## A concrete reverted correction

- `field_wallclock` (seed 4): field `gps` shows `{'accuracy_m': 57.3, 'lat': 37.840463, 'lon': -122.992789}`, but `dev-1` had already changed it to `{'accuracy_m': 37.8, 'lat': 37.195125, 'lon': -122.576269}` while looking at that exact value.
- `record_lww` (seed 2): field `inspector` shows `m.okafor`, but `dev-2` had already changed it to `j.reyes` while looking at that exact value.

## Is the comparison still discriminating?

A table where nothing fails proves nothing about the winner, so each control
arm is
asserted to *still fail* the oracle it exists to fail. If an arm were
accidentally
fixed — or an oracle went blind — this check fails instead of quietly
reporting a tie.

**holds**
