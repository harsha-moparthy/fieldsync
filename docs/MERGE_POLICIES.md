# Merge policies: what each field does under conflict, and why

The decision this document records is not "which CRDT" — it is **which field gets which
conflict behaviour, and who decided**. Every field on the inspection form declares its
policy in `src/fieldsync/schema.py` with a rationale attached, and a test asserts the
rationale exists, because a field whose merge behaviour was *defaulted* rather than
*decided* is the failure this project is about.

The default everywhere is last-writer-wins, and the problem with it is not that it is
wrong — for two of these nine fields it is exactly right. The problem is that it is
**silent**. The losing inspector's reading is simply gone, with no record that there was
ever a disagreement, and nobody finds out.

## The nine fields

| field | policy | conflict outcome | why this and not last-writer-wins |
|---|---|---|---|
| `asset_id` | `lww` | latest causal write | Two devices disagreeing means one typed the wrong asset. The later correction is intended, and the earlier value is still in the oplog. |
| `inspector` | `lww` | latest causal write | There is no sense in which two people are both "the" inspector of a filing. |
| `status` | `manual_review` | **both held, a human picks** | Pass/fail is the *output* of the inspection. Resolving a professional disagreement by clock is indefensible — a bridge does not pass because one tablet's NTP was ahead. |
| `severity` | `max_wins` | worse grade wins *among concurrent writes* | Over-reporting costs a follow-up visit; under-reporting costs a structural failure. But a *sequential* downgrade by someone who saw the higher grade is honoured. |
| `meter_reading` | `manual_review` | **both held** | Two numbers for one gauge means someone misread it. Picking by timestamp manufactures precision that was never there. |
| `notes` | `append` | every entry kept, causal order | Every line is somebody's observation. None can be dropped. |
| `defect_tags` | `or_set` | union, minus observed removals | Tags are added *and* genuinely removed. Observed-remove keeps a concurrent re-add. |
| `photo_ids` | `g_set` | union, never shrinks | A photo that was taken was taken. No merge can orphan an uploaded attachment. |
| `gps` | `best_accuracy` | smallest radius wins | A 60 m fix under canopy must not overwrite a 4 m fix from ten minutes earlier. |

## The three policies with a subtlety worth the words

### `max_wins` must not become a ratchet

The obvious implementation is `max` over every op the field ever had. It is wrong, and
the way it is wrong is worse than the problem it solves: once anyone records severity 5,
**nobody can ever correct it down**, because the fold keeps rediscovering the 5. An
inspector who mistyped a grade has no way to fix it.

So the max is taken only over the **concurrent frontier** — the ops nobody superseded:

- two inspectors who never saw each other write 5 and 3 → **5** (worse grade wins)
- an inspector who *saw* the 5 and wrote 3 → **3** (a considered correction stands)

Distinguishing those two cases requires knowing whether an edit *observed* another, which
is what `deps` is for. It cannot be derived from timestamps: with a total order, a
concurrent op can still carry a smaller timestamp, and mistaking that for "was observed"
would silently discard it.

### `or_set` must remove *observations*, not *values*

The natural implementation keeps a set of removed **values**. It loses data in the one
case that matters most:

1. Inspector A tags `corrosion`, then retracts it — wrong asset.
2. Inspector B, offline and unaware, independently observes corrosion and tags it.
3. They sync.

With value-keyed removal, A's retraction cancels B's tag too. B's *observation* vanished
because of a decision B never saw — a reported defect, silently dropped.

Observed-remove tracks the **op ids** a removal saw. A's removal retracts A's addition,
B's survives, and under-reporting a defect — the worse error — does not happen.

### `best_accuracy` must treat "unknown" as worst, not best

Schema v1 recorded GPS with no accuracy radius. Migration fills in `accuracy_m: None`,
and the sort key maps `None` to **+∞**, so a legacy fix loses to any measured one.

The tempting idiom is `float(acc or 0)`, which maps unknown to **zero** — a perfect fix —
so every legacy reading beats every real one. Both versions run; only one is right.
Mutant 11 in the mutation check is exactly this substitution, and it is caught.

## Why HLC and not wall-clock time

Field tablets have bad clocks. A device ten minutes fast wins every last-writer-wins
comparison it enters — including against edits made *after* it, by someone looking at its
value and deliberately changing it. That is not an unlucky tie-break; it is a correction
silently reverted.

A hybrid logical clock guarantees: **if edit A observed edit B, then `hlc(A) > hlc(B)`**,
regardless of skew. So a correction can never lose to the value it corrects.

What HLC does *not* fix: genuinely concurrent writes still tie-break on the physical
component, so a fast clock still wins those. This project does not pretend otherwise — it
is precisely why `status` and `meter_reading` are `manual_review` rather than `lww`. The
`field_wallclock` control arm measures the difference: over 200 schedules it reverts **86**
corrections that the causal ordering preserves.

## The strongest counter-argument, and the answer

*"Per-field ops with a causal clock and last-writer-wins everywhere is much simpler, and
it fixes both the granularity bug and the clock-skew bug. Why bother with per-field
policy?"*

That is the `field_hlc_lww_everywhere` arm, and it is the honest baseline — what a careful
engineer builds. Over the same 200 schedules it loses **1,338** pieces of content on
accumulating fields and swallows **279** professional disagreements, while committing zero
causal violations. Causal ordering alone gets you a consistent answer; it does not get you
the *right* answer about a form where different fields mean different things.

Full numbers: [results/arm_comparison.md](../results/arm_comparison.md).
