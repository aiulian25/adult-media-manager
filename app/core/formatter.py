"""
Template formatter for adult content naming.
Provides template variables for flexible naming schemes.
"""

import re
import unicodedata
from pathlib import Path
from typing import Optional, Any


# Canonical set of placeholder names apply_template can resolve (the union of
# the bindings from extract_template_vars and the derived keys computed below).
# This is the SINGLE SOURCE OF TRUTH for UI validation — it is surfaced via
# /api/templates and /api/preview-paths so the client never hardcodes a list
# that could silently drift from the formatter and produce false warnings.
TEMPLATE_VARS: frozenset[str] = frozenset({
    "site", "network", "performer", "performers", "scene", "title", "id",
    "clean_name", "date", "year", "month", "day", "quality", "vf", "source", "group",
    "duration", "code",
})


# Preset templates — the ONE list the UI renders its preset buttons from
# (/api/templates → _renderPresetButtons in core.js), so backend changes here
# appear in the UI without HTML edits and the two can never drift (F13).
# "simple" doubles as the server-side fallback for rename requests that
# carry no template, and matches the shipped default of the #template input.
TEMPLATES = {
    "site_date":        "{site}/{performer}/{site}.{date}.{scene}.{quality}",
    # Performer leads the FILENAME (not just the folder): with "No subfolders"
    # the old "{performer}/{site} - {scene}" collapsed to "{site} - {scene}"
    # and the performer vanished from the name entirely — defeating the whole
    # ladies-first ordering. The directory keeps the performer grouping.
    "performer_focus":  "{performer}/{performer} - {scene} ({site})",
    "studio_organized": "{site}/{year}/{scene}",
    "simple":           "{performer} - {scene} ({site})",
    "multi_performer":  "{site}/{performers}/{scene}",
    "dated_folders":    "{site}/{year}/{month}/{performer}.{scene}",
}


# A "/" inside a title or a name is text, not a folder: only a "/" written in the
# template itself makes folders (A02). "24/7 Party" becomes "24-7 Party".
_SEPARATOR_IN_VALUE = re.compile(r"[/\\]")
_SEPARATOR_REPLACEMENT = "-"
_ISO_DATE_LENGTH = len("YYYY-MM-DD")
# Where a value sits while the template's own separators are tidied (A05).
_VALUE_MARK = "\x00"
_VALUE_MARK_PATTERN = re.compile(r"\x00(\d+)\x00")
_SCENE_KEYS = frozenset({"scene", "title"})
# Invisible formatting characters (Unicode "Cf") can hide or disguise part of a name:
# a bidirectional control shows "Scene\u202egpj.exe" as "Sceneexe.jpg", a zero-width
# space makes two names look alike (A06). The joiners emoji and some scripts need
# stay, as do the tag characters that spell subdivision flags such as Scotland's.
_KEPT_FORMAT_CHARACTERS = frozenset({"\u200c", "\u200d"})
_EMOJI_TAG_CHARACTERS = range(0xE0020, 0xE0080)
_FORMAT_CATEGORY = "Cf"


def _shown(character: str) -> bool:
    return (unicodedata.category(character) != _FORMAT_CATEGORY or character in _KEPT_FORMAT_CHARACTERS
            or ord(character) in _EMOJI_TAG_CHARACTERS)


def _as_name_text(value: Any) -> str:
    return _SEPARATOR_IN_VALUE.sub(_SEPARATOR_REPLACEMENT, str(value))


def _pad(value: Any, width: int = 2) -> str:
    """Zero-pad a number."""
    if value is None:
        return ""
    try:
        return str(int(value)).zfill(width)
    except (ValueError, TypeError):
        return str(value)


def apply_template(template: str, bindings: dict[str, Any]) -> str:
    """
    Apply a naming template with {variable} placeholders.
    
    Supported variables:
      {site}        - Site/studio name
      {network}     - Parent network
      {performer}   - Primary performer (first in list)
      {performers}  - All performers (comma-separated)
      {scene}       - Scene title
      {title}       - Alias for {scene}
      {id}          - Scene ID from TPDB
      {date}        - Release date (YYYY-MM-DD)
      {year}        - Year only (YYYY)
      {month}       - Month only (MM)
      {day}         - Day only (DD)
      {quality}     - Resolution (1080p, 4K, etc.)
      {vf}          - Video format (x264, x265)
      {source}      - Source (WEB-DL, BluRay)
      {group}       - Release group
    
    Args:
        template: Template string with {var} placeholders
        bindings: Dictionary of template variables
        
    Returns:
        Formatted string
    """
    # Pre-compute derived bindings
    # A provider date can carry a time ("2023-07-28T10:00:00"); names use the day (A03).
    date = str(bindings.get("date") or "")[:_ISO_DATE_LENGTH]
    performers_list = bindings.get("performers", [])
    
    # Date components
    year = ""
    month = ""
    day = ""
    if len(date) == _ISO_DATE_LENGTH:
        parts = date.split("-")
        if len(parts) >= 3:
            year = parts[0]
            month = parts[1]
            day = parts[2]
    elif bindings.get("year"):
        year = str(bindings.get("year"))
    
    # Performers. {performer} is always the first name; {performers} renders at
    # most `performer_limit` names then "et al" (F9) so group scenes can't blow
    # past the filesystem's 255-byte component cap. Default 3; 0/negative = all.
    performer = performers_list[0] if performers_list else ""
    try:
        _plimit = int(bindings.get("performer_limit"))
    except (TypeError, ValueError):
        _plimit = 3
    if _plimit <= 0:
        _plimit = None  # "All" — today's unbounded join
    if performers_list and _plimit and len(performers_list) > _plimit:
        performers_str = ", ".join(str(p) for p in performers_list[:_plimit]) + " et al"
    else:
        performers_str = ", ".join(performers_list) if performers_list else ""

    # Duration → "NNmin" (whole minutes, floored). Read from raw seconds under
    # either "duration_seconds" (what a scanned file_data carries) or "duration"
    # (what extract_template_vars binds). Empty string when absent/zero/invalid,
    # so {duration} simply renders to nothing rather than crashing.
    _dur_raw = bindings.get("duration_seconds")
    if _dur_raw is None:
        _dur_raw = bindings.get("duration")
    duration_str = ""
    try:
        _secs = float(_dur_raw)
        if _secs > 0:
            duration_str = f"{int(_secs // 60)}min"
    except (TypeError, ValueError):
        duration_str = ""

    derived = {
        "date": date,
        "year": year,
        "month": month,
        "day": day,
        "performer": performer,
        "performers": performers_str,
        "title": bindings.get("scene", ""),  # Alias for scene
        "duration": duration_str,
    }
    
    all_bindings = {**bindings, **derived}
    
    # §4.5 — If {scene}/{title} is empty, the TPDB scene {id} stands in, otherwise
    # {clean_name} from the detector, so every output path keeps a unique part.
    scene_fallback = ""
    if not all_bindings.get("scene"):
        identifier = all_bindings.get("id")
        identifier_text = str(identifier).strip() if identifier is not None else ""
        scene_fallback = identifier_text or str(all_bindings.get("clean_name") or "").strip()

    # The tidy-up below is for separators that EMPTY variables leave behind, so it
    # runs over the template's own text only: each value waits as a numbered mark,
    # and a title's own "..." or "--" comes through untouched (A05).
    values: list[str] = []

    def mark(match: re.Match) -> str:
        key = match.group(1)
        value = all_bindings.get(key)
        if key in _SCENE_KEYS and not value:
            value = scene_fallback
        if value is None or value == "":
            return ""
        values.append(_as_name_text(value).replace(_VALUE_MARK, ""))
        return f"{_VALUE_MARK}{len(values) - 1}{_VALUE_MARK}"

    structure = re.sub(r'\{(\w+)\}', mark, template)
    structure = re.sub(r'  +', ' ', structure)  # Multiple spaces
    structure = re.sub(r'\s*-\s*-\s*', ' - ', structure)  # Double dashes
    structure = re.sub(r'/+', '/', structure)  # Multiple slashes
    structure = re.sub(r'\s*\(\s*\)', '', structure)  # Empty parens
    structure = re.sub(r'\s*\[\s*\]', '', structure)  # Empty brackets
    # Dot runs from empty dot-separated bindings ("{site}.{code}.{scene}" with
    # no code → "Site..Scene"). Component-edge dots ("/." , "./") drop too, so an
    # empty leading binding can't produce a hidden dotfile. A value can't make a
    # ".." folder: it holds no "/" and build_new_path trims every part's dots.
    structure = re.sub(r'\.\.+', '.', structure)
    structure = re.sub(r'/\.+', '/', structure)   # leading dots in a component
    structure = re.sub(r'\.+/', '/', structure)   # trailing dots in a component
    result = _VALUE_MARK_PATTERN.sub(lambda placed: values[int(placed.group(1))], structure)
    return result.strip(' -/.')


# ext4/btrfs/xfs and the usual NAS protocols cap each path COMPONENT at 255
# bytes (NAME_MAX) — not characters, bytes. Enforced at generation time (F9) so
# an over-long template result is deterministically shortened instead of
# erroring the whole row at rename time with a raw OSError.
_MAX_COMPONENT_BYTES = 255


def _truncate_component(name: str, reserve: int = 0) -> str:
    """UTF-8-truncate one path component to 255 bytes minus ``reserve``.

    The byte cut uses ``errors="ignore"`` so a multi-byte character straddling
    the boundary is dropped whole (never mojibake). Trailing ` ._-` separators
    left dangling by the cut are stripped — unless that would empty the
    component, in which case the raw cut is kept.
    """
    budget = _MAX_COMPONENT_BYTES - max(0, reserve)
    raw = name.encode("utf-8")
    if len(raw) <= budget:
        return name
    cut = raw[:budget].decode("utf-8", errors="ignore")
    stripped = cut.rstrip(" ._-")
    return stripped if stripped else cut


def sanitize_filename(name: str) -> str:
    """
    Remove characters not allowed in filenames.
    
    Args:
        name: Filename or path component
        
    Returns:
        Sanitized string
    """
    # Replace problematic characters
    name = re.sub(r'[<>:"/\\|?*]', '', name)
    
    # Replace control characters
    name = re.sub(r'[\x00-\x1f]', '', name)

    # Invisible formatting characters that could disguise the name (A06)
    name = "".join(filter(_shown, name))
    
    # Collapse whitespace
    name = re.sub(r'\s+', ' ', name)
    
    # Trim dots and spaces from ends (Windows compat)
    name = name.strip('. ')
    
    return name


UNUSABLE_NAME_MESSAGE = ("The naming template leaves this file without a name: once unusable characters "
                         "are removed, its file-name part has no letter or digit. Nothing was changed.")


class UnusableName(ValueError):
    """The template gives this file no usable name."""


def build_new_path(
    original_path: Path,
    template: str,
    bindings: dict[str, Any],
    output_dir: Optional[Path] = None,
    report: Optional[dict] = None,
) -> Path:
    """
    Build new file path from template.

    Args:
        original_path: Original file path
        template: Naming template
        bindings: Template variables
        output_dir: Output directory (default: same as original)
        report: optional out-param dict (F10) — filled with
            ``{"truncated": bool}``: True when any component was shortened to
            fit the 255-byte NAME_MAX budget, so the preflight modal can call
            it out before the user commits.

    Returns:
        New file path

    Raises:
        UnusableName: the file-name part is empty after sanitizing.
    """
    # Apply template
    new_name = apply_template(template, bindings)

    # Sanitize each path component first, then drop the empty ones: a folder
    # whose variables were all blank is skipped. The file name itself must
    # survive sanitizing with at least one letter or digit, in any script —
    # "***", an empty {title} or a bare " - " between blank variables leaves
    # nothing to name the file. It is refused rather than becoming ".mp4", "-"
    # or a made-up name that would differ between the preview and the rename.
    # The template's own file-name part is judged, not the last piece of the
    # output: apply_template trims a dangling "/", so "{site}/{scene}" with no
    # scene would otherwise name the file after its site.
    file_part = sanitize_filename(apply_template(template.rsplit("/", 1)[-1], bindings))
    if not any(character.isalnum() for character in file_part):
        raise UnusableName(UNUSABLE_NAME_MESSAGE)
    parts = [part for part in map(sanitize_filename, new_name.split("/")) if part]

    # Add file extension from original
    extension = original_path.suffix

    # Byte-budget every component (F9). The final one reserves room for the
    # extension plus 8 bytes for a collision suffix (" (NN)", F1) so appending
    # either can never push it back over NAME_MAX.
    reserve_last = len(extension.encode("utf-8")) + 8
    budgeted = ([_truncate_component(p) for p in parts[:-1]]
                + [_truncate_component(parts[-1], reserve=reserve_last)])
    if report is not None:
        report["truncated"] = budgeted != parts
    parts = budgeted

    parts[-1] = parts[-1] + extension

    # Build path
    if output_dir:
        base = output_dir
    else:
        base = original_path.parent

    new_path = base
    for part in parts:
        new_path = new_path / part

    return new_path


def _strip_performer_prefix(title: str, performers: list) -> str:
    """
    Strip performer names from the start of TPDB scene titles.

    TPDB commonly formats scene titles as "Performer Name, Actual Title"
    (e.g. "Sladyen Skaya, Anal Debut").  This strips that prefix so
    {scene} only contains the actual scene title ("Anal Debut").

    Returns the original title unchanged when the stripped result would be
    empty (e.g. TPDB returned only "Performer Name, ").
    """
    if not title or not performers:
        return title
    for performer in performers:
        if not performer:
            continue
        # Match "Performer, Title" or "Performer And Performer2, Title"
        prefix = str(performer) + ", "
        if title.lower().startswith(prefix.lower()):
            stripped = title[len(prefix):].strip()
            return stripped if stripped else title
    return title


def extract_template_vars(
    scene_data: dict,
    file_data: dict,
    performer_limit: Optional[int] = None,
) -> dict[str, Any]:
    """
    Extract template variables from scene and file data.

    Args:
        scene_data: Metadata from TPDB
        file_data: Detected file metadata
        performer_limit: Max names {performers} renders before "et al" (F9);
            None → apply_template's default (3), 0 → all

    Returns:
        Dictionary of template variables
    """
    performers = scene_data.get("performers") or file_data.get("performers", [])
    raw_title = scene_data.get("title") or file_data.get("scene_title", "")
    scene_title = _strip_performer_prefix(raw_title, performers)

    return {
        "site": scene_data.get("site") or file_data.get("site", ""),
        "network": scene_data.get("network", ""),
        # Studio's canonical scene code (StashDB `code`, F6). TPDB scenes lack
        # the key → empty string, and apply_template collapses the empty slot.
        "code": scene_data.get("code") or "",
        "performers": performers,
        "scene": scene_title,
        "id": scene_data.get("id", ""),
        "clean_name": file_data.get("clean_name", ""),
        "date": scene_data.get("release_date") or file_data.get("release_date", ""),
        "year": None,  # Will be derived from date
        "month": None,  # Will be derived from date
        "day": None,  # Will be derived from date
        # Prefer the file's detected resolution; fall back to the scene's quality
        # (e.g. a manual/confirmed match that carries the user's chosen quality)
        # so {quality} still resolves when the filename had no resolution token.
        # Mirrors the scene→file fallback already used for site/date above.
        "quality": file_data.get("quality") or scene_data.get("quality", ""),
        "vf": file_data.get("video_format", ""),
        "source": file_data.get("source", ""),
        "group": file_data.get("group", ""),
        # Raw runtime seconds (from the scan's ffprobe / API); apply_template
        # renders {duration} from this as "NNmin". Falls back to the API scene's
        # duration when the file wasn't probed at scan time.
        "duration": file_data.get("duration_seconds") or scene_data.get("duration"),
        # {performers} cap (F9) — rides in the bindings so apply_template and
        # every preview/rename path see the same value.
        "performer_limit": performer_limit,
    }
