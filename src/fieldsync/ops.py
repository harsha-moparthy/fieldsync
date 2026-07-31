"""The unit of capture: one op per field edit, content-addressed.

Three decisions here carry most of the system's weight.

**Ops are per-field, never per-record.** A device that syncs a whole record
overwrites fields the user never touched, so two inspectors editing different
halves of the same form destroy each other's work — the classic "lost update" that
looks like a sync bug but is really a granularity bug. Per-field ops make that
class of conflict structurally impossible: there is no op that says "the record is
now this".

**An op's id is the hash of its content.** Retransmission is therefore free of
consequence — the same edit sent five times through five flaky reconnects is the
same id five times, and the server's primary key collapses it. This is what makes
the sync endpoint idempotent without a dedupe table, an at-least-once delivery
story, or any reasoning about retries. The alternative (random uuid per attempt)
turns every retry into a duplicate append, which for an ``append``-policy field
means the same note appearing five times in the report.

**Ops carry explicit causal dependencies (``deps``), not just a timestamp.** An
op names the ids of the values it replaces — what the editor was looking at when
they typed. That is the only sound way to distinguish "someone considered the
existing value and changed it" from "two people wrote at the same time without
seeing each other", and several policies need exactly that distinction. Deriving
it from timestamp comparison is wrong: with a total HLC order, a *concurrent* op
can still have a smaller timestamp, and mistaking that for "was observed" would
silently discard it.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from dataclasses import field as dc_field
from typing import Any

from .hlc import HLC
from .schema import CURRENT_VERSION, POLICY_KINDS, Policy, spec

KINDS = frozenset({"set", "append", "add", "remove"})


@dataclass(frozen=True)
class Op:
    record_id: str
    field: str
    kind: str
    value: Any
    hlc: str  # HLC.encode()
    device_id: str
    schema_version: int = CURRENT_VERSION
    # Ids of the ops whose values this op supersedes — i.e. what the editor saw.
    deps: tuple[str, ...] = ()
    # For OR-Set removals only: the ids of the `add` ops this removal observed.
    # A removal takes off exactly the additions it saw, which is what makes a
    # concurrent re-add survive.
    removes: tuple[str, ...] = ()
    # Identity of the *edit event*, preserved when the op is replayed forward
    # through a schema migration. NEVER travels on the wire — see `id` below.
    origin_id: str | None = None

    @property
    def id(self) -> str:
        """Stable identity: the content hash of the op **as originally written**.

        This distinction is load-bearing and easy to get wrong. Migrating a v2
        ``severity=3`` op to v3 changes its value to ``5``, so its content hash
        changes too. If identity followed the migrated content, then every
        ``deps`` entry citing that op — written by the device that created it,
        against the id it computed locally — would match nothing on the server.
        The op would look unsuperseded, sit on the concurrent frontier forever,
        and manufacture a conflict out of what was a plain sequential edit.

        So identity is of the event, not of the current interpretation: migration
        carries ``origin_id`` forward, and every device and server agrees on an
        op's id regardless of which schema version it can interpret.
        """
        return self.origin_id or op_id(self)

    def to_json(self) -> dict[str, Any]:
        """The wire form. Deliberately excludes ``origin_id``.

        Ops travel **verbatim**, exactly as the authoring device wrote them, and
        each peer migrates on read into its own understanding. That keeps one
        format on the wire and keeps ``id`` computable from content by anyone —
        which is what lets the receiver verify integrity instead of trusting a
        sender-supplied id.
        """
        return {
            "id": self.id,
            "record_id": self.record_id,
            "field": self.field,
            "kind": self.kind,
            "value": self.value,
            "hlc": self.hlc,
            "device_id": self.device_id,
            "schema_version": self.schema_version,
            "deps": list(self.deps),
            "removes": list(self.removes),
        }

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> Op:
        op = cls(
            record_id=d["record_id"],
            field=d["field"],
            kind=d["kind"],
            value=d["value"],
            hlc=d["hlc"],
            device_id=d["device_id"],
            schema_version=int(d["schema_version"]),
            deps=tuple(d.get("deps") or ()),
            removes=tuple(d.get("removes") or ()),
        )
        # If a client sent an id, it must be the content hash. A mismatch means
        # either a mutated payload or a client on a different canonicalisation —
        # both of which would break the idempotency guarantee silently, so this
        # is a hard error rather than "trust the sender's id".
        sent = d.get("id")
        if sent is not None and sent != op.id:
            raise ValueError(f"op id {sent} does not match its content hash {op.id}")
        return op

    @property
    def hlc_key(self) -> HLC:
        return HLC.decode(self.hlc)


def _canonical(value: Any) -> str:
    """Canonical JSON. `sort_keys` matters: {lat,lon} and {lon,lat} are one value.

    Without it the same GPS reading serialised by two clients hashes to two
    different ids, and the content-addressing guarantee — retransmission is a
    no-op — quietly stops holding for exactly the field type most likely to be
    resent (a large object from a flaky device).
    """
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def op_id(op: Op) -> str:
    """Content hash of the op's own fields. Use ``Op.id``, which honours origin_id."""
    payload = "|".join(
        (
            op.record_id,
            op.field,
            op.kind,
            _canonical(op.value),
            op.hlc,
            op.device_id,
            str(op.schema_version),
            # deps and removes are sorted: two clients that observed the same
            # things in different orders produced the same op.
            _canonical(sorted(op.deps)),
            _canonical(sorted(op.removes)),
        )
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


class ValidationError(ValueError):
    pass


def validate(op: Op) -> None:
    """Structural validation against the *current* schema.

    Only called for ops this build can interpret. An op from a future schema
    version is stored unvalidated and deferred — see ``store.Store.ingest`` — on
    the principle that the door never refuses data. Validating against a schema
    the op was not written for would reject perfectly good future ops.
    """
    if op.kind not in KINDS:
        raise ValidationError(f"unknown op kind {op.kind!r}")
    s = spec(op.field)  # raises KeyError for unknown fields
    allowed = POLICY_KINDS[s.policy]
    if op.kind not in allowed:
        raise ValidationError(
            f"field {op.field!r} has policy {s.policy!r} which accepts {sorted(allowed)}, "
            f"not {op.kind!r}"
        )
    if op.kind == "remove" and not op.removes:
        # A removal that observed nothing removes nothing, and would sit in the
        # log looking like an effective delete. Rejecting it surfaces the bug in
        # the caller instead of producing a silently ineffective op.
        raise ValidationError("a remove op must name the add ops it observed")
    if op.removes and op.kind != "remove":
        raise ValidationError("only remove ops may carry `removes`")

    v = op.value
    if s.kind == "int":
        if isinstance(v, bool) or not isinstance(v, int):
            raise ValidationError(f"{op.field} must be an int, got {type(v).__name__}")
        if s.lo is not None and not (s.lo <= v <= (s.hi if s.hi is not None else v)):
            raise ValidationError(f"{op.field}={v} outside {s.lo}..{s.hi}")
    elif s.kind == "float":
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise ValidationError(f"{op.field} must be a number, got {type(v).__name__}")
    elif s.kind == "enum":
        if v not in (s.enum or ()):
            raise ValidationError(f"{op.field}={v!r} not in {s.enum}")
    elif s.kind in ("str", "text_log"):
        if not isinstance(v, str):
            raise ValidationError(f"{op.field} must be a string, got {type(v).__name__}")
    elif s.kind == "set":
        if not isinstance(v, str):
            raise ValidationError(f"{op.field} elements must be strings, got {type(v).__name__}")
    elif s.kind == "geo":
        if not isinstance(v, dict) or "lat" not in v or "lon" not in v:
            raise ValidationError(f"{op.field} must be an object with lat and lon")
        acc = v.get("accuracy_m")
        if acc is not None and (isinstance(acc, bool) or not isinstance(acc, (int, float))):
            raise ValidationError(f"{op.field}.accuracy_m must be a number or null")
        if acc is not None and acc < 0:
            raise ValidationError(f"{op.field}.accuracy_m must be non-negative")


@dataclass
class OpBuilder:
    """Helper the client uses to stamp ops with a clock and the right deps.

    Kept separate from ``Op`` so that constructing an op for a test never
    accidentally advances a clock.
    """

    device_id: str
    clock: Any
    schema_version: int = CURRENT_VERSION
    _issued: list[Op] = dc_field(default_factory=list)

    def make(
        self,
        record_id: str,
        field: str,
        value: Any,
        *,
        kind: str | None = None,
        deps: tuple[str, ...] = (),
        removes: tuple[str, ...] = (),
    ) -> Op:
        if kind is None:
            policy = spec(field).policy
            kind = {
                Policy.APPEND: "append",
                Policy.G_SET: "add",
                Policy.OR_SET: "add",
            }.get(policy, "set")
        op = Op(
            record_id=record_id,
            field=field,
            kind=kind,
            value=value,
            hlc=self.clock.tick().encode(),
            device_id=self.device_id,
            schema_version=self.schema_version,
            deps=deps,
            removes=removes,
        )
        self._issued.append(op)
        return op
