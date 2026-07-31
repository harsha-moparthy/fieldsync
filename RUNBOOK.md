# RUNBOOK — operating fieldsync

For whoever runs the sync backend and handles what the crews send back. Written to be
followed under mild pressure, at the end of a day when four tablets have just come back
into coverage and one of them is behaving oddly.

The governing principle: **the system never discards a crew's data, and never resolves a
professional disagreement on their behalf.** Everything below follows from those two.

---

## 0. Ten-second mental model

- A **device** holds a local oplog and an outbox. An edit is on disk before it is sent,
  and leaves the outbox only when the server names its exact id.
- An **op** is one field edit. Its id is the hash of its content, so re-sending it is
  free of consequence — the same edit five times is one op.
- The server's state is a **fold over the oplog**, not a stored document. Nothing is
  overwritten; a late op lands in its causally correct position.
- A **deferred** op is stored but not yet interpretable by this build. It is *not* lost.
- A **conflict** is a disagreement on a `manual_review` field. It waits for a person.

---

## 1. Start the backend

```bash
uv sync --extra dev
uv run fieldsync serve                 # http://127.0.0.1:8412/
```

That serves both the sync API and the capture PWA. Open the URL on a phone on the same
network and install it; it will work with the network off.

Check it is healthy:

```bash
curl -s localhost:8412/health   # {"ok":true,"schema_version":3}
curl -s localhost:8412/stats    # op counts, records, uploads
```

Good: `ops_deferred` is 0. If it is not, go to §4.

---

## 2. A crew has come back into coverage

Nothing to do — devices sync themselves. What to look at:

```bash
curl -s localhost:8412/stats
uv run fieldsync conflicts
```

| what you see | what it means | what to do |
|---|---|---|
| `ops_total` rising, `ops_deferred` 0 | normal | nothing |
| open conflicts | two inspectors disagreed | §3 |
| `ops_deferred` > 0 | a device is on a schema this build cannot read | §4 |
| a device's `unsynced` count not falling | its link is failing, or the server is rejecting | §5 |

**Twenty devices reconnecting at once is a normal event, not an incident.** The measured
storm converges in a few seconds with zero loss ([results/storm.md](results/storm.md)).
Writes serialise behind one lock by design; a queue is expected and is not a fault.

---

## 3. Resolve a conflict

```bash
uv run fieldsync conflicts
```

You will see something like:

```
BR-1042-2026-07.status — 2 concurrent values on a manual-review field
  'pass' from tablet-reyes
  'fail' from tablet-okafor
```

This is a real professional disagreement, surfaced because the field is declared
`manual_review` (see [docs/MERGE_POLICIES.md](docs/MERGE_POLICIES.md)). **Do not guess.**
The two inspectors were at the same structure and reached different verdicts; one of them
knows something the record does not contain.

1. Read both. `uv run fieldsync record BR-1042-2026-07` shows the whole record — the notes
   usually explain the disagreement.
2. Call whichever inspector you need to.
3. Resolve, in the PWA's "Needs a human" panel or via the API:

```bash
curl -s -X POST localhost:8412/resolve -H 'content-type: application/json' \
  -d '{"record_id":"BR-1042-2026-07","field":"status","op_id":"<the op you chose>",
       "resolver":"your.name"}'
```

**A resolution can reopen, and that is correct.** It binds only over the candidates you
were shown. If a third inspector's concurrent verdict arrives afterwards, the conflict
comes back marked `stale` — because you never saw that value, and settling it on your
behalf would be exactly the silent-loss failure the field exists to prevent. Resolve it
again.

---

## 4. `ops_deferred` is not zero

A deferred op is **stored and safe**. It means this build cannot *interpret* it. Two
causes:

```bash
uv run python -c "
from fieldsync.store import Store
s = Store('var/server.db')
for r in s._conn.execute(
    'SELECT device_id, field, schema_version, deferred_reason, COUNT(*) n FROM op '
    'WHERE deferred_reason IS NOT NULL GROUP BY 1,2,3,4'):
    print(dict(r))
"
```

| reason | cause | fix |
|---|---|---|
| `schema: op is from schema vN…` | a crew updated their app before the backend rolled out | deploy the matching backend, then §4.1 |
| `unknown-field: …` | same, or a field added in a newer app build | same |
| `invalid: …` | a value that fails validation — usually a migration edge case | investigate; the op is not lost, so there is no clock on this |

### 4.1 After deploying a backend that understands them

```bash
uv run python -c "
from fieldsync.store import Store
print(Store('var/server.db').reproject())
"
# {'examined': 7, 'recovered': 7}
```

Those ops become part of state with **no action from the devices**, which may still be
offline. `recovered` less than `examined` means some are still uninterpretable; re-run the
query above to see which.

---

## 5. A device's unsynced count is not falling

Work through this in order.

1. **Is the link actually up?** The PWA's own log line says
   `sync failed (…) — N edit(s) still queued`. That is the expected, safe state: the
   outbox is untouched and the next attempt re-sends the same ops.
2. **Is the server returning 5xx?** Check its log. The device deliberately does **not**
   clear its outbox on a non-200, so nothing is lost while you fix it.
3. **Are ops coming back `malformed`?** That is the one category the server does not
   store, because a payload whose id does not match its content has no identity to be
   idempotent about. It indicates a client bug or a tampered payload — not a field
   problem. Check `malformed` in the `/sync` response.
4. **Are they coming back `deferred`?** Then they *are* stored and the outbox will clear.
   Go to §4.

**Never** "reset" a device or clear its local store to make a number go down. The outbox
is the only copy of an unsynced edit.

---

## 6. An upload is stuck

```bash
curl -s localhost:8412/upload/<upload_id>
# {"total_chunks":6,"bytes_received":393216,"missing":[3,4,5],"complete":false}
```

`missing` is authoritative — it is the server's own record, and it is what a resuming
client reads. Just have the device retry; it will send exactly the missing chunks. The
measured worst case is **zero** wasted chunks
([results/uploads.md](results/uploads.md)).

If finalising returns **409 with a digest mismatch**, every chunk arrived at the right
length but the assembled file is not what the device declared. The chunks are deliberately
**kept**, not deleted, because they are the only evidence of what went wrong and
re-uploading over a bad link is expensive. Investigate before discarding:

```bash
ls var/media/<upload_id>/     # the individual chunks, still there
```

---

## 7. Rolling out a new schema version

The order matters, and only one direction is safe.

1. **Backend first.** A new backend understands old ops (it migrates them forward). An
   old backend cannot understand new ops — it stores and defers them, which is safe but
   means the data is not in state until you deploy.
2. Add the field to `FIELDS_V3`, bump `CURRENT_VERSION`, add the migration function to
   `MIGRATIONS`, and add the version's field set to `FIELDS_BY_VERSION`.
3. **If a migration rescales a value, assert the rescaled value in a test.** The v2→v3
   severity change is the cautionary case: v2's `3` was that scale's *maximum*, and
   leaving it alone silently downgrades a critical defect to "moderate". Nothing errors.
   Nothing is invalid. Only asserting the value catches it.
4. Deploy, then `reproject()` (§4.1) to pull in anything that was deferred.
5. Roll out the app whenever the crews next have signal. Old tablets keep working: they
   show a partial record for fields they cannot interpret, and forward those ops on
   untouched.

Verify the whole path before deploying:

```bash
uv run fieldsync migration-study
```

---

## 8. Verify the system end to end

```bash
uv run pytest tests properties      # 124 tests
uv run fieldsync arms --schedules 200
uv run fieldsync storm --devices 20
uv run fieldsync upload-study
uv run fieldsync migration-study
uv run python scripts/mutation_check.py    # slow: runs the suite 21 times
```

Or run exactly what CI runs, parsed from the workflow rather than retyped:

```bash
python scripts/ci_local.py --list
python scripts/ci_local.py
```

---

## 9. What is deliberately *not* automated

- **Conflict resolution.** A `manual_review` field never resolves itself. That is the
  design, not a missing feature.
- **Deleting a photo.** `photo_ids` is grow-only, so no merge can remove evidence.
  Deletion is a separate, audited action outside the sync path.
- **Pruning the oplog.** State is a fold over the log; the log is the record. There is no
  compaction, and adding one would need its own design review — it is the only operation
  in the system that can destroy data.
