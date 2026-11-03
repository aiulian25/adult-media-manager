"""Per-field metadata merge, locks and provenance (R05).

A match used to be one provider's whole scene: picking TPDB's title meant taking
its date too. A file can now record, per field, which source its value comes
from and whether it is locked. Each record is applied to every later match of
the file, so the choice survives a re-match:

  - a field that FOLLOWS a source takes that source's value when a match from
    it is applied, and keeps the value it last gave otherwise;
  - a LOCKED field keeps its value whatever any source says now;
  - a value the user typed (source "manual") has no source to follow, so it
    behaves as locked.

The scene a match points at (its provider and id, the F13 decision) is left as
it is: the merge changes field values, never which scene the file is.

Records are plain dicts, stored by the caller keyed by the file's content hash:
    {"choices":   {field: {"source", "locked", "value", "at"}},
     "snapshots": {source: {field: value, ..., "id", "fetched_at"}},
     "history":   {field: [{"value", "source", "at"}, ...]}}   (newest last)
"""

import copy
from typing import Optional

MERGEABLE_FIELDS = ("title", "release_date", "site", "performers", "tags", "description")
PROVIDER_SOURCES = ("tpdb", "stashdb")
SOURCE_MANUAL = "manual"
CHOICE_SOURCES = PROVIDER_SOURCES + (SOURCE_MANUAL,)
HISTORY_KEPT = 10


def snapshot(scene: dict) -> dict:
    """What a provider said about the mergeable fields, and which scene it was."""
    return {**{field: copy.deepcopy(scene.get(field)) for field in MERGEABLE_FIELDS}, "id": scene.get("id")}


def _same(first, second) -> bool:
    """Equal as values: a provider's missing field (None) and a saved empty one ("") agree."""
    return (first or None) == (second or None)


def _remember(record: dict, field: str, value, source: str, now: float) -> None:
    entries = record.setdefault("history", {}).setdefault(field, [])
    entries.append({"value": copy.deepcopy(value), "source": source, "at": now})
    del entries[:-HISTORY_KEPT]


def apply(scene: dict, source: Optional[str], record: Optional[dict], now: float) -> tuple[dict, Optional[dict], dict]:
    """Merge `record` into a match from `source`.

    Returns (merged scene, updated record, field sources). The record is only
    updated — never created — so files nobody chose anything for stay as they
    were; the field sources are empty then too.
    """
    if not record:
        return scene, record, {}
    record = copy.deepcopy(record)
    snapshots = record.setdefault("snapshots", {})
    if source in PROVIDER_SOURCES:
        snapshots[source] = {**snapshot(scene), "fetched_at": now}
    merged = dict(scene)
    sources: dict = {}
    for field, choice in record.get("choices", {}).items():
        if field not in MERGEABLE_FIELDS:
            continue
        follows = not choice.get("locked") and choice.get("source") == source
        value = scene.get(field) if follows else choice.get("value")
        if follows and not _same(value, choice.get("value")):
            choice["value"] = copy.deepcopy(value)
            choice["at"] = now
            _remember(record, field, value, choice["source"], now)
        merged[field] = copy.deepcopy(value)
        sources[field] = {"source": choice["source"], "locked": bool(choice.get("locked")),
                          "offered": copy.deepcopy(scene.get(field)), "value": copy.deepcopy(value)}
    return merged, record, sources


def record_choices(record: Optional[dict], choices: dict, snapshots: dict, accepted: dict, now: float) -> Optional[dict]:
    """The record after a save that chose `choices` ({field: {"source", "locked"}}).

    `accepted` holds the values actually saved. A value that is not what its
    chosen source says is the user's own, so it is recorded as typed by hand.
    Fields not chosen go back to following the match. Returns None when nothing
    is chosen and nothing was recorded before.
    """
    if not choices and not record:
        return None
    record = copy.deepcopy(record or {})
    kept = record.setdefault("snapshots", {})
    for source, scene in snapshots.items():
        if source in PROVIDER_SOURCES and isinstance(scene, dict):
            kept[source] = {**snapshot(scene), "fetched_at": now}
    chosen = record.setdefault("choices", {})
    for field in list(chosen):
        if field not in choices:
            del chosen[field]
    for field, choice in choices.items():
        value = accepted.get(field)
        source = choice["source"]
        if source in PROVIDER_SOURCES and not _same(kept.get(source, {}).get(field), value):
            source = SOURCE_MANUAL
        previous = chosen.get(field) or {}
        if not _same(previous.get("value"), value) or previous.get("source") != source:
            _remember(record, field, value, source, now)
        chosen[field] = {"source": source, "locked": bool(choice.get("locked")) or source == SOURCE_MANUAL,
                         "value": copy.deepcopy(value), "at": now}
    return record
