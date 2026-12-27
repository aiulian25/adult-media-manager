"""
SQLite file→match catalog (review item R1).

An *additive* persistence layer that records what AMM knows about each media file
on disk: its content fingerprint, derived metadata, and — once organised — the
canonical scene it was matched to and whether the user confirmed it. This is what
makes re-scans *incremental*: files AMM has already organised can be skipped, and
duplicate content (same oshash, different paths) can be surfaced.

Why SQLite (not another JSON file): the catalog is the one store that benefits
from indexed lookups (by path and by oshash) and partial updates without
rewriting the whole file. ``sqlite3`` is in the Python standard library, so this
adds **no** dependency and behaves identically on Docker, deb and AppImage. The
database lives in ``DATA_DIR`` alongside the existing JSON stores (history,
settings, …), so it inherits the same directory permissions and ownership
(PUID/PGID) — no new secrets and no new write paths outside the secured data dir.

The already-hardened JSON stores (history, settings, user_tags, known_sites,
match_cache) are intentionally left in place; this module only adds the new
file→match catalog rather than re-doing working, recently-hardened code.

Concurrency: the app is pinned to a single worker (review item P7), but its sync
handlers run in FastAPI's thread-pool, so catalog calls can still arrive from
several threads. A single connection (``check_same_thread=False``) is guarded by
one re-entrant lock, and WAL mode is enabled for durability. Every public method
is best-effort: a catalogue failure must never break a scan or a rename, so
errors are swallowed (and logged) and a safe default is returned.
"""

import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Optional


_SCHEMA_VERSION = 2

# Which version of a file a row describes (F12). A path and a size can survive a
# replacement; these together can't, short of deliberate forgery. Derived data
# (duration, pHash) is reused only while all of them still match the file.
_GENERATION_FIELDS = ("size", "modified_ns", "inode", "device")

# Columns added in schema version 2, with their declarations.
_ADDED_COLUMNS = (
    ("device", "INTEGER"),
    ("inode", "INTEGER"),
    ("modified_ns", "INTEGER"),
    # How the pHash was made and written down. NULL on older rows: such a value is
    # kept as history but never compared, because its encoding can't be known.
    ("phash_algorithm", "TEXT"),
    # 1 once the content changed under a match or confirmation. The decision is
    # kept, but no longer trusted for this content.
    ("content_changed", "INTEGER NOT NULL DEFAULT 0"),
    # Modification time the app itself last gave the file (an embed), so a scan
    # taken before that write still counts as this file.
    ("app_written_ns", "INTEGER"),
)

# pHash kinds and the base their text is written in.
PHASH_SPRITE_HEX = "sprite-hex"
PHASH_FRAME_DECIMAL = "frame-decimal"
_HEX_BASE = 16
_DECIMAL_BASE = 10
_PHASH_BASES = {PHASH_SPRITE_HEX: _HEX_BASE, PHASH_FRAME_DECIMAL: _DECIMAL_BASE}


def file_generation(status: os.stat_result) -> dict:
    """The fields that tell one version of a file from another."""
    return {"size": status.st_size, "modified_ns": status.st_mtime_ns,
            "inode": status.st_ino, "device": status.st_dev}

# Columns observed purely from scanning a file on disk (no match involved). These
# are refreshed on every scan; the match columns below are preserved across scans.
_SCAN_COLUMNS = (
    "oshash",
    "phash",
    "size",
    "duration",
    "normalized_filename",
    "extracted_date",
)

# Near-duplicate (pHash) grouping tunables (used by find_duplicates).
#   _PHASH_HAMMING_MAX   : max bit difference (of 64) still counted as "similar".
#                          8 tolerates re-encode/resize noise without merging
#                          unrelated scenes.
#   _PHASH_BITS          : width of every supported pHash.
#   _PHASH_SLICE_BOUNDS  : the hash cut into _PHASH_HAMMING_MAX + 1 slices. Two
#                          hashes at most _PHASH_HAMMING_MAX bits apart are equal
#                          in at least one slice, so only hashes sharing a slice
#                          need comparing — the same answer as comparing all pairs.
#   _PHASH_COMPARISON_BUDGET: comparisons allowed per algorithm. Many hashes that
#                          are nearly alike fill the same slices; past this the
#                          search stops and reports itself incomplete.
_PHASH_HAMMING_MAX = 8
_PHASH_BITS = 64
_PHASH_SLICES = _PHASH_HAMMING_MAX + 1
_PHASH_SLICE_BOUNDS = [_PHASH_BITS * index // _PHASH_SLICES for index in range(_PHASH_SLICES + 1)]
_PHASH_COMPARISON_BUDGET = 20_000_000

# F3 embed-log retention. Every other persistent store in AMM is bounded
# (AMM_HISTORY_MAX, AMM_MATCH_CACHE_MAX); an append-only audit table must be too,
# or re-embedding a large library repeatedly grows catalog.db without limit.
# 0 = unlimited (explicit opt-out). Pruning is amortised: the oldest rows are
# trimmed once every _EMBED_LOG_PRUNE_EVERY inserts, not on every write.
_EMBED_LOG_MAX = 20000
_EMBED_LOG_PRUNE_EVERY = 500
# Durable store, so cap the free-text reason defensively even though the caller
# (app.main._embed_one) already truncates it — a log must not become the place
# an unbounded ffmpeg stderr lands.
_EMBED_LOG_DETAIL_MAX = 500


def _split_sizes(raw) -> list[int]:
    """Split a ``GROUP_CONCAT(size, char(10))`` blob into a list of ints.

    Positionally parallel to the same row's ``GROUP_CONCAT(path)``. Any
    unparseable entry becomes 0 so the list length always matches the paths list.
    """
    if not raw:
        return []
    out: list[int] = []
    for part in str(raw).split("\n"):
        try:
            out.append(int(part))
        except (ValueError, TypeError):
            out.append(0)
    return out


class Catalog:
    """Thread-safe, best-effort SQLite catalog of files AMM has seen/organised."""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self._lock = threading.RLock()
        self._conn: Optional[sqlite3.Connection] = None
        # F3: insert counter driving amortised embed_log pruning (see log_embed).
        self._embed_log_writes = 0
        try:
            self._conn = sqlite3.connect(
                str(self.db_path), check_same_thread=False
            )
            self._conn.row_factory = sqlite3.Row
            with self._lock:
                self._conn.execute("PRAGMA journal_mode=WAL")
                self._conn.execute("PRAGMA synchronous=NORMAL")
                self._init_schema()
        except Exception as e:  # pragma: no cover - construction must never raise
            print(f"WARNING: catalog init failed ({e}); catalog disabled")
            self._conn = None

    # ── schema ────────────────────────────────────────────────────────────
    def _init_schema(self) -> None:
        c = self._conn
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS files (
                path                TEXT PRIMARY KEY,
                oshash              TEXT,
                phash               TEXT,
                size                INTEGER,
                duration            REAL,
                normalized_filename TEXT,
                extracted_date      TEXT,
                source_system       TEXT,
                canonical_scene_id  TEXT,
                confidence_score    REAL,
                user_confirmed      INTEGER NOT NULL DEFAULT 0,
                organized           INTEGER NOT NULL DEFAULT 0,
                matched_at          REAL,
                updated_at          REAL NOT NULL
            )
            """
        )
        existing = {row["name"] for row in c.execute("PRAGMA table_info(files)")}
        for name, declaration in _ADDED_COLUMNS:
            if name not in existing:
                c.execute(f"ALTER TABLE files ADD COLUMN {name} {declaration}")
        c.execute("CREATE INDEX IF NOT EXISTS idx_files_oshash ON files(oshash)")
        # F3 — per-file embed audit trail. Additive table (CREATE IF NOT EXISTS),
        # so an existing catalog.db upgrades in place with no migration step and
        # no schema-version bump: nothing reads or writes it on older builds.
        # A LOG, not a state table: rows are append-only history keyed by the
        # path as it was at embed time, so a later rename does not rewrite them.
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS embed_log (
                path      TEXT    NOT NULL,
                mode      TEXT,
                status    TEXT,
                detail    TEXT,
                bytes     INTEGER,
                elapsed_s REAL,
                at        REAL    NOT NULL
            )
            """
        )
        c.execute("CREATE INDEX IF NOT EXISTS idx_embed_log_path ON embed_log(path)")
        c.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")
        c.commit()

    @property
    def enabled(self) -> bool:
        return self._conn is not None

    # ── scan-time upsert ────────────────────────────────────────────────────
    def upsert_scanned(self, entries: list[dict]) -> None:
        """Record/refresh the observed (on-disk) metadata for scanned files.

        Only the scan-derived columns are written; the match columns
        (organized / user_confirmed / canonical_scene_id / …) are *preserved* so a
        re-scan never forgets a previously-confirmed match. One transaction for the
        whole batch (mirrors the batched history write, review item P5).
        """
        if not self._conn or not entries:
            return
        now = time.time()
        rows = [
            (
                e.get("path"),
                e.get("oshash"),
                e.get("phash"),
                e.get("phash_algorithm") if e.get("phash") else None,
                e.get("size"),
                e.get("modified_ns"),
                e.get("inode"),
                e.get("device"),
                e.get("duration_seconds"),
                e.get("normalized_name"),
                e.get("release_date"),
                now,
            )
            for e in entries
            if e.get("path")
        ]
        if not rows:
            return
        try:
            with self._lock:
                self._conn.executemany(
                    """
                    INSERT INTO files
                        (path, oshash, phash, phash_algorithm, size, modified_ns,
                         inode, device, duration, normalized_filename,
                         extracted_date, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(path) DO UPDATE SET
                        -- A pHash describes one version of the file. A scan that
                        -- didn't compute one (AMM_SCAN_PHASH off) keeps the stored
                        -- value only while the file is that same version; a row
                        -- from before versions were recorded keeps it as history
                        -- if nothing visibly changed, never as a usable hash.
                        phash=CASE
                            WHEN excluded.phash IS NOT NULL THEN excluded.phash
                            WHEN files.oshash IS NOT excluded.oshash
                                 OR files.size IS NOT excluded.size THEN NULL
                            WHEN files.modified_ns IS NULL THEN files.phash
                            WHEN files.modified_ns IS excluded.modified_ns
                                 AND files.inode IS excluded.inode
                                 AND files.device IS excluded.device THEN files.phash
                            ELSE NULL
                        END,
                        phash_algorithm=CASE
                            WHEN excluded.phash IS NOT NULL THEN excluded.phash_algorithm
                            WHEN files.oshash IS excluded.oshash
                                 AND files.size IS excluded.size
                                 AND files.modified_ns IS excluded.modified_ns
                                 AND files.inode IS excluded.inode
                                 AND files.device IS excluded.device THEN files.phash_algorithm
                            ELSE NULL
                        END,
                        -- Different content under a match or confirmation: keep the
                        -- decision as history, but stop trusting it for these bytes.
                        content_changed=CASE
                            WHEN files.oshash IS NOT NULL AND excluded.oshash IS NOT NULL
                                 AND files.oshash != excluded.oshash
                                 AND (files.canonical_scene_id IS NOT NULL
                                      OR files.user_confirmed = 1 OR files.organized = 1)
                            THEN 1 ELSE files.content_changed
                        END,
                        oshash=excluded.oshash,
                        size=excluded.size,
                        modified_ns=excluded.modified_ns,
                        inode=excluded.inode,
                        device=excluded.device,
                        duration=excluded.duration,
                        normalized_filename=excluded.normalized_filename,
                        extracted_date=excluded.extracted_date,
                        updated_at=excluded.updated_at
                    """,
                    rows,
                )
                self._conn.commit()
        except Exception as e:
            print(f"WARNING: catalog upsert_scanned failed: {e}")

    def save_phash(self, path: str, generation: dict, phash: str, algorithm: str,
                   oshash: Optional[str] = None) -> bool:
        """Keep a pHash computed outside a scan, for this exact version of the file.

        A decode is the most expensive thing a match does, and what it produces
        is a fact about the file, not about what a provider answered: it is
        kept whether the lookup found a scene, found none or failed. The row is
        written only if it still describes ``generation``, checked in the same
        statement, so a hash never lands on a version it was not made from. A
        file not scanned yet gets a row holding just this; the next scan of the
        same version keeps the hash. The match columns are never touched.

        Returns whether the hash was stored.
        """
        if not self._conn or not path or not phash:
            return False
        try:
            with self._lock:
                stored = self._conn.execute(
                    """
                    INSERT INTO files
                        (path, oshash, phash, phash_algorithm, size, modified_ns,
                         inode, device, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(path) DO UPDATE SET
                        phash=excluded.phash,
                        phash_algorithm=excluded.phash_algorithm,
                        updated_at=excluded.updated_at
                    WHERE files.size IS excluded.size
                      AND files.modified_ns IS excluded.modified_ns
                      AND files.inode IS excluded.inode
                      AND files.device IS excluded.device
                    """,
                    (path, oshash, phash, algorithm,
                     *(generation[field] for field in _GENERATION_FIELDS), time.time()),
                ).rowcount > 0
                self._conn.commit()
                return stored
        except Exception as e:
            print(f"WARNING: catalog save_phash failed: {e}")
            return False

    def get_phash(self, path: str, generation: dict, algorithm: str) -> Optional[str]:
        """The stored pHash for ``path``, only if it was made by ``algorithm`` from
        this exact version of the file (F3 match-time reuse, F12)."""
        if not self._conn or not path:
            return None
        try:
            with self._lock:
                row = self._conn.execute(
                    "SELECT phash, phash_algorithm, size, modified_ns, inode, device "
                    "FROM files WHERE path=?", (path,)
                ).fetchone()
        except Exception as e:
            print(f"WARNING: catalog get_phash failed: {e}")
            return None
        if not row or not row["phash"] or row["phash_algorithm"] != algorithm:
            return None
        if any(row[field] != generation[field] for field in _GENERATION_FIELDS):
            return None
        return row["phash"]

    def app_wrote(self, path: str, generation: dict) -> bool:
        """Whether this version of the file is one the app itself wrote."""
        if not self._conn or not path:
            return False
        try:
            with self._lock:
                row = self._conn.execute(
                    "SELECT app_written_ns, size FROM files WHERE path=?", (path,)
                ).fetchone()
        except Exception as e:
            print(f"WARNING: catalog app_wrote failed: {e}")
            return False
        return bool(row and row["app_written_ns"] == generation["modified_ns"]
                    and row["size"] == generation["size"])

    def get_states(self, paths: list[str]) -> dict[str, dict]:
        """Return per-path match state for the given paths (only those present).

        Shape: ``{path: {organized, user_confirmed, canonical_scene_id,
        source_system, confidence_score}}``. Used by scan to annotate / skip files
        AMM has already organised.
        """
        if not self._conn or not paths:
            return {}
        out: dict[str, dict] = {}
        try:
            with self._lock:
                # Chunk to stay well under SQLite's variable limit (999).
                for i in range(0, len(paths), 500):
                    chunk = paths[i : i + 500]
                    q = ",".join("?" for _ in chunk)
                    cur = self._conn.execute(
                        f"""SELECT path, organized, user_confirmed, content_changed,
                                   canonical_scene_id, source_system, confidence_score
                            FROM files WHERE path IN ({q})""",
                        chunk,
                    )
                    for r in cur.fetchall():
                        out[r["path"]] = {
                            "organized": bool(r["organized"]),
                            "user_confirmed": bool(r["user_confirmed"]),
                            "content_changed": bool(r["content_changed"]),
                            "canonical_scene_id": r["canonical_scene_id"],
                            "source_system": r["source_system"],
                            "confidence_score": r["confidence_score"],
                        }
        except Exception as e:
            print(f"WARNING: catalog get_states failed: {e}")
        return out

    def get_scanned(self, paths: list[str]) -> dict[str, dict]:
        """Return ``{path: {duration, phash, phash_algorithm, oshash, size,
        modified_ns, inode, device, organized, content_changed}}`` for the paths
        this catalog holds: what earlier work already measured and decided, read
        once for a whole scan.

        Lets a rescan skip the per-file ffprobe and the pHash decode for a file
        that has not changed — the two most expensive steps in a scan, each
        re-asking a question this table already answered.

        The caller reuses a value only for the same version of the file (F12): a
        replacement can keep the size. ``duration`` and ``phash`` are None where
        nothing measured them (AMM_SCAN_PROBE_DURATION=0, no decode yet).
        """
        if not self._conn or not paths:
            return {}
        out: dict[str, dict] = {}
        try:
            with self._lock:
                # Chunk to stay well under SQLite's variable limit (999).
                for i in range(0, len(paths), 500):
                    chunk = paths[i : i + 500]
                    q = ",".join("?" for _ in chunk)
                    cur = self._conn.execute(
                        f"""SELECT path, duration, phash, phash_algorithm, oshash, size,
                                   modified_ns, inode, device, organized, content_changed
                            FROM files WHERE path IN ({q})""",
                        chunk,
                    )
                    for r in cur.fetchall():
                        out[r["path"]] = {key: r[key] for key in r.keys() if key != "path"}
        except Exception as e:
            print(f"WARNING: catalog get_scanned failed: {e}")
        return out

    # ── match-time updates ──────────────────────────────────────────────────
    def mark_organized(
        self,
        path: str,
        *,
        oshash: Optional[str] = None,
        scene_id: Optional[str] = None,
        source: Optional[str] = None,
        confidence: Optional[float] = None,
        confirmed: bool = False,
    ) -> None:
        """Mark ``path`` as organised by AMM and attach its canonical match.

        Keeps an existing ``user_confirmed`` flag for the same scene, drops it for a
        different one, and only overwrites match fields with non-NULL values
        (COALESCE), so a later, sparser update can't wipe richer data.
        """
        if not self._conn or not path:
            return
        now = time.time()
        try:
            with self._lock:
                self._conn.execute(
                    """
                    INSERT INTO files
                        (path, oshash, source_system, canonical_scene_id,
                         confidence_score, user_confirmed, organized,
                         matched_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)
                    ON CONFLICT(path) DO UPDATE SET
                        oshash=COALESCE(excluded.oshash, files.oshash),
                        source_system=COALESCE(excluded.source_system, files.source_system),
                        canonical_scene_id=COALESCE(excluded.canonical_scene_id, files.canonical_scene_id),
                        confidence_score=COALESCE(excluded.confidence_score, files.confidence_score),
                        -- A confirmation belongs to one scene (F13): a different
                        -- scene arriving without one is not confirmed.
                        user_confirmed=CASE
                            WHEN excluded.user_confirmed = 1 THEN 1
                            WHEN excluded.canonical_scene_id IS NOT NULL
                                 AND (files.canonical_scene_id IS NOT excluded.canonical_scene_id
                                      OR files.source_system IS NOT COALESCE(excluded.source_system,
                                                                             files.source_system))
                            THEN 0
                            ELSE files.user_confirmed
                        END,
                        organized=1,
                        content_changed=0,
                        matched_at=excluded.matched_at,
                        updated_at=excluded.updated_at
                    """,
                    (
                        path,
                        oshash,
                        source,
                        str(scene_id) if scene_id is not None else None,
                        confidence,
                        1 if confirmed else 0,
                        now,
                        now,
                    ),
                )
                self._conn.commit()
        except Exception as e:
            print(f"WARNING: catalog mark_organized failed: {e}")

    def set_organized(self, path: str, organized: bool) -> None:
        """Flip ONLY the organised flag for ``path`` (keeps match/confirm data).

        Used by the scan to self-heal a stale row: if the catalog says a file is
        organised but its NFO sidecar is gone from disk (an embed that never
        completed, or a user-deleted NFO), the filesystem is authoritative and
        the flag is cleared — without discarding the canonical match/confirm
        state, which ``forget`` would.
        """
        if not self._conn or not path:
            return
        try:
            with self._lock:
                self._conn.execute(
                    "UPDATE files SET organized=?, updated_at=? WHERE path=?",
                    (1 if organized else 0, time.time(), path),
                )
                self._conn.commit()
        except Exception as e:
            print(f"WARNING: catalog set_organized failed: {e}")

    def update_fingerprint(self, path: str, oshash: Optional[str],
                           generation: Optional[dict] = None) -> None:
        """Refresh ONLY the content-fingerprint columns for an existing row.

        Used after a metadata embed rewrites a file's bytes (F6): oshash and
        size change but duration, normalized name, extracted date and the match
        columns do not — so unlike ``upsert_scanned`` (whose upsert overwrites
        those with NULLs when absent) this can never degrade the row. The pHash
        is untouched: tags don't alter decoded video. No-op when the path has
        no row yet — the next scan creates it with correct values anyway.

        The new version is recorded as the app's own, so a scan taken before the
        write still identifies this file, and the next scan reuses its values.
        """
        if not self._conn or not path or not oshash:
            return
        generation = generation or {}
        try:
            with self._lock:
                self._conn.execute(
                    "UPDATE files SET oshash=?, size=COALESCE(?, size), "
                    "modified_ns=COALESCE(?, modified_ns), inode=COALESCE(?, inode), "
                    "device=COALESCE(?, device), app_written_ns=?, updated_at=? "
                    "WHERE path=?",
                    (oshash, generation.get("size"), generation.get("modified_ns"),
                     generation.get("inode"), generation.get("device"),
                     generation.get("modified_ns"), time.time(), path),
                )
                self._conn.commit()
        except Exception as e:
            print(f"WARNING: catalog update_fingerprint failed: {e}")

    def forget(self, path: str) -> None:
        """Drop the row for ``path`` (e.g. the source side of a move)."""
        if not self._conn or not path:
            return
        try:
            with self._lock:
                self._conn.execute("DELETE FROM files WHERE path=?", (path,))
                self._conn.commit()
        except Exception as e:
            print(f"WARNING: catalog forget failed: {e}")

    def move_path(self, from_path: str, to_path: str) -> None:
        """Carry a row to a new path after a revert, no longer marked organised.

        Fingerprint and match data stay: the bytes moved, they did not change.
        A scan refreshes everything else.
        """
        if not self._conn or not from_path or not to_path:
            return
        try:
            with self._lock:
                self._conn.execute("DELETE FROM files WHERE path=?", (to_path,))
                self._conn.execute(
                    "UPDATE files SET path=?, organized=0 WHERE path=?",
                    (to_path, from_path),
                )
                self._conn.commit()
        except Exception as e:
            print(f"WARNING: catalog move_path failed: {e}")

    # ── embed audit trail (F3) ──────────────────────────────────────────────
    def log_embed(self, path: str, mode: Optional[str], status: Optional[str],
                  detail: Optional[str], bytes_: Optional[int],
                  elapsed_s: Optional[float]) -> None:
        """Append one embed outcome for ``path`` (best-effort, never raises).

        Durable answer to "did this file actually get remuxed, when, in which
        mode, and why did it warn/fail" — the in-memory job dict that carries
        this today is discarded after EMBED_JOB_TTL (10 min).

        Retention is amortised here rather than in a background task: once every
        _EMBED_LOG_PRUNE_EVERY inserts the oldest rows beyond _EMBED_LOG_MAX are
        deleted (by rowid, which is monotonic for an append-only table), so the
        common path stays a single INSERT.
        """
        if not self._conn or not path:
            return
        if detail is not None:
            detail = str(detail)[:_EMBED_LOG_DETAIL_MAX]
        try:
            with self._lock:
                self._conn.execute(
                    """
                    INSERT INTO embed_log
                        (path, mode, status, detail, bytes, elapsed_s, at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (path, mode, status, detail, bytes_, elapsed_s, time.time()),
                )
                self._embed_log_writes += 1
                if (_EMBED_LOG_MAX
                        and self._embed_log_writes % _EMBED_LOG_PRUNE_EVERY == 0):
                    self._conn.execute(
                        """
                        DELETE FROM embed_log WHERE rowid NOT IN (
                            SELECT rowid FROM embed_log ORDER BY rowid DESC LIMIT ?
                        )
                        """,
                        (_EMBED_LOG_MAX,),
                    )
                self._conn.commit()
        except Exception as e:
            print(f"WARNING: catalog log_embed failed: {e}")

    def embed_log_for(self, path: str, limit: int = 20) -> list[dict]:
        """Newest-first embed history for ``path`` (at most ``limit`` rows).

        ``path`` is matched exactly as stored AND against its resolved form, so a
        caller passing a symlinked or non-normalised variant of the same file
        still finds its history. Returns [] when the catalog is disabled or on
        any error — a reporting call must never break the UI.
        """
        if not self._conn or not path:
            return []
        try:
            resolved = str(Path(path).resolve())
        except Exception:
            resolved = path
        try:
            with self._lock:
                rows = self._conn.execute(
                    """
                    SELECT path, mode, status, detail, bytes, elapsed_s, at
                    FROM embed_log
                    WHERE path = ? OR path = ?
                    ORDER BY at DESC, rowid DESC
                    LIMIT ?
                    """,
                    (path, resolved, max(1, min(int(limit), 200))),
                ).fetchall()
            return [dict(r) for r in rows]
        except Exception as e:
            print(f"WARNING: catalog embed_log_for failed: {e}")
            return []

    def embed_log_stats(self) -> dict:
        """{"count": rows, "last_at": newest epoch or None} for the Library tile.

        One cheap aggregate query; returns zeros when the catalog is disabled so
        the Library modal renders unchanged on a broken/absent catalog.
        """
        if not self._conn:
            return {"count": 0, "last_at": None}
        try:
            with self._lock:
                row = self._conn.execute(
                    "SELECT COUNT(*) AS n, MAX(at) AS last_at FROM embed_log"
                ).fetchone()
            return {"count": int(row["n"] or 0), "last_at": row["last_at"]}
        except Exception as e:
            print(f"WARNING: catalog embed_log_stats failed: {e}")
            return {"count": 0, "last_at": None}

    # ── reporting ───────────────────────────────────────────────────────────
    def stats(self) -> dict:
        """Aggregate counts for the UI: total tracked / organised / confirmed."""
        if not self._conn:
            return {"total": 0, "organized": 0, "confirmed": 0, "duplicates": 0}
        try:
            with self._lock:
                row = self._conn.execute(
                    """SELECT COUNT(*) AS total,
                              COALESCE(SUM(organized), 0) AS organized,
                              COALESCE(SUM(user_confirmed), 0) AS confirmed
                       FROM files"""
                ).fetchone()
                dups = self._conn.execute(
                    """SELECT COUNT(*) AS n FROM (
                           SELECT oshash FROM files
                           WHERE oshash IS NOT NULL AND oshash != ''
                           GROUP BY oshash HAVING COUNT(*) > 1
                       )"""
                ).fetchone()
            return {
                "total": row["total"],
                "organized": row["organized"],
                "confirmed": row["confirmed"],
                "duplicates": dups["n"],
            }
        except Exception as e:
            print(f"WARNING: catalog stats failed: {e}")
            return {"total": 0, "organized": 0, "confirmed": 0, "duplicates": 0}

    def find_duplicates(self) -> dict:
        """Return ``{"groups": [...], "complete": bool}``. ``complete`` is false
        when a group may be missing: the catalog could not be read, or the
        near-duplicate search ran out of budget. Each group is
        ``{kind, count, paths, sizes[, oshash]}`` (``sizes`` are per-file byte
        sizes, positionally parallel to ``paths``, for the UI) where ``kind`` is:

          • ``"oshash"`` — UNVERIFIED candidates: same size and same first/last
            64 KiB. Differing middles collide, so resolve_duplicates must prove
            equality over the whole file before changing anything.
          • ``"phash"``  — near-duplicates (same scene, different encode/resize):
            pHashes within :data:`_PHASH_HAMMING_MAX` bits that span ≥2 distinct
            oshashes. Only produced when pHashes exist (opt-in AMM_SCAN_PHASH).

        Slow work — reading every file's inode and the pHash search — runs after
        the catalog is released, so scans and saves are not held up by it.
        """
        if not self._conn:
            return {"groups": [], "complete": True}
        try:
            with self._lock:
                # 1) Candidate content dups — same sampled hash (grouped in SQL).
                #    paths and sizes are concatenated in the same row-visitation
                #    order, so they line up positionally after the split.
                cur = self._conn.execute(
                    """SELECT oshash,
                              GROUP_CONCAT(path, char(10)) AS paths,
                              GROUP_CONCAT(COALESCE(size, 0), char(10)) AS sizes,
                              COUNT(*) AS n
                       FROM files
                       WHERE oshash IS NOT NULL AND oshash != ''
                       GROUP BY oshash HAVING COUNT(*) > 1
                       ORDER BY n DESC"""
                )
                oshash_rows = cur.fetchall()
                phash_rows = self._conn.execute(
                    """SELECT path, oshash, phash, phash_algorithm, size FROM files
                       WHERE phash IS NOT NULL AND phash != ''
                         AND phash_algorithm IS NOT NULL"""
                ).fetchall()
        except Exception as e:
            print(f"WARNING: catalog find_duplicates failed: {e}")
            return {"groups": [], "complete": False}

        groups: list[dict] = []
        for r in oshash_rows:
            paths = (r["paths"] or "").split("\n")
            # Hardlink-resolved groups (F16): copies replaced with links
            # to the kept file all share one inode — no space to reclaim,
            # so the group is no longer a duplicate. Filtering here (not
            # at resolve time) makes the fix survive rescans, which
            # re-upsert the rows without knowing about inodes. stat
            # errors count as distinct so a flaky mount can't hide dups.
            inodes = set()
            distinct = 0
            for p in paths:
                try:
                    st = os.stat(p)
                    key = (st.st_dev, st.st_ino)
                except OSError:
                    key = ("?", p)
                if key not in inodes:
                    inodes.add(key)
                    distinct += 1
            if distinct < 2:
                continue
            groups.append({
                "kind": "oshash",
                "oshash": r["oshash"],
                "count": r["n"],
                "paths": paths,
                "sizes": _split_sizes(r["sizes"]),
            })

        near_groups, complete = self._phash_groups(phash_rows)
        return {"groups": groups + near_groups, "complete": complete}

    @staticmethod
    def _phash_groups(rows) -> tuple[list[dict], bool]:
        """Cluster pHash rows into near-duplicate groups (union-find, Hamming ≤ cap).

        Pure/self-contained (no DB, no lock) so it is easy to unit-test. Clusters
        confined to a single oshash are dropped — those are exact copies already
        reported by the oshash pass; a kept cluster spans ≥2 oshashes, i.e. a real
        re-encode. Returns ``([{kind:"phash", count, paths, sizes}], complete)``.
        """
        by_algorithm: dict[str, list] = {}
        for r in rows:
            if r["phash_algorithm"] in _PHASH_BASES:
                by_algorithm.setdefault(r["phash_algorithm"], []).append(r)
        # Different algorithms measure different things: only like is compared.
        groups: list[dict] = []
        complete = True
        for algorithm, members in by_algorithm.items():
            found, searched_all = Catalog._phash_groups_of(members, _PHASH_BASES[algorithm])
            groups.extend(found)
            complete = complete and searched_all
        return groups, complete

    @staticmethod
    def _phash_groups_of(rows, base: int) -> tuple[list[dict], bool]:
        """Near-duplicate groups among pHashes of one algorithm, written in ``base``."""
        # Each item: (path, oshash, phash_int, size). The base comes from the
        # recorded algorithm, never from which characters the value happens to use.
        items: list[tuple[str, object, int, int]] = []
        for r in rows:
            try:
                value = int(str(r["phash"]), base)
                size = int(r["size"] or 0)
            except (ValueError, TypeError):
                continue
            if 0 <= value < 1 << _PHASH_BITS:
                items.append((r["path"], r["oshash"], value, size))

        n = len(items)
        parent = list(range(n))

        def _find(i: int) -> int:
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i

        def _union(a: int, b: int) -> None:
            ra, rb = _find(a), _find(b)
            if ra != rb:
                parent[rb] = ra

        # Equal hashes join outright; the search below then runs on distinct values.
        first_with_value: dict[int, int] = {}
        for i in range(n):
            _union(first_with_value.setdefault(items[i][2], i), i)
        values = list(first_with_value)

        sharing_a_slice: dict[tuple[int, int], list[int]] = {}
        for position, value in enumerate(values):
            for slice_index in range(_PHASH_SLICES):
                low, high = _PHASH_SLICE_BOUNDS[slice_index], _PHASH_SLICE_BOUNDS[slice_index + 1]
                key = (slice_index, (value >> low) & ((1 << (high - low)) - 1))
                sharing_a_slice.setdefault(key, []).append(position)

        # ponytail: 9 exact slices finish ~20k random hashes in seconds but stop
        # incomplete near 100k; probing each slice one bit either way (5 slices)
        # or a background job with progress is the upgrade if libraries get there.
        complete = True
        comparisons = 0
        for positions in sharing_a_slice.values():
            pairs = len(positions) * (len(positions) - 1) // 2
            if comparisons + pairs > _PHASH_COMPARISON_BUDGET:
                complete = False
                continue
            comparisons += pairs
            for offset, first in enumerate(positions):
                for second in positions[offset + 1:]:
                    # Hamming distance via popcount of XOR (bin().count is 3.9-safe).
                    if bin(values[first] ^ values[second]).count("1") <= _PHASH_HAMMING_MAX:
                        _union(first_with_value[values[first]], first_with_value[values[second]])

        clusters: dict[int, list[int]] = {}
        for i in range(n):
            clusters.setdefault(_find(i), []).append(i)

        out: list[dict] = []
        for members in clusters.values():
            if len(members) < 2:
                continue
            # Keep only clusters that mix distinct oshashes (true re-encodes);
            # a single-oshash cluster is just the exact dups already reported.
            oshashes = {items[m][1] for m in members if items[m][1]}
            if len(oshashes) < 2:
                continue
            out.append({
                "kind": "phash",
                "count": len(members),
                "paths": [items[m][0] for m in members],
                "sizes": [items[m][3] for m in members],
            })
        return out, complete

    def close(self) -> None:
        if self._conn:
            try:
                with self._lock:
                    self._conn.close()
            except Exception:
                pass
            self._conn = None
