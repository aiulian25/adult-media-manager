"""
Adult scene detector - extracts metadata from filenames.
Supports common adult content filename patterns.
"""

import re
from datetime import date, datetime
from pathlib import Path
from dataclasses import dataclass, field, replace
from typing import Optional
from enum import Enum

from app.core.matcher import normalize


class MediaType(str, Enum):
    SCENE = "scene"
    UNKNOWN = "unknown"


@dataclass
class AdultDetectionResult:
    """Detection result from filename parsing."""
    media_type: MediaType
    clean_name: str
    site: Optional[str] = None
    performers: list[str] = field(default_factory=list)
    scene_title: Optional[str] = None
    release_date: Optional[str] = None  # YYYY-MM-DD
    year: Optional[int] = None
    quality: Optional[str] = None  # 720p, 1080p, 2160p, 4K
    source: Optional[str] = None  # WEB-DL, BluRay, DVDRip
    video_format: Optional[str] = None  # x264, x265, HEVC
    group: Optional[str] = None
    original_filename: str = ""
    # Derived signals (review item D4) — surfaced for matching/search:
    #   normalized_name: lowercased, separators→spaces, scene-release junk
    #                    (XXX/1080p/WEB-DL/x265/-GROUP…) stripped.
    #   tokens:          unique word tokens of normalized_name (cheap pre-filter).
    normalized_name: str = ""
    tokens: list[str] = field(default_factory=list)
    # F8: "folder" when site/title/date were (partly) inferred from an ancestor
    # directory name rather than the filename; None otherwise. The UI shows a
    # subtle hint so the user knows where the guess came from.
    context_source: Optional[str] = None
    # What to search a provider for: the words of the name without release tags,
    # and not cut at a performer/title boundary that is only a guess.
    search_text: str = ""
    # Other ways the same name can be read, likeliest first, each a dict of the
    # fields above that it would set (see Reading). The fields above are the
    # preferred reading; a caller that has candidate scenes can try the others.
    readings: list[dict] = field(default_factory=list)


@dataclass
class Reading:
    """One interpretation of a file's name and folders."""
    site: Optional[str] = None
    performers: list[str] = field(default_factory=list)
    scene_title: Optional[str] = None
    release_date: Optional[str] = None
    year: Optional[int] = None
    from_folder: bool = False

    def as_fields(self) -> dict:
        return {"site": self.site, "performers": self.performers,
                "scene_title": self.scene_title, "release_date": self.release_date}


@dataclass
class NameReadings:
    """Every reading of one name, the preferred one first, and what to search for."""
    readings: list[Reading]
    search_text: str = ""


# Video file extensions — all formats the scanner will consider
VIDEO_EXTENSIONS = {
    # MPEG-4 / ISO Base Media
    ".mp4", ".m4v", ".m4b", ".m4p",
    # Matroska
    ".mkv", ".mk3d",
    # QuickTime / Apple
    ".mov", ".qt",
    # AVI / DivX / Xvid
    ".avi", ".divx", ".xvid",
    # Windows Media
    ".wmv", ".asf", ".wtv", ".dvr-ms",
    # Flash / FLV
    ".flv", ".f4v", ".f4p",
    # WebM
    ".webm",
    # Ogg / Theora
    ".ogv", ".ogm", ".ogg",
    # MPEG / Transport Streams
    ".mpg", ".mpeg", ".mpe", ".m1v", ".m2v",
    ".ts", ".m2ts", ".mts", ".trp", ".tp",
    # DVD
    ".vob", ".ifo",
    # RealMedia  (read-only — metadata embedded via NFO sidecar)
    ".rmvb", ".rm", ".ra", ".rv",
    # 3GPP / Mobile
    ".3gp", ".3g2", ".3gpp", ".3gpp2",
    # Digital Video / Camcorder
    ".dv", ".dif",
    # Nullsoft / other streaming  (read-only)
    ".nsv",
    # AMV (portable media players)
    ".amv",
    # HEVC / H.264 raw
    ".hevc", ".h264", ".h265",
    # Miscellaneous
    ".nut", ".mxf", ".roq", ".fli", ".flc",
}

SUBTITLE_EXTENSIONS = {".srt", ".sub", ".ass", ".ssa", ".idx", ".sup", ".vtt"}


# "[Site] Performer - Scene Title (YYYY-MM-DD)" and "Site - Performer - Scene Title
# (YYYY-MM-DD)": every field has its own delimiter, so there is one way to read them.
_DELIMITED_PATTERNS = [
    re.compile(r'^\[([^\]]+)\]\s*([^-]+?)\s*-\s*([^(]+?)\s*\((\d{4}-\d{2}-\d{2})\)'),
    re.compile(r'^([^-]+?)\s*-\s*([^-]+?)\s*-\s*([^(]+?)\s*\((\d{4}-\d{2}-\d{2})\)'),
]


# Quality patterns
QUALITY_PATTERN = re.compile(r'\b(720p|1080p|2160p|4K|UHD)\b', re.IGNORECASE)

# Source patterns
SOURCE_PATTERN = re.compile(r'\b(WEB-DL|WEBRip|BluRay|BRRip|DVDRip|HDTV)\b', re.IGNORECASE)

# Video format patterns
FORMAT_PATTERN = re.compile(r'\b(x264|x265|HEVC|H\.264|H\.265|AVC)\b', re.IGNORECASE)

# Release group pattern
GROUP_PATTERN = re.compile(r'-([A-Z0-9]+)$', re.IGNORECASE)

# Release tags are not part of a title. The hard ones mean nothing else, so they
# are dropped wherever they stand. The soft ones are also ordinary words and
# numbers ("Proper Ladies", "Scene 51", "HD Remaster"), so they are dropped only
# after a hard tag, where a release name keeps its technical tail.
_HARD_TAG = (
    r'xxx|'
    r'480p|540p|576p|720p|1080p|1440p|2160p|4k|uhd|'
    r'web-?dl|web-?rip|webcap|bluray|blu-?ray|brrip|bdrip|dvdrip|hdtv|hdrip|'
    r'x ?264|x ?265|h ?264|h ?265|hevc|avc|xvid|divx'
)
_SOFT_TAG = (
    r'hdr|hd|sd|aac|ac3|dts|mp3|flac|opus|2 0|5 1|7 1|'
    r'multi|internal|proper|repack|uncut|remux|mp4|mkv|avi|wmv|mov'
)
HARD_TAG_RE = re.compile(rf'\b(?:{_HARD_TAG})\b', re.IGNORECASE)
_SOFT_TAG_RE = re.compile(rf'\b(?:{_SOFT_TAG})\b', re.IGNORECASE)
_HARD_TAG_TOKEN_RE = re.compile(rf'(?:{_HARD_TAG}|h26[45])', re.IGNORECASE)
_RELEASE_GROUP_RE = re.compile(r'-[A-Za-z0-9]+\s*$')
_SPLIT_CODEC_RE = re.compile(r'\b[Hh][._ ]26([45])\b')

# "Site - Title (YYYY-MM-DD)" / "Site - Title" — a very common naming style the
# pattern table doesn't cover. Consolidated here (from main._extract_site_title)
# so BOTH datasources get site/title/date from these files (review item D4).
_SITE_TITLE_RE = re.compile(r'^(?P<site>.+?)\s+[-–]\s+(?P<title>.+?)\s*$')
_DATE_SUFFIX_RE = re.compile(r'\s*\((\d{4})[-./](\d{2})[-./](\d{2})\)\s*$')
# AMM's own names. "{performer} - {scene} ({site})" is the default template.
_TRAILING_SITE_RE = re.compile(r'^(?P<body>.+?)\s+\((?P<site>[^()]+)\)$')
_LEAD_AND_TITLE_RE = re.compile(r'^(?P<lead>.+?)\s+-\s+(?P<title>.+)$')
_SITE_DATE_RE = re.compile(
    r'^(?:(?P<site>.+?)\.)?(?P<date>\d{4}-\d{2}-\d{2})\.(?P<scene>.+?)(?:\.(?:\d{3,4}p|4K|UHD))?$', re.IGNORECASE)
_YEAR_FOLDER_RE = re.compile(r'^(?:19|20)\d{2}$')
_MONTH_FOLDER_RE = re.compile(r'^(?:0[1-9]|1[0-2])$')
_ISO_DATE_TOKEN_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
_TWO_DIGITS_RE = re.compile(r'^\d{2}$')
_FOUR_DIGITS_RE = re.compile(r'^\d{4}$')
_DATE_TOKEN_COUNT = 3
_MARKER_TOKEN = "xxx"
_NAME_JOINERS = frozenset({"and", "&"})
# A performer is most often credited by two words, then one, then three.
_PERFORMER_WORD_COUNTS = (2, 1, 3)
_ET_AL_SUFFIX = " et al"
_PERFORMER_LIST_SEPARATOR = ", "
# Enough to cover the splits of one name; each one is scored against every candidate.
_MAX_OTHER_READINGS = 5
CONTEXT_FOLDER = "folder"


def normalize_filename(name: str) -> str:
    """Return a clean, comparable form of a filename.

    Separators → spaces and release tags dropped (the trailing ``-GROUP`` only
    when a tag shows the name is a release name), then run through
    ``matcher.normalize`` (accents/case/punctuation) so the detector and the
    matcher share ONE normalization definition. A title's own numbers, hyphens
    and words stay.
    """
    return normalize(_without_release_tags(name))


def _without_release_tags(name: str) -> str:
    """``name`` with separators as spaces and its release tags gone, case kept."""
    text = re.sub(r'[._]', ' ', _SPLIT_CODEC_RE.sub(r'h26\1', name))
    first_tag = HARD_TAG_RE.search(text)
    if first_tag is None:
        return clean_text(text)
    head, tail = text[:first_tag.start()], text[first_tag.start():]
    tail = _SOFT_TAG_RE.sub(' ', HARD_TAG_RE.sub(' ', _RELEASE_GROUP_RE.sub(' ', tail)))
    return clean_text(f"{head} {tail}")


def _bracketed_date(text: str) -> tuple[str, Optional[str], Optional[int]]:
    """Split a trailing "(YYYY-MM-DD)" off: (the rest, the date, its year). A date
    that is not on the calendar is dropped and stays unknown."""
    found = _DATE_SUFFIX_RE.search(text)
    if not found:
        return text, None, None
    year, month, day = found.groups()
    release_date, real_year = _calendar_date(int(year), month, day)
    return _DATE_SUFFIX_RE.sub("", text).strip(), release_date, real_year


def _try_site_title(filename: str):
    """Parse 'Site - Title (YYYY-MM-DD)' / 'Site - Title'.

    Returns ``(site, title, release_date|None, year|None)`` or ``None``.
    """
    text, release_date, year = _bracketed_date(filename.strip())
    m = _SITE_TITLE_RE.match(text)
    if not m:
        return None
    site = m.group("site").strip()
    title = clean_text(m.group("title"))
    if not site or not title:
        return None
    return site, title, release_date, year


def is_video_file(path: Path) -> bool:
    """Check if file is a video file."""
    return path.suffix.lower() in VIDEO_EXTENSIONS


def is_subtitle_file(path: Path) -> bool:
    """Check if file is a subtitle file."""
    return path.suffix.lower() in SUBTITLE_EXTENSIONS


def clean_text(text: str) -> str:
    """Clean extracted text - replace dots/underscores with spaces."""
    text = re.sub(r'[._]', ' ', text)
    text = re.sub(r'\s+', ' ', text)
    return text.strip()


def extract_performers(text: str) -> list[str]:
    """
    Extract performer names from text.
    Handles formats like "Jane.Doe" or "Jane_Doe_And_John_Smith"
    """
    # Split on common separators
    text = re.sub(r'[._]', ' ', text)
    text = re.sub(r'\s+and\s+', ',', text, flags=re.IGNORECASE)
    text = re.sub(r'\s+&\s+', ',', text)
    
    performers = [p.strip() for p in text.split(',') if p.strip()]
    return performers if performers else [text.strip()]


# A two-digit year up to this far past the current one is 20xx and anything later
# is 19xx, so a 1999 scene labelled "99.12.31" isn't dated 2099 (A19).
_TWO_DIGIT_YEAR_LEEWAY = 1
_YEARS_PER_CENTURY = 100
_CENTURY_2000 = 2000
_CENTURY_1900 = 1900


def _full_year(two_digit_year: int) -> int:
    current = datetime.now().year % _YEARS_PER_CENTURY
    century = _CENTURY_2000 if two_digit_year <= current + _TWO_DIGIT_YEAR_LEEWAY else _CENTURY_1900
    return century + two_digit_year


def _calendar_date(year: int, month: str, day: str) -> tuple[Optional[str], Optional[int]]:
    """(YYYY-MM-DD, year) for a real date; (None, None) for one like 2023-02-30."""
    try:
        return date(year, int(month), int(day)).isoformat(), year
    except ValueError:
        return None, None


def parse_date(date_str: str) -> tuple[Optional[str], Optional[int]]:
    """
    Parse date string and return (YYYY-MM-DD, year).
    Handles formats: YY.MM.DD, YYYY-MM-DD, YYYY.MM.DD
    """
    # Full date: YYYY-MM-DD or YYYY.MM.DD
    match = re.match(r'(\d{4})[-.](\d{2})[-.](\d{2})', date_str)
    if match:
        year, month, day = match.groups()
        return _calendar_date(int(year), month, day)

    # Short date: YY.MM.DD
    match = re.match(r'(\d{2})[-.](\d{2})[-.](\d{2})', date_str)
    if match:
        two_digit_year, month, day = match.groups()
        return _calendar_date(_full_year(int(two_digit_year)), month, day)

    return None, None


def _is_known(name: str, known_sites: Optional[set]) -> bool:
    return bool(known_sites) and normalize(name) in known_sites


def _folder_names(path: Path) -> list[str]:
    """The names of the folders above the file, nearest first, "" where there is none."""
    names = [parent.name.strip() for parent in list(path.parents)[:3]]
    return names + [""] * (3 - len(names))


def _title_text(text: str) -> str:
    """A title as written: its own dots stay when it is spaced, a dotted one is spaced."""
    return text.strip() if " " in text.strip() else clean_text(text)


def _delimited_reading(stem: str) -> Optional[NameReadings]:
    for pattern in _DELIMITED_PATTERNS:
        found = pattern.match(stem)
        if not found:
            continue
        site, performers, title, written_date = found.groups()
        release_date, year = parse_date(written_date)
        reading = Reading(site.strip(), extract_performers(performers), clean_text(title), release_date, year)
        return NameReadings([reading], reading.scene_title)
    return None


def _default_name_readings(stem: str, parent: str, known_sites: Optional[set]) -> Optional[NameReadings]:
    """"Performer - Scene (Site)" and "Scene (Site)", as the default template writes them.

    The same shape is also "Site - Title (Something)". A studio known at either
    end, or a folder named after the performer, settles it. Otherwise AMM's own
    layout comes first and the other reading is kept beside it.
    """
    found = _TRAILING_SITE_RE.match(stem)
    if not found or _DATE_SUFFIX_RE.search(stem):
        return None
    body, site = found.group("body").strip(), found.group("site").strip()
    split = _LEAD_AND_TITLE_RE.match(body)
    if not split:
        if not _is_known(site, known_sites):
            return NameReadings([Reading(scene_title=clean_text(stem)), Reading(site, scene_title=body)], body)
        return NameReadings([Reading(site, scene_title=body)], body)
    lead, title = split.group("lead").strip(), split.group("title").strip()
    ours = Reading(site, extract_performers(lead), title)
    theirs = Reading(lead, scene_title=f"{title} ({site})")
    if _is_known(lead, known_sites) and not _is_known(site, known_sites):
        return NameReadings([theirs], theirs.scene_title)
    settled = _is_known(site, known_sites) or normalize(parent) == normalize(lead)
    return NameReadings([ours] if settled else [ours, theirs], title)


def _site_date_reading(stem: str, folders: list[str]) -> Optional[NameReadings]:
    """"Site.YYYY-MM-DD.Scene[.Quality]", and the same with no studio written.

    The folder above names the performer only when the one above that is the
    studio the name itself gives. With no studio in the name nothing vouches for
    the folder, so it is kept as a hint.
    """
    found = _SITE_DATE_RE.match(stem)
    if not found:
        return None
    release_date, year = parse_date(found.group("date"))
    site = clean_text(found.group("site") or "") or None
    is_written_by_the_template = bool(site) or " " in found.group("scene")
    if release_date is None or not is_written_by_the_template:
        return None
    parent, grandparent = folders[0], folders[1]
    title = _title_text(found.group("scene"))
    if site is None:
        plain = Reading(None, [], title, release_date, year)
        hint = [replace(plain, performers=_listed_performers(parent), from_folder=True)] if parent else []
        return NameReadings([plain] + hint, title)
    in_its_own_folders = bool(parent) and normalize(grandparent) == normalize(site)
    performers = _listed_performers(parent) if in_its_own_folders else []
    return NameReadings([Reading(site, performers, title, release_date, year, from_folder=in_its_own_folders)], title)


def _listed_performers(text: str) -> list[str]:
    """The names of a "{performers}" folder: "Ann, Zoe et al" → ["Ann", "Zoe"]."""
    listed = text[:-len(_ET_AL_SUFFIX)] if text.endswith(_ET_AL_SUFFIX) else text
    return [name.strip() for name in listed.split(_PERFORMER_LIST_SEPARATOR) if name.strip()]


def _is_release_marker(token: str) -> bool:
    return bool(_HARD_TAG_TOKEN_RE.fullmatch(token))


def _date_at(tokens: list[str], index: int) -> tuple[int, Optional[str], Optional[int]]:
    """(tokens used, date, year) for a date starting at ``index``; 0 used when none does.
    "24.01.12" and "2024.01.12" take three tokens, "2024-01-12" one."""
    if _ISO_DATE_TOKEN_RE.match(tokens[index]):
        return (1, *parse_date(tokens[index]))
    group = tokens[index:index + _DATE_TOKEN_COUNT]
    is_year = _TWO_DIGITS_RE.match(group[0]) or _FOUR_DIGITS_RE.match(group[0])
    if len(group) < _DATE_TOKEN_COUNT or not is_year or not all(map(_TWO_DIGITS_RE.match, group[1:])):
        return 0, None, None
    return (_DATE_TOKEN_COUNT, *parse_date(".".join(group)))


def _name_lengths(words: list[str]) -> list[int]:
    """How many leading words could be the performers, likeliest first. A name
    followed by "and" takes the next name with it; one word is always left as title."""
    limit = len(words) - 1
    lengths = []
    for count in _PERFORMER_WORD_COUNTS:
        length = count
        while length + count < limit and words[length].lower() in _NAME_JOINERS:
            length += 1 + count
        if 1 <= length <= limit and length not in lengths:
            lengths.append(length)
    return lengths


def _splits(words: list[str], site: Optional[str], release_date: Optional[str],
            year: Optional[int]) -> list[Reading]:
    """Each way to cut ``words`` into performers and a title, then no cut at all."""
    cuts = [Reading(site, extract_performers(" ".join(words[:length])), " ".join(words[length:]),
                    release_date, year) for length in _name_lengths(words)]
    return cuts + [Reading(site, [], " ".join(words), release_date, year)]


def _release_readings(stem: str, known_sites: Optional[set]) -> Optional[NameReadings]:
    """A dotted or underscored release name: "Site.YY.MM.DD.Performer.Title.XXX.1080p".

    The words up to the first release tag are the studio, the performers and the
    title, with nothing marking where one ends. A date marks the studio: it is
    what stands before the date, or the first word after a date that leads. With
    no date, a known studio or (in an underscored name) a leading word is taken
    as the studio. Where the performers end is a guess, so every likely cut is
    kept, and the search text is all of the words.
    """
    if " " in stem or not re.search(r'[._]', stem):
        return None
    underscored = "_" in stem and "." not in stem.replace("WEB-DL", "")
    tokens = [token for token in re.split(r'[._]', _SPLIT_CODEC_RE.sub(r'h26\1', stem)) if token]
    is_marked = any(token.lower() == _MARKER_TOKEN for token in tokens)
    first_tag = next((index for index, token in enumerate(tokens) if _is_release_marker(token)), len(tokens))
    words = tokens[:first_tag]

    before_date: list[str] = []
    release_date = year = None
    date_found = False
    for index in range(len(words)):
        used, release_date, year = _date_at(words, index)
        if used:
            before_date, words, date_found = words[:index], words[index + used:], True
            break
    if not words:
        return None

    site = " ".join(before_date) or None
    studio_leads = date_found and not before_date
    if site is None and len(words) > 1 and (studio_leads or _is_known(words[0], known_sites)
                                             or (underscored and is_marked)):
        site, words = words[0], words[1:]
    search_text = " ".join(words)
    cuts = _splits(words, site, release_date, year)
    if site or is_marked or date_found:
        return NameReadings(cuts, search_text)
    # Nothing says this is more than a title: read it as one, and keep the old
    # "Site.Performer.Title" guess as the other reading.
    guessed_site = _splits(words[1:], words[0], release_date, year)[:1] if len(words) > 2 else []
    return NameReadings([cuts[-1]] + guessed_site + cuts[:-1], search_text)


def _under_studio_folder(readings: list[Reading], folder: str, known_sites: Optional[set]) -> list[Reading]:
    """The readings of a file found under ``folder``. A folder AMM knows as a
    studio is the studio. Any other may be one, or just where the library
    starts, so the readings stand without it and are offered again with it."""
    with_studio = [replace(reading, site=folder) for reading in readings]
    return with_studio if _is_known(folder, known_sites) else readings + with_studio


def _dated_folder_readings(stem: str, folders: list[str], known_sites: Optional[set]) -> Optional[NameReadings]:
    """"Site/YYYY/MM/Performer.Scene" and "Site/YYYY/Scene": the folders give the
    year and, above them, the studio; no day is written, so the date stays unknown."""
    month, year_folder, site = folders
    if _MONTH_FOLDER_RE.match(month) and _YEAR_FOLDER_RE.match(year_folder):
        whole = Reading(None, [], _title_text(stem), None, int(year_folder), from_folder=True)
        performer, dot, title = stem.partition(".")
        is_cut = bool(dot and performer.strip() and title.strip())
        readings = [replace(whole, performers=[performer.strip()], scene_title=title.strip()), whole] if is_cut else [whole]
        return NameReadings(_under_studio_folder(readings, site, known_sites) if site else readings,
                            readings[0].scene_title)
    year_folder, site = folders[0], folders[1]
    if _YEAR_FOLDER_RE.match(year_folder):
        readings = [Reading(None, [], _title_text(stem), None, int(year_folder), from_folder=True)]
        return NameReadings(_under_studio_folder(readings, site, known_sites) if site else readings,
                            readings[0].scene_title)
    return None


def _dashed_readings(stem: str, known_sites: Optional[set]) -> Optional[NameReadings]:
    """"Site - Title (Date)" / "Site - Title". Without a studio AMM knows, the
    same shape is the default template with no studio: "Performer - Title"."""
    found = _try_site_title(stem)
    if not found:
        return None
    site, title, release_date, year = found
    as_site = Reading(site, [], title, release_date, year)
    if _is_known(site, known_sites):
        return NameReadings([as_site], title)
    return NameReadings([as_site, Reading(None, extract_performers(site), title, release_date, year)], title)


def _same_name(one: str, other: str) -> bool:
    return bool(one) and normalize(one) == normalize(other)


def _bare_title_readings(stem: str, folders: list[str], known_sites: Optional[set]) -> NameReadings:
    """A name with nothing in it but words, read as a title.

    "Lead.Rest" may be "Site.Scene" or "Performer.Scene" with their other fields
    left out. A studio AMM knows, or a folder above the file with the same name,
    settles it as the studio. Otherwise both are hints, and so are the folders
    above a title, which may be "Site/Performers/" or "Site/": each is kept as
    another reading for the candidates to bear out.
    """
    year_match = re.search(r'\b(19|20)\d{2}\b', stem)
    year = int(year_match.group(0)) if year_match else None
    title = _without_release_tags(stem) or clean_text(stem)
    parent, grandparent = folders[0], folders[1]
    lead, dot, rest = stem.partition(".")
    lead, rest = lead.strip(), _without_release_tags(rest)
    is_pair = bool(dot and lead and rest)
    if is_pair and (_is_known(lead, known_sites) or _same_name(lead, parent) or _same_name(lead, grandparent)):
        in_its_own_folders = _same_name(lead, grandparent) and not _same_name(lead, parent)
        performers = _listed_performers(parent) if in_its_own_folders else []
        return NameReadings([Reading(lead, performers, rest, year=year, from_folder=in_its_own_folders)], rest)

    plain = Reading(scene_title=title, year=year)
    may_be_under_a_studio = bool(parent) and not _is_known(parent, known_sites)
    hints = []
    # Likeliest first: only so many readings are kept (_MAX_OTHER_READINGS).
    if is_pair and " " in stem:
        by_performer = Reading(None, [lead], rest, year=year)
        hints.append(by_performer)
        if may_be_under_a_studio:
            hints.append(replace(by_performer, site=parent, from_folder=True))
        hints.append(Reading(lead, [], rest, year=year))
    if may_be_under_a_studio:
        hints.append(replace(plain, site=parent, from_folder=True))
    if may_be_under_a_studio and grandparent:
        listed = replace(plain, performers=_listed_performers(parent), from_folder=True)
        hints += _under_studio_folder([listed], grandparent, known_sites)
    return NameReadings([plain] + hints, title)


def _read_name(path: Path, known_sites: Optional[set]) -> NameReadings:
    """Read a file's name, the most specific layout first."""
    stem = path.stem
    folders = _folder_names(path)
    has_release_shape = bool(HARD_TAG_RE.search(stem)) or " " not in stem
    return (
        _delimited_reading(stem)
        or _default_name_readings(stem, folders[0], known_sites)
        or _site_date_reading(stem, folders)
        or (None if has_release_shape or " - " in stem else _dated_folder_readings(stem, folders, known_sites))
        or _release_readings(stem, known_sites)
        or _dashed_readings(stem, known_sites)
        or _bare_title_readings(stem, folders, known_sites)
    )


def _site_from_folders(reading: Reading, path: Path, known_sites: Optional[set]) -> None:
    """F8: fill a missing site from up to two ancestor directory names.

    Filename-derived fields are never overwritten: a "Site - Title (Date)"-shaped
    folder supplies the site, plus title/date only when the filename produced no
    structure at all (no performers, no date — the bare-title case, where a
    folder-shaped title is strictly better information); a folder whose
    normalized name is in ``known_sites`` supplies the site alone.
    """
    if reading.site:
        return
    unstructured = not reading.performers and reading.release_date is None
    for name in filter(None, _folder_names(path)[:2]):
        st = _try_site_title(name)
        if st:
            f_site, f_title, f_date, f_year = st
            reading.site = f_site
            if unstructured and f_title:
                reading.scene_title = f_title
            if reading.release_date is None and f_date:
                reading.release_date = f_date
                reading.year = f_year
            reading.from_folder = True
            return
        if _is_known(name, known_sites):
            reading.site = name
            reading.from_folder = True
            return


def detect(path: Path, known_sites: Optional[set] = None) -> AdultDetectionResult:
    """
    Detect adult scene metadata from filename.

    Args:
        path: File path
        known_sites: optional set of NORMALIZED site names (injected by the
            caller — this module stays storage-free, mirroring matcher's
            alias_resolver pattern). A known studio settles a name that can be
            read two ways, and fills a missing site from a folder (F8).

    Returns:
        AdultDetectionResult with the preferred reading in its fields and the
        other readings of the same name in ``readings``
    """
    name = _read_name(path, known_sites)
    preferred, others = name.readings[0], name.readings[1:]
    had_a_site = bool(preferred.site)
    _site_from_folders(preferred, path, known_sites)
    if preferred.site and not had_a_site:
        # A studio the folders settle for the file holds for its other readings too.
        others = [other if other.site else replace(other, site=preferred.site) for other in others]
    result = _build_result(path.stem, preferred.site, preferred.performers, preferred.scene_title,
                           preferred.release_date, preferred.year, None, path.stem)
    result.context_source = CONTEXT_FOLDER if preferred.from_folder else None
    result.search_text = name.search_text if not preferred.from_folder else (preferred.scene_title or "")
    result.readings = [other.as_fields() for other in others if other.as_fields() != preferred.as_fields()
                       ][:_MAX_OTHER_READINGS]
    return result


def _build_result(
    original: str,
    site: Optional[str],
    performers: list[str],
    scene_title: Optional[str],
    release_date: Optional[str],
    year: Optional[int],
    quality: Optional[str],
    filename: str,
) -> AdultDetectionResult:
    """Build detection result with additional metadata extraction."""
    
    # Extract source ("_" counts as part of a word, so it is spaced out first)
    source_match = SOURCE_PATTERN.search(filename.replace("_", " "))
    source = source_match.group(1) if source_match else None
    
    # Extract video format
    format_match = FORMAT_PATTERN.search(filename)
    video_format = format_match.group(1) if format_match else None
    
    # Extract release group
    # ...which is not the "-DL" of a name that ends in its source tag.
    ends_with_source = bool(source_match) and source_match.end() == len(filename)
    group_match = None if ends_with_source else GROUP_PATTERN.search(filename)
    group = group_match.group(1) if group_match else None
    
    # Extract quality if not provided
    if not quality:
        quality_match = QUALITY_PATTERN.search(filename)
        quality = quality_match.group(1) if quality_match else None
    
    clean_name = scene_title or clean_text(filename)

    # Derived signals (D4): a junk-stripped normalized name + unique token set,
    # computed once here so every detection path (patterns, site-title, fallback)
    # carries them consistently.
    normalized_name = normalize_filename(filename)
    tokens = list(dict.fromkeys(normalized_name.split()))

    return AdultDetectionResult(
        media_type=MediaType.SCENE,
        clean_name=clean_name,
        site=site,
        performers=performers,
        scene_title=scene_title,
        release_date=release_date,
        year=year,
        quality=quality,
        source=source,
        video_format=video_format,
        group=group,
        original_filename=original,
        normalized_name=normalized_name,
        tokens=tokens,
    )
