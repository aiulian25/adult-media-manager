"""Metadata-only batch updates with a before/after diff (R08).

Updating metadata used to mean renaming: a file already at its right path
dropped out of the rename preview, and Manual Save and Write All NFOs rewrite
every field. A patch changes only the selected fields of the selected files and
never their paths: each target (the NFO sidecar, the container tags) keeps the
values it has for every field not selected, and a field whose value would not
change is not written at all.

The NFO is patched in place: only the elements that carry the selected fields
are replaced, so everything else in the sidecar — a second studio, extra genres,
actor portraits, elements other tools wrote — stays exactly as it was.

The fields are the ones per-field choices cover (R05), mapped to the NFO and to
container tags the same way the full writers map them (``write_nfo`` and
``embedder.ffmpeg_metadata_args``).
"""

import re
import xml.etree.ElementTree as ET
from typing import Optional

from app.core.metadata_merge import MERGEABLE_FIELDS

PATCH_FIELDS = MERGEABLE_FIELDS
BASE_GENRE = "Adult"            # write_nfo's genre for every file, not a tag
REMUX_WRITE_FACTOR = 2          # a remux writes the file to staging, then back

# Container tag names per field, lowercased, in the order they are trusted.
_TAG_NAMES = {
    "title": ("title",),
    "performers": ("artist",),
    "site": ("album",),
    "release_date": ("date_released", "date"),
    "tags": ("comment",),
    "description": ("description", "synopsis"),
}
_LIST_FIELDS = ("performers", "tags")
# XML 1.0 allows only tab, newline, carriage return and these ranges. Provider text
# with any other control character made an NFO that no player could parse (A17).
_INVALID_XML_CHARACTERS = re.compile("[^\t\n\r\u0020-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


def normal(value):
    """Values as compared: a missing field and an empty one are the same."""
    if isinstance(value, list):
        return [item for item in value if item] or None
    if isinstance(value, str):
        return value.strip() or None
    return value or None


def tags_to_metadata(format_tags: dict) -> dict:
    """What a file's container tags say about each field."""
    tags = {str(name).lower(): str(value) for name, value in (format_tags or {}).items()}
    found = {}
    for field, names in _TAG_NAMES.items():
        value = next((tags[name] for name in names if tags.get(name)), "")
        if field in _LIST_FIELDS:
            found[field] = [part.strip() for part in value.split(",") if part.strip()]
        else:
            found[field] = value.strip()
    return found


def patched(before: dict, proposed: dict, fields) -> tuple[dict, list[str]]:
    """The target's values after the patch, and the selected fields that change."""
    after = {field: before.get(field) for field in PATCH_FIELDS}
    changes = []
    for field in fields:
        if normal(proposed.get(field)) != normal(before.get(field)):
            after[field] = proposed.get(field)
            changes.append(field)
    return after, changes


def _replace_text(root, tag: str, value: Optional[str], anchor_after: Optional[str] = None) -> None:
    """Set the first <tag> to `value`; remove it when empty; add it when missing."""
    element = root.find(tag)
    if not value:
        if element is not None:
            root.remove(element)
        return
    if element is None:
        element = ET.Element(tag)
        anchor = root.find(anchor_after) if anchor_after else None
        root.insert(list(root).index(anchor) + 1 if anchor is not None else len(root), element)
    element.text = value


def _replace_all(root, tag: str, values: list, build) -> None:
    old = root.findall(tag)
    position = list(root).index(old[0]) if old else len(root)
    for element in old:
        root.remove(element)
    for offset, value in enumerate(values):
        root.insert(position + offset, build(value))


def patch_nfo(existing_xml: str, after: dict, changes: list[str]) -> str:
    """The NFO with only the elements of the `changes` fields rewritten."""
    root = ET.fromstring(existing_xml)
    before_tags = [(element.text or "").strip() for element in root.findall("tag")]
    if "title" in changes:
        for tag in ("title", "originaltitle", "sorttitle"):
            _replace_text(root, tag, after["title"], anchor_after="title")
    if "release_date" in changes:
        date = after["release_date"] or ""
        _replace_text(root, "year", date[:4], anchor_after="sorttitle")
        _replace_text(root, "releasedate", date, anchor_after="year")
        _replace_text(root, "premiered", date, anchor_after="releasedate")
    if "site" in changes:
        _replace_text(root, "studio", after["site"], anchor_after="premiered")
    if "description" in changes:
        _replace_text(root, "plot", after["description"], anchor_after="studio")
        _replace_text(root, "outline", after["description"], anchor_after="plot")
    if "tags" in changes:
        new_tags = after["tags"] or []

        def element(tag, text):
            node = ET.Element(tag)
            node.text = text
            return node

        # Genres repeat the old tags; other genres (the base one, others' own) stay.
        for genre in [g for g in root.findall("genre") if (g.text or "").strip() in before_tags]:
            root.remove(genre)
        anchor = root.findall("genre")
        position = list(root).index(anchor[-1]) + 1 if anchor else len(root)
        for offset, tag in enumerate(t for t in new_tags if t != BASE_GENRE):
            root.insert(position + offset, element("genre", tag))
        _replace_all(root, "tag", new_tags, lambda text: element("tag", text))
    if "performers" in changes:
        kept = {(actor.findtext("name") or "").strip(): actor for actor in root.findall("actor")}

        def actor(name):
            if name in kept:
                return kept[name]   # its portrait and anything else it carries stay
            node = ET.Element("actor")
            ET.SubElement(node, "name").text = name
            return node

        _replace_all(root, "actor", after["performers"] or [], actor)
    drop_invalid_xml_characters(root)
    tree = ET.ElementTree(root)
    ET.indent(tree, space="  ")
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode") + "\n"


def drop_invalid_xml_characters(root) -> None:
    """Remove the characters XML 1.0 forbids from every text and attribute under ``root``."""
    for element in root.iter():
        if element.text:
            element.text = _INVALID_XML_CHARACTERS.sub("", element.text)
        element.attrib = {key: _INVALID_XML_CHARACTERS.sub("", value) for key, value in element.attrib.items()}


def remux_bytes_written(size: Optional[int]) -> int:
    """What a remux of a `size`-byte file writes: the staged copy, then the copy back."""
    return REMUX_WRITE_FACTOR * (size or 0)
