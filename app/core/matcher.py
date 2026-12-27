"""
Similarity matching engine for adult content.
Scores matches between detected files and API metadata.
"""

import os
import re
import unicodedata
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Optional
from datetime import datetime, timedelta


def normalize(text: str) -> str:
    """
    Normalize text for comparison.
    Strips accents, lowercases, collapses whitespace.
    """
    if not text:
        return ""
    
    # Decompose unicode, strip combining marks (accents)
    text = unicodedata.normalize("NFD", text)
    text = "".join(c for c in text if unicodedata.category(c) != "Mn")
    text = text.lower()
    
    # Normalize separators
    text = re.sub(r'[._\-–—:;!?,\'\"()[\]{}]', ' ', text)
    text = re.sub(r'\s+', ' ', text)
    return text.strip()


def tokenize(text: str) -> list[str]:
    """Split normalized text into word tokens."""
    return normalize(text).split()


def name_similarity(a: str, b: str) -> float:
    """
    String similarity using SequenceMatcher.
    
    Args:
        a: First string
        b: Second string
        
    Returns:
        Similarity score 0.0-1.0
    """
    if not a or not b:
        return 0.0
    
    a_norm = normalize(a)
    b_norm = normalize(b)
    
    if not a_norm or not b_norm:
        return 0.0
    
    return SequenceMatcher(None, a_norm, b_norm).ratio()


# Single-token performer names ("Mia", "Riley") are highly ambiguous — many
# performers share a first name — so a single token aligning with one token of a
# full name is only weak evidence and must not be credited like a full match
# (review item D5: over-crediting short/substring names). This caps such cases.
SINGLE_TOKEN_SCORE = 0.5
# One first OR last name aligning between two full names (e.g. "Mia Malkova" vs
# "Mia Khalifa") is similarly ambiguous and down-weighted from the old flat 0.7.
PARTIAL_NAME_SCORE = 0.5


def _initials_align(a: str, b: str) -> bool:
    """True when one token is a single-letter initial of the other (d ↔ doe)."""
    if a == b:
        return True
    if len(a) == 1 and b.startswith(a):
        return True
    if len(b) == 1 and a.startswith(b):
        return True
    return False


def _performer_pair_score(f_perf: str, a_perf: str) -> float:
    """
    Score a single filename-performer against a single API-performer (0.0–1.0).

    Token-aware (review item D5) instead of the old character-substring test,
    which over-credited short names: "mia" was a substring of "mia malkova",
    "mia khalifa", … (all 0.9), and "ana" a substring of "ariana". The rules:

    - Exact normalized match → 1.0.
    - Two full names (first+last each): require BOTH to align for a strong score;
      first matches with the surname an initial of the other → 0.9; only one of
      first/last aligning is ambiguous → PARTIAL_NAME_SCORE.
    - A single-token name aligning with one token of a full name is weak evidence
      → SINGLE_TOKEN_SCORE (no longer 0.9).
    - Otherwise a conservative fuzzy fallback.
    """
    if f_perf == a_perf:
        return 1.0

    f_parts = f_perf.split()
    a_parts = a_perf.split()
    if not f_parts or not a_parts:
        return 0.0

    f_multi = len(f_parts) > 1
    a_multi = len(a_parts) > 1

    if f_multi and a_multi:
        first_align = _initials_align(f_parts[0], a_parts[0])
        last_align = _initials_align(f_parts[-1], a_parts[-1])
        if f_parts[0] == a_parts[0] and f_parts[-1] == a_parts[-1]:
            return 1.0
        if first_align and last_align:
            # At least one side abbreviated (Jane Doe vs Jane D.) — strong, not exact.
            return 0.9
        if first_align or last_align:
            # Only one name component aligns — could be a different performer.
            return PARTIAL_NAME_SCORE
    else:
        # One side is a lone token; only credit a token-equality, and only weakly.
        single = f_parts if not f_multi else a_parts
        multi = a_parts if not f_multi else f_parts
        if single[0] in multi:
            return SINGLE_TOKEN_SCORE

    # Conservative fuzzy fallback for typos / spacing variants.
    similarity = name_similarity(f_perf, a_perf)
    return similarity if similarity > 0.85 else 0.0


def match_performers(
    file_performers: list[str],
    api_performers: list[str],
    alias_resolver=None,
) -> float:
    """
    Match performers with token-aware fuzzy matching.

    Handles:
    - Name variations (Jane Doe vs Jane D.)
    - Multiple performers (intersection score)
    - Order independence

    Short/ambiguous names (single tokens, single shared name component) are
    deliberately down-weighted so a lone "Mia" can't masquerade as a confident
    match for any "Mia ..." (review item D5).

    Args:
        file_performers: Performers from filename
        api_performers: Performers from API
        alias_resolver: optional ``name -> canonical name | None`` callable
            (F12). A filename performer whose resolved canonical name equals an
            API performer scores 1.0 for that pair — a learned alias is exact
            knowledge, not fuzziness. Injected so this module stays pure;
            None (the default) is byte-for-byte the previous behavior.

    Returns:
        Match score 0.0-1.0
    """
    if not file_performers or not api_performers:
        return 0.0

    file_names = [normalize(performer) for performer in file_performers]
    unclaimed = [normalize(performer) for performer in api_performers]
    total = max(len(file_names), len(unclaimed))

    # Known aliases first (F12), so an exact credit is never spent on a fuzzy pair.
    matched = 0.0
    unresolved = []
    for raw, name in zip(file_performers, file_names):
        canonical = normalize(str(alias_resolver(raw) or "")) if alias_resolver else ""
        if canonical and canonical in unclaimed:
            unclaimed.remove(canonical)
            matched += 1.0
            continue
        unresolved.append(name)

    # ponytail: strongest pair first, not an optimal assignment; fine for a handful of names.
    pairs = sorted(
        ((_performer_pair_score(name, credit), name_index, credit_index)
         for name_index, name in enumerate(unresolved)
         for credit_index, credit in enumerate(unclaimed)),
        key=lambda pair: -pair[0],
    )
    paired_names: set[int] = set()
    paired_credits: set[int] = set()
    for score, name_index, credit_index in pairs:
        if score <= 0:
            break
        if name_index in paired_names or credit_index in paired_credits:
            continue
        paired_names.add(name_index)
        paired_credits.add(credit_index)
        matched += score

    return matched / total


def _contains_whole_words(one: str, other: str) -> bool:
    """One name appears in the other as complete words: "sweet" in "sweet sinner", not "art" in "cartwheel"."""
    return f" {one} " in f" {other} " or f" {other} " in f" {one} "


def match_site(file_site: Optional[str], api_site: str, site_resolver=None) -> float:
    """
    Match site/studio names with alias and CamelCase handling.

    site_resolver (F17): optional ``name -> canonical site | None`` callable,
    injected by the caller — same pure-module pattern as match_performers'
    alias_resolver. It consults the learned site-alias table plus the known-
    sites store (name AND network spellings); this module never touches
    storage itself. The legacy four-entry abbreviation dict (bg/rk/ts/bang)
    retired into the seeded site_aliases.json defaults.
    """
    if not file_site:
        return 0.0

    file_norm = normalize(file_site)
    api_norm = normalize(api_site)

    # Exact match
    if file_norm == api_norm:
        return 1.0

    if _contains_whole_words(file_norm, api_norm):
        return 0.9

    # CamelCase split: "SweetSinner" → "sweet sinner"
    import re as _re
    def _split_camel(s: str) -> str:
        return _re.sub(r'(?<=[a-z])(?=[A-Z])', ' ', s).lower()

    file_camel = normalize(_split_camel(file_site))
    api_camel  = normalize(_split_camel(api_site))
    if file_camel == api_camel:
        return 1.0
    if _contains_whole_words(file_camel, api_camel):
        return 0.9

    # Learned / known site alias (F17): a resolver hit that lands exactly on
    # the API site is authoritative (a user confirm or a provider record put
    # it there). A hit that merely overlaps keeps the old abbreviation score.
    if site_resolver:
        resolved = site_resolver(file_site)
        if resolved:
            resolved_norm = normalize(resolved)
            if resolved_norm == api_norm:
                return 1.0
            if resolved_norm and _contains_whole_words(resolved_norm, api_norm):
                return 0.95

    # Fuzzy match on both raw and camel-split versions
    sim = max(
        name_similarity(file_site, api_site),
        name_similarity(file_camel, api_camel),
    )
    if sim > 0.7:
        return sim

    return 0.0


# Date matching tolerance (review item D6). The old window was generous and flat
# (±7d → 0.9, ±30d → 0.7), so two *different* scenes by the same performers in the
# same month could still score a date "match". Releases are usually dated to the
# day (or off by a day or two between sites), so the curve is now steep: an exact
# date is strong evidence, a couple of days is normal cross-site drift, a week is
# weak, and anything past the configurable hard cap contributes nothing.
# AMM_DATE_TOLERANCE_DAYS sets that outer cap (default 7 — tightened from 30);
# raise it for libraries whose filename dates are unreliable. Same default on
# every build target.
try:
    DATE_TOLERANCE_DAYS = int(os.getenv("AMM_DATE_TOLERANCE_DAYS", "7"))
except ValueError:
    DATE_TOLERANCE_DAYS = 7
if DATE_TOLERANCE_DAYS < 0:
    DATE_TOLERANCE_DAYS = 0


def match_release_date(
    file_date: Optional[str],
    api_date: Optional[str],
    tolerance_days: Optional[int] = None,
) -> float:
    """
    Match release dates with a steep, asymmetric tolerance curve (review item D6).

    - exact            → 1.0
    - within 2 days    → 0.9  (normal cross-site dating drift)
    - within 7 days    → 0.6  (weak — same week)
    - within tolerance → 0.3  (soft window only when tolerance > 7)
    - beyond tolerance → 0.0  (hard cap)

    Args:
        file_date: Date from filename (YYYY-MM-DD)
        api_date: Date from API (YYYY-MM-DD)
        tolerance_days: Outer hard cap in days; defaults to AMM_DATE_TOLERANCE_DAYS

    Returns:
        Match score 0.0-1.0
    """
    if not file_date or not api_date:
        return 0.0

    if tolerance_days is None:
        tolerance_days = DATE_TOLERANCE_DAYS

    try:
        file_dt = datetime.strptime(file_date[:10], "%Y-%m-%d")
        api_dt = datetime.strptime(api_date[:10], "%Y-%m-%d")

        diff = abs((file_dt - api_dt).days)

        # Hard cap first so a tighter tolerance always wins over the buckets below.
        if diff > tolerance_days:
            return 0.0
        if diff == 0:
            return 1.0
        if diff <= 2:
            return 0.9
        if diff <= 7:
            return 0.6
        # Only reachable when tolerance_days > 7.
        return 0.3

    except (ValueError, TypeError):
        return 0.0


# ── Duration matching ────────────────────────────────────────────────────────
# Runtime is one of the strongest, cheapest disambiguators for adult scenes:
# many share titles/performers but the duration is nearly unique. We treat it as
# a confirmation/penalty layered ON TOP of the base cascade (not a fixed weight),
# so files without a probed duration — or APIs that don't return one — score
# exactly as before (no regression). Tunable constants:
DURATION_TOLERANCE = 0.03          # ±3% counts as a perfect duration match
DURATION_BONUS = 0.12              # max additive boost when durations agree
DURATION_MISMATCH_FACTOR = 0.75   # multiplier applied when durations clearly differ

# Title-only fallback (review item D2). The cascade weights title at just 0.1,
# so a file with ONLY a title (no performers/site/date) can never clear the
# acceptance threshold even on a perfect title. When the cascade fails we fall
# back to direct title similarity so strong title matches still surface — for
# BOTH datasources (previously only StashDB had an ad-hoc copy of this).
TITLE_ONLY_THRESHOLD = 0.50        # minimum title similarity to accept a fallback match
TITLE_ONLY_SCALE = 0.80            # cap text-only confidence (perfect title → 0.80)

# A field has to agree at least this well before a matching runtime may add to
# the score: two unrelated scenes are often the same length.
POSITIVE_SIGNAL_MIN = 0.5
# Title and date both comparable, the date outside tolerance and the titles this
# unalike: a different scene by the same people, however well the rest agrees.
TITLE_CONTRADICTION_BELOW = 0.5
# ponytail: uncalibrated; tune both against labelled files when there are some.
MIN_LEAD = 0.05                    # closer than this to the runner-up needs a person
RANKED_CANDIDATES_MAX = 20         # one provider page; scoring 20 takes about 2.5 ms

REVIEW_EPISODE = "episode"
REVIEW_TITLE_DATE = "title_date"
REVIEW_RUNNER_UP = "runner_up"
_PART_NUMBER = re.compile(r"\b(?:part|pt|episode|ep|vol|volume|chapter)\s*(\d{1,3})\b")


def match_duration(
    file_seconds: Optional[float],
    api_seconds: Optional[float],
    tolerance: float = DURATION_TOLERANCE,
) -> float:
    """
    Score how closely two durations agree (0.0–1.0).

    Returns 1.0 when within ``tolerance`` (fractional, relative to the longer of
    the two), decaying linearly to 0.0 by ~3× tolerance, and 0.0 when either
    value is missing or non-positive. Comparing the *fractional* difference makes
    the tolerance scale-invariant (a few seconds matters for a 5-min clip, not a
    2-hour movie).
    """
    try:
        f = float(file_seconds)
        a = float(api_seconds)
    except (TypeError, ValueError):
        return 0.0
    if f <= 0 or a <= 0:
        return 0.0

    longer = max(f, a)
    rel_diff = abs(f - a) / longer
    if rel_diff <= tolerance:
        return 1.0
    if rel_diff >= 3 * tolerance:
        return 0.0
    # Linear decay between tolerance (→1.0) and 3× tolerance (→0.0)
    return 1.0 - (rel_diff - tolerance) / (2 * tolerance)


# Cascade field weights (must sum to 1.0). Kept as data so the absolute score,
# the renormalized agreement, and the evidence-coverage list all derive from ONE
# definition (review item D7).
CASCADE_WEIGHTS = {
    "performers": 0.4,
    "site": 0.3,
    "date": 0.2,
    "title": 0.1,
}
_TOTAL_WEIGHT = sum(CASCADE_WEIGHTS.values())


@dataclass
class MatchScore:
    """
    Result of scoring one file against one API scene (review item D7).

    - ``agreement``: renormalized confidence among the evidence that was actually
      comparable on both sides — i.e. "agreement among available fields", not
      "fraction of all possible evidence". This is the honest percentage shown to
      the user and fixes the misleading low % a correct-but-sparse match used to
      get (root cause of D2/U4).
    - ``rank``: the absolute weighted score (Σ field·weight, + duration
      adjustment). Used ONLY for ranking/thresholding so that a richer match still
      outranks a thin one and the acceptance bar is unchanged — keeping
      false-positive behaviour identical to before this change.
    - ``coverage``: fraction of total cascade weight that was comparable (how much
      evidence existed), so the UI can say "92% · based on title + duration only".
    - ``fields``: the comparable field keys that contributed (for that UI note).

    ``rank`` is not capped at 1.0, so a runtime match still separates two scenes
    whose other details are both perfect.
    """
    agreement: float
    rank: float
    coverage: float
    fields: list[str] = field(default_factory=list)
    # Reasons a person should look even when the rest agrees (REVIEW_* codes).
    contradictions: list[str] = field(default_factory=list)


def _part_number(title: str) -> Optional[str]:
    found = _PART_NUMBER.search(normalize(title))
    return found.group(1).lstrip("0") if found else None


def _contradictions(file_title: str, api_title: str, title_score: Optional[float],
                    date_score: Optional[float]) -> list[str]:
    """What speaks against a scene, strongest first, whatever its other fields say."""
    reasons = []
    if file_title and api_title and _part_number(file_title) != _part_number(api_title):
        reasons.append(REVIEW_EPISODE)
    both_comparable = title_score is not None and date_score is not None
    if both_comparable and date_score == 0.0 and title_score < TITLE_CONTRADICTION_BELOW:
        reasons.append(REVIEW_TITLE_DATE)
    return reasons


def score_match(file_data: dict, api_result: dict, alias_resolver=None,
                site_resolver=None, identified: bool = False) -> MatchScore:
    """
    Score a file against an API scene, returning both the absolute (rank) score
    and the renormalized agreement + evidence coverage (review item D7).

    A field counts as *comparable* only when both sides carry it (matching the
    presence checks the old absolute cascade used), so ``rank`` is bit-for-bit the
    same value the previous ``adult_cascade_score`` returned — no change to which
    candidate is picked or accepted.

    Args:
        file_data: Detected file metadata (may include ``duration_seconds``)
        api_result: API scene metadata (may include ``duration`` in seconds)
        alias_resolver: optional learned-alias lookup forwarded to
            :func:`match_performers` (F12); None = unchanged behavior
        site_resolver: optional learned-site lookup forwarded to
            :func:`match_site` (F17); None = unchanged behavior
        identified: something other than these details already points at this
            scene (a fingerprint hit), so a matching runtime counts on its own
    """
    weighted = 0.0        # Σ score·weight over comparable fields  → absolute base
    present_weight = 0.0  # Σ weight over comparable fields        → coverage
    fields: list[str] = []
    scores: dict[str, float] = {}

    # 1. Performer matching (40% weight)
    file_performers = file_data.get("performers", [])
    api_performers = api_result.get("performers", [])
    if file_performers and api_performers:
        w = CASCADE_WEIGHTS["performers"]
        scores["performers"] = match_performers(file_performers, api_performers,
                                                alias_resolver=alias_resolver)
        weighted += scores["performers"] * w
        present_weight += w
        fields.append("performers")

    # 2. Site/studio matching (30% weight). Like every field, only comparable when
    #    both sides carry it: a provider with no site says nothing against it (A20).
    file_site = file_data.get("site")
    api_site = api_result.get("site")
    if file_site and api_site:
        w = CASCADE_WEIGHTS["site"]
        scores["site"] = match_site(file_site, api_site, site_resolver=site_resolver)
        weighted += scores["site"] * w
        present_weight += w
        fields.append("site")

    # 3. Date matching (20% weight)
    file_date = file_data.get("release_date")
    api_date = api_result.get("release_date")
    if file_date and api_date:
        w = CASCADE_WEIGHTS["date"]
        scores["date"] = match_release_date(file_date, api_date)
        weighted += scores["date"] * w
        present_weight += w
        fields.append("date")

    # 4. Title similarity (10% weight)
    file_title = file_data.get("scene_title") or file_data.get("clean_name", "")
    api_title = api_result.get("title", "")
    if file_title and api_title:
        w = CASCADE_WEIGHTS["title"]
        scores["title"] = name_similarity(file_title, api_title)
        weighted += scores["title"] * w
        present_weight += w
        fields.append("title")

    # 5. Duration disambiguation (D1) — a confirmation/penalty applied AFTER the
    #    cascade, to BOTH the absolute rank and the renormalized agreement so the
    #    two stay consistent. No-op when either duration is missing.
    earns_bonus = identified or any(score >= POSITIVE_SIGNAL_MIN for score in scores.values())
    rank = _apply_duration_adjustment(weighted, file_data, api_result,
                                      earns_bonus=earns_bonus, ceiling=None)
    agreement = weighted / present_weight if present_weight > 0 else 0.0
    agreement = _apply_duration_adjustment(agreement, file_data, api_result, earns_bonus=earns_bonus)
    if file_data.get("duration_seconds") and api_result.get("duration"):
        fields.append("duration")

    coverage = present_weight / _TOTAL_WEIGHT
    return MatchScore(agreement=agreement, rank=rank, coverage=coverage, fields=fields,
                      contradictions=_contradictions(file_title, api_title,
                                                     scores.get("title"), scores.get("date")))


def adult_cascade_score(file_data: dict, api_result: dict) -> float:
    """
    Backward-compatible scalar score. Returns the renormalized **agreement**
    (the honest 0–1 confidence shown to users); callers that need ranking or the
    evidence coverage should use :func:`score_match` instead.
    """
    return score_match(file_data, api_result).agreement


def _apply_duration_adjustment(score: float, file_data: dict, api_result: dict, *,
                               earns_bonus: bool = True,
                               ceiling: Optional[float] = 1.0) -> float:
    """
    Nudge a 0–1 match score by how well the durations agree (see match_duration).
    No-op when either duration is missing, so absent data never changes the score.
    Shared by the cascade and the title-only fallback so both treat runtime the
    same way. ``earns_bonus``: whether anything else identifies the scene; without
    it a matching runtime adds nothing, though a clearly different one still costs.
    """
    file_dur = file_data.get("duration_seconds")
    api_dur = api_result.get("duration")
    if not (file_dur and api_dur):
        return score
    dur = match_duration(file_dur, api_dur)
    if dur < 0.5:
        return score * DURATION_MISMATCH_FACTOR
    if not earns_bonus:
        return score
    raised = score + DURATION_BONUS * dur
    return raised if ceiling is None else min(ceiling, raised)


@dataclass
class Candidate:
    scene: dict
    score: MatchScore
    position: int   # where the provider listed it
    reading: int = 0   # which reading of the file's name scored best; 0 is the preferred one


@dataclass
class Ranking:
    """Every distinct scene a provider returned for one file, strongest first."""
    candidates: list[Candidate]
    accepted: bool   # the strongest clears the bar for a suggestion

    @property
    def best(self) -> Optional[Candidate]:
        return self.candidates[0] if self.candidates else None

    @property
    def lead(self) -> Optional[float]:
        if len(self.candidates) < 2:
            return None
        return self.candidates[0].score.rank - self.candidates[1].score.rank

    def review_reasons(self) -> list[str]:
        """Why a person should decide on the strongest candidate, strongest reason first."""
        if not self.candidates:
            return []
        reasons = list(self.best.score.contradictions)
        if self.lead is not None and self.lead < MIN_LEAD:
            reasons.append(REVIEW_RUNNER_UP)
        return reasons


def _distinct_scenes(scenes: list[dict]) -> list[dict]:
    """The first of each provider scene; one without an id cannot be told apart, so it stays."""
    seen: set = set()
    distinct = []
    for scene in scenes:
        identity = (scene.get("source"), scene.get("id"))
        if scene.get("id") is not None and identity in seen:
            continue
        seen.add(identity)
        distinct.append(scene)
    return distinct


def _title_only_score(file_data: dict, file_title: str, candidate: Candidate) -> Optional[MatchScore]:
    """The fallback score of a candidate whose title alone is close enough (D2)."""
    scene = candidate.scene
    similarity = name_similarity(file_title, scene.get("title", ""))
    if similarity < TITLE_ONLY_THRESHOLD:
        return None
    fields = ["title"]
    if file_data.get("duration_seconds") and scene.get("duration"):
        fields.append("duration")
    return MatchScore(
        agreement=_apply_duration_adjustment(similarity, file_data, scene),
        rank=_apply_duration_adjustment(similarity * TITLE_ONLY_SCALE, file_data, scene, ceiling=None),
        coverage=CASCADE_WEIGHTS["title"] / _TOTAL_WEIGHT,
        fields=fields,
        contradictions=candidate.score.contradictions,
    )


def _as_read(file_data: dict) -> list[dict]:
    """The file's details under each way its name can be read, the preferred one first."""
    return [file_data] + [{**file_data, **other} for other in file_data.get("readings") or []]


def _scored(scene: dict, position: int, readings: list[dict], **scoring) -> Candidate:
    """The scene scored under the reading that fits it best; the preferred one wins a tie."""
    scores = [score_match(reading, scene, **scoring) for reading in readings]
    best = max(range(len(scores)), key=lambda index: (scores[index].rank, -index))
    return Candidate(scene, scores[best], position, best)


def _strongest_first(candidate: Candidate) -> tuple:
    return (-candidate.score.rank, candidate.position)


def rank_candidates(
    file_data: dict, api_results: list[dict], alias_resolver=None,
    site_resolver=None, identified: bool = False,
) -> Ranking:
    """
    Order the scenes a provider returned by how well they fit the file.

    The provider's own order only breaks ties, so the same scenes rank the same
    however they arrive. Ranking and the acceptance bar use the **absolute**
    ``rank``; the reported confidence is the renormalized agreement (D7). The bar
    adapts: rich metadata (performers/site/date) needs a higher score; sparse
    metadata relies more on the search engine and accepts a lower one.

    Title-only fallback (D2): the cascade weights title at only 0.1, so a file
    with just a title can't clear the bar even on a perfect title. When nothing
    clears it, candidates whose title alone is close enough lead instead, with
    the title similarity as their score. Nothing is dropped either way: a caller
    can still offer the rest when ``accepted`` is False.

    ``identified``: every candidate answered a fingerprint or an id lookup, so
    all are acceptable and the details only order them.

    A name that can be read more than one way (``file_data["readings"]``) is
    tried each way against each scene: the scene's own credits settle which
    reading was meant.
    """
    readings = _as_read(file_data)
    candidates = sorted(
        (_scored(scene, position, readings, alias_resolver=alias_resolver,
                 site_resolver=site_resolver, identified=identified)
         for position, scene in enumerate(_distinct_scenes(api_results)[:RANKED_CANDIDATES_MAX])),
        key=_strongest_first,
    )
    if not candidates:
        return Ranking([], accepted=False)

    read_as = readings[candidates[0].reading]
    rich_metadata = any(read_as.get(key) for key in ("performers", "site", "release_date"))
    min_threshold = 0.25 if rich_metadata else 0.12
    if identified or candidates[0].score.rank >= min_threshold:
        return Ranking(candidates, accepted=True)

    file_title = file_data.get("scene_title") or file_data.get("clean_name", "")
    by_title = []
    rest = []
    for candidate in candidates:
        fallback = _title_only_score(file_data, file_title, candidate) if file_title else None
        if fallback is None:
            rest.append(candidate)
            continue
        by_title.append(Candidate(candidate.scene, fallback, candidate.position, candidate.reading))
    by_title.sort(key=_strongest_first)
    return Ranking(by_title + rest, accepted=bool(by_title))
