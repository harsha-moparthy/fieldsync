"""fieldsync — offline-first field data capture with sync.

Public surface, in the order the sync path uses it:

    schema     the form, each field's merge policy, and the migration chain
    ops        one content-addressed op per field edit
    hlc        hybrid logical clocks — the causal ordering key
    policies   the per-field merge functions
    client     a device: local oplog, outbox, projection
    store      the server's durable oplog and projection
    media      chunked resumable upload
    transport  the sync loop, and a link that can be told to fail
    server     the HTTP surface and the PWA
    arms       the three control designs this one is argued against
    simulate   randomised offline-edit schedules
"""

from .hlc import HLC, Clock
from .ops import Op, ValidationError
from .policies import Conflict, merge_field
from .schema import CURRENT_VERSION, FIELDS_V3, Policy, spec

__all__ = [
    "CURRENT_VERSION",
    "FIELDS_V3",
    "HLC",
    "Clock",
    "Conflict",
    "Op",
    "Policy",
    "ValidationError",
    "merge_field",
    "spec",
]
