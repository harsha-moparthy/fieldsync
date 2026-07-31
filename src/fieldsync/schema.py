"""Form schema, per-field merge policy, and the migration chain across app versions.

Two things live here that are usually spread across a codebase, and they are
together on purpose:

1. **Every field declares its merge policy.** A field's conflict behaviour is part
   of its type, not a decision made later by whoever writes the sync endpoint.
   The reason is that the wrong default is invisible: last-writer-wins is the
   default everywhere, and it is *silent* — the losing inspector's reading is
   simply gone, with no record that there was ever a disagreement. Declaring the
   policy per field forces the question to be answered once, in the open, with a
   rationale attached (see ``FieldSpec.rationale`` and docs/MERGE_POLICIES.md).

2. **The migration chain is data, not code paths.** Crews run whatever version
   was installed when they last had signal. The server therefore has to accept
   ops written against older schemas *and* ops written against a newer one (a
   crew that updated before the backend rollout finished). Migrations are pure
   functions on a single op, so an op can be replayed forward at any time —
   including years later, out of the deferred queue.

The remap in ``V2_TO_V3`` is the one to look at. v1/v2 graded severity 1--3; v3
grades 1--5. A v2 op carrying ``severity=3`` means *the worst grade there is*. If
migration leaves the integer alone, that inspection silently becomes "moderate"
on the new scale. Nothing errors, no test fails unless you wrote the test, and a
critical defect has been downgraded by a schema change.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

CURRENT_VERSION = 3
# Ops from this version onwards can be migrated forward. Below it the server
# still *accepts and stores* the ops (nothing is ever refused at the door), it
# just cannot project them into current state — see `store.deferred`.
MIN_SUPPORTED_VERSION = 1


class Policy:
    """Merge policy names. Semantics live in ``policies.py``; docs in MERGE_POLICIES.md."""

    LWW = "lww"
    MAX_WINS = "max_wins"
    APPEND = "append"
    OR_SET = "or_set"
    G_SET = "g_set"
    BEST_ACCURACY = "best_accuracy"
    MANUAL_REVIEW = "manual_review"


ALL_POLICIES = (
    Policy.LWW,
    Policy.MAX_WINS,
    Policy.APPEND,
    Policy.OR_SET,
    Policy.G_SET,
    Policy.BEST_ACCURACY,
    Policy.MANUAL_REVIEW,
)

# Policies whose merge asks "did this op supersede that one?" — only these need an
# op to carry `deps`.
#
# The distinction is not cosmetic. On an accumulating field (`append`, `g_set`,
# `or_set`) nothing is ever superseded, so citing deps would make each new op name
# every op before it: the 200th note in a long inspection would carry 199 dependency
# ids, the log would grow quadratically, and a crew's sync payload would balloon on
# exactly the connection least able to carry it. Set-valued fields instead express
# causality where it is actually needed — `removes`, which names only the additions
# a removal saw.
POLICIES_USING_DEPS = frozenset(
    {Policy.LWW, Policy.MAX_WINS, Policy.BEST_ACCURACY, Policy.MANUAL_REVIEW}
)

# Which op kinds a policy accepts. A `remove` op against a g_set field is a
# programming error, not a merge outcome, and is rejected at validation.
POLICY_KINDS: dict[str, frozenset[str]] = {
    Policy.LWW: frozenset({"set"}),
    Policy.MAX_WINS: frozenset({"set"}),
    Policy.MANUAL_REVIEW: frozenset({"set"}),
    Policy.BEST_ACCURACY: frozenset({"set"}),
    Policy.APPEND: frozenset({"append"}),
    Policy.G_SET: frozenset({"add"}),
    Policy.OR_SET: frozenset({"add", "remove"}),
}


@dataclass(frozen=True)
class FieldSpec:
    name: str
    kind: str  # "str" | "int" | "float" | "enum" | "text_log" | "set" | "geo"
    policy: str
    rationale: str
    enum: tuple[str, ...] | None = None
    lo: float | None = None
    hi: float | None = None


# --- v3: the current form -------------------------------------------------------
#
# A bridge/culvert inspection. Nine fields, six different merge policies, because
# nine fields of a real form genuinely do not want the same conflict behaviour.

FIELDS_V3: tuple[FieldSpec, ...] = (
    FieldSpec(
        "asset_id",
        "str",
        Policy.LWW,
        "Identity of the thing being inspected. Two devices disagreeing means one "
        "typed the wrong asset; the later correction is the intended one, and the "
        "earlier value is still in the oplog if anyone asks.",
    ),
    FieldSpec(
        "inspector",
        "str",
        Policy.LWW,
        "Who is filing. Reassignment is a normal sequential edit, and there is no "
        "sense in which two inspectors are both 'the' inspector of a filing.",
    ),
    FieldSpec(
        "status",
        "enum",
        Policy.MANUAL_REVIEW,
        "Pass/fail is the output of the inspection. Two inspectors reaching "
        "different verdicts offline is a real professional disagreement, and "
        "resolving it by clock is indefensible — a bridge does not pass because "
        "one tablet's NTP was ahead. Both verdicts are held and a human picks.",
        enum=("pass", "fail", "needs_followup"),
    ),
    FieldSpec(
        "severity",
        "int",
        Policy.MAX_WINS,
        "Safety grade 1-5. Under *concurrent* disagreement the worse grade wins: "
        "the cost of over-reporting is an unnecessary follow-up visit, the cost of "
        "under-reporting is a structural failure. A *sequential* downgrade by "
        "someone who saw the higher grade is honoured — that is a considered "
        "correction, not a lost update.",
        lo=1,
        hi=5,
    ),
    FieldSpec(
        "meter_reading",
        "float",
        Policy.MANUAL_REVIEW,
        "A physical measurement. Two different numbers for the same gauge means "
        "someone misread it or read a different gauge; picking one by timestamp "
        "manufactures precision that was never there.",
    ),
    FieldSpec(
        "notes",
        "text_log",
        Policy.APPEND,
        "Free text from the field. Every line is somebody's observation and none "
        "of them can be dropped, so notes are an append-only log ordered by "
        "causal time, not a string that gets overwritten.",
    ),
    FieldSpec(
        "defect_tags",
        "set",
        Policy.OR_SET,
        "Tags are added and genuinely removed (a tag applied to the wrong asset "
        "must come off). Observed-remove: a removal takes off exactly the "
        "additions it saw, so re-adding a tag concurrently with its removal keeps "
        "the tag — under-reporting a defect is the worse error.",
    ),
    FieldSpec(
        "photo_ids",
        "set",
        Policy.G_SET,
        "A photo that was taken was taken. Grow-only: there is no op that can "
        "remove evidence during a merge, so no concurrent edit can orphan an "
        "uploaded attachment. Deleting a photo is a separate, audited action "
        "outside the sync path.",
    ),
    FieldSpec(
        "gps",
        "geo",
        Policy.BEST_ACCURACY,
        "{lat, lon, accuracy_m}. The best fix wins, not the latest: a reading "
        "taken under canopy with a 60 m radius should not overwrite a 4 m fix from "
        "ten minutes earlier. Ties on accuracy fall back to causal time. A legacy "
        "reading with unknown accuracy is treated as worst-case, so it never beats "
        "a measured fix.",
    ),
)

FIELD_MAP_V3: dict[str, FieldSpec] = {f.name: f for f in FIELDS_V3}


# --- historical versions --------------------------------------------------------
#
# Kept as explicit field-name sets because "does this version know this field?" is
# a question the sync endpoint asks on every request, and the answer decides
# whether an op is applied or deferred.

FIELDS_BY_VERSION: dict[int, frozenset[str]] = {
    1: frozenset({"asset_id", "inspector", "status", "severity", "remarks", "photo_ids", "gps"}),
    2: frozenset(
        {
            "asset_id",
            "inspector",
            "status",
            "severity",
            "notes",
            "defect_tags",
            "meter_reading",
            "photo_ids",
            "gps",
        }
    ),
    3: frozenset(FIELD_MAP_V3),
}

# v1 and v2 graded severity 1-3. v3 grades 1-5. See the module docstring.
SEVERITY_V2_TO_V3 = {1: 1, 2: 3, 3: 5}


def _v1_to_v2(op: dict[str, Any]) -> dict[str, Any]:
    """v1 -> v2: ``remarks`` was renamed to ``notes``; nothing else moves.

    The rename is safe precisely because ops are per-field: a v1 device only ever
    emitted ops naming the fields it knew, so there is no v1 op that touches
    ``defect_tags`` or ``meter_reading`` and needs a value invented for it.
    """
    if op["field"] == "remarks":
        op = {**op, "field": "notes"}
    return op


def _v2_to_v3(op: dict[str, Any]) -> dict[str, Any]:
    """v2 -> v3: severity rescales 1-3 -> 1-5, and gps gains an accuracy radius."""
    if op["field"] == "severity" and isinstance(op.get("value"), int):
        # A v2 `3` is that scale's maximum and must land on v3's maximum. Anything
        # out of range is left alone rather than guessed at, and validation will
        # reject it loudly downstream instead of storing a quietly wrong grade.
        if op["value"] in SEVERITY_V2_TO_V3:
            op = {**op, "value": SEVERITY_V2_TO_V3[op["value"]]}
    elif op["field"] == "gps" and isinstance(op.get("value"), dict):
        v = op["value"]
        if "accuracy_m" not in v:
            # Unknown, not good. `policies.best_accuracy` reads None as worst-case
            # so a legacy fix never displaces a measured one.
            op = {**op, "value": {**v, "accuracy_m": None}}
    return op


MIGRATIONS: dict[int, Callable[[dict[str, Any]], dict[str, Any]]] = {
    1: _v1_to_v2,
    2: _v2_to_v3,
}


def migrate_op(op: dict[str, Any], to_version: int = CURRENT_VERSION) -> dict[str, Any]:
    """Replay an op forward through the migration chain. Pure; safe to re-run.

    Raises ``ValueError`` for a version this build cannot reach, which is how the
    server decides to *defer* an op rather than apply it. Deferral is not data
    loss: the op is already durably stored before this is ever called.
    """
    v = int(op["schema_version"])
    if v > to_version:
        raise ValueError(f"op is from schema v{v}, this build understands v{to_version}")
    if v < MIN_SUPPORTED_VERSION:
        raise ValueError(
            f"op is from schema v{v}, below the supported floor v{MIN_SUPPORTED_VERSION}"
        )
    while v < to_version:
        op = MIGRATIONS[v](op)
        v += 1
    return {**op, "schema_version": to_version}


def spec(field: str, version: int = CURRENT_VERSION) -> FieldSpec:
    """The spec for a field, as of ``version``.

    Historical field names resolve to their current descendant. A v1 device names
    ``remarks``; there is no v1 ``FieldSpec`` table, and there does not need to be —
    the field's *type and merge policy* never changed, only its name, so the v3 spec
    for ``notes`` is the correct answer to "how does a v1 device's remarks field
    merge?". This keeps one policy table instead of one per historical version,
    which matters because a policy defined twice can drift.

    A v1 device therefore captures with the same append semantics it always had, and
    the rename is handled where renames belong: in the migration chain.
    """
    if field in FIELD_MAP_V3:
        return FIELD_MAP_V3[field]
    renamed = _RENAMES.get(field)
    if renamed is not None:
        return FIELD_MAP_V3[renamed]
    raise KeyError(f"unknown field {field!r} in schema v{version}")


# Historical name → current name. Derived from the migration functions rather than
# restated: `_v1_to_v2` is the single source of truth for the rename, and a second
# hand-maintained copy would be exactly the sort of thing that goes stale silently.
def _derive_renames() -> dict[str, str]:
    out: dict[str, str] = {}
    for version, fields in FIELDS_BY_VERSION.items():
        if version >= CURRENT_VERSION:
            continue
        for name in fields:
            if name in FIELD_MAP_V3:
                continue
            probe = {"field": name, "value": None, "schema_version": version}
            try:
                migrated = migrate_op(probe, CURRENT_VERSION)
            except (ValueError, KeyError):
                continue
            if migrated["field"] in FIELD_MAP_V3:
                out[name] = migrated["field"]
    return out


_RENAMES: dict[str, str] = _derive_renames()


def knows_field(version: int, field: str) -> bool:
    """Does an app on ``version`` know this field, under any of its names?"""
    fields = FIELDS_BY_VERSION.get(version, frozenset())
    if field in fields:
        return True
    # A v3 field name that a v1 device knows under its old name still counts as
    # known: the v1 tablet understands `notes` content, it just calls it `remarks`.
    return any(current == field and old in fields for old, current in _RENAMES.items())
