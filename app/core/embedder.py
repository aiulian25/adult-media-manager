"""
Pluggable metadata-embedding strategy (review item R4).

This module holds the *portable, decision* part of metadata writing — which has
no dependency on FastAPI, the filesystem layout, or platform tool locations:

  • the container classification (which formats support fast in-place tagging),
  • the field→tag mapping shared by every writer (so embedded metadata is
    consistent no matter which tool wrote it),
  • and `plan_embed()` — the strategy planner that, given a container and the
    requested mode plus which in-place tools are actually available, returns the
    ordered list of strategies to attempt.

The heavy I/O executors (FFmpeg remux, mkvpropedit, AtomicParsley) stay in the
app layer because they need the staging directory and the platform-resolved tool
paths — those are the "thin platform adapters". Keeping the planner pure here
means it is unit-testable and there is ONE definition of the embedding policy
shared across Docker, deb and AppImage (no release drift).

Strategy vocabulary (canonical → what it does):
  • "remux"        – FFmpeg `-codec copy` rewrite (works for any writable
                     container; the universal last resort).
  • "mkvpropedit"  – Matroska in-place tag edit (near-instant, header-only).
  • "atomicparsley"– MP4/M4V/MOV in-place tag edit.
  • (nfo_only)     – no container write at all; the caller writes only the NFO.

Public mode names accepted by the API stay backward-compatible:
  "embed" ≡ remux-only (+ NFO), "smart" ≡ in-place-then-remux (+ NFO),
  "nfo_only" ≡ sidecars only, .nfo + poster (no container write),
  "nfo_without_poster" ≡ the .nfo alone, "poster_only" ≡ the poster alone,
  "embed_only" ≡ in-place-then-remux container write with NO NFO sidecar.

The container-write PLAN is the only thing decided here; whether an NFO sidecar
is ALSO written is decided by the app layer (per mode: nfo_only/smart/embed write
one; embed_only does not). "embed_only" therefore shares the fast in-place plan
with "smart" — the two differ only by the sidecar, which lives outside this pure
planner.
"""

import xml.etree.ElementTree as ET
from typing import Optional


# Containers that support fast in-place tagging (no media re-mux).
MATROSKA_EXTS: frozenset[str] = frozenset({".mkv", ".mk3d", ".webm"})
MP4_LIKE_EXTS: frozenset[str] = frozenset({".mp4", ".m4v", ".mov", ".m4a"})

# What a stream-copy rewrite has to carry across unchanged.
_KEPT_STREAM_FIELDS = ("codec_type", "codec_name", "width", "height", "channels",
                       "sample_rate", "pix_fmt", "color_primaries", "color_transfer",
                       "color_space")
_KEPT_DISPOSITIONS = ("default", "forced", "attached_pic", "hearing_impaired",
                      "visual_impaired", "comment")
_UNDETERMINED_LANGUAGE = "und"
_TIMECODE_TAG = "tmcd"
_MOV_FAMILY_SUFFIXES = MP4_LIKE_EXTS | {".3gp", ".3g2"}

# Modes that write no NFO, so a container that can't be written leaves nothing.
CONTAINER_ONLY_MODES = frozenset({"embed_only", "remux_only"})
# Modes that leave the video's bytes alone and write only files beside it.
SIDECAR_ONLY_MODES = frozenset({"nfo_only", "nfo_without_poster", "poster_only"})

# Extensions whose files are rewritten under another extension's writer. Each is
# the same container family; nothing here converts one format into another.
FFMPEG_OUT_SUFFIX: dict[str, str] = {
    ".m4v":  ".mp4",   # iPod muxer → mp4 muxer (supports all codecs)
    ".m4b":  ".mp4",
    ".m4p":  ".mp4",
    ".ogm":  ".ogv",   # ogm is read-only in FFmpeg; use ogv muxer
    ".xvid": ".avi",
    ".divx": ".avi",
    ".trp":  ".ts",
    ".tp":   ".ts",
    ".mpe":  ".mpg",
    ".m1v":  ".mpg",
    ".m2v":  ".mpg",
    ".3gpp": ".3gp",
    ".3gpp2": ".3g2",
    ".f4p":  ".f4v",
    ".mk3d": ".mkv",
    ".qt":   ".mov",
}

# The container family each writer produces, named as ffprobe reports a file of
# that family. A rewrite is allowed only when the file really is that family, so
# a Matroska file named .mp4, a raw .m2v stream or a WTV recording is never
# quietly converted. Anything missing here is not rewritten at all.
_WRITER_FAMILY: dict[str, str] = {
    ".mkv": "matroska", ".webm": "matroska",
    ".mp4": "mov", ".mov": "mov", ".f4v": "mov",
    ".avi": "avi",
    ".wmv": "asf", ".asf": "asf",
    ".flv": "flv",
    ".ogv": "ogg", ".ogg": "ogg",   # Ogg keeps them per stream, where players read them
    ".nut": "nut",
}
# Writers that run cleanly but have no place for the title, performers or site,
# measured by rewriting a file with them: a rewrite would report success with
# nothing written. (MPEG-TS keeps only the title, as its service name.)
_TAGLESS_WRITERS = frozenset({".mpg", ".mpeg", ".vob", ".ts", ".m2ts", ".mts",
                              ".mxf", ".dv", ".3gp", ".3g2"})


def container_write_problem(extension: str, format_name: Optional[str]) -> Optional[str]:
    """Why this file's container can't be rewritten, or None if it can.

    ``format_name`` is ffprobe's comma-separated demuxer list for the file, or None
    when the file couldn't be read.
    """
    extension = (extension or "").lower()
    writer = FFMPEG_OUT_SUFFIX.get(extension, extension)
    if writer in _TAGLESS_WRITERS:
        return f"the {extension} format has no place for these tags"
    family = _WRITER_FAMILY.get(writer)
    if family is None:
        return f"this app can't rewrite {extension or 'extensionless'} files"
    if not format_name:
        return "its format could not be read"
    found = format_name.split(",")
    if family not in found:
        return f"it is really a {found[0]} file named {extension}"
    return None

# Public embed modes (the API/UI contract). Kept stable for backward compat.
#   nfo_only           → .nfo + poster (no container write)
#   nfo_without_poster → .nfo alone
#   poster_only        → poster alone
#   embed_only         → container tags only, NO sidecar
#   smart/embed        → both (container tags + sidecar)
EMBED_MODES: frozenset[str] = frozenset(
    {"embed", "smart", "nfo_only", "nfo_without_poster", "poster_only", "embed_only", "remux_only"}
)


def writes_container(mode: str) -> bool:
    return mode not in SIDECAR_ONLY_MODES


def writes_nfo(mode: str) -> bool:
    return mode not in CONTAINER_ONLY_MODES and mode != "poster_only"


def writes_poster(mode: str) -> bool:
    return mode not in CONTAINER_ONLY_MODES and mode != "nfo_without_poster"


# Why a container write was skipped, shown on the file's queue row.
LINKED_FILE_NOTE = ("Container tags skipped: this file shares its data with another "
                    "path, so tagging would change the other copy or break the link. "
                    "For an independent tagged file, use Copy.")

# Matroska tag names this app writes. Everything else in a file belongs to someone
# else and survives an in-place edit.
_MKV_DEFAULT_LANGUAGES = frozenset({"", "und", "eng", "en"})
_MKV_TARGET_UID_NAMES = ("TrackUID", "EditionUID", "ChapterUID", "AttachmentUID")
_MKV_ALBUM_TARGET_VALUE = "50"


def validate_embed_mode(v: str) -> str:
    """Raise ValueError unless ``v`` is a recognised embed mode."""
    if v not in EMBED_MODES:
        raise ValueError(
            f"Invalid embed_mode: {v}. Must be one of: {sorted(EMBED_MODES)}"
        )
    return v


def ffmpeg_metadata_args(metadata: dict) -> list[str]:
    """
    Build the FFmpeg ``-metadata key=value`` argument list from a metadata dict.

    Shared field mapping (mirrored by the mkvpropedit/AtomicParsley writers):
        title       → title
        performers  → artist (comma-separated)
        site        → album
        release_date→ date
        tags        → comment (comma-separated)
        description → description + synopsis (mkv: DESCRIPTION/SYNOPSIS tags,
                      mp4: desc/ldes atoms — both emitted so remux output
                      matches the in-place writers on either container)
    Empty values are omitted.
    """
    description = (metadata.get("description") or "").strip()
    pairs = [
        ("title",   (metadata.get("title") or "").strip()),
        ("artist",  ", ".join(metadata.get("performers", []) or [])),
        ("album",   (metadata.get("site") or "")),
        ("date",    (metadata.get("release_date") or "")),
        ("comment", ", ".join(metadata.get("tags", []) or [])),
        ("description", description),
        ("synopsis",    description),
    ]
    args: list[str] = []
    for key, value in pairs:
        if value:
            args.extend(["-metadata", f"{key}={value}"])
    return args


def _mkv_tag_values(metadata: dict) -> list[tuple[str, str]]:
    """(name, value) pairs for a metadata dict. Empty values are omitted.

    Field mapping mirrors the FFmpeg path so embedded metadata is consistent:
        performers → ARTIST, site → ALBUM, release_date → DATE_RELEASED,
        tags → COMMENT, title → TITLE, description → DESCRIPTION + SYNOPSIS.
    """
    simple: list[tuple[str, str]] = []
    artist = ", ".join(metadata.get("performers", []) or [])
    if artist:
        simple.append(("ARTIST", artist))
    if metadata.get("site"):
        simple.append(("ALBUM", str(metadata["site"])))
    if metadata.get("release_date"):
        simple.append(("DATE_RELEASED", str(metadata["release_date"])))
    comment = ", ".join(metadata.get("tags", []) or [])
    if comment:
        simple.append(("COMMENT", comment))
    if metadata.get("title"):
        simple.append(("TITLE", str(metadata["title"])))
    description = (metadata.get("description") or "").strip()
    if description:
        simple.append(("DESCRIPTION", description))
        simple.append(("SYNOPSIS", description))
    return simple


def _append_mkv_values(tag, values: list[tuple[str, str]]) -> None:
    for name, value in values:
        simple = ET.SubElement(tag, "Simple")
        ET.SubElement(simple, "Name").text = name
        ET.SubElement(simple, "String").text = value


def build_mkv_tags_xml(metadata: dict) -> Optional[str]:
    """
    Build a Matroska tags XML document (matroskatags.dtd) from metadata.

    Returns the serialised <Tags> element, or None when there are no tag values.
    Values are escaped by ElementTree, so API/user-supplied strings are safe.
    """
    values = _mkv_tag_values(metadata)
    if not values:
        return None
    tags = ET.Element("Tags")
    tag = ET.SubElement(tags, "Tag")
    ET.SubElement(tag, "Targets")  # empty Targets = applies to the whole file
    _append_mkv_values(tag, values)
    return ET.tostring(tags, encoding="unicode")


def _is_global_mkv_tag(tag) -> bool:
    targets = tag.find("Targets")
    return targets is None or not any(targets.find(name) is not None
                                      for name in _MKV_TARGET_UID_NAMES)


def _is_default_language(simple) -> bool:
    language = simple.findtext("TagLanguageIETF") or simple.findtext("TagLanguage") or ""
    return language.strip().lower() in _MKV_DEFAULT_LANGUAGES


def _whole_file_tag(tags, global_tags):
    """The tag new whole-file values belong in, created if the file has none."""
    for tag in global_tags:
        target_value = (tag.findtext("Targets/TargetTypeValue") or _MKV_ALBUM_TARGET_VALUE).strip()
        if target_value == _MKV_ALBUM_TARGET_VALUE:
            return tag
    tag = ET.SubElement(tags, "Tag")
    ET.SubElement(tag, "Targets")
    return tag


def merge_mkv_tags_xml(existing_xml: Optional[str], metadata: dict) -> Optional[str]:
    """Merge metadata into a file's existing tags, for ``--tags global:``.

    That option REPLACES every global tag, so writing only our own fields would
    destroy whatever else the file carries. Here a field with a new value replaces
    its default-language entry; everything else stays: unknown names, nested
    values, other-language variants, and fields with no new value.

    Tags aimed at a specific track, edition, chapter or attachment are left out,
    because the replacement never touches them. Raises ParseError on malformed
    input so a caller can't overwrite tags it failed to read.
    """
    values = _mkv_tag_values(metadata)
    if not values:
        return None
    if not existing_xml or not existing_xml.strip():
        return build_mkv_tags_xml(metadata)

    tags = ET.fromstring(existing_xml)
    for tag in [tag for tag in tags.findall("Tag") if not _is_global_mkv_tag(tag)]:
        tags.remove(tag)
    global_tags = tags.findall("Tag")

    replaced_names = {name for name, _ in values}
    for tag in global_tags:
        for simple in tag.findall("Simple"):
            name = (simple.findtext("Name") or "").strip().upper()
            if name in replaced_names and _is_default_language(simple):
                tag.remove(simple)

    _append_mkv_values(_whole_file_tag(tags, global_tags), values)
    return ET.tostring(tags, encoding="unicode")


def summarize_streams(probe: dict) -> dict:
    """The parts of an ffprobe report that a stream-copy rewrite must keep."""
    streams = []
    for stream in probe.get("streams", []):
        tags = stream.get("tags") or {}
        disposition = stream.get("disposition") or {}
        streams.append({
            **{field: stream.get(field) for field in _KEPT_STREAM_FIELDS},
            "language": _meaningful_language(tags.get("language") or tags.get("LANGUAGE")),
            "title": tags.get("title") or tags.get("TITLE"),
            "filename": tags.get("filename"),
            "mimetype": tags.get("mimetype"),
            "timecode": tags.get("timecode"),
            "codec_tag_string": stream.get("codec_tag_string"),
            "dispositions": sorted(flag for flag in _KEPT_DISPOSITIONS if disposition.get(flag)),
            "all_flags": sorted(flag for flag, active in disposition.items() if active),
            "side_data": sorted(side.get("side_data_type", "")
                                for side in stream.get("side_data_list") or []),
        })
    chapters = [(chapter.get("tags") or {}).get("title") for chapter in probe.get("chapters", [])]
    return {"streams": streams, "chapters": chapters}


def _meaningful_language(language: Optional[str]) -> Optional[str]:
    return None if language == _UNDETERMINED_LANGUAGE else language


def _is_timecode_track(stream: dict) -> bool:
    return stream["codec_type"] == "data" and stream["codec_tag_string"] == _TIMECODE_TAG


def remux_stream_arguments(summary: dict, out_suffix: str) -> list[str]:
    """FFmpeg arguments that carry every stream across, each one named explicitly.

    The MOV family's timecode track is the one exception: its muxer refuses to copy
    the track and writes a new one from the video's timecode tag. The output check
    confirms it came back.
    """
    regenerated = out_suffix in _MOV_FAMILY_SUFFIXES
    mapped = [(index, stream) for index, stream in enumerate(summary["streams"])
              if not (regenerated and _is_timecode_track(stream))]
    arguments = [argument for index, _stream in mapped for argument in ("-map", f"0:{index}")]
    arguments.append("-copy_unknown")
    # Left to itself FFmpeg marks the first stream of a type as default when none
    # is, which makes players show a subtitle the file left off. Setting any stream's
    # flags by hand turns that off, and the other streams keep their own.
    if mapped:
        arguments.extend(["-disposition:0", "+".join(mapped[0][1]["all_flags"]) or "0"])
    return arguments


def _stream_label(stream: dict) -> str:
    return stream["filename"] or stream["codec_name"] or stream["codec_type"] or "unknown"


def _changes_to_stream(before: dict, after: dict) -> list[str]:
    fields = (*_KEPT_STREAM_FIELDS, "language", "title", "filename", "mimetype", "timecode")
    changed = [field for field in fields
               if before[field] is not None and before[field] != after[field]]
    if before["dispositions"] != after["dispositions"]:
        changed.append("dispositions")
    if not set(before["side_data"]) <= set(after["side_data"]):
        changed.append("side data")
    return changed


def streams_not_kept(before: dict, after: dict) -> list[str]:
    """What the rewrite lost or altered, as short phrases. Empty means safe to commit.

    Compares only what the source states. Timestamps are left out because a chapter
    legitimately follows its streams when a muxer shifts their start.
    """
    def split(summary):
        streams = summary["streams"]
        return ([stream for stream in streams if not _is_timecode_track(stream)],
                [stream for stream in streams if _is_timecode_track(stream)])

    kept_before, timecodes_before = split(before)
    kept_after, timecodes_after = split(after)
    problems = []
    if len(kept_before) > len(kept_after):
        missing = kept_before[len(kept_after):]
        problems.append("lost " + ", ".join(map(_stream_label, missing)))
    if len(kept_before) < len(kept_after):
        problems.append("gained a stream")
    for stream_before, stream_after in zip(kept_before, kept_after):
        changed = _changes_to_stream(stream_before, stream_after)
        if changed:
            problems.append(f"{_stream_label(stream_before)} changed {', '.join(changed)}")
    if len(timecodes_before) != len(timecodes_after):
        problems.append("lost the timecode track")
    if before["chapters"] != after["chapters"]:
        problems.append("changed the chapters")
    return problems


def plan_embed(
    ext: str,
    mode: str,
    *,
    has_mkvpropedit: bool = False,
    has_atomicparsley: bool = False,
    clear_metadata: bool = False,
    is_linked: bool = False,
) -> list[str]:
    """
    Return the ordered list of embedding strategies to attempt for one file.

    The list is tried in order until one succeeds; "remux" is always appended as
    the universal fallback after an in-place attempt, so the final on-disk result
    matches plain "embed" even when the in-place tool is missing or fails.

    Args:
        ext: lowercased file extension (e.g. ".mkv").
        mode: public mode — one of EMBED_MODES (aliases: "remux" ≡ embed, "inplace" ≡ smart).
              "embed_only" shares "smart"'s in-place container plan and
              "remux_only" shares "embed"'s remux plan — each pair differs only
              by whether the app also writes a sidecar, which is decided
              outside this planner.
        has_mkvpropedit / has_atomicparsley: whether each in-place tool resolved.
        clear_metadata: user wants pre-existing container metadata dropped
            before writing. Only the remux can truly strip unknown/stale tags —
            in-place editors overwrite the fields they know and leave the rest —
            so this forces the remux path for every mode that embeds.
        is_linked: the file shares its data with another path (hardlink) or is a
            symlink. Nothing is written to the container then: an in-place editor
            would change the other path's bytes, and a remux would silently turn
            the link into a full independent copy. Copying first is the explicit
            way to get a separately tagged file.

    Returns:
        e.g. ["mkvpropedit", "remux"], ["atomicparsley", "remux"], ["remux"], [].
    """
    ext = (ext or "").lower()

    if not writes_container(mode) or is_linked:
        return []
    if clear_metadata:
        return ["remux"]
    if mode in ("embed", "remux", "remux_only"):
        return ["remux"]

    # "smart" / "inplace" / "embed_only": prefer the fast in-place editor for the
    # container, then fall back to the remux.
    if ext in MATROSKA_EXTS and has_mkvpropedit:
        return ["mkvpropedit", "remux"]
    if ext in MP4_LIKE_EXTS and has_atomicparsley:
        return ["atomicparsley", "remux"]
    return ["remux"]
