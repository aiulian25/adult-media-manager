"""
Adult Media Manager - FastAPI backend.
Serves web UI and provides API endpoints for scanning, matching, and renaming adult content.
"""

import os
import re
import json
import mimetypes
import copy
import asyncio
import weakref
from datetime import date
import functools
import threading
import atexit
from concurrent.futures import ThreadPoolExecutor
import subprocess
import tempfile
import base64
import hashlib
from urllib.parse import urlsplit
import io
import sqlite3
import xml.etree.ElementTree as ET
from contextlib import ExitStack, closing, contextmanager, nullcontext
from itertools import chain
import shutil
import stat
from pathlib import Path
from collections import Counter, deque
from typing import Optional

import httpx

import time as _time
import uuid

from fastapi import FastAPI, HTTPException, Query, BackgroundTasks, Request
from fastapi.staticfiles import StaticFiles
from fastapi.responses import (FileResponse, HTMLResponse, Response,
                               StreamingResponse)
from starlette.middleware.gzip import GZipMiddleware
from starlette.datastructures import Headers
from pydantic import BaseModel, Field, field_validator, model_validator

from app.core.detector import (
    detect, MediaType, is_video_file, is_subtitle_file,
    VIDEO_EXTENSIONS, SUBTITLE_EXTENSIONS,
)
from app.core.matcher import (
    rank_candidates, Ranking, match_site, match_duration, normalize as _perf_normalize,
    _performer_pair_score, PARTIAL_NAME_SCORE as _PARTIAL_NAME_SCORE,
)
from app.core.formatter import (
    apply_template, build_new_path, TEMPLATES, TEMPLATE_VARS, UnusableName, extract_template_vars,
)
from app.core.api_guard import (
    ApiGuard, ApiGuardMiddleware, SESSION_COOKIE, SESSION_LIFETIME_SECONDS, SESSION_PATH,
    SIGN_IN_WITH_PASSWORD,
)
from app.core.path_policy import FORBIDDEN_MESSAGE, is_path_allowed
from app.core.renamer import (
    COLLISION_REFUSED, COLLISION_SKIPPED, TARGET_EXISTS_MESSAGE,
    execute_rename, execute_rename_with_companions, resolve_collision,
    RenameAction, RenameResult,
    plan_companions, read_result_identity,
)
from app.core.history import CODE_BUSY, RenameHistory, HistoryEntry, entry_from_row
from app.core.catalog import Catalog, file_generation
from app.core.dedupe import (
    CODE_ALREADY_LINKED, CODE_CHANGED, CODE_CHANGED_DURING_VERIFY, CODE_ERROR,
    CODE_HASH_FAILED, CODE_HASH_MISMATCH, CODE_NOT_FOUND, CODE_NOT_REGULAR_FILE,
    CODE_NOT_SAME_FILESYSTEM, CODE_OK, FileChangedError, FileIdentity, FileSnapshot,
    NotRegularFileError, identity_matches, settle_duplicate,
    sha256_of_unchanged_file, snapshot_regular_file,
)
from app.core.file_commit import (
    PRIVATE_FILE_MODE, UNREADABLE_COPY_MARK, copy_attributes, create_private_file, create_sibling_temp,
    flush_to_disk, inherited_descriptors, keep_unreadable_copy, pinned_entry, verify_size,
)
from app.core.staging import StagingArea, WORK_FILE_PREFIX, prepare_staging
from app.core.tools import (
    LOCAL_INPUT_ONLY, ffmpeg_path, ffprobe_path, file_sha256, real_binary, tool_version,
)
from app.core.jobs import JobStore
from app.core.review_sessions import ReviewSessionStore, RevisionConflict
from app.core.watchers import WatchStore, poll_root, root_device
from app.core import backup, login, metadata_merge, metadata_patch, provider_budget
from app.core.sidecars import (
    ACTION_SIDECAR_REPLACED, SIDECAR_ACTIONS, SIDECAR_BACKUP_FOLDER, ForeignSidecarLink, is_sidecar_backup,
    write_sidecar_file,
)
from app.core.image_fetcher import REASON_BAD_URL, ImageFetchRefused, fetch_image
from app.core.operations import (
    ACTION_COPY, ACTION_DELETE, ACTION_HARDLINK, ACTION_LINK_TO_KEPT, ACTION_METADATA,
    ACTION_MOVE, ACTION_SYMLINK, OUTCOME_COMPLETED, OUTCOME_METADATA_PENDING, OUTCOME_PENDING,
    OUTCOME_UNCERTAIN, STATE_COMMITTED, STATE_EMBEDDING, STATE_FAILED, STATE_FINISHED,
    STATE_INTENDED, STATE_SKIPPED, STATUS_COMPLETE, STATUS_FAILED, AdjustableGate,
    OperationStore, OperationStoreError, PathBusyError, PathClaims, child_processes,
    file_identity, settled_outcome,
)
from app.core.embedder import (
    LINKED_FILE_NOTE, merge_mkv_tags_xml,
    validate_embed_mode, ffmpeg_metadata_args, build_mkv_tags_xml, plan_embed,
    remux_stream_arguments, streams_not_kept, summarize_streams,
    CONTAINER_ONLY_MODES, FFMPEG_OUT_SUFFIX, container_write_problem,
    writes_container, writes_nfo, writes_poster,
)
from app.api.tpdb import TPDBClient
from app.api.stashdb import (
    StashDBClient, compute_oshash, compute_phash_ffmpeg, compute_phash_ffmpeg_sync,
    phash_algorithm,
    PHASH_MATCH_TIMEOUT, _classify_error as _classify_stashdb_error,
)


def _resolve_app_version() -> str:
    """Resolve the app version from ONE source, so no stale literal can drift.

    Priority:
      1. ``AMM_VERSION`` env — Docker sets it from the Dockerfile ``ARG`` (which
         also drives the image ``LABEL``); the Electron launcher sets it from
         ``package.json`` via ``app.getVersion()``.
      2. ``package.json`` on disk — dev runs from the repo root, and the packaged
         deb/AppImage ship it at ``resources/app/package.json``. (It is NOT copied
         into the Docker image, which is exactly why Docker uses the env above.)
      3. ``"0.0.0"`` — an honest "unknown", never a stale hard-coded release number.
    """
    env = os.getenv("AMM_VERSION", "").strip()
    if env:
        return env
    for cand in (
        Path(__file__).resolve().parent.parent / "package.json",
        Path.cwd() / "package.json",
    ):
        try:
            v = json.loads(cand.read_text(encoding="utf-8")).get("version")
            if v:
                return str(v)
        except Exception:
            continue
    return "0.0.0"


APP_VERSION = _resolve_app_version()

app = FastAPI(
    title="Adult Media Manager",
    version=APP_VERSION,
    description="Professional metadata organizer for adult content"
)

# ── Response compression ─────────────────────────────────────────────────────
# The UI shell is 455 KB of text (index + CSS + 8 JS files + locale JSON) and
# was served uncompressed; gzip takes it to ~135 KB. It also shrinks the 1 Hz
# embed-status poll of a 200-file batch from 25.7 KB to 1.3 KB.
#
# minimum_size: below this the gzip header and the client's decompress cost
# more than the saved bytes, so /api/health (170 B) and friends stay raw.
#
# compresslevel: 6, not the library default of 9. Measured on this app's own
# assets, 9 costs 1.5–2.6× the CPU of 6 for 0.1–0.3% fewer bytes (core.js:
# 4.92 ms vs 1.91 ms to save 108 bytes) — a bad trade for a server that runs a
# SINGLE worker and must stay responsive to /api/embed-status during a remux.
#
# SSE is safe: starlette excludes text/event-stream from compression
# (DEFAULT_EXCLUDED_CONTENT_TYPES, verified present in the shipped 1.3.1 for
# BOTH the Docker image and the deb/rpm/AppImage bundle), so the scan and match
# streams still deliver each event the instant it is produced.
# Already-compressed payloads are excluded on top of starlette's own
# text/event-stream rule: woff2 carries Brotli internally and PNG/JPEG carry
# their own codecs, so gzip spends CPU to save nothing. Measured on this app's
# assets: inter-latin.woff2 48,256 → 48,249 B (SEVEN bytes) and icon.png
# actually grew on the wire once gzip framing is counted.
_GZIP_MIN_BYTES = 1000
_GZIP_LEVEL = 6
_PRECOMPRESSED_TYPES = ("image/", "video/", "audio/", "font/", "application/zip")


def _build_gzip_middleware():
    """GZipMiddleware that also skips already-compressed content types.

    starlette exposes no hook for a wider exclusion set — DEFAULT_EXCLUDED_
    CONTENT_TYPES is a module constant read inside the responder — but it only
    *stores* the response-start message and acts on the flag when the body
    arrives, so widening the flag in between is enough. None of its compression
    logic is copied here.

    The internals this leans on (GZipResponder / IdentityResponder /
    content_type_is_excluded) are private, so a future starlette could rename
    them. That must never stop the app from booting on any build target: if the
    import fails we fall back to the stock middleware, which is simply the
    previous behaviour — correct, just wasteful on media.
    tools/gzip-exclusion-check.py fails loudly if that fallback ever engages.
    """
    try:
        from starlette.middleware.gzip import GZipResponder, IdentityResponder
    except ImportError as e:
        print(f"WARNING: starlette gzip internals changed ({e}); "
              f"media responses will be re-compressed pointlessly")
        return GZipMiddleware

    class _SkipPrecompressedResponder(GZipResponder):
        async def send_with_compression(self, message) -> None:
            await super().send_with_compression(message)
            if message["type"] == "http.response.start" and not self.content_type_is_excluded:
                content_type = Headers(raw=message["headers"]).get("content-type", "")
                self.content_type_is_excluded = content_type.startswith(_PRECOMPRESSED_TYPES)

    class _GZipSkipPrecompressed(GZipMiddleware):
        async def __call__(self, scope, receive, send) -> None:
            if scope["type"] != "http":
                await self.app(scope, receive, send)
                return
            if "gzip" in Headers(scope=scope).get("Accept-Encoding", ""):
                responder = _SkipPrecompressedResponder(
                    self.app, self.minimum_size, compresslevel=self.compresslevel)
            else:
                responder = IdentityResponder(self.app, self.minimum_size)
            await responder(scope, receive, send)

    return _GZipSkipPrecompressed


app.add_middleware(_build_gzip_middleware(), minimum_size=_GZIP_MIN_BYTES,
                   compresslevel=_GZIP_LEVEL)

_api_guard = ApiGuard(
    token=os.getenv("AMM_API_TOKEN", "").strip(),
    allowed_hosts=frozenset(
        name.strip().lower() for name in os.getenv("AMM_ALLOWED_HOSTS", "").split(",")
        if name.strip()),
)
app.add_middleware(ApiGuardMiddleware, guard=_api_guard)

# Serve static files
STATIC_DIR = Path(__file__).parent / "static"
# Registered explicitly so every target agrees: the type otherwise depends on the
# Python version and the host's /etc/mime.types, which the slim Docker image lacks.
# Unregistered there, the fonts go out as application/octet-stream and get gzipped.
mimetypes.add_type("font/woff2", ".woff2")
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# ── Static asset caching ─────────────────────────────────────────────────────
# Without an explicit Cache-Control, Chromium applies *heuristic* freshness
# (10% of the file's age) to /static responses and can keep serving JS/CSS
# from its disk cache for hours after a package upgrade replaced the files —
# the app updates but the UI doesn't.
#
# So index.html is served with a ?v= token on every asset URL, and anything
# carrying that token is cached hard (a year, immutable): the browser stops
# asking about the shell entirely, and an upgrade changes the URLs, which is a
# guaranteed cache bust rather than a hopeful one. URLs WITHOUT a token keep
# the old `no-cache` revalidate-every-time behaviour.
#
# The token is APP_VERSION plus a digest of the static tree (path, size, mtime).
# Version alone would have been a trap: it is a release string, so editing a CSS
# file during development — or shipping a hotfix without bumping it — would leave
# every browser pinned to the old asset for a year with no way to tell. Folding
# the file contents in means the token moves whenever the bytes move, in dev and
# in production alike, with no dev-only branch to drift between build targets.
_IMMUTABLE_CACHE = "public, max-age=31536000, immutable"

# Font URLs are deliberately NOT versioned: index.html preloads
# /static/fonts/inter-latin.woff2 and fonts.css requests the same file, and a
# token on only one of them would be two different URLs — the preload wasted and
# the font fetched twice. They stay on `no-cache` (a 304 costs ~1 ms).
_ASSET_URL_RE = re.compile(r'((?:src|href)=")(/static/(?!fonts/)[^"?]+)"')


def _asset_version() -> str:
    """Cache-busting token for static assets: app version + content digest.

    Walks the (small, ~24 file) static tree once per page load — 0.9 ms
    measured — so a changed file always yields a new token. Keeps the dev loop
    honest without a dev/prod branch: edit style.css, reload, see the change.
    """
    digest = hashlib.sha256()
    try:
        for asset in sorted(STATIC_DIR.rglob("*")):
            if asset.is_file():
                stat = asset.stat()
                digest.update(
                    f"{asset.relative_to(STATIC_DIR)}:{stat.st_size}:{stat.st_mtime_ns}"
                    .encode())
    except OSError:
        return APP_VERSION          # unreadable tree → fall back to no-cache URLs
    return f"{APP_VERSION}-{digest.hexdigest()[:8]}"


def _render_index() -> str:
    """index.html with ?v=<token> appended to every versionable asset URL."""
    token = _asset_version()
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    return _ASSET_URL_RE.sub(lambda m: f'{m.group(1)}{m.group(2)}?v={token}"', html)


# Sent with every answer, refusals included. nosniff: a file is only ever treated
# as the type the server says it is. Referrer-Policy: a link or image on another
# site is never told the address this app is reached at.
_EVERY_RESPONSE_HEADERS = {"X-Content-Type-Options": "nosniff", "Referrer-Policy": "same-origin"}


@app.middleware("http")
async def _headers_on_every_response(request, call_next):
    response = await call_next(request)
    response.headers.update(_EVERY_RESPONSE_HEADERS)
    return response


@app.middleware("http")
async def _no_stale_ui_cache(request, call_next):
    response = await call_next(request)
    path = request.url.path
    if path.startswith("/static") and request.query_params.get("v"):
        # Reached through a versioned URL, so the bytes behind it can never
        # change without the URL changing. Safe to cache forever.
        response.headers["Cache-Control"] = _IMMUTABLE_CACHE
    elif path == "/" or path.startswith("/static"):
        response.headers["Cache-Control"] = "no-cache"
    return response

# Initialize history tracking
DATA_DIR = Path(os.getenv("DATA_DIR", "/data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
history = RenameHistory(DATA_DIR / "history.json")

# File→match catalog (review item R1): SQLite, in the same secured DATA_DIR. An
# additive store that tracks what AMM has seen/organised so re-scans are
# incremental (skip already-organised files) and duplicate content is detectable.
# Best-effort — if it can't initialise it self-disables and the app still works.
catalog = Catalog(DATA_DIR / "catalog.db")

# ── FFmpeg staging directory ─────────────────────────────────────────────────
# Work files are written here (local Docker named volume, /data) rather than
# on the NAS/FUSE mount.  Advantages:
#   • FFmpeg reads the original once and writes at local-disk speed.
#   • No partial or ghost files ever appear in the user's media library.
#   • The original is only atomically replaced in the final os.replace() step.
#   • A container crash leaves stale files here, not in the library; the next
#     start reclaims them (see app/core/staging.py for what proves they are ours).
# AMM_EMBED_STAGING (optional): the directory to stage UNDER — the big win is
# pointing it at a tmpfs/RAM disk (e.g. docker-compose `tmpfs:`) so the
# remux writes at memory speed and local disk I/O drops to zero; only the
# final verified copy-back touches the NAS. Operator-controlled env (same
# trust level as DATA_DIR itself); falls back to the default on any error.
_staging_default_base = DATA_DIR / "embed-tmp"
_staging_override = os.getenv("AMM_EMBED_STAGING", "").strip()
_staging_area: Optional[StagingArea] = None
if _staging_override:
    try:
        _staging_base = Path(_staging_override)
        if not _staging_base.is_absolute():
            raise ValueError("AMM_EMBED_STAGING must be an absolute path")
        _staging_area = prepare_staging(_staging_base)
    except (OSError, ValueError) as _stage_e:
        print(f"WARNING: AMM_EMBED_STAGING unusable ({_stage_e}); "
              f"falling back to {_staging_default_base}")
if _staging_area is None:
    _staging_area = prepare_staging(_staging_default_base)
_EMBED_STAGING_DIR: Path = _staging_area.work_dir

# In-memory store for Phase-2 (embed) background jobs.
# Keyed by job_id (hex uuid4). Each value:
#   {"total": int, "done": int, "warnings": list[dict], "complete": bool, "created": float}
# Cleaned up automatically when older than EMBED_JOB_TTL seconds.
# PROCESS-LOCAL: shared with _match_sessions; requires single-worker deployment
# (enforced by the launchers + _startup_single_worker_check). See review item P7.
#
# DURABILITY (review item R2): the in-memory dict stays the hot path while the
# process lives, but every create/progress/finish is written through to a SQLite
# JobStore so a page refresh can re-attach to an in-flight job and a server
# restart returns the last-known state (interrupted) instead of a 404. The store
# lives in the same secured DATA_DIR as history/catalog.
_embed_jobs: dict[str, dict] = {}
EMBED_JOB_TTL = 600  # 10 minutes
_job_store = JobStore(DATA_DIR / "jobs.db")
try:
    _review_store: Optional[ReviewSessionStore] = ReviewSessionStore(DATA_DIR / "review_sessions.db")
except sqlite3.Error as store_error:
    print(f"WARNING: review workspace store unavailable, reviews will not be saved: {store_error}")
    _review_store = None
try:
    _watch_store: Optional[WatchStore] = WatchStore(DATA_DIR / "watch.db")
except sqlite3.Error as store_error:
    print(f"WARNING: watched-folder store unavailable, folders will not be watched: {store_error}")
    _watch_store = None
_pending_job_writes: set[asyncio.Future] = set()

# ─── Durable file operations ────────────────────────────────────────────
#
# Every change to media files goes through one protocol: claim the files, record
# the intent, change them, record the receipt. See app/core/operations.py.
OPERATION_KIND_RENAME = "rename"
OPERATION_KIND_MANUAL = "manual"
OPERATION_KIND_REVERT = "revert"
OPERATION_KIND_DEDUPE = "dedupe"
_OPERATION_KINDS_WRITING_METADATA = (OPERATION_KIND_RENAME, OPERATION_KIND_MANUAL)
_FILE_ACTIONS = (ACTION_MOVE, ACTION_COPY, ACTION_HARDLINK, ACTION_SYMLINK)
_DEDUPE_ACTIONS = {ACTION_DELETE: "dedupe_delete", ACTION_LINK_TO_KEPT: "dedupe_hardlink"}

PATH_BUSY_MESSAGE = "Another operation is working on this file. Try again when it has finished."
OPERATION_STORE_MESSAGE = "Could not record this operation, so no files were changed."
OPERATION_MISMATCH_MESSAGE = "This operation id was already used for a different request."
OPERATION_INTERRUPTED_MESSAGE = "This operation was interrupted. Check the file before trying again."
PENDING_ITEM_MESSAGE = "Not started: the operation was interrupted before this file."
UNCERTAIN_ITEM_MESSAGE = "Interrupted during this file. Check both paths before trying again."
METADATA_PENDING_MESSAGE = "The file was renamed, but the operation was interrupted before its metadata was written."

_SHUTDOWN_WAIT_SECONDS = 5.0
_SIDECAR_BACKUP_DIR = DATA_DIR / SIDECAR_BACKUP_FOLDER
_STATE_BACKUP_DIR = DATA_DIR / "backups"
_BACKUP_ARCHIVE_SUFFIX = ".zip"

_path_claims = PathClaims()
_tracked_tasks: set[asyncio.Task] = set()
_active_operations: dict[str, asyncio.Future] = {}
try:
    _operation_store: Optional[OperationStore] = OperationStore(DATA_DIR / "operations.db")
except sqlite3.Error as store_error:
    print(f"WARNING: operation store unavailable, file changes are disabled: {store_error}")
    _operation_store = None


def _operations() -> OperationStore:
    if _operation_store is None:
        raise OperationStoreError("operation store unavailable")
    return _operation_store


def _start_tracked(work) -> asyncio.Task:
    """Run work outside the request, so uvicorn's shutdown does not wait on it and
    the shutdown handler can stop it."""
    task = asyncio.create_task(work)
    _tracked_tasks.add(task)
    task.add_done_callback(_tracked_tasks.discard)
    return task


def _restore_receipt(kind: str, item: dict) -> None:
    """A file really changed but the crash came before its history entry."""
    if kind == OPERATION_KIND_REVERT:
        reverted = history.mark_reverted(item["entry_id"])
        entry = history.get_entry(item["entry_id"])
        if reverted and entry is not None:
            _reconcile_catalog_after_revert(entry)
        return
    if item["action"] in _DEDUPE_ACTIONS:
        history_action = _DEDUPE_ACTIONS[item["action"]]
        if history.has_receipt(item["source"], item["target"], history_action):
            return
        history.add_entries([(Path(item["source"]), Path(item["target"]), history_action, True)])
        if item["action"] == ACTION_DELETE:
            catalog.forget(item["source"])
        return
    if item["action"] not in _FILE_ACTIONS or item["state"] not in (STATE_INTENDED, STATE_COMMITTED):
        return
    if item["source"] == item["target"]:
        return
    if history.has_receipt(item["source"], item["target"], item["action"]):
        return
    target = Path(item["target"])
    history.add_entries([(Path(item["source"]), target, item["action"], True, None,
                          item["group_id"], read_result_identity(target))])
    if item["action"] == ACTION_MOVE:
        catalog.forget(item["source"])


def _settle_operation(operation_id: str, kind: str) -> dict[str, int]:
    """Decide what an unfinished operation did. Reports only: nothing is replayed."""
    store = _operations()
    outcomes: dict[int, str] = {}
    counts: dict[str, int] = {}
    for item in store.items(operation_id):
        outcome = settled_outcome(item, kind in _OPERATION_KINDS_WRITING_METADATA)
        if outcome is None:
            continue
        if outcome in (OUTCOME_COMPLETED, OUTCOME_METADATA_PENDING):
            _restore_receipt(kind, item)
        outcomes[item["id"]] = outcome
        counts[outcome] = counts.get(outcome, 0) + 1
    store.record_outcomes(operation_id, outcomes)
    return counts


def _settle_interrupted_operations() -> None:
    if _operation_store is None:
        return
    for operation in _operation_store.unsettled_operations():
        counts = _settle_operation(operation["id"], operation["kind"])
        print(f"INFO: {operation['kind']} operation interrupted by the last stop: {counts}")
    _operation_store.prune()


def _request_digest(request: BaseModel) -> str:
    payload = request.model_dump(exclude={"operation_id", "embed_job_id"})
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


def _stored_outcome(existing: dict, digest: str, interrupted_response) -> dict:
    """What a retry gets: the original result, never a second run."""
    if existing["request_digest"] != digest:
        raise HTTPException(status_code=409, detail=OPERATION_MISMATCH_MESSAGE)
    if existing["status"] == STATUS_FAILED:
        raise HTTPException(status_code=existing["http_status"], detail=existing["response"])
    if existing["response"] is not None:
        return existing["response"]
    return interrupted_response(_operations().items(existing["id"]))


async def _run_once(operation_id: Optional[str], kind: str, request: BaseModel,
                    items: list[dict], work, interrupted_response) -> dict:
    """Run ``work(operation_id, item_ids)`` at most once for this operation id.

    A retry while the original is running waits for it and gets the same answer.
    """
    operation_id = operation_id or uuid.uuid4().hex
    digest = _request_digest(request)
    while operation_id in _active_operations:
        await asyncio.shield(_active_operations[operation_id])

    finished = asyncio.get_running_loop().create_future()
    _active_operations[operation_id] = finished
    try:
        try:
            store = _operations()
            existing = await asyncio.to_thread(store.find, operation_id)
            if existing is not None:
                return _stored_outcome(existing, digest, interrupted_response)
            item_ids = await asyncio.to_thread(store.begin, operation_id, kind, digest, items)
        except (OperationStoreError, sqlite3.Error) as error:
            print(f"WARNING: could not record an operation: {error}")
            raise HTTPException(status_code=503, detail=OPERATION_STORE_MESSAGE) from error
        try:
            response = await work(operation_id, item_ids)
        except HTTPException as refused:
            _path_claims.release_operation(operation_id)
            await asyncio.to_thread(store.finish, operation_id, STATUS_FAILED,
                                    refused.detail, refused.status_code)
            raise
        except Exception:
            _path_claims.release_operation(operation_id)
            await asyncio.to_thread(_settle_operation, operation_id, kind)
            raise
        await asyncio.to_thread(store.finish, operation_id, STATUS_COMPLETE, response)
        return response
    finally:
        del _active_operations[operation_id]
        finished.set_result(None)


@contextmanager
def _revert_guard(entry: HistoryEntry):
    """Claim a revert's files and record its intent. Runs in the revert's thread."""
    operation_id = uuid.uuid4().hex
    source = Path(entry.new_path)
    paths = [source, Path(entry.old_path)] if entry.old_path else [source]
    if not _path_claims.claim(operation_id, paths):
        raise PathBusyError(entry.new_path)
    try:
        store = _operations()
        store.begin(operation_id, OPERATION_KIND_REVERT, None, [{
            "primary": False, "source": entry.new_path, "target": entry.old_path,
            "action": ACTION_MOVE if entry.action == ACTION_MOVE else ACTION_DELETE,
            "entry_id": entry.id, "identity": file_identity(source), "state": STATE_INTENDED,
        }])
        try:
            yield
        except Exception:
            store.finish(operation_id, STATUS_FAILED)
            raise
        store.finish(operation_id, STATUS_COMPLETE)
    finally:
        _path_claims.release(operation_id)

# ─── Per-file embed stages ──────────────────────────────────────────────
#
# One status value, "embedding", covers five structurally different pieces of
# work, and only the first of them reports a number. Three of the others are
# slow enough to dominate a file's wall time — the re-hash re-reads every byte,
# the copy-back crosses the network, the poster fetch waits on a CDN — so a
# single spinner for all of them tells the user nothing about why a file has sat
# still for four minutes.
#
# `stage` names the step the file is actually in. It NEVER guesses: each value
# is written at the code point that starts that work, by the layer that knows it
# is doing it (staging admission reports its own wait; the remux reports mux vs
# copy-back; the caller reports the tail it runs itself). A file whose stage is
# None is simply one nobody has claimed yet — the UI falls back to the spinner
# rather than inventing a label.
#
# These strings are a contract with the client: it renders `embed.stage_<value>`
# from the locale files, so adding one here means adding a key to all six.
_STAGE_WAITING = "waiting"      # queued on staging space (up to _STAGING_WAIT_MAX)
_STAGE_MUXING = "muxing"        # FFmpeg remux into staging (reports progress)
_STAGE_COPYING = "copying"      # verified copy-back to the destination volume
_STAGE_TAGGING = "tagging"      # fast in-place tag edit (mkvpropedit/AtomicParsley)
_STAGE_REHASHING = "rehashing"  # post-embed fingerprint — re-reads the WHOLE file
_STAGE_POSTER = "poster"        # poster download (network, 10 s timeout)
_STAGE_NFO = "nfo"              # NFO sidecar + catalog write

_EMBED_STAGES = (_STAGE_WAITING, _STAGE_MUXING, _STAGE_COPYING, _STAGE_TAGGING,
                 _STAGE_REHASHING, _STAGE_POSTER, _STAGE_NFO)
# When the current stage began (monotonic, never sent): status reports the
# seconds since as stage_elapsed, so a long hold in one step is visible (F27).
_STAGE_SINCE = "stage_since"


def _set_file_stage(entry: dict, stage: Optional[str]) -> None:
    entry["stage"] = stage
    entry[_STAGE_SINCE] = _time.monotonic()


def _files_for_status(files: list) -> list:
    """Queue rows as the client sees them: each with how long it has been in its stage."""
    now = _time.monotonic()
    shown = []
    for entry in files:
        row = {key: value for key, value in entry.items() if key != _STAGE_SINCE}
        since = entry.get(_STAGE_SINCE)
        row["stage_elapsed"] = round(now - since, 1) if entry.get("stage") and since is not None else None
        shown.append(row)
    return shown


def _job_create(job_id: str, total: int, kind: str = "embed") -> dict:
    """Register a background embed job in memory AND in the durable store."""
    complete = total == 0  # trivially complete if there's nothing to embed
    _now = _time.monotonic()
    job = {
        "total": total, "done": 0, "warnings": [],
        "complete": complete, "created": _now,
        # A COMPLETE job always carries its finish time — the TTL sweep in
        # embed_status keys on it. This trivially-complete path (total == 0)
        # never reaches _job_finish, so it must stamp its own.
        "finished": _now if complete else None,
        # Per-file live states for the embed queue panel: [{name, status,
        # detail, size, progress, stage}] in processing (natural) order.
        # status: pending | embedding | done | warning | error; `stage` refines
        # the "embedding" span into the real step (see _EMBED_STAGES). Both are
        # memory-only — after a server restart the durable store restores totals
        # but not per-file detail (acceptable: the queue panel simply doesn't
        # render for resumed jobs).
        "files": [],
    }
    _embed_jobs[job_id] = job
    _job_store.create(job_id, kind, total, complete=complete)
    return job


def _job_progress(job_id: str, warning: Optional[dict] = None) -> None:
    """Record one unit of progress (and an optional warning) for a job.

    The in-memory counter is bumped SYNCHRONOUSLY — the completion check in
    _run_embed_phase reads job["done"] immediately after, so it must be exact.
    Only the durable sqlite mirror is offloaded (F1): it is a commit on the
    caller's thread, and with 3 concurrent embeds finishing together those
    commits landed on the event loop and delayed /api/embed-status polls.
    Fire-and-forget is safe — JobStore.progress swallows its own errors and the
    row is a progress mirror, not the source of truth (the live job dict is).
    """
    job = _embed_jobs.get(job_id)
    if job is None:
        return
    job["done"] += 1
    if warning:
        job["warnings"].append(warning)
    # Snapshot the warnings list: the executor thread must not iterate a list
    # another coroutine may append to while json.dumps walks it.
    done_snapshot = job["done"]
    warn_snapshot = list(job["warnings"])
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None            # called from a sync context — persist inline
    if loop is not None:
        write = loop.run_in_executor(None, _job_store.progress, job_id,
                                     done_snapshot, warn_snapshot)
        _pending_job_writes.add(write)
        write.add_done_callback(_pending_job_writes.discard)
    else:
        _job_store.progress(job_id, done_snapshot, warn_snapshot)


def _job_extend(job_id: str, extra_total: int) -> None:
    """Grow an existing job (chunked rename: every chunk after the first joins
    the first chunk's job, so the embed banner counts the WHOLE batch instead
    of resetting to the last chunk's size). Resurrects a job that completed
    between chunks — same batch, still in flight from the user's view."""
    job = _embed_jobs.get(job_id)
    if job is None:
        return
    job["total"] += extra_total
    job["complete"] = job["done"] >= job["total"]
    if not job["complete"]:
        job["finished"] = None    # batch continues — the clock keeps running
    _job_store.extend(job_id, extra_total)


def _job_finish(job_id: str) -> None:
    """Mark a job complete in memory AND in the durable store.

    F6 — terminal-state reconciliation. "complete" and the per-file states are
    two independent bookkeeping channels: completion is decided by
    done >= total, while each entry["status"] is mutated by its own _embed_one.
    The client STOPS polling the moment it sees complete (_finishEmbedPolling),
    so any entry still pending/embedding at this instant would keep its spinner
    on screen forever — the "stuck at the 3rd file" report. Sweeping here makes
    the server the single source of truth: a completed job can never contain a
    non-terminal file.

    The sweep marks stragglers "warning", not "done": reaching this point
    without a reported outcome means we genuinely do not know whether the file
    was written, and claiming success would be a lie. In normal operation the
    sweep finds nothing (every _embed_one sets its own terminal state), so the
    queue still auto-collapses to "✓ N embedded".
    """
    job = _embed_jobs.get(job_id)
    if job is not None:
        stranded = [e for e in job.get("files", [])
                    if e.get("status") in ("pending", "embedding")]
        for e in stranded:
            e["status"] = "warning"
            if not e.get("detail"):
                e["detail"] = ("Embed state unknown — the job ended before "
                               "this file reported its outcome")
            e["progress"] = None
            e["stage"] = None
        if stranded:
            # Permanent diagnostic: in normal operation this NEVER fires, so a
            # line here means a file's outcome went missing — grep the logs for
            # "[embed] stranded" when a queue row looks wrong.
            print(f"[embed] stranded at finish job={job_id} "
                  f"done={job['done']}/{job['total']} "
                  f"files={[e['name'] for e in stranded]}")
        job["complete"] = True
        job["finished"] = _time.monotonic()   # total wall time = finished-created
    _job_store.finish(job_id, "complete")

# ── Persistent user settings (API keys saved via the UI) ──────────────────────
# Keys set through environment variables ALWAYS take precedence.
# The settings file is a fallback for users who did not configure their .env /
# docker-compose environment.  Key values are stored in plain text inside the
# already-secured Docker named volume (/data) — the same place history is kept.
# They are NEVER returned to the browser; only an "active / source" status is.
_SETTINGS_FILE: Path = DATA_DIR / "settings.json"
_SETTINGS_KEY_MAX_LEN = 512   # sanity cap — real keys are well under this

# UI preferences persisted alongside the API keys.  These are NOT secrets, so
# (unlike keys) they are safely returned to the browser.  Both are whitelisted
# on write AND read because `locale` is interpolated into the static path
# `/static/locales/<locale>.json` on the client — an unvalidated value would be
# a path-injection vector.  Keep these in sync with the locale files that ship
# under app/static/locales/ and the <option>s in the Settings UI.
_ALLOWED_LOCALES: frozenset[str] = frozenset({"en", "de", "es", "fr", "ja", "pt"})
_ALLOWED_THEMES:  frozenset[str] = frozenset({"default", "dark", "light"})
_DEFAULT_LOCALE = "en"
_DEFAULT_THEME  = "default"
# Persisted default metadata write mode (embedder.EMBED_MODES). Not a secret, so
# it is returned to the browser like locale/theme; the client uses it to seed the
# per-rename Metadata selector and sends it back on rename/save. "smart" =
# "Both (file + .nfo)", the recommended default.
_DEFAULT_EMBED_MODE = "embed"   # full ffmpeg remux + NFO — the universal path


def _setting_text(name: str) -> str:
    """A saved setting that should be text. Anything else, from a hand-edited or a
    restored file, reads as unset instead of breaking the reader (S3)."""
    value = _load_settings().get(name)
    return value if isinstance(value, str) else ""


def _effective_locale() -> str:
    val = _setting_text("locale")
    return val if val in _ALLOWED_LOCALES else _DEFAULT_LOCALE


def _effective_theme() -> str:
    val = _setting_text("theme")
    return val if val in _ALLOWED_THEMES else _DEFAULT_THEME


def _effective_embed_mode() -> str:
    from app.core.embedder import EMBED_MODES
    val = _setting_text("embed_mode")
    return val if val in EMBED_MODES else _DEFAULT_EMBED_MODE


# Performer order in generated names/NFOs: "female_first" (default) sorts
# female performers to the front of every scene's performer list at match
# time; "source" keeps whatever order TPDB/StashDB returned.
_ALLOWED_PERFORMER_ORDERS = {"female_first", "source"}
_DEFAULT_PERFORMER_ORDER = "female_first"


def _effective_performer_order() -> str:
    val = _setting_text("performer_order")
    return val if val in _ALLOWED_PERFORMER_ORDERS else _DEFAULT_PERFORMER_ORDER


# Parallel metadata embeds. Remux is I/O-bound, so the right number tracks the
# STORAGE, not the core count: on an HDD-backed CIFS share three concurrent
# remuxes measured ~7 MB/s each against ~110 MB/s for one, i.e. a batch finishes
# SOONER at 1 than at 3, and three multi-GB jobs can exhaust RAM/staging on a
# small box. Docker exposed this as AMM_EMBED_CONCURRENCY, but the desktop
# builds had no way to reach it — the Electron launcher deliberately starts the
# backend with a clean environment — so it was effectively hard-wired to 3 there.
# It is now a Settings item too, which works identically on all four targets.
_EMBED_CONCURRENCY_MIN = 1
_EMBED_CONCURRENCY_MAX = 8
_DEFAULT_EMBED_CONCURRENCY = 3


def _effective_embed_concurrency() -> int:
    """How many files may be embedded at once (clamped 1–8).

    Environment wins over the saved setting, matching how API keys resolve: an
    operator who pinned AMM_EMBED_CONCURRENCY in compose keeps that value and the
    UI shows it as read-only rather than silently disagreeing with the container.
    """
    raw = os.getenv("AMM_EMBED_CONCURRENCY", "").strip()
    if not raw:
        raw = _load_settings().get("embed_concurrency")
    if raw in (None, ""):
        return _DEFAULT_EMBED_CONCURRENCY
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return _DEFAULT_EMBED_CONCURRENCY
    return max(_EMBED_CONCURRENCY_MIN, min(_EMBED_CONCURRENCY_MAX, value))


def _embed_concurrency_source() -> Optional[str]:
    """'env' when the environment pins it, 'settings' when saved, else None."""
    if os.getenv("AMM_EMBED_CONCURRENCY", "").strip():
        return "env"
    return "settings" if _load_settings().get("embed_concurrency") else None


def _effective_clear_metadata() -> bool:
    """Clear pre-existing container metadata before embedding (default OFF).

    When True the remux starts from a blank slate (-map_metadata -1) instead of
    merging over whatever tags the file arrived with — the fix for files that
    carry wrong or dated embedded metadata. Global/container metadata only:
    per-stream tags (audio language, subtitle language) are preserved."""
    return _load_settings().get("clear_metadata") is True


# Genders counted as "female" for the ♀-first sort. Sources use different
# vocabularies (StashDB enum FEMALE/TRANSGENDER_FEMALE, TPDB "Female"/"Trans");
# values arrive normalized to lowercase by the API clients.
_FEMALE_GENDERS = {"female", "transgender_female", "trans female", "trans_female"}


def _apply_performer_order(scene: dict) -> dict:
    """Reorder a scene dict's performers ♀-first (when the setting says so).

    The sort is STABLE and keys only on is-female — performers whose gender the
    source didn't state keep their relative position instead of being guessed.
    `performer_genders` is re-aligned in the same pass so the UI badges stay
    truthful. Everything downstream ({performer}/{performers}, match cards,
    NFO <actor> order) reads the list, so sorting once here keeps them agreed.
    """
    if _effective_performer_order() != "female_first":
        return scene
    perfs = scene.get("performers") or []
    if len(perfs) < 2:
        return scene
    genders = list(scene.get("performer_genders") or [])
    genders += [None] * (len(perfs) - len(genders))
    order = sorted(range(len(perfs)),
                   key=lambda i: 0 if (genders[i] or "") in _FEMALE_GENDERS else 1)
    if order != list(range(len(perfs))):
        scene["performers"] = [perfs[i] for i in order]
        scene["performer_genders"] = [genders[i] for i in order]
    return scene


def _load_settings() -> dict:
    """Return the persisted settings dict, or {} if missing / corrupt."""
    try:
        raw = json.loads(_SETTINGS_FILE.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def _save_settings(data: dict) -> None:
    """Atomically write settings to disk (temp-file swap), owner-only: they hold API keys."""
    tmp = _SETTINGS_FILE.with_suffix(".json.tmp")
    tmp.unlink(missing_ok=True)
    with create_private_file(tmp) as stream:
        stream.write(json.dumps(data, indent=2).encode("utf-8"))
    flush_to_disk(tmp)
    os.replace(str(tmp), str(_SETTINGS_FILE))


def _effective_key(env_var: str, settings_key: str) -> tuple[str | None, str | None]:
    """
    Return (key_value, source) where source is 'env', 'settings', or None.
    Environment variables always win over saved settings.
    """
    env_val = os.getenv(env_var, "").strip()
    if env_val:
        return env_val, "env"
    saved = _setting_text(settings_key).strip()
    if saved:
        return saved, "settings"
    return None, None


_PROVIDERS = ("tpdb", "stashdb")
_PROVIDER_KEYS = {"tpdb": ("TPDB_API_KEY", "tpdb_api_key"), "stashdb": ("STASHDB_API_KEY", "stashdb_api_key")}


def _effective_provider_concurrency(provider: str) -> int:
    """Requests `provider` may have in flight at once, across every match run (R18)."""
    saved = _load_settings().get("provider_concurrency")
    raw = saved.get(provider) if isinstance(saved, dict) else None
    if not isinstance(raw, int) or isinstance(raw, bool):
        return provider_budget.DEFAULT_LIMIT
    return max(provider_budget.LIMIT_MIN, min(provider_budget.LIMIT_MAX, raw))


def _provider_limits() -> dict[str, int]:
    return {provider: _effective_provider_concurrency(provider) for provider in _PROVIDERS}


def _init_tpdb() -> "TPDBClient | None":
    key, _ = _effective_key("TPDB_API_KEY", "tpdb_api_key")
    if not key:
        print("WARNING: TPDB API key not configured. Set TPDB_API_KEY or use the Settings UI.")
        return None
    try:
        client = TPDBClient(api_key=key)
        client.budget.set_limit(_effective_provider_concurrency("tpdb"))
        return client
    except Exception as e:
        print(f"WARNING: TPDB client init failed: {e}")
        return None


def _init_stashdb() -> "StashDBClient | None":
    key, _ = _effective_key("STASHDB_API_KEY", "stashdb_api_key")
    if not key:
        print("INFO: StashDB API key not configured. Set STASHDB_API_KEY or use the Settings UI.")
        return None
    try:
        client = StashDBClient(api_key=key)
        client.budget.set_limit(_effective_provider_concurrency("stashdb"))
        return client
    except Exception as e:
        print(f"WARNING: StashDB client init failed: {e}")
        return None


# Initialize API clients (env var → saved settings → None)
tpdb    = _init_tpdb()
stashdb = _init_stashdb()

# When running as a native desktop app (DEB/AppImage), the Electron main process
# sets AMM_NATIVE=1. In this mode the Docker-centric path allowlist is lifted so
# users can browse and scan any directory on their own machine. Docker deployments
# keep the restriction to prevent host-filesystem exposure.
_AMM_NATIVE: bool = os.getenv("AMM_NATIVE", "0") == "1"

# Allowed roots for filesystem access — never include "/" (root of the whole filesystem).
# Only used in Docker mode. Native mode bypasses this list entirely.
_default_roots: set[Path] = {
    Path("/media"),
    Path("/mnt"),
    Path("/data"),
    Path("/downloads"),
    Path("/organized"),
    Path("/home"),       # User home directories (DEB/AppImage native installs)
    Path("/root"),       # Root user home
    Path("/srv"),        # NAS/network mounts
    Path("/nas"),        # NAS mount point
    Path("/storage"),    # Additional storage mount point
    Path("/run/media"),  # Removable media (systemd automount)
}
_extra_roots: set[Path] = set()
for _r in os.getenv("AMM_EXTRA_ROOTS", "").split(":"):
    _r = _r.strip()
    if _r and _r != "/":           # safety: never allow bare root
        _extra_roots.add(Path(_r))
ALLOWED_ROOTS: frozenset[Path] = frozenset(_default_roots | _extra_roots)
_state_dir: Path = DATA_DIR.resolve()
_protected_state_trees: tuple[Path, ...] = (
    _state_dir / "embed-tmp",
    _state_dir / "thumbnails",
    _STATE_BACKUP_DIR.resolve(),
    _SIDECAR_BACKUP_DIR.resolve(),
    _EMBED_STAGING_DIR.resolve().parent,
)


def _is_allowed_path(p: Path) -> bool:
    """Whether a route may touch *p* (see app/core/path_policy.py).

    Native mode (AMM_NATIVE=1) skips the allowlist — the user is browsing
    their own machine, so any absolute path is valid outside AMM's own state.
    """
    return is_path_allowed(
        p, roots=ALLOWED_ROOTS, unrestricted=_AMM_NATIVE, state_dir=_state_dir,
        protected_trees=_protected_state_trees)


# ── Update notifier (F17) ────────────────────────────────────────────────────
# One shared implementation for every target. The ONLY per-target inputs are:
# The backend only PUBLISHES release facts (latest version + asset list with
# sha256 digests from the GitHub API); downloading and installing live in the
# Electron main process, so the HTTP API carries no write endpoint for updates
# (a LAN-exposed Docker port can never be induced to fetch binaries).
# AMM_UPDATE_CHECK=0 disables ALL outbound update traffic (zero-egress option).
_AMM_UPDATE_CHECK: bool = os.getenv("AMM_UPDATE_CHECK", "1") != "0"
_GITHUB_REPO = "aiulian25/adult-media-manager"
_RELEASES_URL = f"https://github.com/{_GITHUB_REPO}/releases"
_UPDATE_TTL_OK = 24 * 3600      # successful check → re-ask GitHub once a day
_UPDATE_TTL_FAIL = 3600         # failed check → retry hourly, don't hammer
_UPDATE_REFRESH_FLOOR = 30.0    # manual "Check for updates" floor — anti-mash
_update_cache: dict = {"checked_at": 0.0, "release": None, "ok": False}
_update_refresh_at = 0.0        # last MANUAL refresh (separate from cache TTLs)
_update_lock = asyncio.Lock()


def _version_tuple(v: str) -> tuple:
    """'v1.4.1' → (1, 4, 1); non-numeric pieces count as 0."""
    parts = []
    for piece in v.strip().lstrip("vV").split("."):
        m = re.match(r"\d+", piece)
        parts.append(int(m.group()) if m else 0)
    return tuple(parts)


async def _fetch_latest_release() -> Optional[dict]:
    try:
        async with httpx.AsyncClient(timeout=4.0) as client:
            resp = await client.get(
                f"https://api.github.com/repos/{_GITHUB_REPO}/releases/latest",
                headers={
                    "Accept": "application/vnd.github+json",
                    "User-Agent": f"adult-media-manager/{APP_VERSION}",
                },
            )
            if resp.status_code != 200:
                return None
            return resp.json()
    except Exception:
        return None  # offline / rate-limited / DNS-blocked → silently no update


async def _get_update_info() -> Optional[dict]:
    """Newer-release info or None. Cached in memory; failures are silent."""
    if not _AMM_UPDATE_CHECK:
        return None
    now = _time.time()
    async with _update_lock:
        ttl = _UPDATE_TTL_OK if _update_cache["ok"] else _UPDATE_TTL_FAIL
        if not _update_cache["checked_at"] or now - _update_cache["checked_at"] >= ttl:
            release = await _fetch_latest_release()
            _update_cache.update(checked_at=now, release=release, ok=release is not None)
        release = _update_cache["release"]
    if not release:
        return None
    latest = str(release.get("tag_name", "")).lstrip("vV")
    if not latest or _version_tuple(latest) <= _version_tuple(APP_VERSION):
        return None
    # Full asset list so the desktop shell picks the right package (type+arch)
    # itself; size + sha256 digest let its downloader verify integrity
    # end-to-end (during download AND re-checked right before install).
    return {
        "latest": latest,
        "url": str(release.get("html_url") or _RELEASES_URL),
        "assets": [
            {
                "name": str(a["name"]),
                "url": str(a["browser_download_url"]),
                "size": int(a.get("size") or 0),
                "digest": a.get("digest"),
            }
            for a in (release.get("assets") or [])
            if a.get("name")
            and str(a.get("browser_download_url", "")).startswith("https://")
        ],
    }


async def _force_update_refresh() -> str:
    """Manual "Check for updates" (Settings card). Bypasses the daily/hourly
    cache TTLs so a stale or failed check is never a 24h lockout — with two
    deliberate guards:
      • AMM_UPDATE_CHECK=0 still wins ("disabled"): an admin who turned off
        outbound update traffic cannot be overridden by a UI click.
      • A 30s floor ("throttled"): button-mashing serves the cache instead of
        spamming GitHub's API.
    Returns "disabled" | "throttled" | "ok" | "unreachable"; on "ok"/
    "unreachable" the shared cache is updated, so the banner and the periodic
    checks see the same fresh answer."""
    global _update_refresh_at
    if not _AMM_UPDATE_CHECK:
        return "disabled"
    now = _time.time()
    async with _update_lock:
        if now - _update_refresh_at < _UPDATE_REFRESH_FLOOR:
            return "throttled"
        _update_refresh_at = now
        release = await _fetch_latest_release()
        _update_cache.update(checked_at=now, release=release, ok=release is not None)
    return "ok" if release is not None else "unreachable"


_BACKEND_OPTIONS_FILE = Path(__file__).parent / "backend-options.json"
_SECRET_SHOWN_AS = "set"


def _report_environment_settings() -> None:
    """Say which settings came from the environment, so an option that never
    reached the app is noticed (F19). Secrets are named, never shown."""
    options = json.loads(_BACKEND_OPTIONS_FILE.read_text(encoding="utf-8"))["options"]
    given = [(option, os.getenv(option["name"], "").strip()) for option in options]
    shown = [f"{option['name']}={_SECRET_SHOWN_AS if option['secret'] else value}"
             for option, value in given if value]
    print(f"INFO: settings from the environment: {', '.join(shown) or 'none'}")


def _make_private(path: Path) -> None:
    try:
        os.chmod(path, PRIVATE_FILE_MODE)
    except FileNotFoundError:
        return
    except OSError as error:
        print(f"WARNING: could not make {path.name} private to its owner: {error}")


# Other users can't open the data folder: it holds the rename history (file names) and
# frames from the videos. The owner and the group (PGID in Docker) keep their access.
_DATA_FOLDER_CLOSED_BITS = stat.S_IWGRP | stat.S_IRWXO


def _close_data_folder() -> None:
    try:
        mode = stat.S_IMODE(DATA_DIR.stat().st_mode)
        if mode & _DATA_FOLDER_CLOSED_BITS:
            DATA_DIR.chmod(mode & ~_DATA_FOLDER_CLOSED_BITS)
    except OSError as error:
        print(f"WARNING: could not close the data folder to other users: {error}")


@app.on_event("startup")
async def _make_secret_files_private():
    """Settings, sessions and backups written by older versions kept the umask's mode,
    often world-readable, and so did the data folder itself."""
    _close_data_folder()
    for path in (_SETTINGS_FILE, _SESSIONS_FILE, *_STATE_BACKUP_DIR.glob(f"*{_BACKUP_ARCHIVE_SUFFIX}")):
        _make_private(path)


@app.on_event("startup")
async def _start_watching_folders():
    """R02: poll watched folders in the background until shutdown. Not one of the
    _tracked_tasks: those are work that must finish, and this never does."""
    global _watch_task
    if _watch_store is not None:
        _watch_task = asyncio.create_task(_watch_loop())


@app.on_event("startup")
async def _startup_access_notice():
    _report_environment_settings()
    if _api_guard.password_login:
        _announce_new_password()
        return
    if not _AMM_NATIVE and not _api_guard.token:
        print("NOTICE: AMM_ALLOW_UNAUTHENTICATED=1 and AMM_API_TOKEN is not set, so anyone "
              "who can reach this port can use the API and move files in your media "
              "directories. Keep the port private (see DEPLOYMENT.md).")


def _announce_new_password() -> None:
    generated = _login.ensure_password()
    if not generated:
        return
    print(f"NOTICE: Sign-in password, generated and shown only this once: {generated}\n"
          f"NOTICE:   Change it in Settings > Access password. Lost it? Delete "
          f"{_PASSWORD_FILE} and restart for a new one.", flush=True)


@app.on_event("startup")
async def _startup_single_worker_check():
    """
    AMM keeps match sessions (_match_sessions), embed-job progress
    (_embed_jobs) and the embed concurrency gate (_embed_gate) in
    PROCESS-LOCAL memory.  None of it can be shared across worker processes, so
    the app MUST run with a single worker: with >1 worker the SSE match stream
    and the embed-status poller would reach a different process than the one
    holding the state and fail (session-not-found / progress stuck).

    The shipped launchers already guarantee one worker (the Docker entrypoint
    passes ``--workers 1``; the Electron deb/AppImage spawns uvicorn with the
    default single worker).  This is a best-effort safety net for custom
    deployments: warn loudly when a conventional multi-worker env knob is set
    above 1.  ``AMM_ALLOW_MULTIWORKER=1`` silences the warning (the flows still
    won't work — that needs the shared-store refactor, review item R2).

    Identical behaviour on every build target — pure env inspection, no
    platform-specific code.
    """
    # Durable jobs (R2): any embed job still marked "running" belongs to a
    # previous process whose FFmpeg work died with it — flip it to "interrupted"
    # so a re-attaching client sees a terminal state, and prune old terminal jobs.
    try:
        interrupted = _job_store.interrupt_running()
        if interrupted:
            print(f"INFO: marked {interrupted} interrupted embed job(s) from a previous run.")
        _job_store.prune(EMBED_JOB_TTL)
    except Exception as e:
        print(f"WARNING: job store startup maintenance failed: {e}")
    try:
        await asyncio.to_thread(_settle_interrupted_operations)
    except (sqlite3.Error, OSError) as e:
        print(f"WARNING: could not settle interrupted operations: {e}")

    # Thumbnail garbage collection (roadmap-2 F1): extract-thumbnails writes six
    # JPEGs per Manual-Edit open and nothing ever deleted them. Age-prune dirs
    # older than 7 days — EXCEPT those containing selected.jpg, which confirmed
    # cache entries reference via their stored thumbnail_url (deleting them would
    # silently break match-row previews). Best-effort; never blocks startup.
    try:
        cutoff = _time.time() - 7 * 86400
        thumbs_root = DATA_DIR / "thumbnails"
        removed = 0
        if thumbs_root.is_dir():
            for d in thumbs_root.iterdir():
                try:
                    if (d.is_dir() and d.stat().st_mtime < cutoff
                            and not (d / "selected.jpg").exists()):
                        shutil.rmtree(d, ignore_errors=True)
                        removed += 1
                except OSError:
                    continue
        if removed:
            print(f"INFO: pruned {removed} stale thumbnail dir(s).")
    except Exception as e:
        print(f"WARNING: thumbnail prune failed: {e}")

    if os.getenv("AMM_ALLOW_MULTIWORKER", "0") == "1":
        return
    for var in ("AMM_WORKERS", "WEB_CONCURRENCY", "UVICORN_WORKERS", "GUNICORN_WORKERS"):
        raw = os.getenv(var, "").strip()
        if not raw:
            continue
        try:
            n = int(raw)
        except ValueError:
            continue
        if n > 1:
            print(
                f"WARNING: {var}={raw} requests multiple workers, but Adult Media "
                "Manager stores match sessions and embed-job progress in "
                "process-local memory. Matching (SSE) and embed-progress polling "
                "WILL break across workers. Run a single worker (the shipped "
                "default), or set AMM_ALLOW_MULTIWORKER=1 to acknowledge."
            )
            break
    print(f"INFO: Adult Media Manager started (single-worker mode, pid={os.getpid()}).")


@app.on_event("shutdown")
async def shutdown():
    """Cleanup on shutdown."""
    # Kill first so each embed stops at its own failure path and removes its own
    # partial files, then cancel whatever is still waiting.
    child_processes.stop()
    if _watch_task is not None:
        _watch_task.cancel()
    for task in list(_tracked_tasks):
        task.cancel()
    unfinished = {*_tracked_tasks, *_pending_job_writes}
    if unfinished:
        await asyncio.wait(unfinished, timeout=_SHUTDOWN_WAIT_SECONDS)
    try:
        await child_processes.reap(_SHUTDOWN_WAIT_SECONDS)
    except asyncio.TimeoutError:
        print("WARNING: a child process did not exit after being killed.")
    # Persist any deferred match-cache rekey before the process goes away. This
    # is the reliable path (uvicorn runs it on SIGTERM, i.e. `docker stop`);
    # the atexit hook below is the belt-and-braces for other exit routes.
    try:
        await asyncio.to_thread(_match_cache_store.flush)
        await asyncio.to_thread(_field_store.flush)
    except Exception as e:
        print(f"WARNING: match-cache flush on shutdown failed: {e}")
    if tpdb:
        await tpdb.close()
    if stashdb:
        await stashdb.close()


# The page runs only its own script files, so markup that provider text smuggles
# into the page can't execute (A13). Inline style attributes stay allowed because
# the markup uses them; provider artwork is shown from its own https CDN.
_SECURITY_POLICY_HEADER = "Content-Security-Policy"
_CONTENT_SECURITY_POLICY = "; ".join((
    "default-src 'self'",
    "script-src 'self'",
    "style-src 'self' 'unsafe-inline'",
    "img-src 'self' data: blob: https:",
    "connect-src 'self'",
    "font-src 'self'",
    "object-src 'none'",
    "base-uri 'none'",
    "frame-ancestors 'none'",
    "form-action 'self'",
))


@app.get("/")
async def index():
    """Serve the main web UI, with cache-busting tokens on its asset URLs."""
    return HTMLResponse(_render_index(), headers={_SECURITY_POLICY_HEADER: _CONTENT_SECURITY_POLICY})


@app.get("/Adult%20Media%20Manager.png")
@app.get("/Adult Media Manager.png")
async def logo():
    """Serve the round app logo (kept for backward compat with cached favicons).

    The canonical asset is /static/icon.png; this legacy path just serves the same
    round PNG so any old reference still gets the current logo, not the retired
    placeholder SVG. Falls back to a tiny round SVG if the file is somehow missing.
    """
    icon = STATIC_DIR / "icon.png"
    if icon.is_file():
        return FileResponse(str(icon), media_type="image/png")
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
        '<circle cx="32" cy="32" r="32" fill="#14100c"/>'
        '<circle cx="32" cy="32" r="20" fill="none" stroke="#b24bf3" stroke-width="4"/>'
        '</svg>'
    )
    return Response(content=svg, media_type="image/svg+xml")


# ─── Models ────────────────────────────────────────────────────────────

# Several picked paths travel joined by commas, and each of them is absolute, so
# only a comma right before a "/" separates two. A file or folder whose name has
# commas ("Ann, Bea - Studio") is one path, and so is anything that exists (A08).
_SCAN_PATH_SEPARATOR = re.compile(r",\s*(?=/)")


def _split_scan_paths(value: str) -> list[str]:
    if Path(value).expanduser().exists():
        return [value]
    return [part.strip() for part in _SCAN_PATH_SEPARATOR.split(value) if part.strip()]


SCAN_PATH_REQUIRED_MESSAGE = "Choose a folder or files to scan."
SCAN_PATHS_MISSING_MESSAGE = "None of the provided paths exist"


def _allowed_existing_paths(paths: list[str]) -> list[str]:
    """The allowed ones among several picked paths. The allowlist comes first, so a
    refusal can't reveal what exists elsewhere; at least one must exist."""
    allowed = [path for path in paths if _is_allowed_path(Path(path).expanduser())]
    if not allowed:
        raise ValueError(FORBIDDEN_MESSAGE)
    if not any(Path(path).expanduser().exists() for path in allowed):
        raise ValueError(SCAN_PATHS_MISSING_MESSAGE)
    return allowed


class ScanRequest(BaseModel):
    path: str = ""
    # Several picked paths, each exactly as given, so a comma in a name can't split
    # one (A08). `path` stays for typed paths and older clients.
    paths: list[str] = []
    recursive: bool = True
    # Incremental rescan (review item R1): when true, files the catalog already
    # records as organised by AMM are excluded from the results, so a re-scan of a
    # large library only surfaces new/unorganised work. Default false → unchanged
    # behaviour.
    skip_organized: bool = False
    # F12: scan dot-files/dirs too. Default False → today's behaviour (hidden
    # media is skipped and tallied); the picker can already SHOW hidden files,
    # so the scanner must be able to honour a hidden selection.
    include_hidden: bool = False

    @field_validator("path")
    @classmethod
    def validate_path(cls, v: str) -> str:
        if not v:
            return v                      # `paths` carries the request; needs_a_path checks one is there
        # Several paths typed into one value — validate each one.
        parts = _split_scan_paths(v)
        if len(parts) > 1:
            return ",".join(_allowed_existing_paths(parts))
        if not _is_allowed_path(Path(v).expanduser()):
            raise ValueError(FORBIDDEN_MESSAGE)
        p = Path(v).expanduser().resolve()
        if not p.exists():
            raise ValueError(f"Path does not exist: {v}")
        return str(p)

    @field_validator("paths")
    @classmethod
    def validate_paths(cls, paths: list[str]) -> list[str]:
        return _allowed_existing_paths(paths) if paths else paths

    @model_validator(mode="after")
    def needs_a_path(self):
        if not self.path and not self.paths:
            raise ValueError(SCAN_PATH_REQUIRED_MESSAGE)
        return self


class MatchRequest(BaseModel):
    files: list[dict]
    datasource: str = "tpdb"
    template: Optional[str] = None
    auto_match: bool = True
    # When True, ignore the persistent match cache and re-query the API (D3).
    # The fresh results still update the cache.
    refresh: bool = False

    @field_validator("files")
    @classmethod
    def validate_file_paths(cls, files: list[dict]) -> list[dict]:
        # Matching hashes the file at this path and sends the hash to a provider,
        # so a forbidden path must fail before any of that starts.
        for file in files:
            path = file.get("path")
            if path and not _is_allowed_path(Path(str(path))):
                raise ValueError(FORBIDDEN_MESSAGE)
        return files


# Metadata write modes (Phase 2 of a rename, and manual save). The mode names are
# the stable API/UI contract; the actual per-container strategy is decided by the
# pluggable planner in app/core/embedder.py (review item R4):
#   "embed"    – FFmpeg remux for every container AND an NFO sidecar (default;
#                preserves historical behaviour).
#   "smart"    – fast IN-PLACE tagging where the container supports it
#                (mkvpropedit for Matroska, AtomicParsley for MP4/M4V/MOV);
#                every other container, or a missing/failed in-place tool, falls
#                back to the FFmpeg remux, so the outcome always matches "embed".
#   "nfo_only" – write only the sidecars (.nfo + poster); skip embedding entirely.
#                Jellyfin/Plex read the sidecar, so metadata still shows, but we
#                avoid the heavy read+local-write+NAS-copy-back per file.
#   "nfo_without_poster" / "poster_only" – just one of those two sidecars.
# (EMBED_MODES / validate_embed_mode now live in app/core/embedder.py.)
_validate_embed_mode = validate_embed_mode


# In-place tagging tools. Each ships the same way across targets so behaviour is
# consistent; if a tool is missing the planner falls back to the FFmpeg remux:
#   • Docker   — installed in the image (Dockerfile apt-get).
#   • deb      — declared in package.json deb.depends.
#   • AppImage — bundled by prepare-build.sh into bundled-tools/ and pointed at via
#                AMM_MKVPROPEDIT / AMM_ATOMICPARSLEY (set by electron/main.js);
#                if the bundle is absent it resolves on PATH, then remuxes.


def _mkvpropedit_path() -> Optional[str]:
    """Resolve the mkvpropedit binary (Matroska in-place tagging).

    AMM_MKVPROPEDIT lets a packager point at a bundled binary; otherwise we look
    it up on PATH.  Returns None when unavailable so callers can fall back.
    """
    override = os.getenv("AMM_MKVPROPEDIT", "").strip()
    if override:
        return override if Path(override).exists() else None
    return shutil.which("mkvpropedit")


_MKV_TOOL_TIMEOUT_S = 300
_MKVTOOLNIX_OK_EXIT_CODES = (0, 1)   # 1 = warnings, but the work was done


def _mkvextract_path() -> Optional[str]:
    """Resolve mkvextract, which reads a file's tags so an edit can merge with them.

    Same rule as _mkvpropedit_path. Without it the in-place editor can't be used
    safely, so the planner sends MKV files to the remux, which already merges.
    """
    override = os.getenv("AMM_MKVEXTRACT", "").strip()
    if override:
        return override if Path(override).exists() else None
    return shutil.which("mkvextract")


def _atomicparsley_path() -> Optional[str]:
    """Resolve the AtomicParsley binary (MP4/M4V/MOV in-place tagging).

    AMM_ATOMICPARSLEY lets a packager point at a bundled binary; otherwise we look
    it up on PATH (the Debian package name is ``atomicparsley`` but the binary is
    ``AtomicParsley`` — accept either casing). Returns None so callers fall back.
    """
    override = os.getenv("AMM_ATOMICPARSLEY", "").strip()
    if override:
        return override if Path(override).exists() else None
    return shutil.which("AtomicParsley") or shutil.which("atomicparsley")


OPERATION_ID_PATTERN = r"^[A-Za-z0-9_-]{8,128}$"


class RenameRequest(BaseModel):
    operations: list[dict]
    action: str = "test"
    embed_mode: str = "embed"
    # Chunked batches: the client passes the FIRST chunk's embed job id with
    # every later chunk so all chunks report into one job — the progress banner
    # then counts the whole batch ("7 of 23") instead of resetting to the last
    # chunk's size ("0 of 5"). None/unknown/foreign ids simply start a new job.
    embed_job_id: Optional[str] = None
    # Stable across retries of the same request, so a lost response never runs it
    # twice. Scripted callers may leave it out and get no retry protection.
    operation_id: Optional[str] = Field(default=None, pattern=OPERATION_ID_PATTERN)
    # Collision policy (F1): what to do when a target path already exists (on
    # disk, or claimed earlier in this batch). suffix = auto-number " (N)".
    on_conflict: str = "suffix"

    @field_validator("on_conflict")
    @classmethod
    def validate_on_conflict(cls, v: str) -> str:
        if v not in ("suffix", "skip", "fail"):
            raise ValueError("on_conflict must be 'suffix', 'skip' or 'fail'")
        return v

    @field_validator("embed_job_id", mode="before")
    @classmethod
    def validate_embed_job_id(cls, v) -> Optional[str]:
        # Server-generated ids are uuid4().hex — anything else is discarded
        # (treated as "start a new job"), never an error: the id is a UX hint,
        # not a capability.
        if v is None:
            return None
        v = str(v).strip().lower()
        return v if re.fullmatch(r"[0-9a-f]{32}", v) else None

    @field_validator("action")
    @classmethod
    def validate_action(cls, v: str) -> str:
        valid = {a.value for a in RenameAction}
        if v not in valid:
            raise ValueError(f"Invalid action: {v}. Must be one of: {valid}")
        return v

    @field_validator("embed_mode")
    @classmethod
    def validate_embed_mode(cls, v: str) -> str:
        return _validate_embed_mode(v)


class FieldChoice(BaseModel):
    """Where one field's value comes from, and whether it stays put on a re-match (R05)."""
    source: str
    locked: bool = False

    @field_validator("source")
    @classmethod
    def known_source(cls, value: str) -> str:
        if value not in metadata_merge.CHOICE_SOURCES:
            raise ValueError(f"source must be one of {', '.join(metadata_merge.CHOICE_SOURCES)}")
        return value


class ManualMetadataRequest(BaseModel):
    operation_id: Optional[str] = Field(default=None, pattern=OPERATION_ID_PATTERN)
    file_path: str
    title: str
    site: Optional[str] = None
    performers: list[str] = []
    release_date: Optional[str] = None
    tags: list[str] = []
    quality: Optional[str] = None
    thumbnail_index: Optional[int] = None  # Which generated thumbnail to use
    embed_mode: str = "embed"             # one of embedder.EMBED_MODES
    # Synopsis + provider identity (F7) — set by the Fetch buttons; absent for
    # hand-typed entries, which then keep id="manual" (no <uniqueid> in the NFO).
    description: Optional[str] = None
    scene_id: Optional[str] = None
    source: Optional[str] = None
    # Cover art + provider page from a Fetch — previously LOST on the manual
    # path (the batch rename pipeline had them since F3/F7, manual saves not).
    poster_url: Optional[str] = None
    fanart_url: Optional[str] = None
    url: Optional[str] = None
    # Honor the active naming template on save (in-place MOVE rename before
    # the NFO/embed so everything lands next to the final name).
    rename: bool = False
    template: Optional[str] = None
    flat: bool = False
    on_conflict: str = "suffix"
    # The same cap the batch rename and every preview use (F18).
    performer_limit: Optional[int] = None
    # R05: per-field choices from the editor's "Sources and changes", and what
    # each provider said. None = this client does not manage choices (older
    # pages, scripts): the file's recorded choices stay exactly as they are.
    field_choices: Optional[dict[str, FieldChoice]] = None
    sources: dict[str, dict] = {}

    @field_validator("field_choices")
    @classmethod
    def mergeable_fields(cls, value):
        unknown = set(value or {}) - set(metadata_merge.MERGEABLE_FIELDS)
        if unknown:
            raise ValueError(f"fields cannot be chosen per source: {', '.join(sorted(unknown))}")
        return value

    @field_validator("sources")
    @classmethod
    def provider_sources(cls, value):
        unknown = set(value) - set(metadata_merge.PROVIDER_SOURCES)
        if unknown:
            raise ValueError(f"unknown sources: {', '.join(sorted(unknown))}")
        return value

    @field_validator("embed_mode")
    @classmethod
    def validate_embed_mode(cls, v: str) -> str:
        return _validate_embed_mode(v)

    @field_validator("poster_url", "fanart_url", "url", mode="before")
    @classmethod
    def _validate_art_urls(cls, v) -> Optional[str]:
        if v is None:
            return None
        v = str(v).strip()
        if not v or len(v) > 500 or not v.startswith(("http://", "https://")):
            return None   # silently drop junk — art is best-effort, never fatal
        return v

    @field_validator("on_conflict")
    @classmethod
    def _validate_manual_conflict(cls, v: str) -> str:
        if v not in ("suffix", "skip", "fail"):
            raise ValueError("on_conflict must be 'suffix', 'skip' or 'fail'")
        return v

    @field_validator("template", mode="before")
    @classmethod
    def _validate_manual_template(cls, v) -> Optional[str]:
        if v is None:
            return None
        v = str(v).strip()
        return v[:500] or None

    @field_validator("source")
    @classmethod
    def validate_source(cls, v: Optional[str]) -> Optional[str]:
        v = (v or "").strip().lower() or None
        if v is not None and v not in ("tpdb", "stashdb"):
            raise ValueError("source must be 'tpdb' or 'stashdb'")
        return v

    @field_validator("scene_id")
    @classmethod
    def validate_scene_id(cls, v: Optional[str]) -> Optional[str]:
        v = (v or "").strip() or None
        if v is not None and len(v) > 200:
            raise ValueError("scene_id too long")
        return v


# The NFOs this app writes are a few kilobytes; one with a long description and
# hundreds of tags stays far below this.
_NFO_MAX_BYTES = 2 * 1024 * 1024


def _parse_nfo(nfo_path: Path) -> dict | None:
    """
    Parse a Jellyfin-compatible NFO sidecar written by write_nfo().
    Returns a metadata dict on success, None if the file is missing/malformed.
    Intentionally never raises — a bad NFO must never break scanning.
    """
    try:
        # The parser reads the whole file into memory, and this one comes from
        # the media folder: one too large to be a sidecar is treated as unreadable.
        if nfo_path.stat().st_size > _NFO_MAX_BYTES:
            return None
        tree = ET.parse(nfo_path)
        root = tree.getroot()
        def _text(tag: str) -> str:
            el = root.find(tag)
            return (el.text or "").strip() if el is not None else ""

        performers = [
            (a.findtext("name") or "").strip()
            for a in root.findall("actor")
            if (a.findtext("name") or "").strip()
        ]
        tags = [
            (t.text or "").strip()
            for t in root.findall("tag")
            if (t.text or "").strip()
        ]
        # Provider linkage (F7): read the <uniqueid> back so an organised file
        # keeps its scene id/source across rescans instead of losing them the
        # moment the only copy lives in the sidecar.
        uid = root.find("uniqueid")
        # Every typed id, so the one for the provider being asked is found even
        # when another provider's is listed first.
        scene_ids = {(found.get("type") or "").strip().lower(): (found.text or "").strip()
                     for found in reversed(root.findall("uniqueid"))}
        return {
            "title":        _text("title"),
            "site":         _text("studio"),
            "performers":   performers,
            "release_date": _text("premiered") or _text("releasedate"),
            "tags":         tags,
            "description":  _text("plot"),
            "scene_id":     (uid.text or "").strip() if uid is not None else "",
            "source":       (uid.get("type") or "").strip() if uid is not None else "",
            "scene_ids":    {kind: scene_id for kind, scene_id in scene_ids.items() if kind and scene_id},
        }
    except Exception:
        return None


# ─── Scan Endpoint ─────────────────────────────────────────────────────

# Probe each scanned video's duration via ffprobe so the matcher can use runtime
# as a disambiguator (review item D1). On by default; set AMM_SCAN_PROBE_DURATION=0
# to skip it on very large libraries / slow mounts where the extra per-file
# ffprobe is not worth the scan-time cost. Purely a performance knob — matching
# degrades gracefully to the previous behaviour when duration is absent. This is
# a config/env concern, so it lives here rather than in core scoring logic, and
# behaves identically on Docker/deb/AppImage.
_SCAN_PROBE_DURATION: bool = (os.getenv("AMM_SCAN_PROBE_DURATION") or "1").strip() == "1"

# Compute a perceptual hash (pHash) for each scanned video and store it in the
# catalog so duplicate detection can catch *re-encodes* — the same scene at a
# different bitrate/resolution/container has a DIFFERENT oshash (exact bytes) but a
# near-identical pHash. OFF by default (unlike duration): pHash needs an ffmpeg
# frame-decode per file — materially heavier than the header-only ffprobe — so it
# is opt-in for users who want near-duplicate grouping. Set AMM_SCAN_PHASH=1 to
# enable. Purely a performance/opt-in knob (mirrors AMM_SCAN_PROBE_DURATION); when
# off, no ffmpeg runs at scan time and the phash column stays NULL — zero
# regression. Behaves identically on Docker/deb/AppImage (same ffmpeg dependency).
_SCAN_PHASH: bool = os.getenv("AMM_SCAN_PHASH", "0") == "1"

# How many files a streaming scan processes at once. The per-file work is
# blocking I/O (stat, NFO read, oshash, and the ffprobe subprocess), so it
# parallelises well: measured 8.2 s → ~1 s for 200 files on 12 cores, because
# the probe alone was ~40 ms per file running strictly one at a time.
# Clamped 1–16. Lower it to 2–4 on a NAS that slows down under parallel access
# (some HDD-backed SMB shares collapse when several readers interleave); the
# probes only read file headers, so they are far lighter than a parallel remux.
_SCAN_WORKERS: int = max(1, min(16, int(os.getenv("AMM_SCAN_WORKERS", "8") or 8)))
# How far past the next file to emit a streamed scan may start work, so one slow
# file holds back the output but not the workers.
_SCAN_WINDOW: int = _SCAN_WORKERS * 4

# When renaming an API-matched scene, download the scene's poster image and save
# it next to the video as "<stem>-poster.jpg" (referenced by the NFO) so
# Jellyfin/Plex show it. ON by default; set AMM_FETCH_POSTERS=0 to disable the
# server-side fetch (e.g. for zero-egress deployments — the browser already loads
# these same CDN images during matching, so this adds no new trust boundary, but
# some users want the server itself to make no outbound image requests). The
# manual-edit poster path never touches the network — it copies the locally
# generated thumbnail — so it is unaffected by this flag.
# Empty means unset, as Compose passes an unset .env value (F19).
_FETCH_POSTERS: bool = (os.getenv("AMM_FETCH_POSTERS") or "1").strip() == "1"


def _probe_duration_seconds(path: Path) -> Optional[float]:
    """Return media duration in seconds via ffprobe, or None on any failure.

    Best-effort and never raises: a missing ffprobe, an unreadable/corrupt file,
    or a slow mount simply yields None and duration-based scoring is skipped for
    that file. Reads only the container header (format=duration), so it does not
    scan the whole file. ffprobe is provisioned identically across build targets
    (same binary used for thumbnails/phash), so behaviour does not diverge.
    """
    try:
        out = subprocess.run(
            [ffprobe_path(), *LOCAL_INPUT_ONLY, "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
            capture_output=True, text=True, timeout=8, pass_fds=inherited_descriptors([path]),
        )
        val = float(out.stdout.strip())
        return val if val > 0 else None
    except Exception:
        return None


def _known_duration(metadata: dict) -> Optional[float]:
    """Duration already carried by the scan entry / API scene (seconds), or None.

    The scan probes every video once and stores the result on the entry, which
    the rename path threads into the embed metadata — so re-probing here was
    paying ffprobe twice for the same answer (~40 ms locally, and up to the 8 s
    probe timeout per file on a sleeping NAS mount).
    """
    try:
        value = float(metadata.get("duration_seconds") or 0)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


# Natural ("human alphabetical") ordering: digit runs compare as numbers, the
# rest case-insensitively — so "2 Alex" sorts before "10 Brandi" instead of the
# lexicographic 1, 10, 11, 2 the file picker used to show. Tokens are tagged
# tuples ((0,int) | (1,str)) so int/str never compare directly (TypeError-safe
# for names like "10 Brandi" vs "Ann"). Shared by /api/browse and the scan
# path resolution so every listing agrees, on every build target.
_NAT_SPLIT_RE = re.compile(r"(\d+)")


def _natural_key(name: str) -> list:
    return [(0, int(tok)) if tok.isdigit() else (1, tok.casefold())
            for tok in _NAT_SPLIT_RE.split(name) if tok]


def _within_policy(paths: list[Path]) -> list[Path]:
    """Drop discovered entries the path policy forbids.

    A walk starting inside a root can only leave it through a symlink, or wander
    into AMM's own data directory, so only those pay for a full path resolution.
    That keeps this cheap on a large NAS scan.
    """
    state_prefix = f"{_state_dir}/"
    return [path for path in paths
            if not (path.is_symlink() or str(path).startswith(state_prefix))
            or _is_allowed_path(path)]


def _resolve_scan_paths_req(req: "ScanRequest") -> tuple[list[Path], Optional[str]]:
    """Resolve a scan request into a candidate file list, honouring ``recursive``.

    Returns (paths, error). ``error`` is non-None only for the directory access /
    not-found cases the UI surfaces distinctly. Shared by the batch ``/api/scan``
    and the streaming ``/api/scan-stream`` so the two never diverge in what they
    enumerate.
    """
    parts = req.paths or _split_scan_paths(req.path)
    if len(parts) > 1:
        # Several picked paths may mix files AND directories — the native OS
        # picker (deb/AppImage) returns multiple folders, multiple files, or a
        # mix. Expand each directory into its media candidates (honouring
        # ``recursive``) instead of dropping it; a bare directory entry would
        # otherwise be skipped by _build_file_entry's is_file() check.
        out: list[Path] = []
        for raw in parts:
            p = Path(raw)
            if not p.exists():
                continue
            if p.is_dir():
                try:
                    out.extend(sorted(p.rglob("*"), key=lambda q: _natural_key(str(q))) if req.recursive
                                else sorted(p.iterdir(), key=lambda q: _natural_key(str(q))))
                except (OSError, PermissionError):
                    continue
            else:
                out.append(p)
        return _within_policy(out), None
    base = Path(parts[0])
    if base.is_file():
        return [base], None
    if base.is_dir():
        try:
            paths = (sorted(base.rglob("*"), key=lambda q: _natural_key(str(q))) if req.recursive
                     else sorted(base.iterdir(), key=lambda q: _natural_key(str(q))))
        except (OSError, PermissionError) as e:
            return [], f"Cannot access directory: {e}"
        return _within_policy(paths), None
    return [], f"Path not found: {parts[0]}"


_SCAN_MEDIA_EXTS = VIDEO_EXTENSIONS | SUBTITLE_EXTENSIONS


def _known_site_norms() -> set:
    """Normalized known-site names for folder-context detection (F8).

    Computed ONCE per scan by the callers and threaded into every
    `_build_file_entry` call — never per file (the store read is cached, but
    the set comprehension over hundreds of sites is not free ×10k files).
    """
    return {_perf_normalize(s.get("name") or "")
            for s in _load_known_sites() if s.get("name")}


def _is_version(path: Path, generation: dict) -> bool:
    """Whether the file at ``path`` is still the version ``generation`` describes."""
    try:
        return file_generation(path.stat()) == generation
    except OSError:
        return False


def _phash_of_this_version(path: Path, generation: dict, duration: Optional[float]) -> Optional[str]:
    """Decode a pHash during a scan; None if the file changed while it was read,
    since the hash then describes neither version for certain. ``duration``: the
    one the scan holds for this version, so the decoder need not measure it again."""
    phash = compute_phash_ffmpeg_sync(path, duration)
    return phash if phash and _is_version(path, generation) else None


def _measured_duration(path: Path, generation: dict) -> Optional[float]:
    """The duration the catalog holds for exactly this version of the file. It is
    what a scan read from the container, the same number the decoder would read,
    so sampling from it gives the same frames. A duration sent with a request is
    not used: only one measured for these bytes will do."""
    row = catalog.get_scanned([str(path)]).get(str(path))
    is_this_version = bool(row) and all(row[field] == value for field, value in generation.items())
    return row["duration"] if is_this_version else None


# What _build_file_entry returns for a file an incremental scan leaves out
# without reading it: organised, unchanged, its sidecar still good.
SETTLED = object()


def _is_settled(path: Path, row: Optional[dict]) -> bool:
    """Whether the catalog already holds everything about this file: it was
    organised, it is still the very version that was organised, and the sidecar
    that marks it organised still reads. Anything else is looked at afresh."""
    if not row or not row["organized"] or row["content_changed"]:
        return False
    try:
        generation = file_generation(path.stat())
    except OSError:
        return False
    is_same_version = all(row[field] == value for field, value in generation.items())
    return is_same_version and _parse_nfo(path.with_suffix(".nfo")) is not None


def _build_file_entry(p: Path, known_sites: Optional[set] = None,
                      include_hidden: bool = False,
                      known: Optional[dict] = None,
                      skip_organized: bool = False):
    """Build the scan ``file_entry`` for one path, or None to skip it.

    With ``skip_organized`` a file the catalog has settled (see _is_settled) is
    answered with ``SETTLED`` before it is hashed, parsed or probed: an
    incremental rescan lists none of those files, so it need not read them.

    All blocking filesystem/CPU work for a single file (existence/stat, NFO XML
    parse, regex detection, oshash, optional ffprobe) lives here so it can be run
    in a worker thread by the streaming endpoint and reused verbatim by the batch
    endpoint — one implementation, identical across Docker/deb/AppImage.
    """
    # Double-check file still exists (race condition with deletion)
    try:
        if not p.is_file():
            return None
    except (OSError, PermissionError):
        return None

    # Skip hidden files: .fuse_hidden* stubs, .DS_Store, .Trash, etc. — unless
    # the scan explicitly asked for them (F12); dot-junk without a media
    # extension still falls out at the next check either way.
    if p.name.startswith('.') and not include_hidden:
        return None
    if p.suffix.lower() not in _SCAN_MEDIA_EXTS:
        return None
    if skip_organized and _is_settled(p, (known or {}).get(str(p))):
        return SETTLED

    try:
        det = detect(p, known_sites=known_sites)
    except Exception as e:
        print(f"WARNING: Could not detect {p}: {e}")
        return None

    # NFO sidecar detection (read-only) — presence means "already organised".
    nfo_path = p.with_suffix(".nfo")
    nfo_meta = _parse_nfo(nfo_path) if nfo_path.is_file() else None

    try:
        generation = file_generation(p.stat())
    except (OSError, PermissionError):
        return None
    file_size = generation["size"]

    duration_seconds = None
    oshash = None
    phash = None
    if is_video_file(p):
        oshash = compute_oshash(p)
        # Reuse what the catalog already holds only for this exact version of
        # the file (F12): a replacement can have the same size.
        cached = (known or {}).get(str(p))
        same_version = bool(cached) and cached["oshash"] == oshash and all(
            cached[field] == value for field, value in generation.items())
        if same_version and cached["duration"] is not None:
            duration_seconds = cached["duration"]
        elif _SCAN_PROBE_DURATION:
            duration_seconds = _probe_duration_seconds(p)
        # A pHash made earlier by the current algorithm, by a scan or by a match,
        # rides along so matching never decodes this version again.
        if same_version and cached["phash_algorithm"] == phash_algorithm():
            phash = cached["phash"]
        # pHash (opt-in via AMM_SCAN_PHASH) — enables near-duplicate detection of
        # re-encodes. Best-effort: None on any failure, so scanning never breaks.
        if phash is None and _SCAN_PHASH:
            phash = _phash_of_this_version(p, generation, duration_seconds)

    return {
        "path":             str(p),
        "filename":         p.name,
        "size":             file_size,
        # Which version of the file this entry describes (F12). Sent back with a
        # rename, so a file replaced since the scan is caught before it moves.
        "modified_ns":      generation["modified_ns"],
        "inode":            generation["inode"],
        "device":           generation["device"],
        "oshash":           oshash,
        "phash":            phash,
        "phash_algorithm":  phash_algorithm() if phash else None,
        "duration_seconds": duration_seconds,
        "media_type":       det.media_type.value,
        "clean_name":       det.clean_name,
        "normalized_name":  det.normalized_name,   # junk-stripped (D4)
        "tokens":           det.tokens,            # cheap pre-filter set (D4)
        "site":             det.site,
        "performers":       det.performers,
        "scene_title":      det.scene_title,
        "release_date":     det.release_date,
        "year":             det.year,
        "quality":          det.quality,
        "source":           det.source,
        "video_format":     det.video_format,
        "group":            det.group,
        # F8: "folder" when site/title/date were inferred from a directory
        # name (gap-fill only) — the UI shows a 📁 hint on such rows.
        "context_source":   det.context_source,
        # What to search for, and the other ways the name can be read; the
        # ranking tries each against the candidates.
        "search_text":      det.search_text,
        "readings":         det.readings,
        # Subtitle files are companions of a video, not standalone scenes (F2).
        # The UI hides a subtitle row when its sibling video is in the same scan
        # (it will be moved along with the video); orphan subtitles still show.
        "is_companion":     is_subtitle_file(p),
        # NFO-derived flags — None when no sidecar found
        "already_organized": nfo_meta is not None,
        "nfo_metadata":      nfo_meta,
    }


def _annotate_catalog_states(files: list[dict]) -> None:
    """Fold the catalog's organised/confirmed knowledge into scanned entries.

    Mutates each entry in place: adds ``user_confirmed`` / ``canonical_scene_id``
    / ``catalog_organized``, and self-heals stale ``organized`` rows (catalog says
    organised but no NFO on disk → clear it). The on-disk NFO is authoritative.
    Best-effort: a catalog hiccup must never break a scan.
    """
    if not files:
        return
    try:
        states = catalog.get_states([f["path"] for f in files])
        for f in files:
            st = states.get(f["path"])
            if not st:
                continue
            # A match or confirmation made for different content no longer
            # applies to these bytes (F12). It stays in the catalog as history.
            if st["content_changed"]:
                f["content_changed"] = True
                f["user_confirmed"] = False
                f["canonical_scene_id"] = None
                f["canonical_source"] = None
                f["catalog_organized"] = False
                continue
            f["user_confirmed"] = st["user_confirmed"]
            f["canonical_scene_id"] = st["canonical_scene_id"]
            f["canonical_source"] = st["source_system"]
            nfo_present = bool(f.get("already_organized"))
            if st["organized"] and not nfo_present:
                catalog.set_organized(f["path"], False)
                f["catalog_organized"] = False
            else:
                f["catalog_organized"] = st["organized"]
    except Exception as e:
        print(f"WARNING: catalog state annotation failed: {e}")


@app.post("/api/scan")
def scan_directory(req: ScanRequest):
    """
    Scan a directory for adult media files and auto-detect metadata.
    Supports a single directory, a single file, or comma-separated file paths.

    Plain ``def`` (not ``async def``) on purpose: all work here is blocking
    filesystem/CPU work with no awaits, so FastAPI runs it in its anyio worker
    threadpool and a slow scan over a large NAS/FUSE mount never blocks the event
    loop. Identical across Docker/deb/AppImage — pure stdlib, no platform code.

    This non-streaming endpoint is retained for compatibility and the small/
    scripted cases; the UI uses the cancellable streaming pair
    (/api/scan-session + /api/scan-stream) so users can stop a long scan and keep
    the partial results.
    """
    paths, error = _resolve_scan_paths_req(req)
    if error:
        return {"count": 0, "files": [], "error": error}

    _ks = _known_site_norms()   # once per scan, not per file (F8)
    # Same two wins as the streaming endpoint, so both scan paths behave
    # identically: reuse catalog durations for unchanged files, and build the
    # entries _SCAN_WORKERS at a time. This endpoint is a plain def running in
    # FastAPI's worker threadpool, so it fans out with a ThreadPoolExecutor
    # rather than asyncio.to_thread. Executor.map preserves input order.
    _known = catalog.get_scanned([str(q) for q in paths])
    with ThreadPoolExecutor(max_workers=_SCAN_WORKERS) as pool:
        built = pool.map(
            lambda q: _build_file_entry(q, _ks, req.include_hidden, _known, req.skip_organized), paths)
        files = [e for e in built if e is not None and e is not SETTLED]

    # ── Catalog (R1): record this scan + apply incremental rescan ───────────
    try:
        catalog.upsert_scanned(files)
    except Exception as e:
        print(f"WARNING: catalog upsert_scanned failed: {e}")
    _annotate_catalog_states(files)
    if req.skip_organized:
        files = [f for f in files if not f.get("already_organized")]

    return {"count": len(files), "files": files}


# ─── Scan — SSE streaming endpoint (cancellable) ───────────────────────
#
# Mirrors the match SSE two-step handshake so the file list/flags are POSTed
# (no URL-size limits) and the GET only carries an opaque token:
#   1. POST /api/scan-session  →  { session_id }
#   2. GET  /api/scan-stream?session_id=…  →  SSE stream of per-file results
#
# The stream lets the UI show results incrementally AND lets the user STOP the
# scan: closing the EventSource disconnects the request, the server detects it
# between files and stops walking, keeping whatever was already scanned. Sessions
# are in-memory and single-use (process-local — same single-worker constraint as
# the match stream, review item P7).
_SCAN_SESSION_TTL = 120  # seconds before an unused scan session expires
_scan_sessions: dict[str, dict] = {}  # { session_id: { "expires": float, "body": ScanRequest } }


@app.post("/api/scan-session")
async def create_scan_session(req: ScanRequest):
    """Stage 1: stash the scan request and return a short-lived session token."""
    session_id = uuid.uuid4().hex
    _scan_sessions[session_id] = {
        "expires": _time.monotonic() + _SCAN_SESSION_TTL,
        "body": req,
    }
    # Opportunistically evict expired sessions (cheap; sessions are rare).
    expired = [k for k, v in _scan_sessions.items() if _time.monotonic() > v["expires"]]
    for k in expired:
        _scan_sessions.pop(k, None)
    return {"session_id": session_id}


_SCAN_STAGE_LISTING = "listing"


@app.get("/api/scan-stream")
async def scan_stream(request: Request, session_id: str = Query(...)):
    """
    Stage 2: stream one result per scanned file so the UI can render
    incrementally and the user can STOP at any time (closing the EventSource).

    Events:
      event: stage     data: {"stage": "listing"}   (folders are being listed;
                       nothing can be reported until that finishes)
      event: progress  data: {"done": N, "total": M, "filename": "..."}
      event: result    data: {"file": {…file_entry…}}
      event: error     data: {"detail": "..."}                  (path errors)
      event: done      data: {"scanned": N, "total": M, "stopped": bool}

    Per-file work runs in a worker thread (asyncio.to_thread) so the event loop
    stays responsive and the disconnect check between files can fire promptly.
    Identical across Docker/deb/AppImage — pure stdlib + FastAPI, no platform code.
    """
    session = _scan_sessions.pop(session_id, None)
    if session is None or _time.monotonic() > session["expires"]:
        async def _serr():
            yield "event: error\ndata: {\"detail\": \"Session not found or expired\"}\n\n"
        return StreamingResponse(_serr(), media_type="text/event-stream")

    req: ScanRequest = session["body"]

    async def _event_stream():
        # Resolve the candidate file list (blocking rglob/iterdir → thread). On a
        # large library this alone takes a while; say so instead of looking idle.
        yield f"event: stage\ndata: {json.dumps({'stage': _SCAN_STAGE_LISTING})}\n\n"
        paths, error = await asyncio.to_thread(_resolve_scan_paths_req, req)
        if error:
            yield f"event: error\ndata: {json.dumps({'detail': error})}\n\n"
            return

        total = len(paths)
        yield f"event: progress\ndata: {json.dumps({'done': 0, 'total': total, 'filename': ''})}\n\n"
        scanned = 0
        stopped = False
        # Why files were skipped, for the "K skipped" summary (F9). Directories
        # (rglob includes them) are structural, not skipped *files*, so they are
        # deliberately not tallied here.
        skip_non_media = 0
        skip_hidden = 0
        skip_unreadable = 0
        batch: list[dict] = []   # accumulate for a single catalog upsert
        _scan_known_sites = _known_site_norms()   # once per scan, not per file (F8)

        async def _flush_upsert():
            if batch:
                # Persist scan-derived columns for everything processed so far,
                # even on stop, so the catalog stays consistent. Best-effort.
                try:
                    await asyncio.to_thread(catalog.upsert_scanned, list(batch))
                except Exception as e:
                    print(f"WARNING: catalog upsert (stream) failed: {e}")
                batch.clear()

        # What this library already measured (see Catalog.get_scanned): a rescan
        # of unchanged files then costs no ffprobe and no decode at all. One
        # query for the whole scan, off the loop.
        try:
            known_durations = await asyncio.to_thread(
                catalog.get_scanned, [str(q) for q in paths])
        except Exception as e:
            print(f"WARNING: catalog get_scanned failed: {e}")
            known_durations = {}

        window: deque = deque()   # (index, path, task) of files started and not yet emitted
        try:
            # _SCAN_WORKERS files are being read at any moment, and a finished
            # worker takes the next file at once instead of waiting for the
            # slowest of its group. Results are still emitted in input order: a
            # file that finishes early waits in the window for the ones before
            # it. A Stop costs at most the files already started.
            reading = asyncio.Semaphore(_SCAN_WORKERS)

            async def _read(q: Path):
                async with reading:
                    return await asyncio.to_thread(_build_file_entry, q, _scan_known_sites, req.include_hidden,
                                                   known_durations, req.skip_organized)

            started = 0
            while started < total or window:
                # Stop point: the client closed the stream → keep partial results.
                if await request.is_disconnected():
                    stopped = True
                    break

                while started < total and len(window) < _SCAN_WINDOW:
                    window.append((started, paths[started], asyncio.create_task(_read(paths[started]))))
                    started += 1

                # The next file in order, and every finished one right behind it.
                ready = [window.popleft()]
                await ready[0][2]
                while window and window[0][2].done():
                    ready.append(window.popleft())
                entries = [reader.result() for _i, _p, reader in ready]

                # One catalog round-trip for the whole group instead of one per
                # file; _annotate_catalog_states already takes a list.
                built = [e for e in entries if e is not None and e is not SETTLED]
                if built:
                    await asyncio.to_thread(_annotate_catalog_states, built)

                for (i, p, _reader), entry in zip(ready, entries):
                    if entry is SETTLED:
                        # Organised and unchanged: left out unread (incremental rescan).
                        yield (
                            "event: progress\ndata: "
                            + json.dumps({"done": i + 1, "total": total, "filename": p.name})
                            + "\n\n"
                        )
                        continue
                    if entry is None:
                        # Classify WHY this candidate was skipped, for the
                        # summary (F9). Order mirrors _build_file_entry's own
                        # skip checks (not-a-file → hidden → non-media →
                        # otherwise unreadable), so the reason matches what
                        # actually caused the None.
                        try:
                            if not p.is_file():
                                pass  # directory / non-regular — not a skipped file
                            elif p.name.startswith('.') and not req.include_hidden:
                                skip_hidden += 1
                            elif p.suffix.lower() not in _SCAN_MEDIA_EXTS:
                                skip_non_media += 1
                            else:
                                skip_unreadable += 1   # media ext but stat/detect failed
                        except OSError:
                            skip_unreadable += 1
                        # Advance progress only.
                        yield (
                            "event: progress\ndata: "
                            + json.dumps({"done": i + 1, "total": total, "filename": p.name})
                            + "\n\n"
                        )
                        continue

                    # Queue for the batched on-disk upsert (catalog annotation
                    # for this chunk already happened above).
                    batch.append(entry)
                    if len(batch) >= 50:
                        await _flush_upsert()

                    # Incremental rescan: hide already-organised files from the list
                    # (still counted + upserted), matching /api/scan?skip_organized.
                    if req.skip_organized and entry.get("already_organized"):
                        yield (
                            "event: progress\ndata: "
                            + json.dumps({"done": i + 1, "total": total, "filename": entry["filename"]})
                            + "\n\n"
                        )
                        continue

                    scanned += 1
                    yield (
                        "event: progress\ndata: "
                        + json.dumps({"done": i + 1, "total": total, "filename": entry["filename"]})
                        + "\n\n"
                    )
                    yield "event: result\ndata: " + json.dumps({"file": entry}) + "\n\n"
        finally:
            for _i, _p, reader in window:
                reader.cancel()
            await _flush_upsert()

        yield (
            "event: done\ndata: "
            + json.dumps({
                "scanned": scanned, "total": total, "stopped": stopped,
                # Breakdown of skipped candidates (F9). Sums to (files − scanned)
                # for a flat scan; directories and skip_organized files are not
                # counted here (they aren't "skipped media").
                "skipped": {
                    "non_media": skip_non_media,
                    "hidden": skip_hidden,
                    "unreadable": skip_unreadable,
                },
            })
            + "\n\n"
        )

    return StreamingResponse(
        _event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ─── Catalog Endpoints (R1) ────────────────────────────────────────────

# ── Store stats (F16): entry counts + on-disk bytes per persistent store. ──
# The thumbnails rglob can be slow on big DATA_DIRs, so the whole block is
# cached for 60 s; maintenance endpoints invalidate it.
_store_stats_cache: dict = {"at": 0.0, "data": None}


def _fsize(p: Path) -> int:
    try:
        return p.stat().st_size
    except OSError:
        return 0


def _dir_stats(d: Path) -> tuple[int, int]:
    """(file_count, total_bytes) for a directory tree; (0, 0) when absent."""
    files = 0
    total = 0
    try:
        for f in d.rglob("*"):
            if f.is_file():
                files += 1
                total += _fsize(f)
    except OSError:
        pass
    return files, total


def _store_stats() -> dict:
    now = _time.time()
    if _store_stats_cache["data"] is not None and now - _store_stats_cache["at"] < 60:
        return _store_stats_cache["data"]
    mc = _match_cache_store.get()
    th_count, th_bytes = _dir_stats(DATA_DIR / "thumbnails")
    data = {
        "match_cache": {
            "count": len(mc),
            "confirmed": sum(1 for v in mc.values() if v.get("user_confirmed")),
            "bytes": _fsize(_MATCH_CACHE_FILE),
        },
        "aliases": {
            # Learned knowledge, one tile: performer + site aliases + portraits.
            "count": (len(_performer_aliases_store.get())
                      + len(_site_aliases_store.get())
                      + len(_performer_images_store.get())),
            "bytes": (_fsize(_PERFORMER_ALIASES_FILE) + _fsize(_SITE_ALIASES_FILE)
                      + _fsize(_PERFORMER_IMAGES_FILE)),
        },
        "known_sites": {"count": len(_load_known_sites()),
                        "bytes": _fsize(KNOWN_SITES_FILE)},
        "history": {"count": len(history.entries),
                    "bytes": _fsize(DATA_DIR / "history.json")},
        "thumbnails": {"count": th_count, "bytes": th_bytes},
        # F3: durable embed audit trail — rows recorded + newest timestamp. Lives
        # in catalog.db (already counted under its own file), so no bytes here.
        "embed_log": catalog.embed_log_stats(),
    }
    _store_stats_cache.update(at=now, data=data)
    return data


@app.get("/api/catalog/stats")
async def catalog_stats():
    """Aggregate catalog counts for the UI (total / organised / confirmed /
    duplicate groups) + per-store counts/sizes (F16). Read-only; safe defaults
    if the catalog is disabled."""
    out = catalog.stats()
    try:
        out["stores"] = _store_stats()
    except Exception as e:   # stats must never break the Library modal
        print(f"WARNING: store stats failed: {e}")
    return out


@app.post("/api/maintenance/clear-match-cache")
async def clear_match_cache():
    """Drop every NON-confirmed match-cache entry (F16). Zero parameters —
    nothing user-controllable; user_confirmed entries always survive."""
    removed = {"n": 0}

    def _apply(cache: dict) -> bool:
        drop = [k for k, v in cache.items() if not v.get("user_confirmed")]
        for k in drop:
            del cache[k]
        removed["n"] = len(drop)
        return bool(drop)

    _match_cache_store.mutate(_apply)
    _store_stats_cache["data"] = None
    return {"removed": removed["n"]}


@app.post("/api/maintenance/clear-thumbnails")
async def clear_thumbnails():
    """Delete all extracted preview thumbnails (F16). Zero parameters; the
    directory itself is kept. Confirmed matches lose their stored preview
    image (the UI's confirm text says so) — matching is unaffected."""
    tdir = DATA_DIR / "thumbnails"
    _, freed = _dir_stats(tdir)
    removed = 0
    if tdir.is_dir():
        try:
            for child in tdir.iterdir():
                try:
                    if child.is_dir():
                        shutil.rmtree(child)
                    else:
                        child.unlink()
                    removed += 1
                except OSError as e:
                    print(f"WARNING: clear-thumbnails skipped {child.name}: {e}")
        except OSError as e:
            print(f"WARNING: clear-thumbnails failed: {e}")
    _store_stats_cache["data"] = None
    return {"freed_bytes": freed, "removed": removed}


@app.get("/api/catalog/embed-log")
async def catalog_embed_log(path: str = Query(..., min_length=1, max_length=4096),
                            limit: int = Query(20, ge=1, le=200)):
    """Durable per-file embed history (F3): newest first, at most ``limit`` rows.

    Answers "was this file actually remuxed, when, in which mode, and why did it
    warn/fail" after the in-memory job expired (EMBED_JOB_TTL, 10 min).

    Read-only. The SAME allowed-roots guard every other path-taking endpoint
    uses (/api/browse, /api/preview-paths, /api/save-manual-metadata) applies, so
    this cannot be used to probe for the existence of files outside the
    configured media directories. Rows are returned only for a path the caller
    already knows; no listing/enumeration is exposed.
    """
    p = Path(path)
    if not _is_allowed_path(p):
        raise HTTPException(status_code=403,
                            detail="Path not in an allowed media directory")
    return {"entries": await asyncio.to_thread(catalog.embed_log_for, str(p), limit)}


_duplicate_analysis_lock = asyncio.Lock()


@app.get("/api/catalog/duplicates")
async def catalog_duplicates():
    """Duplicate groups, and whether the search covered the whole library (F21).
    Runs in a worker thread, one analysis at a time, so other requests are
    answered meanwhile and repeated clicks queue instead of piling up."""
    async with _duplicate_analysis_lock:
        return await asyncio.to_thread(catalog.find_duplicates)


class ResolveDuplicatesRequest(BaseModel):
    """Request body for /api/catalog/resolve-duplicates (F16)."""
    keep: str
    remove: list[str]
    mode: str  # "delete" | "hardlink"

    @field_validator("mode")
    @classmethod
    def validate_mode(cls, v: str) -> str:
        if v not in ("delete", "hardlink"):
            raise ValueError("mode must be 'delete' or 'hardlink'")
        return v

    @field_validator("remove")
    @classmethod
    def validate_remove(cls, v: list[str]) -> list[str]:
        if not v:
            raise ValueError("remove must not be empty")
        if len(v) > 100:
            raise ValueError("too many files in one request")
        if len(set(v)) != len(v):
            raise ValueError("remove contains duplicates")
        return v


def _verify_duplicate_candidate(path: Path, keep: FileSnapshot, keep_digest: str,
                                mode: str) -> tuple[Optional[FileSnapshot], Optional[str]]:
    """Prove ``path`` equals the kept file. Returns (snapshot, None) or (None, code)."""
    if not path.is_file():
        return None, CODE_NOT_FOUND
    try:
        snapshot = snapshot_regular_file(path)
        same_data = snapshot.identity.data_key == keep.identity.data_key
        if not same_data and snapshot.identity.size != keep.identity.size:
            return None, CODE_HASH_MISMATCH
        if not same_data and (
                sha256_of_unchanged_file(path, snapshot.identity) != keep_digest):
            return None, CODE_HASH_MISMATCH
    except NotRegularFileError:
        return None, CODE_NOT_REGULAR_FILE
    except FileChangedError:
        return None, CODE_CHANGED_DURING_VERIFY
    except OSError:
        return None, CODE_HASH_FAILED
    if mode == "hardlink" and snapshot.identity.device != keep.identity.device:
        return None, CODE_NOT_SAME_FILESYSTEM
    return snapshot, None


@app.post("/api/catalog/resolve-duplicates")
async def resolve_duplicates(req: ResolveDuplicatesRequest):
    """Hold every file of the group for as long as it is being resolved."""
    owner = uuid.uuid4().hex
    if not _path_claims.claim(owner, [Path(req.keep), *map(Path, req.remove)]):
        raise HTTPException(status_code=409, detail={"code": CODE_BUSY})
    try:
        return await _resolve_duplicates_claimed(req, owner)
    finally:
        _path_claims.release(owner)


async def _resolve_duplicates_claimed(req: ResolveDuplicatesRequest, operation_id: str) -> dict:
    """Resolve a duplicate group: keep one copy, delete or hardlink the rest (F16).

    AMM's first file-DELETING endpoint, so verification is a separate phase
    before any mutation, and the client's grouping is never trusted:
      • every path must pass the allowed-roots check;
      • `keep` is compared to each `remove` by resolved path (a string check
        wouldn't stop symlink/`..` aliases from deleting the kept copy);
      • every `remove` must be a regular file of the same size whose full
        SHA-256 equals `keep`'s. The catalog's OSHash only samples the head and
        tail, so it nominates candidates and proves nothing. Any mismatch 409s
        with per-file detail and nothing is touched;
      • hardlink mode additionally requires same-filesystem (st_dev), and the
        swap is atomic (link to tmp → os.replace) so no path ever disappears;
      • both files must still be the verified objects at commit, or that file
        reports `changed` and stays as it is.
    Each affected file gets a `dedupe_<mode>` history entry (non-revertible by
    construction — the action is outside REVERTIBLE_ACTIONS; delete is honest
    about being final). Deletes are dropped from the catalog. `freed_bytes`
    counts only data whose last link went away, so a file that is hardlinked to
    the kept copy or to anything outside this request reclaims nothing.
    """
    keep_path = Path(req.keep)
    remove_paths = [Path(p) for p in req.remove]

    # ── Phase 1: validate + re-verify (no filesystem mutation here) ──────────
    for p in [keep_path, *remove_paths]:
        if not _is_allowed_path(p):
            raise HTTPException(status_code=403,
                                detail=f"Path not in an allowed media directory: {p}")
    if not keep_path.is_file():
        raise HTTPException(status_code=404, detail=f"Keep file not found: {keep_path}")
    keep_resolved = keep_path.resolve()
    for p in remove_paths:
        if p.resolve() == keep_resolved:
            raise HTTPException(status_code=400,
                                detail="A file to remove is the same file as the one to keep")

    try:
        keep = await asyncio.to_thread(snapshot_regular_file, keep_path)
        if keep.identity.size == 0:
            raise HTTPException(status_code=409, detail={
                "code": CODE_HASH_FAILED, "path": str(keep_path)})
        keep_digest = await asyncio.to_thread(
            sha256_of_unchanged_file, keep_path, keep.identity)
    except NotRegularFileError:
        raise HTTPException(status_code=409, detail={
            "code": CODE_NOT_REGULAR_FILE, "path": str(keep_path)})
    except FileChangedError:
        raise HTTPException(status_code=409, detail={
            "code": CODE_CHANGED_DURING_VERIFY, "path": str(keep_path)})
    except OSError:
        raise HTTPException(status_code=409, detail={
            "code": CODE_HASH_FAILED, "path": str(keep_path)})

    verified: dict[Path, FileSnapshot] = {}
    problems: list[dict] = []
    for p in remove_paths:
        snapshot, code = await asyncio.to_thread(
            _verify_duplicate_candidate, p, keep, keep_digest, req.mode)
        if code:
            problems.append({"path": str(p), "code": code})
            continue
        verified[p] = snapshot
    if problems:
        raise HTTPException(status_code=409, detail={
            "code": problems[0]["code"], "files": problems,
        })

    # ── Phase 2: execute (per-file best effort, everything logged) ──────────
    try:
        store = _operations()
        await asyncio.to_thread(store.begin, operation_id, OPERATION_KIND_DEDUPE, None, [
            {"primary": False, "source": str(p), "target": str(keep_path),
             "action": ACTION_DELETE if req.mode == "delete" else ACTION_LINK_TO_KEPT,
             "state": STATE_INTENDED}
            for p in remove_paths])
    except OperationStoreError as error:
        print(f"WARNING: could not record a duplicate resolution: {error}")
        raise HTTPException(status_code=503, detail=OPERATION_STORE_MESSAGE) from error
    results: list[dict] = []
    history_batch: list[tuple] = []
    freed = 0
    links_gone: dict[tuple[int, int], int] = {}
    for p in remove_paths:
        snapshot = verified[p]
        shares_keep_data = snapshot.identity.data_key == keep.identity.data_key
        try:
            refusal = settle_duplicate(keep_path, p, keep.identity, snapshot.identity,
                                       as_hardlink=req.mode == "hardlink", is_allowed=_is_allowed_path)
            if refusal == CODE_ALREADY_LINKED:
                results.append({"path": str(p), "ok": True, "code": CODE_ALREADY_LINKED})
                continue
            if refusal == CODE_CHANGED:
                results.append({"path": str(p), "ok": False, "code": CODE_CHANGED})
                history_batch.append((p, keep_path, f"dedupe_{req.mode}", False,
                                      "File changed after verification; left untouched"))
                continue
            if req.mode == "delete":
                try:
                    catalog.forget(str(p))
                except Exception as e:
                    print(f"WARNING: catalog forget after dedupe failed: {e}")
            data_key = snapshot.identity.data_key
            links_gone[data_key] = links_gone.get(data_key, 0) + 1
            if not shares_keep_data and links_gone[data_key] == snapshot.link_count:
                freed += snapshot.identity.size
            results.append({"path": str(p), "ok": True, "code": CODE_OK})
            history_batch.append((p, keep_path, f"dedupe_{req.mode}", True))
        except Exception as e:
            results.append({"path": str(p), "ok": False, "code": CODE_ERROR})
            history_batch.append((p, keep_path, f"dedupe_{req.mode}", False, str(e)))
            print(f"WARNING: dedupe {req.mode} failed for {p}: {e}")

    if history_batch:
        history.add_entries(history_batch)
    await asyncio.to_thread(store.finish, operation_id, STATUS_COMPLETE)

    return {
        "success": all(r["ok"] for r in results),
        "results": results,
        "freed_bytes": freed,
    }


# ─── Match Endpoint ────────────────────────────────────────────────────

def _stashdb_scene_to_dict(s) -> dict:
    """Convert a StashDBScene to the common scene dict used throughout the app."""
    return _apply_performer_order({
        "id": s.id,
        "title": s.title,
        "site": s.site,
        "network": s.network,
        "performers": s.performers,
        "performer_genders": s.performer_genders,
        "release_date": s.release_date,
        "tags": s.tags,
        "duration": s.duration,  # seconds — used for duration match scoring (D1)
        "poster_url": s.poster_url,
        "thumbnail_url": s.poster_url,  # StashDB doesn't separate thumb/poster
        "description": s.description,   # synopsis → NFO <plot> (F4)
        "source": "stashdb",            # → NFO <uniqueid type> (F4)
        # F6: scene code / director / studio URL / per-scene performer credits.
        # TPDB scenes simply lack these keys — every consumer .get()s them.
        "code": s.code,
        "director": s.director,
        "url": s.url,
        "performer_credits": s.performer_credits,
        # F7: fanart backdrop (second-widest image) → NFO <fanart>.
        "fanart_url": s.fanart_url,
    })


# Canonical UUID matcher — StashDB scene IDs are UUIDs. Used to extract the id
# from a pasted scene URL (https://stashdb.org/scenes/{UUID}) or a bare UUID, and
# to reject anything else before it ever reaches the GraphQL query (the GraphQL
# ID type is just a string, so validating here keeps malformed/abusive input out).
_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)


def _extract_stashdb_scene_id(raw: str) -> Optional[str]:
    """Pull a StashDB scene UUID out of a pasted URL or a bare id.

    Accepts:
      • https://stashdb.org/scenes/<uuid>  (with/without trailing slash, query,
        fragment, or extra path segments)
      • a bare <uuid>
    Returns the lowercased UUID, or None if no valid UUID is present. Host is not
    enforced (mirrors/self-hosted Stash-box instances exist), but the value must
    be a real UUID — so this can't be used to probe arbitrary URLs/paths.
    """
    if not raw:
        return None
    m = _UUID_RE.search(raw.strip())
    return m.group(0).lower() if m else None


class StashDBLookupRequest(BaseModel):
    """Request body for /api/stashdb/scene — a pasted scene URL or bare UUID."""
    url: str

    @field_validator("url")
    @classmethod
    def _not_blank(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError("A StashDB scene URL or ID is required")
        return v.strip()


@app.post("/api/stashdb/scene")
async def stashdb_scene_lookup(req: StashDBLookupRequest):
    """
    Resolve a StashDB scene URL (https://stashdb.org/scenes/{UUID}) or a bare
    UUID to full scene metadata, for the manual-edit "Fetch from StashDB" action.

    Returns the same scene dict shape used everywhere else so the client can
    populate the manual-edit fields directly. Requires a configured StashDB key
    (env var or Settings UI) — the key never leaves the server.
    """
    if not stashdb:
        raise HTTPException(
            status_code=503,
            detail="StashDB API key not configured. Set it via STASHDB_API_KEY or the Settings UI.",
        )

    scene_id = _extract_stashdb_scene_id(req.url)
    if not scene_id:
        raise HTTPException(
            status_code=400,
            detail="Could not find a scene ID. Paste a link like https://stashdb.org/scenes/<id>.",
        )

    try:
        scene = await stashdb.find_scene_by_id(scene_id)
    except Exception as exc:
        # Typed failure (roadmap-2 F15): classify auth/rate_limit/network so the
        # Manual Edit status line shows the same honest message the match rows
        # do. Raw exception text stays server-side — it can echo GraphQL
        # internals and belongs in the log, not the client.
        kind = _classify_stashdb_error(exc)
        print(f"StashDB scene lookup error ({kind}): {provider_budget.describe(exc)}")
        raise HTTPException(status_code=502, detail={"code": kind})

    if scene is None:
        raise HTTPException(status_code=404, detail="No StashDB scene found for that ID.")

    return {"scene": _stashdb_scene_to_dict(scene)}


# ── ThePornDB scene-by-URL lookup (manual-edit "Fetch") ────────────────────────
# ThePornDB is a REST API (api.theporndb.net, Bearer auth) and its scene URLs use
# a *slug* — https://theporndb.net/scenes/<slug> — not a UUID. We take the last
# path segment and look the scene up; if the API can't resolve the slug directly,
# we fall back to a text search on the de-slugified words so a pasted link still
# works either way. Same UX as the StashDB fetch.
_TPDB_SLUG_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")


def _tpdb_scene_to_dict(s) -> dict:
    """Convert a TPDBScene to the common scene dict used throughout the app."""
    return _apply_performer_order({
        "id": s.id,
        "title": s.title,
        "site": s.site,
        "network": s.network,
        "performers": s.performers,
        "performer_genders": s.performer_genders,
        "release_date": s.release_date,
        "tags": s.tags,
        "duration": s.duration,
        "poster_url": s.poster_url_large,
        "thumbnail_url": s.thumbnail_url_small,
        "description": s.description,   # synopsis → NFO <plot> (F4)
        "source": "tpdb",               # → NFO <uniqueid type> (F4)
        # F7: scene page URL + fanart (background when distinct from poster).
        "url": s.url,
        "fanart_url": s.fanart_url_large,
    })


def _extract_tpdb_scene_slug(raw: str) -> Optional[str]:
    """Pull the scene slug (or id) out of a pasted ThePornDB URL or bare token.

    For a ``…/scenes/<slug>`` URL, takes the segment immediately after ``scenes``;
    otherwise (a bare slug/id) takes the last path segment. The result is validated
    against a strict slug/id charset (letters, digits, ``-``, ``_``) and rejected
    if it is the literal ``scenes`` (i.e. a URL with no id). Because only the part
    up to the next ``/`` is kept and dots/slashes/percent are disallowed, the value
    can never carry a path separator or traversal sequence into the REST path
    ``/scenes/<slug>``. Host is not enforced (the slug carries the identity).
    """
    if not raw:
        return None
    s = raw.strip().split("?", 1)[0].split("#", 1)[0]
    marker = "/scenes/"
    low = s.lower()
    if marker in low:
        seg = s[low.index(marker) + len(marker):].split("/", 1)[0].strip()
    else:
        seg = (s.rstrip("/").rsplit("/", 1)[-1] if "/" in s else s).strip()
    if not seg or seg.lower() == "scenes":
        return None
    return seg if _TPDB_SLUG_RE.fullmatch(seg) else None


@app.post("/api/tpdb/scene")
async def tpdb_scene_lookup(req: StashDBLookupRequest):
    """
    Resolve a ThePornDB scene URL (https://theporndb.net/scenes/{slug}) — or a
    bare slug/id — to full scene metadata, for the manual-edit "Fetch from TPDB"
    action. Returns the shared scene dict shape so the client populates the
    manual-edit fields directly. Requires a configured TPDB key; the key never
    leaves the server.
    """
    if not tpdb:
        raise HTTPException(
            status_code=503,
            detail="ThePornDB API key not configured. Set it via TPDB_API_KEY or the Settings UI.",
        )

    slug = _extract_tpdb_scene_slug(req.url)
    if not slug:
        raise HTTPException(
            status_code=400,
            detail="Could not find a scene from that link. Paste a link like "
                   "https://theporndb.net/scenes/<slug>.",
        )

    # 1) Direct lookup by slug/id. (get_scene already swallows transport errors
    #    and returns None, so a failure here just falls through to the search.)
    scene = await tpdb.get_scene(slug)

    # 2) Fallback: de-slugify ("a-b-c" → "a b c") and text-search, so the link
    #    still resolves even when the API only accepts an internal id.
    if scene is None:
        query = slug.replace("-", " ").replace("_", " ").strip()
        results = await tpdb.search_scene(query=query)
        scene = results[0] if results else None

    if scene is None:
        # Typed failure (roadmap-2 F15): if the provider CALL failed, say so —
        # previously an expired key here surfaced as a plain 404 ("no scene
        # found"), a lie. A genuine miss (both lookups ran clean) stays a 404.
        if tpdb.last_error:
            raise HTTPException(status_code=502, detail={"code": tpdb.last_error})
        raise HTTPException(status_code=404, detail="No ThePornDB scene found for that link.")

    return {"scene": _tpdb_scene_to_dict(scene)}


# The strongest candidate is the suggestion; this many more are offered beside it.
_SHOWN_ALTERNATIVES_MAX = 4
RETRIEVED_BY_FINGERPRINT = "fingerprint"
RETRIEVED_BY_PARSE = "parse"
RETRIEVED_BY_SEARCH = "search"
RETRIEVED_BY_SCENE_ID = "scene_id"
REVIEW_DETAILS = "details"
# An id is a path segment of the request, so only a well-formed one is sent.
_SCENE_ID_FORMATS = {"tpdb": re.compile(r"[A-Za-z0-9-]{1,64}"), "stashdb": _UUID_RE}
_NOT_A_PROVIDER_ID = "manual"


def _recorded_scene_id(file_data: dict, source: str) -> Optional[str]:
    """The id ``source`` gave this file's scene, as its NFO or the catalog recorded it.

    None when neither names one for this provider, when the file's content
    changed since, when the two disagree, or when it is not a well-formed id.
    """
    if file_data.get("content_changed"):
        return None
    nfo = file_data.get("nfo_metadata")
    typed_ids = nfo.get("scene_ids") if isinstance(nfo, dict) else None
    recorded = {str((typed_ids or {}).get(source) or "").strip()}
    if file_data.get("canonical_source") == source:
        recorded.add(str(file_data.get("canonical_scene_id") or "").strip())
    recorded -= {"", _NOT_A_PROVIDER_ID}
    if len(recorded) != 1:
        return None
    scene_id = recorded.pop()
    return scene_id if _SCENE_ID_FORMATS[source].fullmatch(scene_id) else None


def _match_recorded_scene(file_data: dict, scene: dict) -> dict:
    """The result for a scene looked up by the id on record, not searched for.

    Like a single fingerprint hit, it is shown at the floor unless the file's own
    details speak against it; then they are all the score says, and it waits.
    """
    ranking = rank_candidates(file_data, [scene], alias_resolver=_alias_lookup,
                              site_resolver=_site_lookup, identified=True)
    result = _ranked_match(file_data, ranking, RETRIEVED_BY_SCENE_ID)
    score = ranking.best.score
    disagrees = (score.coverage >= _DETAILS_CONFLICT_COVERAGE
                 and score.agreement < _DETAILS_CONFLICT_AGREEMENT)
    reasons = result["review_reasons"] + ([REVIEW_DETAILS] if disagrees else [])
    floor = 0.0 if reasons else _FINGERPRINT_FLOOR
    return {**result, "confidence": max(result["confidence"], floor), "review_reasons": reasons}


def _search_text(file_data: dict) -> str:
    """What to search a provider for: the name's words without release tags.

    A name with no words in it (a number, a date) is no title to search for.
    The file's performer then stands in, with its release date when it has a
    real one; with neither, the name is all there is.
    """
    title = (file_data.get("search_text") or file_data.get("scene_title")
             or file_data.get("normalized_name") or file_data.get("clean_name", ""))
    performer = (file_data.get("performers") or [""])[0]
    has_words = any(character.isalpha() for character in title)
    if has_words or not performer:
        return title
    released = str(file_data.get("release_date") or "") if _release_year(file_data) else ""
    return f"{performer} {released}".strip()


async def _search_then_broaden(file_data: dict, provider, narrow, broad, as_scene) -> Ranking:
    """Rank a search made with one extra clue; if nothing clears the bar, drop the
    clue once and rank both answers together. ``broad`` is None when there was no clue.

    A search that failed (the provider refused, throttled or could not be
    reached) is not followed by another: it would fail the same way, and one
    more request is the last thing a throttled provider needs. ``provider``
    still holds that failure in ``last_error`` afterwards, for the caller to
    report: a lookup that failed is not a scene that does not exist.
    """
    found = await narrow()
    ranking = rank_candidates(file_data, [as_scene(scene) for scene in found],
                              alias_resolver=_alias_lookup, site_resolver=_site_lookup)
    if ranking.accepted or broad is None or provider.last_error:
        return ranking
    found = found + await broad()
    return rank_candidates(file_data, [as_scene(scene) for scene in found],
                           alias_resolver=_alias_lookup, site_resolver=_site_lookup)


def _ranked_match(file_data: dict, ranking: Ranking, retrieved_by: str) -> dict:
    """The match result for a ranking's strongest scene, with what the choice rests on."""
    best = ranking.best
    _add_known_site(best.scene.get("site") or "", best.scene.get("network") or "")
    return {
        "original": file_data,
        "match": best.scene,
        "confidence": round(best.score.agreement * 100, 1),
        "coverage": round(best.score.coverage, 3),
        "match_fields": best.score.fields,
        "alternatives": [candidate.scene for candidate in ranking.candidates[1:1 + _SHOWN_ALTERNATIVES_MAX]],
        "review_reasons": ranking.review_reasons(),
        "ranking": {
            "retrieved_by": retrieved_by,
            "considered": len(ranking.candidates),
            "provider_position": best.position,
            "lead": None if ranking.lead is None else round(ranking.lead, 3),
            # The other reading of the file's name that this scene bore out, if one did.
            "read_as": (file_data.get("readings") or [])[best.reading - 1] if best.reading else None,
        },
    }


def _unmatched_with_suggestions(file_data: dict, ranking: Ranking, lookup_error: Optional[str] = None) -> dict:
    """Nothing cleared the bar: no match, but the closest scenes stay on offer.

    ``lookup_error``: the last search failed (F15). The row then says the lookup
    errored and offers a retry instead of passing for "scene not in database".
    """
    shown = ranking.candidates[:1 + _SHOWN_ALTERNATIVES_MAX]
    unmatched = {"original": file_data, "match": None, "confidence": 0,
                 "alternatives": [candidate.scene for candidate in shown]}
    return {**unmatched, "lookup_error": lookup_error} if lookup_error else unmatched


# A sprite pHash on the wire is a 64-bit number in lowercase hex without padding
# (the stash-box format), so one whose leading digits are zero is shorter than 16.
_PHASH_FORMAT = re.compile(r"[0-9a-f]{1,16}")


def _cheap_phash(file_data: dict, file_path: Path) -> Optional[str]:
    """F3: resolve a pHash without running ffmpeg — request payload, then
    catalog row. A hash is reused only when it was made by the current algorithm
    from this exact version of the file (F12), and only in wire format (lowercase
    hex, up to 16 digits) — the payload crosses the API boundary, so it must never
    reach StashDB unvalidated."""
    try:
        generation = file_generation(file_path.stat())
    except OSError:
        return None
    algorithm = phash_algorithm()
    claimed = file_data.get("phash")
    if (isinstance(claimed, str)
            and _PHASH_FORMAT.fullmatch(claimed)
            and file_data.get("phash_algorithm") == algorithm
            and all(_same_as_sent(file_data.get(field), value) for field, value in generation.items())):
        return claimed
    phash = catalog.get_phash(str(file_path), generation, algorithm)
    if phash is not None and not _PHASH_FORMAT.fullmatch(phash):
        return None
    return phash


# A pHash decode starts dozens of FFmpeg processes, so however many match runs
# are open, only this many videos are decoded at once in the whole app.
_LIVE_DECODE_LIMIT = 5
_OSHASH_FORMAT = re.compile(r"[0-9a-f]{16}")
# One limit per event loop: asyncio primitives belong to the loop that first waits on them.
_decode_limits: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()
# Decodes under way, by file version and algorithm, so two requests share one.
_phash_decodes: dict[tuple, asyncio.Task] = {}


def _decode_limit() -> asyncio.Semaphore:
    return _decode_limits.setdefault(asyncio.get_running_loop(), asyncio.Semaphore(_LIVE_DECODE_LIMIT))


async def _decode_and_keep(file_path: Path, generation: dict, algorithm: str,
                           oshash: Optional[str]) -> Optional[str]:
    """Decode one version of a file and keep its pHash in the catalog.

    The hash is kept whatever a provider later says about it, and only if the
    file is still the version that was decoded; otherwise nothing is returned,
    because a hash of unknown content must not be sent or stored.
    """
    duration = await asyncio.to_thread(_measured_duration, file_path, generation)
    async with _decode_limit():
        try:
            # Budget depends on the algorithm (F14): the stash-compatible
            # sprite needs 25 sequential ffmpeg seeks (slow on NAS mounts).
            phash = await asyncio.wait_for(compute_phash_ffmpeg(file_path, duration), timeout=PHASH_MATCH_TIMEOUT)
        except asyncio.TimeoutError:
            return None
    if not phash or not await asyncio.to_thread(_is_version, file_path, generation):
        return None
    await asyncio.to_thread(catalog.save_phash, str(file_path), generation, phash, algorithm, oshash)
    return phash


async def _live_phash(file_path: Path, oshash: Optional[str]) -> Optional[str]:
    """The pHash of the file as it is now, decoded at most once per version however
    many requests ask. A caller that gives up leaves the decode running for the
    others; it ends on its own time limit and its result is kept either way."""
    try:
        generation = await asyncio.to_thread(lambda: file_generation(file_path.stat()))
    except OSError:
        return None
    algorithm = phash_algorithm()
    key = (str(file_path), *generation.values(), algorithm)
    decode = _phash_decodes.get(key)
    if decode is None or decode.done() or decode.get_loop() is not asyncio.get_running_loop():
        decode = asyncio.create_task(_decode_and_keep(file_path, generation, algorithm, oshash))
        _phash_decodes[key] = decode
        decode.add_done_callback(lambda finished: _phash_decodes.pop(key, None)
                                 if _phash_decodes.get(key) is finished else None)
    return await asyncio.shield(decode)


# One StashDB fingerprint request can carry many files (F4).
_FP_BATCH_SIZE = 40
# A fingerprint lookup for one file waits this long for others to join it, so
# hashes computed at nearly the same time cost one request, not one each. A
# decode takes seconds; a quarter of one more is not felt.
_FP_JOIN_SECONDS = 0.25
ALGORITHM_OSHASH = "OSHASH"
ALGORITHM_PHASH = "PHASH"


class _FingerprintLookups:
    """Fingerprint lookups for single files, sent together when they coincide.

    Each caller hands in the hashes of one file and gets that file's scenes back.
    Lookups made within ``_FP_JOIN_SECONDS`` of the first, up to one request's
    worth, go to the provider as one batch. One that is alone is asked exactly
    as before. A file the batch did not answer is asked alone, which reports its
    own failure: not answered is never taken for not found.
    """

    def __init__(self):
        self._waiting: list[tuple[dict, asyncio.Future]] = []
        self._timer: Optional[asyncio.TimerHandle] = None
        self._asking: set[asyncio.Task] = set()

    async def scenes(self, sent: dict) -> list:
        loop = asyncio.get_running_loop()
        answer = loop.create_future()
        self._waiting.append((sent, answer))
        if len(self._waiting) >= _FP_BATCH_SIZE:
            self._send()
        elif self._timer is None:
            self._timer = loop.call_later(_FP_JOIN_SECONDS, self._send)
        return await answer

    def _send(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        asked, self._waiting = self._waiting, []
        if not asked:
            return
        asking = asyncio.create_task(self._answer(asked))
        self._asking.add(asking)
        asking.add_done_callback(self._asking.discard)

    async def _answer(self, asked: list[tuple[dict, asyncio.Future]]) -> None:
        try:
            together = await self._ask_together([sent for sent, _answer in asked]) if len(asked) > 1 else None
            for position, (sent, answer) in enumerate(asked):
                if answer.done():
                    continue   # its caller gave up
                found = together[position] if together is not None else None
                answer.set_result(found if found is not None else await self._ask_alone(sent))
        except Exception as failure:
            for _sent, answer in asked:
                if not answer.done():
                    answer.set_exception(failure)

    @staticmethod
    async def _ask_together(files: list[dict]) -> Optional[list]:
        groups = [[{"algorithm": algorithm, "hash": value} for algorithm, value in sent.items()] for sent in files]
        return await stashdb.find_by_fingerprints_batch(groups)

    @staticmethod
    async def _ask_alone(sent: dict) -> list:
        return await stashdb.find_by_fingerprint(oshash=sent.get(ALGORITHM_OSHASH), phash=sent.get(ALGORITHM_PHASH))


# One per event loop, like the decode limit above.
_fingerprint_lookups_by_loop: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()


def _fingerprint_lookups() -> _FingerprintLookups:
    loop = asyncio.get_running_loop()
    if loop not in _fingerprint_lookups_by_loop:
        _fingerprint_lookups_by_loop[loop] = _FingerprintLookups()
    return _fingerprint_lookups_by_loop[loop]
# The match stream gives up when nothing arrives for this long. A pHash decode is
# the slowest single step, so the wait outlasts its own limit (F14), and a
# decode that starts announces itself, which restarts the wait.
_SSE_TIMEOUT_MARGIN_S = 30
_SSE_RESULT_TIMEOUT_S = PHASH_MATCH_TIMEOUT + _SSE_TIMEOUT_MARGIN_S
_SSE_STAGE = "stage"


def _known_fingerprints(file_data: dict) -> list[dict]:
    """The fingerprints of one file that cost no decode: its OSHash, and a pHash
    the scan or the catalog already holds. Reads the disk and the catalog, so it
    runs off the event loop. Empty when the file is not there: the per-file path
    refuses fingerprints for it too."""
    path = Path(file_data.get("path", ""))
    if not path.is_file():
        return []
    sent = file_data.get("oshash")
    oshash = sent if isinstance(sent, str) and _OSHASH_FORMAT.fullmatch(sent) else compute_oshash(path)
    phash = _cheap_phash(file_data, path)
    return [{"algorithm": name, "hash": value}
            for name, value in (("OSHASH", oshash), ("PHASH", phash)) if value]


async def _fingerprint_answers(asked: list[tuple[int, list[dict]]]) -> dict[int, dict]:
    """One provider round-trip for up to a batch of files: ``{file_index:
    {"scenes", "searched"}}``. A file the provider did not answer — a transport
    error, or a response short of it — is absent: not searched is not a miss."""
    if not asked:
        return {}
    answered = await stashdb.find_by_fingerprints_batch([group for _index, group in asked])
    if answered is None:
        return {}
    return {index: {"scenes": scenes, "searched": {fingerprint["algorithm"] for fingerprint in group},
                    "sent": {fingerprint["algorithm"]: fingerprint["hash"] for fingerprint in group}}
            for (index, group), scenes in zip(asked, answered) if scenes is not None}


async def _stashdb_fingerprint_batches(files: list[dict], indices: list[int]):
    """F4: resolve the fingerprint tier for many files in ⌈n/40⌉ round-trips,
    handing each batch over as soon as it is answered.

    Yields ``(file_indices, answers)`` once per round-trip: the files that batch
    covered and what the provider said about them (see _fingerprint_answers).
    Only cheaply-known fingerprints enter a batch, never a live decode. A file
    that could not be prepared is covered without an answer and keeps the full
    per-file path.
    """
    covered: list[int] = []
    asked: list[tuple[int, list[dict]]] = []
    for index in indices:
        covered.append(index)
        try:
            group = await asyncio.to_thread(_known_fingerprints, files[index])
        except Exception as exc:
            print(f"WARNING: fingerprint prefetch skipped {files[index].get('filename', '?')}: {exc!r}")
            continue
        if group:
            asked.append((index, group))
        if len(asked) == _FP_BATCH_SIZE:
            yield covered, await _fingerprint_answers(asked)
            covered, asked = [], []
    if covered:
        yield covered, await _fingerprint_answers(asked)


async def _prefetch_stashdb_fingerprints(files: list[dict], refresh: bool) -> dict[int, dict]:
    """Every fingerprint batch of a run, gathered: ``{file_index: answer}``. Files
    with a remembered match are skipped; they never reach the network."""
    if not stashdb:
        return {}
    indices = [index for index, file_data in enumerate(files)
               if refresh or _cached_answer(file_data, "stashdb") is None]
    answers: dict[int, dict] = {}
    async for _covered, answered in _stashdb_fingerprint_batches(files, indices):
        answers.update(answered)
    return answers


# A fingerprint hit says the provider has a scene sharing this file's hash. It
# is not a calibrated probability and never proves byte identity (F15).
_FINGERPRINT_FLOOR = 90.0            # shown for a single hit that nothing contradicts
_DETAILS_CONFLICT_COVERAGE = 0.5     # enough comparable fields to judge them...
_DETAILS_CONFLICT_AGREEMENT = 0.5    # ...and they mostly disagree
_DURATION_CONFLICT_SCORE = 0.0       # match_duration: clearly different (≥ 3× tolerance)
CONFLICT_DURATION = "duration"
CONFLICT_DETAILS = "details"


_HEX = 16


def _as_hash(value) -> Optional[int]:
    """A hex fingerprint as a number, or None for anything else."""
    try:
        return int(str(value), _HEX)
    except ValueError:
        return None


def _matched_algorithms(sent: dict, stored: list[dict]) -> tuple[list[str], Optional[int]]:
    """Which of the hashes ``sent`` the scene really holds, and how many bits lie
    between the file's pHash and the nearest one it holds (None when either side
    has none).

    The provider returns a scene for any hash that matched without saying which.
    An OSHash matches only when equal. A pHash matches within a distance the
    provider configures, so an equal one certainly matched; a near one matched
    for certain only when no OSHash did. Empty when the provider listed no
    fingerprints for the scene: then it is simply not known.
    """
    held = {algorithm: {number for number in (_as_hash(item.get("hash")) for item in stored
                                              if item.get("algorithm") == algorithm) if number is not None}
            for algorithm in (ALGORITHM_OSHASH, ALGORITHM_PHASH)}
    oshash, phash = _as_hash(sent.get(ALGORITHM_OSHASH)), _as_hash(sent.get(ALGORITHM_PHASH))
    on_oshash = oshash is not None and oshash in held[ALGORITHM_OSHASH]
    can_compare = phash is not None and bool(held[ALGORITHM_PHASH])
    distance = min(bin(phash ^ other).count("1") for other in held[ALGORITHM_PHASH]) if can_compare else None
    on_phash = distance == 0 or (distance is not None and not on_oshash)
    matched = [name for name, hit in ((ALGORITHM_OSHASH, on_oshash), (ALGORITHM_PHASH, on_phash)) if hit]
    return matched, distance


def _fingerprint_evidence(results: list, sent: dict, file_data: dict,
                          scene: dict, score) -> dict:
    """What a fingerprint hit actually rests on, so nothing has to be assumed.

    ``sent``: the hashes asked about, by algorithm.
    ``queried``: those algorithms. ``matched``: the ones the chosen scene really
    holds, and ``phash_distance`` how near its pHash is (see _matched_algorithms).
    ``candidates``: distinct scenes returned; more than one is ambiguous.
    ``conflicts``: evidence against the chosen scene: its duration clearly differs
    from the file's, or the file's details mostly disagree with it.
    """
    chosen = next((result for result in results if result.id == scene.get("id")), None)
    matched, phash_distance = _matched_algorithms(sent, chosen.fingerprints if chosen else [])
    conflicts = []
    file_seconds = file_data.get("duration_seconds")
    scene_seconds = scene.get("duration")
    if file_seconds and scene_seconds and \
            match_duration(file_seconds, scene_seconds) <= _DURATION_CONFLICT_SCORE:
        conflicts.append(CONFLICT_DURATION)
    if score.coverage >= _DETAILS_CONFLICT_COVERAGE and score.agreement < _DETAILS_CONFLICT_AGREEMENT:
        conflicts.append(CONFLICT_DETAILS)
    return {
        "queried": sorted(sent),
        "matched": matched,
        "phash_distance": phash_distance,
        "candidates": len({result.id for result in results}),
        "conflicts": conflicts,
    }


async def _match_one_stashdb(file_data: dict, sem: asyncio.Semaphore,
                             prefetched: Optional[dict] = None,
                             on_decode=None) -> dict:
    """Match a single file against StashDB using fingerprint then text search.

    ``prefetched`` (F4): the batch's answer for this file, ``{"scenes",
    "searched"}``, or None when no batch answered for it. A hit is used as is.
    A miss only rules out the fingerprints it searched (F14): after an OSHash
    miss the pHash is still reused or computed and looked up, and only a
    searched pHash miss goes straight to text search. ``on_decode`` is told
    when a pHash has to be computed, the slow step a caller may want to show.
    """
    async with sem:
        no_match = {"original": file_data, "match": None, "confidence": 0, "alternatives": []}

        # ── 0. The scene this file is already recorded as ─────────────
        recorded_id = _recorded_scene_id(file_data, "stashdb")
        if recorded_id:
            try:
                recorded = await stashdb.find_scene_by_id(recorded_id)
            except Exception as failure:
                # The provider could not be asked: match the usual way, which reports it.
                print(f"WARNING: StashDB scene lookup failed: {provider_budget.describe(failure)}")
                recorded = None
            if recorded:
                return _match_recorded_scene(file_data, _stashdb_scene_to_dict(recorded))

        # ── 1. Fingerprint search (highest accuracy) ──────────────────
        file_path = Path(file_data.get("path", ""))
        searched = prefetched["searched"] if prefetched is not None else set()
        fp_results = prefetched["scenes"] if prefetched is not None else None
        # The hashes asked about, by algorithm; a batch that did not say which
        # hashes it sent leaves only the algorithms known.
        sent = dict((prefetched or {}).get("sent") or dict.fromkeys(searched))
        if not fp_results and "PHASH" not in searched and await asyncio.to_thread(file_path.is_file):
            # OSHash reads the file head+tail (blocking disk I/O); run it in a
            # worker thread so a slow NAS read doesn't stall the event loop.
            # Not asked again when the batch already searched it.
            oshash = (None if "OSHASH" in searched
                      else await asyncio.to_thread(compute_oshash, file_path))
            # pHash reuse (F3): scan payload → catalog → live compute, which
            # keeps what it made so no later pass decodes this version again.
            phash = await asyncio.to_thread(_cheap_phash, file_data, file_path)
            if phash is None:
                if on_decode:
                    on_decode()
                sent_oshash = file_data.get("oshash")
                known_oshash = oshash or (sent_oshash if isinstance(sent_oshash, str)
                                          and _OSHASH_FORMAT.fullmatch(sent_oshash) else None)
                phash = await _live_phash(file_path, known_oshash)

            if oshash or phash:
                sent = {name: value for name, value in ((ALGORITHM_OSHASH, oshash), (ALGORITHM_PHASH, phash))
                        if value}
                fp_results = await _fingerprint_lookups().scenes(sent)

        if fp_results:
            # Several scenes can share a fingerprint: the file's details order them.
            ranking = rank_candidates(file_data, [_stashdb_scene_to_dict(s) for s in fp_results],
                                      alias_resolver=_alias_lookup, site_resolver=_site_lookup,
                                      identified=True)
            result = _ranked_match(file_data, ranking, RETRIEVED_BY_FINGERPRINT)
            evidence = _fingerprint_evidence(fp_results, sent, file_data,
                                             ranking.best.scene, ranking.best.score)
            # Only a single hit that nothing contradicts is lifted to the floor;
            # otherwise the details' own agreement is all the score says.
            unresolved = evidence["candidates"] > 1 or evidence["conflicts"]
            floor = 0.0 if unresolved else _FINGERPRINT_FLOOR
            return {**result, "confidence": max(result["confidence"], floor),
                    "match_method": "fingerprint", "fingerprint": evidence}

        # ── 2. Resolve search title/site ──────────────────────────────
        # The detector now extracts site/title/date for "Studio - Title (Date)"
        # filenames too (D4 consolidation), so we just read its output and fall
        # back to the junk-stripped normalized name when there's no scene title.
        parsed_site  = file_data.get("site")
        parsed_title = _search_text(file_data)

        # Build an enriched copy of file_data for cascade scoring
        scoring_data = dict(file_data)
        if parsed_title and not scoring_data.get("scene_title"):
            scoring_data["scene_title"] = parsed_title

        # ── 3. Search: the title and one clue, then the title alone ──
        # Every extra word narrows a StashDB search, so a wrong performer or
        # studio hides the scene: one clue goes with the title, the studio if
        # there is one, and it is dropped once when nothing good comes back.
        performer = (file_data.get("performers") or [""])[0]
        if _perf_normalize(performer) in _perf_normalize(parsed_title):
            performer = ""
        clue = {"studio": parsed_site} if parsed_site else {"performer": performer} if performer else {}
        ranking = await _search_then_broaden(
            scoring_data, stashdb,
            lambda: stashdb.search_scene(query=parsed_title, **clue),
            (lambda: stashdb.search_scene(query=parsed_title)) if clue else None,
            _stashdb_scene_to_dict,
        )

        if not ranking.candidates:
            # F15: distinguish "provider call failed" (auth/rate_limit/network)
            # from "scene not in database" — the UI renders these differently.
            if stashdb.last_error:
                no_match["lookup_error"] = stashdb.last_error
            return no_match

        # rank_candidates() includes the title-only fallback (review item D2),
        # so sparse/title-only files are handled here for both providers.
        if not ranking.accepted:
            return _unmatched_with_suggestions(file_data, ranking, stashdb.last_error)
        return _ranked_match(file_data, ranking, RETRIEVED_BY_SEARCH)


# Trial, both off by default: what else TPDB is told with a file's name. The
# year narrows its answer. The OSHash lets it recognise the file itself; it is
# one more thing leaving this machine, so it is sent only when asked for. A path
# is never sent: the name is the file's own, without its folders.
_TPDB_SEND_YEAR: bool = os.getenv("AMM_TPDB_SEND_YEAR", "0") == "1"
_TPDB_SEND_HASH: bool = os.getenv("AMM_TPDB_SEND_HASH", "0") == "1"
_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _release_year(file_data: dict) -> Optional[int]:
    """The year of the file's release date, when it has a whole, real one. A bare
    year found in a title is not reliable enough to narrow a lookup by."""
    written = str(file_data.get("release_date") or "")
    if not _ISO_DATE.fullmatch(written):
        return None
    try:
        return date.fromisoformat(written).year
    except ValueError:
        return None


def _tpdb_hints(file_data: dict) -> dict:
    """What goes to TPDB beside the file's name, as the switches allow."""
    sent_hash = file_data.get("oshash")
    is_oshash = isinstance(sent_hash, str) and bool(_OSHASH_FORMAT.fullmatch(sent_hash))
    hints = {"year": _release_year(file_data) if _TPDB_SEND_YEAR else None,
             "oshash": sent_hash if _TPDB_SEND_HASH and is_oshash else None}
    return {name: value for name, value in hints.items() if value}


async def _tpdb_parse(filename: str, file_data: dict) -> list:
    """TPDB's scenes for a file name. A hint that finds nothing is dropped and the
    name asked about alone, so a year or a hash TPDB does not hold never costs
    the match. A provider that could not be reached is not asked a second time."""
    hints = _tpdb_hints(file_data)
    parsed = await tpdb.parse_filename(filename, **hints)
    was_answered = tpdb.last_error in (None, provider_budget.ERROR_REJECTED)
    if parsed or not hints or not was_answered:
        return parsed
    return await tpdb.parse_filename(filename)


async def _match_one_tpdb(file_data: dict, sem: asyncio.Semaphore, auto_match: bool) -> dict:
    """Match a single file against TPDB (auto filename-parse, then text search).

    Extracted so the plain and SSE endpoints share ONE implementation (was
    duplicated) and both can be wrapped by the match cache uniformly.
    """
    async with sem:
        filename = file_data.get("filename", "")

        # The scene this file is already recorded as. A failed lookup returns
        # nothing and the file is matched the usual way, which reports the failure.
        recorded_id = _recorded_scene_id(file_data, "tpdb")
        recorded = await tpdb.get_scene(recorded_id) if recorded_id else None
        if recorded and recorded.title:
            return _match_recorded_scene(file_data, _tpdb_scene_to_dict(recorded))

        # Try automatic matching via filename parsing. TPDB's parser is the
        # evidence here, so its strongest candidate is suggested whatever it scores.
        parsed = await _tpdb_parse(filename, file_data) if auto_match else []
        if parsed:
            ranking = rank_candidates(file_data, [_tpdb_scene_to_dict(s) for s in parsed],
                                      alias_resolver=_alias_lookup, site_resolver=_site_lookup)
            return _ranked_match(file_data, ranking, RETRIEVED_BY_PARSE)

        # Fallback to search, within the studio the name gives; a studio read
        # wrongly hides the scene, so it is dropped once when nothing good comes back.
        search_query = _search_text(file_data)
        site_filter  = file_data.get("site")
        ranking = await _search_then_broaden(
            file_data, tpdb,
            lambda: tpdb.search_scene(query=search_query, site=site_filter),
            (lambda: tpdb.search_scene(query=search_query)) if site_filter else None,
            _tpdb_scene_to_dict,
        )

        if ranking.candidates:
            if not ranking.accepted:
                return _unmatched_with_suggestions(file_data, ranking, tpdb.last_error)
            return _ranked_match(file_data, ranking, RETRIEVED_BY_SEARCH)

        # F15: no results at all — if the provider call itself failed, say so
        # instead of letting it masquerade as "scene not in database".
        no_match = {"original": file_data, "match": None, "confidence": 0, "alternatives": []}
        if tpdb.last_error:
            no_match["lookup_error"] = tpdb.last_error
        return no_match


def _cached_answer(file_data: dict, source: str) -> Optional[dict]:
    """The remembered match for this file, ready to return, or None."""
    oshash = file_data.get("oshash")
    cached = _match_cache_lookup(oshash, file_data, source) if oshash else None
    return None if cached is None else _apply_field_choices(cached, source)


def _second_source_for(first: str) -> Optional[str]:
    """The provider to ask after ``first`` found nothing: the other one, when the
    user turned that on and has it configured; otherwise None. Read once per
    match run, not per file."""
    if _load_settings().get(SECOND_SOURCE) is not True:
        return None
    other = next(name for name in _PROVIDERS if name != first)
    return other if {"tpdb": tpdb, "stashdb": stashdb}[other] else None


def _scenes_of_both(*lists: list) -> list:
    """The scenes two sources offer, each once, no more than a card shows."""
    seen: set = set()
    both = []
    for scene in (scene for scenes in lists for scene in scenes or []):
        identity = (scene.get("source"), scene.get("id"))
        if identity not in seen:
            seen.add(identity)
            both.append(scene)
    return both[:1 + _SHOWN_ALTERNATIVES_MAX]


async def _ask_second_source(first: dict, file_data: dict, other: Optional[str], sem: asyncio.Semaphore,
                             refresh: bool, updates: dict, on_decode=None) -> dict:
    """Ask the second source about a file the chosen one could not resolve.

    Only a genuine miss is passed on: a match stands, and a lookup that failed
    is to be retried, not papered over. What the second source finds becomes the
    row's match, marked as its own, with the first source's closest scenes still
    beside it so both can be compared. Field locks apply to it as to any match.
    """
    if other is None or first.get("match") or first.get("lookup_error"):
        return first

    async def ask() -> dict:
        found = (await _match_one_stashdb(file_data, sem, None, on_decode) if other == "stashdb"
                 else await _match_one_tpdb(file_data, sem, True))
        matched = bool(found.get("match"))
        _count_second_source(SECOND_SOURCE_ASKED, *([SECOND_SOURCE_MATCHED] if matched else []))
        return {**found, SECOND_SOURCE: {"asked": other, "found": True}} if matched else found

    second = await _cached_match(file_data, ask, refresh, other, updates)
    if second.get("match"):
        return {**second, "alternatives": _scenes_of_both(second.get("alternatives"), first.get("alternatives"))}
    asked = {"asked": other, "found": False, "error": second.get("lookup_error")}
    return {**first, SECOND_SOURCE: asked,
            "alternatives": _scenes_of_both(first.get("alternatives"), second.get("alternatives"))}


async def _cached_match(file_data: dict, do_match, refresh: bool, source: str,
                        updates: dict) -> dict:
    """Wrap a per-file match with the persistent cache (D3).

    On a cache hit (unless ``refresh``) the stored scene is returned without any
    pHash/API work. On a miss ``do_match()`` runs and a successful result is
    queued in ``updates`` for a single batched write by the caller.
    """
    oshash = file_data.get("oshash")
    cached = None if refresh else _cached_answer(file_data, source)
    if cached is not None:
        return cached
    result = await do_match()
    if oshash and isinstance(result, dict) and result.get("match"):
        updates[oshash] = _make_cache_entry(
            result["match"], source, result.get("confidence", 0),
            result.get("match_method"),
            coverage=result.get("coverage"),
            match_fields=result.get("match_fields"),
            alternatives=result.get("alternatives"),
            fingerprint=result.get("fingerprint"),
            review_reasons=result.get("review_reasons"),
            ranking=result.get("ranking"),
            evidence=_match_evidence(file_data),
            second_source=bool(result.get(SECOND_SOURCE)),
        )
        _compare_with_decision(result, source, _match_cache_store.get_key(oshash))
    return _apply_field_choices(result, source) if isinstance(result, dict) else result


def _record_field_choices(oshash: str, req: "ManualMetadataRequest", metadata: dict) -> None:
    choices = {field: choice.model_dump() for field, choice in (req.field_choices or {}).items()}
    accepted = {field: metadata.get(field) for field in metadata_merge.MERGEABLE_FIELDS}

    def _save(store: dict) -> bool:
        record = metadata_merge.record_choices(store.get(oshash), choices, req.sources, accepted, _time.time())
        if record is None:
            return False
        store[oshash] = record
        return True

    _field_store.mutate(_save)


def _apply_field_choices(result: dict, source: str) -> dict:
    """The match with the file's per-field choices and locks applied (R05), so the
    card, the name, the NFO and the tags all start from the same values. The
    cache keeps the provider's own scene; only this result is merged."""
    oshash = (result.get("original") or {}).get("oshash")
    record = _field_store.get_key(oshash) if oshash and result.get("match") else None
    if not record:
        return result
    match_source = result.get("match_source") or source
    merged, updated, sources = metadata_merge.apply(result["match"], match_source, record, _time.time())
    if updated != record:
        _field_store.mutate(lambda store: store.__setitem__(oshash, updated) or True, defer=True)
    return {**result, "match": merged, "field_sources": sources}


def _compare_with_decision(result: dict, source: str, existing: Optional[dict]) -> None:
    """Say how a fresh match relates to what the user decided before (F13).

    The same scene keeps its confirmation. A different one is a proposal, and
    the row names the scene that was confirmed, so the user can choose.
    """
    if not existing or not existing.get("user_confirmed") or not existing.get("scene"):
        return
    same_scene = (_scene_identity(result["match"], source)
                  == _scene_identity(existing["scene"], existing.get("source")))
    if same_scene and _confirmed_decision(existing) is not None:
        result["user_confirmed"] = True
        return
    if same_scene:
        result["confirmation_unverified"] = True
        return
    result["user_confirmed"] = False
    result["previous_decision"] = {
        "title": existing["scene"].get("title"),
        "id": existing["scene"].get("id"),
        "source": existing.get("source"),
    }


@app.post("/api/match")
async def match_scenes(req: MatchRequest):
    """
    Match detected files against TPDB or StashDB.
    All files are matched concurrently (up to 5 at a time) to avoid rate limits.
    """
    use_stashdb = req.datasource == "stashdb"
    cache_updates: dict = {}   # batched cache writes (one flush after gather)

    if use_stashdb:
        if not stashdb:
            raise HTTPException(
                status_code=503,
                detail="StashDB API key not configured. Set STASHDB_API_KEY environment variable."
            )
        sem = asyncio.Semaphore(5)
        # F4: one batched fingerprint query for the whole run; per-file tasks
        # receive their slice (or None on batch failure → per-file fallback).
        prefetched = await _prefetch_stashdb_fingerprints(req.files, req.refresh)
        other = _second_source_for("stashdb")

        async def _one_stashdb(index: int, file_data: dict) -> dict:
            first = await _cached_match(file_data, lambda: _match_one_stashdb(file_data, sem, prefetched.get(index)),
                                        req.refresh, "stashdb", cache_updates)
            return await _ask_second_source(first, file_data, other, sem, req.refresh, cache_updates)

        matched_files = await asyncio.gather(*[_one_stashdb(i, f) for i, f in enumerate(req.files)])
        await asyncio.to_thread(_match_cache_flush, cache_updates)
        return {"matches": list(matched_files)}

    # ── TPDB path ─────────────────────────────────────────────────────
    if not tpdb:
        raise HTTPException(
            status_code=503,
            detail="TPDB API key not configured. Set TPDB_API_KEY environment variable."
        )

    # Semaphore: max 5 concurrent TPDB requests
    sem = asyncio.Semaphore(5)

    # Run all matches concurrently (cache-wrapped), preserving original order
    other = _second_source_for("tpdb")

    async def _one_tpdb(file_data: dict) -> dict:
        first = await _cached_match(file_data, lambda: _match_one_tpdb(file_data, sem, req.auto_match),
                                    req.refresh, "tpdb", cache_updates)
        return await _ask_second_source(first, file_data, other, sem, req.refresh, cache_updates)

    matched_files = await asyncio.gather(*[_one_tpdb(f) for f in req.files])
    await asyncio.to_thread(_match_cache_flush, cache_updates)
    return {"matches": list(matched_files)}


# ─── Match — SSE streaming endpoint ─────────────────────────────────
#
# Two-step handshake avoids URL query-string size limits (nginx default 8 KB):
#   1. POST /api/match-session  →  { session_id: "<uuid>" }
#   2. GET  /api/match-stream?session_id=<uuid>  →  SSE stream
#
# Sessions are in-memory (no disk I/O), consumed on first stream open,
# and auto-expire after 60 s to prevent orphan accumulation.

_SSE_MAX_FILES     = 500   # hard cap per session
_SSE_SESSION_TTL   = 60    # seconds before an unused session expires
_match_sessions: dict[str, dict] = {}  # { session_id: { "expires": float, "body": MatchRequest } }


@app.post("/api/match-session")
async def create_match_session(req: MatchRequest):
    """
    Stage 1: store the file list server-side and return a short-lived session
    token that the EventSource GET can reference without URL-size limits.
    """
    session_id = uuid.uuid4().hex
    _match_sessions[session_id] = {
        "expires": _time.monotonic() + _SSE_SESSION_TTL,
        "body": req,
    }
    # Evict expired sessions opportunistically (O(n) but sessions are rare)
    expired = [k for k, v in _match_sessions.items() if _time.monotonic() > v["expires"]]
    for k in expired:
        _match_sessions.pop(k, None)
    # Honest oversubmission (F11): the stream truncates at _SSE_MAX_FILES as a
    # DoS guard — echo both counts so a client that sent more can SEE it (the
    # app's own client chunks at the same size and never trips this).
    return {
        "session_id": session_id,
        "accepted": min(len(req.files), _SSE_MAX_FILES),
        "submitted": len(req.files),
    }


@app.get("/api/match-stream")
async def match_stream(request: Request, session_id: str = Query(...)):
    """
    Server-Sent Events endpoint that streams one JSON result event per file
    as it is matched against TPDB or StashDB.  Emits three event types:

      event: progress
      data: {"done": N, "total": M, "filename": "..."}

      event: result
      data: {"index": N, "match": {...}}   (same shape as /api/match items)

      event: done
      data: {"matched": N, "total": M}

    The file list is registered via POST /api/match-session; only the opaque
    session_id token is passed in the query string to avoid URL-size limits.
    """
    # Consume the session (single-use; deleted immediately to free memory)
    session = _match_sessions.pop(session_id, None)
    if session is None or _time.monotonic() > session["expires"]:
        async def _serr():
            yield "event: error\ndata: {\"detail\": \"Session not found or expired\"}\n\n"
        return StreamingResponse(_serr(), media_type="text/event-stream")

    req: MatchRequest = session["body"]
    use_stashdb = req.datasource == "stashdb"

    if use_stashdb and not stashdb:
        async def _err():
            yield "event: error\ndata: {\"detail\": \"StashDB API key not configured. Set STASHDB_API_KEY.\"}\n\n"
        return StreamingResponse(_err(), media_type="text/event-stream")

    if not use_stashdb and not tpdb:
        async def _err():  # type: ignore[no-redef]
            yield "event: error\ndata: {\"detail\": \"TPDB API key not configured\"}\n\n"
        return StreamingResponse(_err(), media_type="text/event-stream")

    files      = req.files[:_SSE_MAX_FILES]
    auto_match = req.auto_match
    total      = len(files)
    sem: asyncio.Semaphore = asyncio.Semaphore(5)
    q: asyncio.Queue = asyncio.Queue()
    cache_updates: dict = {}   # batched cache writes, flushed when the stream ends

    source = "stashdb" if use_stashdb else "tpdb"
    second_source = _second_source_for(source)
    tasks: list[asyncio.Task] = []

    async def _match_one_sse(idx: int, file_data: dict,
                             prefetched: Optional[dict] = None) -> None:
        result = {"original": file_data, "match": None, "confidence": 0, "alternatives": []}
        # The pHash decode is the slow step: say so, and keep the stream alive.
        announce_decode = lambda: q.put_nowait((_SSE_STAGE, idx, file_data.get("filename", "")))
        do_match = ((lambda: _match_one_stashdb(file_data, sem, prefetched, announce_decode)) if use_stashdb
                    else (lambda: _match_one_tpdb(file_data, sem, auto_match)))
        try:
            # The cache was already asked once for the whole run (_start_matching).
            result = await _cached_match(file_data, do_match, True, source, cache_updates)
            result = await _ask_second_source(result, file_data, second_source, sem, req.refresh,
                                              cache_updates, announce_decode)
        except Exception as exc:
            # F15: never silently downgrade a crash to "No match found" — tag
            # the row so the UI says the lookup errored, and log server-side.
            result["lookup_error"] = "internal"
            print(f"WARNING: match failed for {file_data.get('filename', '?')}: {exc!r}")

        await q.put((idx, result))

    def _start(idx: int, prefetched: Optional[dict] = None) -> None:
        tasks.append(asyncio.create_task(_match_one_sse(idx, files[idx], prefetched)))

    def _remembered() -> dict[int, dict]:
        if req.refresh:
            return {}
        answers = ((idx, _cached_answer(file_data, source)) for idx, file_data in enumerate(files))
        return {idx: answer for idx, answer in answers if answer is not None}

    async def _start_matching() -> None:
        """Get every file's work under way without holding any of it back.

        Remembered matches go out at once. For StashDB the rest start batch by
        batch, as each fingerprint round-trip (F4) is answered, so the first
        results do not wait for the last batch. A batch that fails never kills
        the stream: whatever it did not start takes the per-file path.
        """
        try:
            remembered = await asyncio.to_thread(_remembered)
        except Exception as exc:
            print(f"WARNING: match cache could not be read: {exc!r}")
            remembered = {}
        for idx, answer in remembered.items():
            q.put_nowait((idx, answer))
        waiting = [idx for idx in range(total) if idx not in remembered]
        started: set[int] = set()
        if use_stashdb:
            try:
                async for covered, answers in _stashdb_fingerprint_batches(files, waiting):
                    for idx in covered:
                        _start(idx, answers.get(idx))
                    started.update(covered)
            except Exception as exc:
                print(f"WARNING: fingerprint prefetch failed: {exc!r}")
        for idx in waiting:
            if idx not in started:
                _start(idx)

    async def _event_stream():
        starting = asyncio.create_task(_start_matching())
        tasks.append(starting)

        # Ordered slots so we can reconstruct the final list client-side
        ordered: list[dict | None] = [None] * total
        done_count = 0
        saved = False

        try:
            while done_count < total:
                # Check if the client disconnected
                if await request.is_disconnected():
                    for t in tasks:
                        t.cancel()
                    return

                try:
                    item = await asyncio.wait_for(q.get(), timeout=_SSE_RESULT_TIMEOUT_S)
                except asyncio.TimeoutError:
                    # Safety valve: client will reconnect via EventSource
                    yield "event: error\ndata: {\"detail\": \"timeout\"}\n\n"
                    for t in tasks:
                        t.cancel()
                    return
                if item[0] == _SSE_STAGE:
                    _, stage_index, stage_file = item
                    stage = json.dumps({"index": stage_index, "filename": stage_file,
                                        "stage": "fingerprint"})
                    yield f"event: stage\ndata: {stage}\n\n"
                    continue
                idx, result = item

                ordered[idx] = result
                done_count += 1
                filename = result["original"].get("filename", "")

                # progress event
                prog = json.dumps({"done": done_count, "total": total, "filename": filename})
                yield f"event: progress\ndata: {prog}\n\n"

                # result event
                res_payload = json.dumps({"index": idx, "match": result})
                yield f"event: result\ndata: {res_payload}\n\n"

            matched_count = sum(1 for r in ordered if r and r.get("match"))
            # One write for the whole run. It serializes the whole match cache
            # (about 100 ms at 10,000 entries), so it runs off the event loop,
            # and before "done" so the next run finds what this one matched.
            await asyncio.to_thread(_match_cache_flush, cache_updates)
            saved = True
            done_payload = json.dumps({"matched": matched_count, "total": total})
            yield f"event: done\ndata: {done_payload}\n\n"
        finally:
            # A reader that stops early (a closed tab, a cancelled request) must
            # not leave batches being asked for or files being matched.
            for unfinished in tasks:
                unfinished.cancel()
            # A run cut short still keeps what it matched. Nothing may be awaited
            # while a stream is being torn down, so this one write stays here.
            if not saved:
                _match_cache_flush(cache_updates)

    return StreamingResponse(
        _event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",  # disable nginx buffering
        },
    )


# ─── Preview-Paths Endpoint ──────────────────────────────────────────

# Matches {placeholder} tokens in a naming template (same pattern the formatter
# uses), so unknown variables can be flagged against TEMPLATE_VARS.
_TEMPLATE_TOKEN_RE = re.compile(r'\{(\w+)\}')


class PreviewPathsRequest(BaseModel):
    """Request body for /api/preview-paths."""
    operations: list[dict]


class PreviewNamesRequest(BaseModel):
    """Request body for /api/preview-names (match-card output chips)."""
    operations: list[dict]          # {old_path, scene_data, file_data} each
    template: str
    flat: bool = False
    performer_limit: Optional[int] = None

    @field_validator("template", mode="before")
    @classmethod
    def _cap_template(cls, v) -> str:
        return str(v or "")[:500]


@app.post("/api/preview-names")
async def preview_names(req: PreviewNamesRequest):
    """Batch name preview for the match cards' Output chips.

    Pure string work — extract_template_vars + build_new_path, NO filesystem
    I/O — so the whole visible match list previews in one request (capped at
    500 rows; /api/preview-paths keeps its 5-row diagnostic role). Rows whose
    path fails the allowlist, or that blow up in the formatter, yield null
    instead of failing the batch. Read-only; nothing is written or probed.
    """
    names: list[Optional[str]] = []
    same: list[Optional[bool]] = []
    for operation in req.operations[:500]:
        try:
            old_path = Path(str(operation.get("old_path", "")))
            if not old_path.is_absolute() or not _is_allowed_path(old_path):
                names.append(None)
                same.append(None)
                continue
            bindings = extract_template_vars(
                operation.get("scene_data", {}) or {},
                operation.get("file_data", {}) or {},
                req.performer_limit)
            new_path = build_new_path(old_path, req.template, bindings)
            if req.flat:
                new_path = old_path.parent / new_path.name
            try:
                names.append(str(new_path.relative_to(old_path.parent)))
            except ValueError:
                names.append(new_path.name)
            # Per-file same-as-source flag — the card-level answer to the
            # toolbar's generic "Output matches the original path" warning:
            # renaming this file would be a no-op, so the card shows the amber
            # "will be skipped" pill and the user can simply untick it.
            same.append(new_path == old_path)
        except Exception:
            names.append(None)
            same.append(None)
    return {"names": names, "same": same}


@app.post("/api/preview-paths")
async def preview_paths(req: PreviewPathsRequest):
    """
    Lightweight template validation — no filesystem I/O.

    Runs build_new_path() for the first 5 operations and returns the resulting
    paths together with diagnostic flags so the client can detect degenerate
    templates (destination equals source, or effectively empty filename) before
    committing to a full rename pass.
    """
    results = []
    for operation in req.operations[:5]:  # cap at 5 — this is a quick sanity check
        raw_old = operation.get("old_path", "")
        old_path   = Path(raw_old)

        # Security: validate against allowed roots even for a preview,
        # so the endpoint cannot be used to probe arbitrary path strings.
        if not _is_allowed_path(old_path):
            raise HTTPException(status_code=403, detail="Path not in an allowed media directory")

        scene_data = operation.get("scene_data", {})
        file_data  = operation.get("file_data", {})
        tmpl       = operation.get("template", TEMPLATES["simple"])
        flat       = operation.get("flat", False)

        bindings = extract_template_vars(
            scene_data, file_data, operation.get("performer_limit"))
        unknown_vars = sorted(set(_TEMPLATE_TOKEN_RE.findall(tmpl)) - TEMPLATE_VARS)
        try:
            new_path = build_new_path(old_path, tmpl, bindings)
        except UnusableName:
            results.append({"old_path": str(old_path), "new_path": None, "same_as_source": False,
                            "degenerate": True, "unknown_vars": unknown_vars})
            continue
        if flat:
            new_path = old_path.parent / new_path.name

        # Detect {placeholders} the formatter can't resolve — they silently
        # render to empty (formatter.apply_template), so the UI warns about them
        # before a rename rather than after.  Validated against TEMPLATE_VARS,
        # the formatter's own canonical list, so this can never drift.
        results.append({
            "old_path":       str(old_path),
            "new_path":       str(new_path),
            # True when the template produced no effective change
            "same_as_source": new_path.resolve() == old_path.resolve(),
            # The template left no usable file name (build_new_path refuses those)
            "degenerate":     False,
            # Placeholder names not recognised by the formatter (render to empty)
            "unknown_vars":   unknown_vars,
        })

    return {"previews": results}


# ─── Rename Endpoint ───────────────────────────────────────────────────

def _forbidden_rename_result(old_path: Path, new_path: Path,
                             action: RenameAction) -> RenameResult:
    result = RenameResult(success=False, old_path=old_path, new_path=new_path,
                          action=action, error=FORBIDDEN_MESSAGE)
    result.truncated = False
    result.collision_resolved = False
    return result


@app.post("/api/rename")
async def rename_files(req: RenameRequest, background_tasks: BackgroundTasks):
    """
    Execute rename operations.

    Phase 1 (filesystem moves/copies/hardlinks) runs synchronously and the
    results are returned immediately.  Phase 2 (metadata embedding + NFO
    writing) is dispatched as a FastAPI BackgroundTask so that slow FFmpeg
    operations on large files never block the HTTP response.  The client can
    track Phase 2 progress by polling ``/api/embed-status/{job_id}``.

    A real run goes through _run_once: the same ``operation_id`` returns the
    original outcome instead of running again, and each file's intent is saved
    before it changes.
    """
    action = RenameAction(req.action)
    # Deterministic natural order server-side too (the UI already sorts before
    # sending — this covers scripted API callers and keeps collision numbering
    # reproducible for identical batches). Same _natural_key as browse/scan.
    ordered_ops = sorted(req.operations,
                         key=lambda op: _natural_key(str(op.get("old_path", ""))))
    if action == RenameAction.TEST:
        return await _perform_rename(req, background_tasks, action, ordered_ops, None, None)

    async def work(operation_id: str, item_ids: list[int]) -> dict:
        return await _perform_rename(req, background_tasks, action, ordered_ops,
                                     operation_id, item_ids)

    items = [{"source": str(op.get("old_path", "")), "action": action.value} for op in ordered_ops]
    return await _run_once(req.operation_id, OPERATION_KIND_RENAME, req, items, work,
                           _interrupted_rename_response)


def _companion_outcomes(result: RenameResult) -> list[dict]:
    """Every companion's result, because the video's success says nothing about them."""
    return [{"old_path": str(companion.old_path),
             "new_path": str(companion.new_path) if companion.new_path else None,
             "success": companion.success,
             "error": companion.error}
            for companion in result.companions]


def _interrupted_rename_row(item: dict) -> dict:
    outcome = item["outcome"]
    completed = outcome in (OUTCOME_COMPLETED, OUTCOME_METADATA_PENDING)
    errors = {OUTCOME_PENDING: PENDING_ITEM_MESSAGE, OUTCOME_UNCERTAIN: UNCERTAIN_ITEM_MESSAGE}
    return {
        "success": completed,
        "old_path": item["source"],
        "new_path": item["target"],
        "action": item["action"],
        "error": errors.get(outcome, item["detail"] if not completed else None),
        "skipped": None,
        "collision_resolved": False,
        "truncated": False,
        "embed_warning": METADATA_PENDING_MESSAGE if outcome == OUTCOME_METADATA_PENDING else None,
        "companions_moved": 0,
        "companions": [],
    }


def _interrupted_rename_response(items: list[dict]) -> dict:
    return {"results": [_interrupted_rename_row(item) for item in items if item["primary_item"]],
            "interrupted": True}


async def _perform_rename(req: RenameRequest, background_tasks: BackgroundTasks,
                          action: RenameAction, ordered_ops: list[dict],
                          operation_id: Optional[str], item_ids: Optional[list[int]]) -> dict:
    tracked = operation_id is not None
    store = _operation_store

    # ── Phase 1: filesystem operations (sequential to avoid path conflicts) ──
    phase1 = []          # list of (result, new_path, meta, cat) tuples
    history_batch = []   # (old, new, action, success) — written in ONE save below
    confirm_updates = {} # oshash -> confirmed cache entry, flushed once below (D3)
    alias_learn_jobs = []  # (file_performers, api_performers) per confirm (F12)
    fp_submissions = 0     # per-request cap on opt-in StashDB contributions (F5)
    reserved: set[str] = set()  # targets claimed by THIS batch (collision policy, F1)
    skipped_items: list[int] = []
    moved_companions: list[int] = []
    embed_items: dict[str, tuple[str, int]] = {}  # new path -> (claim owner, item id)
    for position, operation in enumerate(ordered_ops):
        item_id = item_ids[position] if tracked else None
        skipped_items.append(item_id)
        old_path   = Path(str(operation.get("old_path", "")))
        if not _is_allowed_path(old_path):
            phase1.append((_forbidden_rename_result(old_path, old_path, action),
                           old_path, {}, None))
            continue
        if await asyncio.to_thread(_changed_since_scan, operation.get("file_data") or {}, old_path):
            result = RenameResult(success=False, old_path=old_path, new_path=None, action=action,
                                  error=_CHANGED_SINCE_SCAN_MESSAGE)
            result.truncated = False
            result.collision_resolved = False
            phase1.append((result, old_path, {}, None))
            continue
        # A mode that only writes into the file can't do anything for a file it
        # can't write, so the file isn't moved for it either. The preview says so.
        # Links are left out: they never get container tags, and their rows say why.
        if req.embed_mode in CONTAINER_ONLY_MODES and action.value not in _LINKING_ACTIONS:
            unsupported = await asyncio.to_thread(_container_write_problem, old_path)
            if unsupported:
                result = RenameResult(success=False, old_path=old_path, new_path=None, action=action,
                                      error=_CONTAINER_REFUSED_MESSAGE.format(reason=unsupported))
                result.truncated = False
                result.collision_resolved = False
                phase1.append((result, old_path, {}, None))
                continue
        scene_data = operation.get("scene_data", {})
        file_data  = operation.get("file_data", {})
        tmpl       = operation.get("template", TEMPLATES["simple"])
        flat       = operation.get("flat", False)

        bindings = extract_template_vars(
            scene_data, file_data, operation.get("performer_limit"))
        # F10: byte-budget truncation is reported so the preflight modal can
        # say "N names shortened" instead of the user discovering it post-hoc.
        path_report: dict = {}
        try:
            new_path = build_new_path(old_path, tmpl, bindings, report=path_report)
        except UnusableName as unusable:
            result = RenameResult(success=False, old_path=old_path, new_path=None, action=action,
                                  error=str(unusable))
            result.truncated = False
            result.collision_resolved = False
            phase1.append((result, old_path, {}, None))
            continue
        if flat:
            new_path = old_path.parent / new_path.name
        if not _is_allowed_path(new_path):
            phase1.append((_forbidden_rename_result(old_path, new_path, action),
                           new_path, {}, None))
            continue

        # Collision policy (F1): resolve against the disk AND the targets this
        # batch already claimed, BEFORE touching the filesystem. Applies in
        # test mode too, so the preview shows the exact suffixed names.
        resolved_target, skip_code, collision_resolved = resolve_collision(
            old_path, new_path, req.on_conflict, reserved | _path_claims.held())
        if resolved_target is None:
            if skip_code == COLLISION_SKIPPED:
                result = RenameResult(
                    success=False, old_path=old_path, new_path=new_path,
                    action=action, error=None, skipped=COLLISION_SKIPPED)
            elif skip_code == COLLISION_REFUSED:
                result = RenameResult(
                    success=False, old_path=old_path, new_path=new_path,
                    action=action, error=TARGET_EXISTS_MESSAGE.format(path=new_path))
            else:  # no_free_suffix — a real error, every (2)..(99) slot taken
                result = RenameResult(
                    success=False, old_path=old_path, new_path=new_path,
                    action=action,
                    error=f"No free auto-number slot for: {new_path}")
            result.truncated = bool(path_report.get("truncated"))   # F10
            result.collision_resolved = False
            phase1.append((result, new_path, {}, None))
            continue
        new_path = resolved_target
        reserved.add(str(new_path))

        # The claim, then the intent, and only then the first change to the disk.
        group_id = uuid.uuid4().hex[:12]
        planned_companions = plan_companions(old_path, new_path)
        source_identity = file_identity(old_path)
        claim_owner = f"{operation_id}:{item_id}"
        companion_items: dict[str, int] = {}
        refusal = None
        if tracked and not _path_claims.claim(
                claim_owner, [old_path, new_path, *chain.from_iterable(planned_companions)]):
            refusal = PATH_BUSY_MESSAGE
        elif tracked:
            try:
                companion_items = await asyncio.to_thread(
                    store.intend, item_id, str(new_path), group_id, source_identity,
                    [{"source": str(source), "target": str(target),
                      "identity": file_identity(source)}
                     for source, target in planned_companions])
            except OperationStoreError as store_error:
                print(f"WARNING: could not record a rename: {store_error}")
                _path_claims.release(claim_owner)
                refusal = OPERATION_STORE_MESSAGE
        if refusal:
            result = RenameResult(success=False, old_path=old_path, new_path=new_path,
                                  action=action, error=refusal)
            result.truncated = bool(path_report.get("truncated"))
            result.collision_resolved = False
            phase1.append((result, new_path, {}, None))
            continue
        skipped_items.pop()

        # Move the video AND its same-stem companions (subtitles / NFO / artwork)
        # with the same action, so a rename never orphans a `.srt`/`-poster.jpg`
        # next to the old name (F2). Companion results ride on result.companions.
        # to_thread: a Copy — or a cross-device Move, which shutil silently
        # degrades to copy+delete (local disk → NAS) — is a full multi-GB file
        # copy; run inline it blocks the single event loop for the whole batch
        # and /api/health (Docker HEALTHCHECK, 10s) times out.
        result = await asyncio.to_thread(
            execute_rename_with_companions, old_path, new_path, action, _is_allowed_path,
            source_identity, planned_companions)
        if tracked:
            companions_here = [companion_items[str(companion.old_path)]
                               for companion in result.companions if companion.success]
            moved_companions.extend(companions_here)
            for companion in result.companions:
                if not companion.success:
                    await asyncio.to_thread(store.set_state,
                                            [companion_items[str(companion.old_path)]],
                                            STATE_FAILED, companion.error)
            if result.success:
                await asyncio.to_thread(store.set_state, [item_id, *companions_here],
                                        STATE_COMMITTED)
                embed_items[str(new_path)] = (claim_owner, item_id)
            else:
                await asyncio.to_thread(store.set_state, [item_id], STATE_FAILED, result.error)
                _path_claims.release(claim_owner)
        # F10: preflight flags for the modal summary — the suffix policy changed
        # this name / a component was byte-budget shortened.
        result.collision_resolved = collision_resolved
        result.truncated = bool(path_report.get("truncated"))

        meta = {
            "title":        scene_data.get("title", ""),
            "site":         scene_data.get("site", ""),
            "performers":   scene_data.get("performers", []),
            "release_date": scene_data.get("release_date", ""),
            "tags":         scene_data.get("tags", []),
            # Scene poster URL (from the API match) — Phase 2 downloads it next to
            # the renamed file so the NFO can reference it (F3). Empty when the
            # scene has no poster.
            "poster_url":   scene_data.get("poster_url", ""),
            # NFO enrichment (F4): synopsis → <plot>, and provider id/source →
            # <uniqueid type="tpdb|stashdb">. The scene dict carries "source"
            # (set by _*_scene_to_dict); fall back to the request datasource.
            "description":  scene_data.get("description", ""),
            "id":           scene_data.get("id", ""),
            "source":       scene_data.get("source") or file_data.get("datasource") or "tpdb",
            # NFO enrichment (F5): probed duration (scan) falls back to the
            # API's scene duration; network → second <studio>; detector
            # quality/video_format → <streamdetails>.
            "duration_seconds": file_data.get("duration_seconds") or scene_data.get("duration"),
            "network":      scene_data.get("network", ""),
            "quality":      file_data.get("quality", ""),
            "video_format": file_data.get("video_format", ""),
            # NFO round three (F7): provider page link + fanart backdrop.
            "url":          scene_data.get("url", ""),
            "fanart_url":   scene_data.get("fanart_url", ""),
        }
        # Catalog payload for this op — applied in Phase 2 ONLY after the NFO is
        # actually written, so a file is never flagged "organized" (which the UI
        # reports as "has metadata + NFO") when the embed/NFO write failed or the
        # process died mid-embed. See _run_embed_phase / _embed_one.
        cat = None
        if result.success and action != RenameAction.TEST:
            # One group id per operation (F10): the video and every companion
            # it dragged along revert together, in one click.
            gid = group_id
            if not result.no_op:
                history_batch.append((old_path, new_path, action.value, True, None, gid,
                                      result.result_identity))
            # Renaming a file is the user accepting its match → confirm it in the
            # cache (only when a real scene was attached). oshash is content-
            # stable, so the confirmation still hits after the move/rename.
            oshash = file_data.get("oshash")
            # A disputed suggestion nobody decided on is renamed as asked, but it is
            # not a confirmation: nothing is learned from it or contributed.
            undecided = bool(operation.get("disputed"))
            if oshash and scene_data.get("title") and not undecided:
                confirm_updates[oshash] = _make_cache_entry(
                    scene_data,
                    scene_data.get("source") or file_data.get("datasource") or "tpdb",
                    100.0, confirmed=True)
                # A confirmed match is ground truth — queue it for alias
                # learning (F12): filename performers that fuzzy-miss every
                # scene performer may be TPDB-known aliases worth remembering.
                alias_learn_jobs.append((
                    file_data.get("performers") or [],
                    scene_data.get("performers") or [],
                ))
                # F6: StashDB per-scene credits carry alias↔canonical pairs
                # directly — seed them now, zero API calls (no-op for TPDB).
                _seed_credit_aliases(scene_data)
                # F5 (OPT-IN, default off): contribute this confirmed file's
                # fingerprints back to StashDB — capped per request.
                if fp_submissions < 20:
                    fp_submissions += _maybe_submit_fingerprints(scene_data, file_data)
                # F17: a confirmed rename whose filename site fuzzy-missed the
                # scene site IS the evidence for a site alias — learn it now.
                _f_site = str(file_data.get("site") or "").strip()
                _s_site = str(scene_data.get("site") or "").strip()
                if (_f_site and _s_site
                        and match_site(_f_site, _s_site, site_resolver=_site_lookup) < 0.9):
                    _site_alias_learn(_f_site, _s_site)
            cat = {
                "oshash":     oshash,
                "scene_id":   scene_data.get("id"),
                # The provider the scene itself came from: its id means nothing
                # without it, and a scanned file does not say which was asked.
                "source":     scene_data.get("source") or file_data.get("datasource"),
                "confidence": (file_data.get("confidence") or None),
                "confirmed":  bool(scene_data.get("title")),
                # Rename action — Phase 2 uses it to decide whether the OLD
                # cache key may be dropped after the embed re-hashes the file
                # (F6): "move" leaves no file with the old bytes; copy/hardlink
                # sources still carry them.
                "action":     action.value,
            }
            # The filesystem move already happened, so drop the stale source row
            # now (its content lives at new_path). Marking new_path "organized"
            # is deferred to Phase 2 (after the NFO write succeeds).
            try:
                if action == RenameAction.MOVE and str(new_path) != str(old_path):
                    catalog.forget(str(old_path))
            except Exception as e:
                print(f"WARNING: catalog rename integration failed: {e}")

            # Companion sidecars (F2): each successful companion move gets its own
            # history entry so it is independently revertible, and its stale
            # catalog row (subtitles are scanned/upserted too) is forgotten on MOVE.
            for comp in result.companions:
                if comp.success and comp.new_path:
                    history_batch.append(
                        (comp.old_path, comp.new_path, action.value, True, None, gid,
                         comp.result_identity))
                    try:
                        if action == RenameAction.MOVE and str(comp.new_path) != str(comp.old_path):
                            catalog.forget(str(comp.old_path))
                    except Exception as e:
                        print(f"WARNING: catalog companion integration failed: {e}")

        phase1.append((result, new_path, meta, cat))

    # Persist all history entries for this request in a SINGLE disk write,
    # rather than one full-file rewrite per file (previously O(n²) per batch).
    if history_batch:
        history.add_entries(history_batch)
    if tracked:
        await asyncio.to_thread(store.set_state, skipped_items, STATE_SKIPPED)
        await asyncio.to_thread(store.set_state, moved_companions, STATE_FINISHED)
        await asyncio.to_thread(store.set_state,
                                [item for _, item in embed_items.values()], STATE_EMBEDDING)
    if confirm_updates:
        await asyncio.to_thread(_match_cache_flush, confirm_updates)
    if alias_learn_jobs:
        # Fire-and-forget: capped TPDB lookups, silently off without a key (F12).
        background_tasks.add_task(_learn_aliases, alias_learn_jobs)

    # Serialize Phase 1 results (embed_warning is null — Phase 2 not run yet)
    phase1_results = [
        {
            "success":       result.success,
            "old_path":      str(result.old_path),
            "new_path":      str(result.new_path) if result.new_path else None,
            "action":        result.action.value,
            "error":         result.error,
            # Collision-policy skip code (F1): "target_exists" renders as a
            # neutral ⏭ row, never as a red error.
            "skipped":       result.skipped,
            # Preflight flags (F10): the suffix policy renamed this target /
            # a component was shortened to the 255-byte budget.
            "collision_resolved": getattr(result, "collision_resolved", False),
            "truncated":          getattr(result, "truncated", False),
            "embed_warning": None,
            # Number of companion sidecars (subtitles/NFO/artwork) moved with this
            # file (F2) — the UI shows "+N companion file(s)" on the row.
            "companions_moved": sum(1 for c in result.companions if c.success),
            "companions": _companion_outcomes(result),
        }
        for result, _, _, _ in phase1
    ]

    # Test mode: no embedding happens, skip the background task.
    if action == RenameAction.TEST:
        return {"results": phase1_results}

    # ── Phase 2: metadata embedding + NFO — runs in background ──────────────
    embeddable = [(r, p, m, c) for r, p, m, c in phase1 if r.success and r.new_path]
    # Chunked batches share ONE job: later chunks pass the first chunk's id
    # back and extend it, so the progress banner counts the whole batch. An
    # unknown/expired id (e.g. server restarted mid-batch) starts a fresh job.
    job_id = None
    if req.embed_job_id and req.embed_job_id in _embed_jobs:
        job_id = req.embed_job_id
        _job_extend(job_id, len(embeddable))
    if job_id is None:
        job_id = uuid.uuid4().hex
        _job_create(job_id, len(embeddable), kind="embed")
    _start_tracked(_run_embed_phase(job_id, embeddable, req.embed_mode, embed_items))
    return {"results": phase1_results, "embed_job_id": job_id}


# Limit concurrent FFmpeg embed processes — NAS links saturate quickly with
# parallel I/O.  2 concurrent jobs keeps throughput high while avoiding timeouts.
# Lazy-initialised inside _run_embed_phase so it is always created inside the
# running event loop (safe across all Python 3.x versions).
_embed_gate: Optional[AdjustableGate] = None


def _get_embed_gate() -> AdjustableGate:
    """The one embed concurrency gate, always at the current setting.

    A changed setting applies to files not yet admitted, including ones already
    queued. Files running keep running, and nothing new starts until the count is
    below the new limit.
    """
    global _embed_gate
    limit = _effective_embed_concurrency()
    if _embed_gate is None:
        _embed_gate = AdjustableGate(limit)
    _embed_gate.set_limit(limit)
    return _embed_gate


# Poster download (F3). Bounded concurrency so a large batch rename doesn't fire
# hundreds of simultaneous CDN GETs (the embed gather runs all files at once).
_POSTER_MAX_BYTES = 20 * 1024 * 1024   # 20 MB cap on a fetched poster
_POSTER_TIMEOUT_S = 10.0
# Hosts on a local network an operator trusts for artwork. Everything else must
# resolve to public addresses only (F29).
_ARTWORK_ALLOWED_HOSTS = frozenset(
    host.strip().lower() for host in os.getenv("AMM_ARTWORK_ALLOWED_HOSTS", "").split(",") if host.strip())
_POSTER_SKIPPED_MESSAGE = "The poster was not downloaded: {reason}"
_POSTER_NOT_SAVED_MESSAGE = "The poster could not be saved: {reason}"
_POSTER_FETCH_OFF_MESSAGE = "No poster: poster downloads are turned off (AMM_FETCH_POSTERS=0)"
_POSTER_NO_URL_MESSAGE = "No poster: the matched scene has none"
_poster_sem: Optional[asyncio.Semaphore] = None


def _get_poster_sem() -> asyncio.Semaphore:
    global _poster_sem
    if _poster_sem is None:
        _poster_sem = asyncio.Semaphore(4)
    return _poster_sem


def _clear_global_tags_args(file_path: Path) -> list[str]:
    """FFmpeg arguments that remove the file's global tags and nothing else.

    "-map_metadata -1" would be simpler, but it also strips chapter names, which
    the setting promises to keep. So everything stays mapped and each global tag
    is blanked by name, and FFmpeg drops a tag with an empty value. Stream tags
    such as audio language ride along either way. If the names can't be read, -1
    still clears the tags, which is what the user asked for.
    """
    try:
        probe = subprocess.run(
            [ffprobe_path(), *LOCAL_INPUT_ONLY, "-v", "error", "-show_entries", "format_tags",
             "-of", "json", str(file_path)],
            capture_output=True, text=True, timeout=_TAG_PROBE_TIMEOUT_S, check=True,
            pass_fds=inherited_descriptors([file_path]))
        tag_names = json.loads(probe.stdout).get("format", {}).get("tags", {})
    except (OSError, subprocess.SubprocessError, ValueError):
        return ["-map_metadata", "-1"]
    arguments = ["-map_metadata", "0"]
    for name in tag_names:
        arguments.extend(["-metadata", f"{name}="])
    return arguments


def _write_sidecar(path: Path, data: bytes) -> None:
    """Write an NFO or poster atomically and record how to undo it.

    The atomic replace also separates a hardlinked sidecar from its other copy. A
    symlink made by a Symlink rename is replaced the same way; any other symlink
    raises ForeignSidecarLink, because it points somewhere this app knows nothing about.
    """
    receipt = write_sidecar_file(path, data, history.link_is_ours(path), _SIDECAR_BACKUP_DIR,
                                 is_allowed=_is_allowed_path)
    if receipt is not None:
        history.add_sidecar_receipt(receipt)


async def _fetch_poster(url: str, dest: Path) -> Optional[str]:
    """Fetch an artwork URL into ``dest`` (<stem>-poster.jpg). None on success,
    otherwise why it was skipped, phrased for the user.

    A server-side fetch of a URL the provider or the user supplied, so it goes
    through ``fetch_image`` (F29): public addresses only unless the operator
    allows a host, no redirects, the size capped while streaming, and the bytes
    must be an image. An existing poster is replaced only by a complete new one
    (``_write_sidecar``). ``dest`` must already be inside a path-validated media
    directory (the caller derives it from the just-renamed file).
    """
    if not url or not isinstance(url, str):
        return _POSTER_SKIPPED_MESSAGE.format(reason=REASON_BAD_URL)
    try:
        async with _get_poster_sem():
            data = await fetch_image(url, max_bytes=_POSTER_MAX_BYTES,
                                     timeout_seconds=_POSTER_TIMEOUT_S,
                                     allowed_hosts=_ARTWORK_ALLOWED_HOSTS)
    except ImageFetchRefused as refused:
        # The host only: a URL can carry tokens that don't belong in a log.
        print(f"INFO: poster from {urlsplit(url).hostname or '?'} skipped: {refused}")
        return _POSTER_SKIPPED_MESSAGE.format(reason=refused)
    await asyncio.to_thread(_write_sidecar, dest, data)
    return None


async def _download_poster(url: str, dest: Path) -> Optional[str]:
    """Like ``_fetch_poster``, with a failed write as a reason too."""
    try:
        return await _fetch_poster(url, dest)
    except (OSError, ForeignSidecarLink) as error:
        print(f"WARNING: poster write failed for {dest.name}: {error}")
        return _POSTER_NOT_SAVED_MESSAGE.format(reason=error)


async def _fetch_scene_poster(video: Path, meta: dict, *, required: bool, entry=None) -> Optional[str]:
    """Fetch the scene's poster to <stem>-poster.jpg and record it in ``meta``.

    Returns why there is no poster, or None. A scene without a poster, or poster
    downloads turned off, only counts when the poster is what was ``required``.
    """
    if not _FETCH_POSTERS:
        return _POSTER_FETCH_OFF_MESSAGE if required else None
    if not meta.get("poster_url"):
        return _POSTER_NO_URL_MESSAGE if required else None
    if entry is not None:
        _set_file_stage(entry, _STAGE_POSTER)
    poster_dest = video.with_name(video.stem + "-poster.jpg")
    note = await _download_poster(meta["poster_url"], poster_dest)
    if note is None:
        meta["poster_path"] = poster_dest.name
    return note


async def _refresh_fingerprint_after_embed(
    path: Path, old_oshash: Optional[str], *, delete_old: bool
) -> Optional[str]:
    """Recompute a file's oshash after a container write changed its bytes (F6).

    Every container strategy mutates the file (FFmpeg os.replace, AtomicParsley
    --overWrite, mkvpropedit header edit), so the match-cache entry that was
    confirmed under the PRE-embed hash would orphan itself on the next scan.
    Re-keys that entry to the new hash and refreshes the catalog row's
    oshash/size in place. ``delete_old`` drops the old key when no file can
    still carry the old bytes (rename action "move"); copy/hardlink sources and
    manual in-place saves keep it. Best-effort: returns the new hash or None.
    """
    try:
        new_oshash = await asyncio.to_thread(compute_oshash, path)
    except Exception:
        new_oshash = None
    if not new_oshash:
        return None
    # F1: both of these are BLOCKING disk I/O — the rekey rewrites the whole
    # match_cache.json (up to AMM_MATCH_CACHE_MAX entries) and the catalog call
    # is a sqlite write. Run inline they stall the single event loop right when
    # 3 concurrent embeds finish together, which froze the embed-queue panel
    # while /api/embed-status waited for a turn. Same offload the scan path
    # already uses for catalog.upsert_scanned.
    await asyncio.to_thread(_match_cache_rekey, old_oshash, new_oshash,
                            delete_old=delete_old)
    try:
        await asyncio.to_thread(catalog.update_fingerprint, str(path),
                                new_oshash, file_generation(path.stat()))
    except Exception as e:
        print(f"WARNING: catalog fingerprint refresh failed: {e}")
    return new_oshash


_TAG_PROBE_TIMEOUT_S = 30
_STREAM_PROBE_TIMEOUT_S = 60
_STREAMS_UNREADABLE_MESSAGE = "Could not read this file's streams, so it was left unchanged"
_STREAMS_NOT_KEPT_MESSAGE = ("Left unchanged: rewriting it would have {details}. "
                             "Use NFO only, or Both for an in-place tag edit")
_STREAMS_UNSUPPORTED_MESSAGE = ("Left unchanged: its {container} format can't rewrite every "
                                "stream it holds. Use NFO only, or Both for an in-place tag edit")
_UNSUPPORTED_STREAM_ERRORS = ("not currently supported in container",
                              "Could not find tag for codec")


_CONTAINER_TAGS_SKIPPED_NOTE = "Container tags not written: {reason}. The NFO carries the metadata"
_CONTAINER_TAGS_FAILED_MESSAGE = ("Nothing written: {reason}. Choose a mode that writes an NFO, "
                                  "or NFO only, for this file")
_CONTAINER_REFUSED_MESSAGE = ("Not changed: {reason}, and this mode only writes tags into the "
                              "file. Choose a mode that writes an NFO, or NFO only")


_CONTENT_VERSION_FIELDS = ("size", "modified_ns")
_CHANGED_SINCE_SCAN_MESSAGE = ("This file changed since it was scanned, so the match may "
                               "no longer fit it. Scan it again before renaming")


def _changed_since_scan(file_data: dict, file_path: Path) -> bool:
    """Whether the file is no longer the version the scan described (F12).

    A rename moves the file and writes the scan's match into it, so a file
    replaced since then must not be renamed under that match. A change the app
    made itself (an embed) still counts as the same file. Requests without the
    scan's version (older clients, scripts) are not checked.

    Size and modification time decide, not inode and device: a move across
    filesystems changes those while keeping the content. Duration and pHash
    reuse still require the full version.
    """
    if file_data.get("modified_ns") is None:
        return False
    try:
        generation = file_generation(file_path.stat())
    except OSError:
        return False   # a missing file is reported by the rename itself
    scanned = all(_same_as_sent(file_data.get(field), generation[field]) for field in _CONTENT_VERSION_FIELDS)
    return not scanned and not catalog.app_wrote(str(file_path), generation)


def _same_as_sent(sent, actual: int) -> bool:
    """Whether a number the page sent back is this value. A page holds numbers as
    doubles, so a nanosecond mtime returns rounded to about 256 ns; Python's float
    is the same double, so comparing as floats is exactly what survives the trip."""
    return isinstance(sent, (int, float)) and float(sent) == float(actual)


def _container_write_problem(file_path: Path) -> Optional[str]:
    """Why the remux can't rewrite this file, judged by what the file really is."""
    try:
        probe = subprocess.run(
            [ffprobe_path(), *LOCAL_INPUT_ONLY, "-v", "error", "-show_entries", "format=format_name",
             "-of", "json", str(file_path)],
            capture_output=True, text=True, timeout=_STREAM_PROBE_TIMEOUT_S, check=True,
            pass_fds=inherited_descriptors([file_path]))
        format_name = json.loads(probe.stdout).get("format", {}).get("format_name")
    except (OSError, subprocess.SubprocessError, ValueError):
        format_name = None
    return container_write_problem(file_path.suffix, format_name)


def _read_stream_inventory(file_path: Path) -> Optional[dict]:
    """A file's streams and chapters, or None if they can't be read."""
    try:
        probe = subprocess.run(
            [ffprobe_path(), *LOCAL_INPUT_ONLY, "-v", "error", "-show_streams", "-show_chapters",
             "-of", "json", str(file_path)],
            capture_output=True, text=True, timeout=_STREAM_PROBE_TIMEOUT_S, check=True,
            pass_fds=inherited_descriptors([file_path]))
        summary = summarize_streams(json.loads(probe.stdout))
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return summary if summary["streams"] else None
_LINKING_ACTIONS = frozenset({RenameAction.HARDLINK.value, RenameAction.SYMLINK.value})


def _read_identities(paths) -> dict:
    """Current FileIdentity per path; None for a path that is not there."""
    identities = {}
    for path in paths:
        try:
            identities[path] = FileIdentity.of(os.lstat(path))
        except OSError:
            identities[path] = None
    return identities


def _rewrites_since(before: dict) -> list[tuple]:
    """(path, before, after) for ``before``, ready for history.record_rewrites."""
    after = _read_identities(before)
    return [(path, before[path], after[path]) for path in before]


def _embed_written_paths(video_path: Path) -> tuple[Path, Path, Path]:
    """Every file an embed may rewrite, including sidecars renamed with the video."""
    return (video_path, video_path.with_suffix(".nfo"),
            video_path.with_name(video_path.stem + "-poster.jpg"))


def _finish_embed_file(embed_items: Optional[dict], path: Path) -> None:
    """A file's last write is done: record it and let other actions at it."""
    owner_and_item = (embed_items or {}).get(str(path))
    if owner_and_item is None:
        return
    owner, item_id = owner_and_item
    _operations().set_state([item_id], STATE_FINISHED)
    _path_claims.release(owner)


async def _run_embed_phase(job_id: str, tasks: list, embed_mode: str = "embed",
                           embed_items: Optional[dict] = None) -> None:
    """
    Background task: write metadata for each successfully renamed file.

    embed_mode (see embedder.EMBED_MODES):
      "embed"      – remux tags into the container via FFmpeg, then write NFO.
      "smart"      – fast in-place tag edit (remux fallback), then write NFO.
      "nfo_only"   – write only the sidecars, NFO + poster (no container write).
      "nfo_without_poster" / "poster_only" – just one of those sidecars.
      "embed_only" – container tags only (fast in-place), NO NFO sidecar.

    Independent axes: a CONTAINER write, an NFO and a poster, each decided by
    embedder.writes_container / writes_nfo / writes_poster. FFmpeg/in-place work is serialised
    through _EMBED_SEM so NAS bandwidth isn't saturated. Updates _embed_jobs[job_id]
    as work completes so the client can poll progress.
    """
    job = _embed_jobs.get(job_id)
    if job is None:
        return

    # Embed in natural/alphabetical order of the FINAL names. gather() starts
    # coroutines in list order and asyncio.Semaphore wakes waiters FIFO, so
    # with the 3-slot cap files ENTER the embed pipeline in this order (small
    # completion interleave aside — a big file may outlast its successors).
    tasks = sorted(tasks, key=lambda t: _natural_key(str(t[0].new_path)))

    # Register this chunk's files on the (possibly shared) job so the embed
    # queue panel can show live per-file states. Entry dicts are mutated in
    # place by _embed_one — loop-local, no locking needed. Sizes are stat'ed
    # in a worker thread (N stats on a NAS mount must not block the loop).
    def _build_entries():
        out = []
        for t in tasks:
            try:
                size = t[0].new_path.stat().st_size
            except OSError:
                size = None
            out.append({"name": t[0].new_path.name, "status": "pending",
                        "detail": None, "size": size, "progress": None,
                        "stage": None})
        return out
    entries = await asyncio.to_thread(_build_entries)
    job.setdefault("files", []).extend(entries)

    embed_gate = _get_embed_gate()
    poster_only = embed_mode == "poster_only"

    rewrites: list[tuple] = []

    async def _embed_one(result, new_path, meta, cat, entry=None):
        identities_before = await asyncio.to_thread(
            _read_identities, _embed_written_paths(result.new_path))
        warning = None
        new_oshash = None
        embed_failed = False
        # F3: wall time for this ONE file, measured across the whole embed
        # (semaphore wait included — that is real latency from the user's view).
        _t0 = _time.monotonic()
        # F6: every per-file step runs inside this try. Previously an
        # unexpected raise here (e.g. _match_cache_rekey hitting a full or
        # read-only DATA_DIR — the one unguarded write in the chain)
        # propagated out of asyncio.gather, so the lines after it never ran:
        # _job_finish was skipped, the job never reached complete, and this
        # file's queue row stayed "embedding" forever. The bookkeeping block
        # below is now unconditional, so a crash costs ONE file's outcome,
        # never the whole batch's completion.
        try:
            # The concurrency cap matters for the FFmpeg remux; sidecar-only
            # modes skip it entirely.
            if writes_container(embed_mode):
                async with embed_gate:
                    if entry is not None:
                        entry["status"] = "embedding"
                    # Live per-file progress for the queue-panel underline bar.
                    _pcb = ((lambda p, _e=entry: _e.__setitem__("progress", round(p * 100, 1)))
                            if entry is not None else None)
                    # …and the stage name beside it. The embed chain reports its
                    # own steps (staging wait, remux, copy-back); the tail below
                    # is set directly, since this function runs it.
                    _scb = ((lambda s, _e=entry: _set_file_stage(_e, s))
                            if entry is not None else None)
                    ok, err = await _embed_for_mode(
                        result.new_path, meta, embed_mode, progress_cb=_pcb, stage_cb=_scb,
                        known_linked=bool(cat and cat.get("action") in _LINKING_ACTIONS))
                    # The container write is the ONLY step that reports a number.
                    # Everything still to come for this file — the fingerprint
                    # re-hash below, the poster fetch and the NFO write — measures
                    # nothing, and none of them is quick: the re-hash re-reads the
                    # whole file and the poster fetch has a 10 s network timeout.
                    # Leaving the last reported value in place parked the queue bar
                    # at a full 100% beside a live spinner for all of it, which
                    # reads as "stuck at 100%" precisely when nothing is being
                    # measured. None removes the bar instead — the renderer only
                    # draws one while Number.isFinite(progress) — so those stages
                    # show a spinner and no bar, which is the truth.
                    if entry is not None:
                        entry["progress"] = None
                    if not ok:
                        warning = f"Metadata embedding warning: {err}"
                        embed_failed = True
                        if entry is not None:
                            entry["detail"] = str(err)[:200]
                    elif err:
                        warning = err
                        if entry is not None:
                            entry["detail"] = err
                    else:
                        # F6: the write changed the file's bytes — re-key the match
                        # cache + catalog to the post-embed hash so the confirmation
                        # made in Phase 1 survives the very embed that follows it.
                        # This re-reads the WHOLE file, so it gets its own stage:
                        # on a multi-GB file over NAS it is minutes of apparent
                        # silence otherwise.
                        if entry is not None:
                            _set_file_stage(entry, _STAGE_REHASHING)
                        new_oshash = await _refresh_fingerprint_after_embed(
                            result.new_path,
                            cat.get("oshash") if cat else None,
                            delete_old=bool(cat and cat.get("action") == "move"),
                        )
            if entry is not None and entry["status"] != "embedding":
                entry["status"] = "embedding"   # sidecar-only modes: mark active here
            if writes_poster(embed_mode):
                meta = dict(meta)
                poster_note = await _fetch_scene_poster(result.new_path, meta,
                                                        required=poster_only, entry=entry)
                # The poster was the whole job, so without one nothing was written.
                embed_failed = embed_failed or (poster_only and poster_note is not None)
                warning = warning or poster_note
                if poster_note and entry is not None and entry.get("detail") is None:
                    entry["detail"] = poster_note
            nfo_written = False
            if writes_nfo(embed_mode):
                if entry is not None:
                    _set_file_stage(entry, _STAGE_NFO)
                try:
                    # F1: XML serialise + file write — off the loop (see the
                    # _refresh_fingerprint_after_embed note above).
                    await asyncio.to_thread(write_nfo, result.new_path, meta)
                    nfo_written = True
                except Exception as nfo_err:
                    if not warning:
                        warning = f"NFO write warning: {nfo_err}"
                    if entry is not None and entry.get("detail") is None:
                        entry["detail"] = f"NFO: {str(nfo_err)[:200]}"
            # Catalog (R1): "organised" is the NFO-on-disk signal (the scan self-heals
            # against it), so only mark it once the NFO is actually written. Modes
            # without an NFO are intentionally NOT tracked as organised — a re-scan
            # would clear the flag anyway (no sidecar on disk).
            if cat and nfo_written:
                try:
                    # F1: sqlite write — off the loop. A local closure keeps the
                    # keyword arguments (asyncio.to_thread forwards *args only
                    # cleanly, and these must not become positional by accident).
                    def _mark() -> None:
                        catalog.mark_organized(
                            str(result.new_path),
                            # Post-embed hash when the container was rewritten (F6);
                            # the pre-embed one otherwise (sidecar-only — bytes untouched).
                            oshash=new_oshash or cat.get("oshash"),
                            scene_id=cat.get("scene_id"),
                            source=cat.get("source"),
                            confidence=cat.get("confidence"),
                            confirmed=cat.get("confirmed", False),
                        )
                    await asyncio.to_thread(_mark)
                except Exception as e:
                    print(f"WARNING: catalog mark_organized (phase 2) failed: {e}")
        except Exception as crash:
            # Honest terminal state: we do NOT know the file was written.
            embed_failed = True
            warning = f"Metadata embedding warning: {crash}"
            if entry is not None and entry.get("detail") is None:
                entry["detail"] = str(crash)[:200]
            print(f"WARNING: embed crashed for {result.new_path}: {crash}")
        # Final per-file state for the queue panel: container-write failure is
        # an "error" (red ✕), sidecar-only trouble a "warning" (amber ⚠).
        _status = ("error" if embed_failed
                   else "warning" if warning else "done")
        if entry is not None:
            entry["status"] = _status
            # A terminal row is not in any stage. Cleared rather than left at
            # the last one so the payload never describes a finished file as
            # mid-step, however the client chooses to render it.
            _set_file_stage(entry, None)
        try:
            rewrites.extend(await asyncio.to_thread(_rewrites_since, identities_before))
        except Exception as e:   # F6: must never cost the count below
            print(f"WARNING: could not re-read {result.new_path} after embed: {e}")
        # F3: durable audit row — the in-memory job (and this status) is gone
        # after EMBED_JOB_TTL, so persist mode/outcome/reason/bytes/duration.
        # Off the loop (F1 discipline) and best-effort: catalog.log_embed
        # swallows its own errors, and an audit write must never fail an embed.
        try:
            await asyncio.to_thread(
                catalog.log_embed, str(result.new_path), embed_mode, _status,
                (entry.get("detail") if entry is not None else warning),
                (entry.get("size") if entry is not None else None),
                _time.monotonic() - _t0,
            )
        except Exception as e:   # F6: an audit write must never cost the count
            print(f"WARNING: embed_log write failed for {result.new_path}: {e}")
        try:
            await asyncio.to_thread(_finish_embed_file, embed_items, result.new_path)
        except OperationStoreError as e:
            print(f"WARNING: could not record a finished embed: {e}")
        # MUST be the last thing and MUST always run: the completion check below
        # reads job["done"], so a skipped increment leaves the job permanently
        # short of its total and the UI polling forever.
        _job_progress(
            job_id,
            {"path": str(result.new_path), "warning": warning} if warning else None,
        )

    # F6: return_exceptions=True — belt and braces with the per-file guard above.
    # gather must never abort the phase before the completion check runs.
    results = await asyncio.gather(*[
        _embed_one(r, p, m, c, entry)
        for (r, p, m, c), entry in zip(tasks, entries)
    ], return_exceptions=True)
    for r in results:
        if isinstance(r, BaseException):
            print(f"WARNING: embed task raised past its guard: {r}")
    # One history write for the whole batch. If this is lost the receipts are
    # stale, which makes Revert refuse rather than act on the wrong file.
    try:
        await asyncio.to_thread(history.record_rewrites, rewrites)
    except Exception as e:
        print(f"WARNING: history receipt update failed: {e}")
    # Chunk-shared jobs (_job_extend): several background tasks report into one
    # job, so completion belongs to whichever task drains the LAST unit — not
    # to each task's own gather. Everything is loop-local (no threads), so this
    # check can't race with a not-yet-counted unit.
    job = _embed_jobs.get(job_id)
    if job is None or job["done"] >= job["total"]:
        # One write for the whole batch instead of one per file: the post-embed
        # rekeys above were deferred (see _JsonStore.mutate) and land here.
        try:
            await asyncio.to_thread(_match_cache_store.flush)
            await asyncio.to_thread(_field_store.flush)
        except Exception as e:
            print(f"WARNING: match-cache flush after embed phase failed: {e}")

        _job_finish(job_id)


async def _run_manual_embed_job(
    job_id: str, file_path: Path, metadata: dict, embed_mode: str,
    old_oshash: Optional[str] = None, embed_items: Optional[dict] = None,
) -> None:
    """
    Background container-embed for a single manual metadata save.

    The NFO sidecar is already written synchronously by the request handler, so
    this only performs the heavy FFmpeg remux (embed_mode "embed"/"smart").  It
    mirrors _run_embed_phase's job bookkeeping for ONE file and shares the same
    embed gate, so manual saves and rename Phase-2 embeds never saturate NAS
    bandwidth together.  Progress is polled via /api/embed-status/{job_id}.

    Identical on every build target — pure stdlib + the shared embed helpers,
    no platform-specific code.
    """
    job = _embed_jobs.get(job_id)
    if job is None:
        return

    _mt0 = _time.monotonic()   # F3: wall time for this single manual embed
    warning = None
    # Queue-panel entry for the manual save too ("port it everywhere") — one
    # file, same live states + size as the batch path.
    entry = None
    _mjob = _embed_jobs.get(job_id)
    if _mjob is not None:
        # Off the loop (F1 discipline, same as the batch path's _build_entries):
        # a stat on a sleeping NAS mount must not block the event loop.
        def _stat_size():
            try:
                return file_path.stat().st_size
            except OSError:
                return None
        _msize = await asyncio.to_thread(_stat_size)
        # "pending" until the semaphore is actually acquired — matching the batch
        # path (see _run_embed_phase's entry builder). Claiming "embedding" while
        # queued behind three other remuxes showed a spinner for work that had
        # not started.
        entry = {"name": file_path.name, "status": "pending",
                 "detail": None, "size": _msize, "progress": None,
                 "stage": None}
        _mjob.setdefault("files", []).append(entry)

    embed_failed = False
    identities_before = await asyncio.to_thread(_read_identities, (file_path,))
    try:
        async with _get_embed_gate():
            if entry is not None:
                entry["status"] = "embedding"
            _pcb = ((lambda p, _e=entry: _e.__setitem__("progress", round(p * 100, 1)))
                    if entry is not None else None)
            _scb = ((lambda s, _e=entry: _set_file_stage(_e, s))
                    if entry is not None else None)
            ok, err = await _embed_for_mode(file_path, metadata, embed_mode,
                                            progress_cb=_pcb, stage_cb=_scb)
            # Same reason as the batch path in _run_embed_phase: nothing after the
            # container write reports a number, so the bar has to go rather than
            # sit at 100% through the re-hash that follows.
            if entry is not None:
                entry["progress"] = None
            if not ok:
                warning = f"Metadata embedding warning: {err}"
                embed_failed = True
                if entry is not None:
                    entry["detail"] = str(err)[:200]
            elif err:
                warning = err
                if entry is not None:
                    entry["detail"] = err
            else:
                # F6: the embed changed the file's bytes — re-key the confirm
                # the request handler stored under the pre-embed hash. Old key
                # kept: an in-place edit has no action context, and an unknown
                # hardlink/copy elsewhere may still carry the old bytes.
                if entry is not None:
                    _set_file_stage(entry, _STAGE_REHASHING)
                await _refresh_fingerprint_after_embed(
                    file_path, old_oshash, delete_old=False)
    except Exception as e:  # never let a background crash leave the job stuck
        warning = f"Metadata embedding warning: {e}"
        embed_failed = True
        if entry is not None and entry.get("detail") is None:
            entry["detail"] = str(e)[:200]

    try:
        await asyncio.to_thread(
            history.record_rewrites, await asyncio.to_thread(_rewrites_since, identities_before))
    except Exception as e:   # the job's completion below must still happen
        print(f"WARNING: history receipt update failed: {e}")

    _status = ("error" if embed_failed
               else "warning" if warning else "done")
    if entry is not None:
        entry["status"] = _status
        _set_file_stage(entry, None)   # terminal rows carry no stage (see batch path)
    # F3: manual saves are embeds too — log them on the SAME audit trail as the
    # batch path, or "did this file get remuxed?" would have a blind spot for
    # every file organised through Manual Edit.
    await asyncio.to_thread(
        catalog.log_embed, str(file_path), embed_mode, _status,
        (entry.get("detail") if entry is not None else warning),
        (entry.get("size") if entry is not None else None),
        _time.monotonic() - _mt0,
    )
    try:
        await asyncio.to_thread(_finish_embed_file, embed_items, file_path)
    except OperationStoreError as e:
        print(f"WARNING: could not record a finished embed: {e}")
    _job_progress(
        job_id, {"path": str(file_path), "warning": warning} if warning else None
    )
    try:
        await asyncio.to_thread(_match_cache_store.flush)
        await asyncio.to_thread(_field_store.flush)
    except Exception as e:
        print(f"WARNING: match-cache flush after manual embed failed: {e}")

    # A metadata patch (R08) shares one job between its files: done when all are.
    job = _embed_jobs.get(job_id)
    if job is None or job["done"] >= job["total"]:
        _job_finish(job_id)


# ─── Embed-status Endpoints ────────────────────────────────────────────

def _prune_embed_jobs() -> None:
    """Drop completed jobs past their TTL. Shared by both job endpoints.

    F1 — a RUNNING job is never evicted, however long its batch takes; the TTL
    clock starts at COMPLETION (see the long note in embed_status). Extracted so
    the two endpoints cannot drift apart on that rule: a listing that pruned on
    creation time would delete the very long-running job it exists to report.
    """
    now = _time.monotonic()
    stale = [
        k for k, v in _embed_jobs.items()
        if v.get("complete")
        and now - (v.get("finished") or v.get("created", now)) > EMBED_JOB_TTL
    ]
    for k in stale:
        _embed_jobs.pop(k, None)


@app.get("/api/jobs/active")
async def list_active_jobs():
    """Jobs worth showing right now, so a returning client can find its work.

    Until this existed, a job could only be found by a client that already held
    its id in localStorage. Anyone else — a second device, a private window,
    cleared storage, or the same browser mid-chunked-batch before the id was
    persisted — got an idle-looking app sitting on top of a live embed. That is
    the "app launches clean over running work" problem, and no amount of client
    state fixes it: the answer has to come from the server.

    "Active" means still in ``_embed_jobs``, which is exactly running jobs plus
    ones that finished recently enough to still be worth reporting (the TTL is
    already the definition of "recent"). Both matter: the first lets the client
    re-attach and keep polling, the second is how someone who stepped away is
    told the batch finished, and whether it finished cleanly.

    Deliberately summary-only — no ``warnings`` (which carry full filesystem
    paths) and no per-file rows. A client that wants those asks
    /api/embed-status/{job_id} for the one job it cares about, which keeps this
    response small whatever the batch size. This is payload hygiene, not an
    access boundary: the ids handed out here unlock that endpoint, and the API
    has no authentication of its own on any route.
    """
    _prune_embed_jobs()

    jobs = [
        {
            "job_id":   job_id,
            "total":    job["total"],
            "done":     job["done"],
            "complete": job["complete"],
            "warnings": len(job["warnings"]),   # count only — see the note above
            "status":   "complete" if job["complete"] else "running",
            "elapsed":  round((job.get("finished") or _time.monotonic())
                              - job["created"], 1),
        }
        for job_id, job in _embed_jobs.items()
    ]
    # Longest-running first: with several in flight the oldest is the one a
    # returning user is most likely waiting on.
    jobs.sort(key=lambda j: j["elapsed"], reverse=True)

    # Durable cross-check. With a single worker every row the store still calls
    # "running" must have a live counterpart here; one that does not means a job
    # died without its bookkeeping running. Reported rather than served around,
    # because silently omitting it is how that bug would stay invisible.
    live = set(_embed_jobs)
    orphaned = [r["job_id"] for r in _job_store.list_running()
                if r["job_id"] not in live]
    if orphaned:
        print(f"WARNING: job store lists {len(orphaned)} running job(s) with no "
              f"in-memory counterpart: {orphaned}")

    return {"jobs": jobs, "orphaned": orphaned,
            "interrupted": _job_store.list_interrupted()}


@app.get("/api/embed-status/{job_id}")
async def embed_status(job_id: str):
    """
    Poll Phase-2 (metadata embedding) progress for a rename job.

    Returns:
        job_id    – echoed back for client convenience
        total     – number of files queued for embedding
        done      – number of files whose embedding has completed (success or warning)
        complete  – true once all files have been processed
        warnings  – list of {path, warning} for files where embedding/NFO failed

    The record is kept for EMBED_JOB_TTL seconds then discarded; polling
    after expiry returns 404.
    """
    # Validate job_id to be a 32-char hex string (uuid4().hex) — no path traversal
    if not job_id.isalnum() or len(job_id) != 32:
        raise HTTPException(status_code=400, detail="Invalid job_id")

    # Prune stale entries (cheap O(n) scan on a tiny dict).
    #
    # F1 — a RUNNING job is never evicted, however long its batch takes. The TTL
    # clock starts at COMPLETION, exactly like the durable layer
    # (JobStore.prune deletes `status IN (_TERMINAL)` rows only, jobs.py).
    # Keying on "created" meant this very poll deleted the live job of any batch
    # whose embed phase outlived 10 minutes — routine for a multi-GB remux over
    # NAS. The fallout was silent and total: `files[]` vanished (the queue panel
    # froze at its last paint), _job_progress's `job is None` early return
    # stopped BOTH the in-memory count and the durable mirror, warnings raised
    # afterwards were dropped, _job_finish skipped the F6 stranded-row sweep,
    # and the batch ended "complete" at a stale count with every later file
    # mislabelled "Embed state unknown". Reproduced with EMBED_JOB_TTL=1: two
    # further completions left done at 1/5, and finish reported complete=true,
    # done=1/5.
    _prune_embed_jobs()

    # Live, in-process job is authoritative while the process is alive.
    job = _embed_jobs.get(job_id)
    if job is not None:
        return {
            "job_id":   job_id,
            "total":    job["total"],
            "done":     job["done"],
            "complete": job["complete"],
            "warnings": job["warnings"],
            "status":   "complete" if job["complete"] else "running",
            # Per-file live states for the embed queue panel (memory-only —
            # absent after a restart, and the client simply skips the panel).
            "files":    _files_for_status(job.get("files", [])),
            # Wall-clock duration of the whole embed phase: still ticking while
            # running, frozen at completion. Monotonic-based — immune to NTP.
            "elapsed":  round((job.get("finished") or _time.monotonic())
                              - job["created"], 1),
        }

    # Fallback (review item R2): not in memory — either the page was refreshed and
    # we're re-attaching, or the server restarted. The durable store returns the
    # last-known state; a job left "running" at the last shutdown was flipped to
    # "interrupted" at startup, so the client gets a clear terminal state instead
    # of a 404 that would hang or silently drop the progress banner.
    stored = _job_store.get(job_id)
    if stored is None:
        raise HTTPException(status_code=404, detail="Embed job not found or expired")
    return {
        "job_id":   job_id,
        "total":    stored["total"],
        "done":     stored["done"],
        "complete": stored["complete"],
        "warnings": stored["warnings"],
        "status":   stored["status"],
    }


# ─── Browser login ────────────────────────────────────────────────────

_FAILED_LOGIN_DELAY_S = 1.0   # slows guessing; the event loop stays free
# The delay alone doesn't stop guesses sent in parallel, so each client gets a few
# wrong tokens per window and is then told to wait (A16).
_FAILED_LOGIN_LIMIT = 10
_FAILED_LOGIN_WINDOW_S = 600
_TOO_MANY_LOGINS_STATUS = 429
_WRONG_PASSWORD_STATUS = 403
_WEAK_PASSWORD_STATUS = 400
_NO_PASSWORD_LOGIN_STATUS = 404
_WRONG_TOKEN_MESSAGE = "Wrong access token"
_TOO_MANY_LOGINS_MESSAGE = "Too many wrong access tokens. Wait a few minutes before trying again."
_WRONG_PASSWORD_MESSAGE = "That is not the password."
_TOO_MANY_PASSWORDS_MESSAGE = "Too many wrong passwords. Try again in {seconds} seconds."
_NO_PASSWORD_LOGIN_MESSAGE = "This server does not sign in with a password."
# Far above login.MAX_LENGTH, so the policy is what answers a long password, and
# far below anything worth hashing.
_MAX_CREDENTIAL_FIELD = 1024
PASSWORD_PATH = "/api/password"
_failed_logins: dict[str, list[float]] = {}


def _recent_failed_logins(client: str, now: float) -> list[float]:
    recent = [failed_at for failed_at in _failed_logins.get(client, []) if now - failed_at < _FAILED_LOGIN_WINDOW_S]
    _failed_logins[client] = recent
    return recent


class SessionRequest(BaseModel):
    token: str = Field(default="", max_length=_MAX_CREDENTIAL_FIELD)
    password: str = Field(default="", max_length=_MAX_CREDENTIAL_FIELD)
    # Off: the cookie ends with the browser, for a device that isn't the user's own.
    keep: bool = True


class PasswordChangeRequest(BaseModel):
    current: str = Field(max_length=_MAX_CREDENTIAL_FIELD)
    new: str = Field(max_length=_MAX_CREDENTIAL_FIELD)


@app.get(SESSION_PATH)
async def session_requirements():
    """What the page has to ask for before it may use the API, if anything."""
    return {"sign_in": _api_guard.sign_in_mode(), "password_min_length": login.MIN_LENGTH}


def _client_address(request: Request) -> str:
    return request.client.host if request.client else ""


async def _check_token(token: str, request: Request) -> None:
    client = _client_address(request)
    failures = _recent_failed_logins(client, _time.time())
    if len(failures) >= _FAILED_LOGIN_LIMIT:
        raise HTTPException(status_code=_TOO_MANY_LOGINS_STATUS, detail=_TOO_MANY_LOGINS_MESSAGE)
    if not _api_guard.token_matches(token):
        failures.append(_time.time())
        await asyncio.sleep(_FAILED_LOGIN_DELAY_S)
        raise HTTPException(status_code=401, detail=_WRONG_TOKEN_MESSAGE)


def _too_many_passwords(refusal: login.TooManyAttempts) -> HTTPException:
    return HTTPException(status_code=_TOO_MANY_LOGINS_STATUS,
                         detail=_TOO_MANY_PASSWORDS_MESSAGE.format(seconds=refusal.seconds_left))


async def _check_password(password: str, request: Request) -> None:
    try:
        # scrypt takes ~0.1 s of CPU, which belongs on a worker thread.
        await asyncio.to_thread(_login.verify, password, _client_address(request))
    except login.TooManyAttempts as refusal:
        raise _too_many_passwords(refusal)
    except login.WrongPassword:
        raise HTTPException(status_code=401, detail=_WRONG_PASSWORD_MESSAGE)


def _start_session(request: Request, response: Response, keep: bool) -> None:
    is_https = (request.url.scheme == "https"
                or request.headers.get("x-forwarded-proto") == "https")
    response.set_cookie(SESSION_COOKIE, _api_guard.issue_session(), httponly=True,
                        samesite="strict", secure=is_https,
                        max_age=SESSION_LIFETIME_SECONDS if keep else None, path="/")


@app.post(SESSION_PATH, status_code=204)
async def create_session(req: SessionRequest, request: Request, response: Response):
    """Exchange the password, or AMM_API_TOKEN where that is what the server asks for,
    for an HttpOnly cookie, so page code never holds either."""
    mode = _api_guard.sign_in_mode()
    if mode is None:
        return
    if mode == SIGN_IN_WITH_PASSWORD:
        await _check_password(req.password, request)
    else:
        await _check_token(req.token, request)
    _start_session(request, response, req.keep)


@app.post(PASSWORD_PATH, status_code=204)
async def change_password(req: PasswordChangeRequest, request: Request, response: Response):
    """Replace the password. Every session ends with the old one, so this browser
    gets a new one and every other device signs in again."""
    if not _api_guard.password_login:
        raise HTTPException(status_code=_NO_PASSWORD_LOGIN_STATUS, detail=_NO_PASSWORD_LOGIN_MESSAGE)
    try:
        await asyncio.to_thread(_login.change_password, req.current, req.new, _client_address(request))
    except login.TooManyAttempts as refusal:
        raise _too_many_passwords(refusal)
    except login.WrongPassword:
        raise HTTPException(status_code=_WRONG_PASSWORD_STATUS, detail=_WRONG_PASSWORD_MESSAGE)
    except login.WeakPassword as refusal:
        raise HTTPException(status_code=_WEAK_PASSWORD_STATUS, detail={"missing": refusal.missing})
    _start_session(request, response, keep=True)


@app.delete(SESSION_PATH, status_code=204)
async def sign_out(request: Request, response: Response):
    """End this browser's session on the server, not only in the browser (A16)."""
    _api_guard.end_session(request.cookies.get(SESSION_COOKIE, ""))
    response.delete_cookie(SESSION_COOKIE, path="/")


# ─── Settings Endpoints ────────────────────────────────────────────────

@app.get("/api/settings")
async def get_settings():
    """
    Return the active/source status of each configurable API key.

    Key VALUES are never exposed — only whether each key is currently active
    and where it came from ('env', 'settings', or null).  This lets the UI
    display accurate badge state without leaking secrets to the browser.
    """
    _, tpdb_src    = _effective_key("TPDB_API_KEY",    "tpdb_api_key")
    _, stashdb_src = _effective_key("STASHDB_API_KEY", "stashdb_api_key")
    return {
        "tpdb":    {"active": tpdb    is not None, "source": tpdb_src},
        "stashdb": {"active": stashdb is not None, "source": stashdb_src},
        # Non-secret UI preferences — safe to expose so a fresh browser/profile
        # can pick up the server-saved choice.
        "locale":  _effective_locale(),
        "theme":   _effective_theme(),
        "embed_mode": _effective_embed_mode(),
        "performer_order": _effective_performer_order(),
        "clear_metadata": _effective_clear_metadata(),
        "embed_concurrency": _effective_embed_concurrency(),
        # 'env' means an operator pinned it (compose/shell); the UI then shows the
        # control read-only rather than offering an edit that would not apply.
        "embed_concurrency_source": _embed_concurrency_source(),
        "embed_concurrency_min": _EMBED_CONCURRENCY_MIN,
        "embed_concurrency_max": _EMBED_CONCURRENCY_MAX,
        "provider_concurrency": _provider_limits(),
        # F5 — opt-in, DEFAULT OFF: only an explicit stored True enables it.
        "contribute_fingerprints": _load_settings().get("contribute_fingerprints") is True,
        # Opt-in, default off: ask the other provider about rows this one cannot resolve.
        SECOND_SOURCE: _load_settings().get(SECOND_SOURCE) is True,
        "second_source_counts": _second_source_counts(),
    }


class SaveSettingsRequest(BaseModel):
    tpdb_api_key:    Optional[str] = None
    stashdb_api_key: Optional[str] = None
    locale:          Optional[str] = None
    theme:           Optional[str] = None
    embed_mode:      Optional[str] = None
    performer_order: Optional[str] = None
    # Clear pre-existing container metadata before embedding. Tri-state like
    # contribute_fingerprints: None = keep, True/False = set explicitly.
    clear_metadata:  Optional[bool] = None
    embed_concurrency: Optional[int] = None
    provider_concurrency: Optional[dict[str, int]] = None
    # F5 — OPT-IN fingerprint contribution to StashDB. Tri-state on the wire:
    # None = leave unchanged, True/False = set explicitly (the generic truthy
    # prefs loop would treat False as "keep", silently making the opt-in
    # impossible to turn OFF — handled separately in save_settings).
    contribute_fingerprints: Optional[bool] = None
    # Opt-in second source for unresolved rows; tri-state on the wire like the above.
    second_source: Optional[bool] = None
    # Explicit key removal (roadmap-2 F14). Blank still means "keep" — clearing
    # must be a deliberate, separate signal so an empty form can never wipe a
    # key by accident. Ignored for env-sourced keys (same precedence as writes).
    clear_tpdb:      bool = False
    clear_stashdb:   bool = False

    @field_validator("tpdb_api_key", "stashdb_api_key", mode="before")
    @classmethod
    def _strip_and_cap(cls, v) -> Optional[str]:
        if v is None:
            return None
        v = str(v).strip()
        if len(v) > _SETTINGS_KEY_MAX_LEN:
            raise ValueError(f"API key exceeds maximum length ({_SETTINGS_KEY_MAX_LEN})")
        return v or None   # normalise empty string → None

    @field_validator("locale", mode="before")
    @classmethod
    def _validate_locale(cls, v) -> Optional[str]:
        if v is None:
            return None
        v = str(v).strip().lower()
        if not v:
            return None
        if v not in _ALLOWED_LOCALES:
            raise ValueError(f"Unsupported locale: {v}. Allowed: {sorted(_ALLOWED_LOCALES)}")
        return v

    @field_validator("theme", mode="before")
    @classmethod
    def _validate_theme(cls, v) -> Optional[str]:
        if v is None:
            return None
        v = str(v).strip().lower()
        if not v:
            return None
        if v not in _ALLOWED_THEMES:
            raise ValueError(f"Unsupported theme: {v}. Allowed: {sorted(_ALLOWED_THEMES)}")
        return v

    @field_validator("embed_mode", mode="before")
    @classmethod
    def _validate_embed_mode_pref(cls, v) -> Optional[str]:
        if v is None:
            return None
        v = str(v).strip()
        if not v:
            return None
        return _validate_embed_mode(v)   # raises on anything outside EMBED_MODES

    @field_validator("performer_order", mode="before")
    @classmethod
    def _validate_performer_order(cls, v) -> Optional[str]:
        if v is None:
            return None
        v = str(v).strip().lower()
        if not v:
            return None
        if v not in _ALLOWED_PERFORMER_ORDERS:
            raise ValueError(
                f"Unsupported performer order: {v}. Allowed: {sorted(_ALLOWED_PERFORMER_ORDERS)}")
        return v


async def _refreshed_client(client, key_changed: bool, create, provider: str):
    if client is not None and not key_changed:
        client.budget.set_limit(_effective_provider_concurrency(provider))
        client.budget.clear_rejected_credentials()
        return client
    if client is not None:
        try:
            await client.close()   # fire-and-forget: the old session is being dropped anyway
        except Exception:
            pass
    return create()


@app.post("/api/settings")
async def save_settings(req: SaveSettingsRequest):
    """
    Persist API keys that were not provided via environment variables.

    Rules:
    • If a key is set in the environment it is immutable — the UI cannot
      override env-supplied secrets (source: 'env' in GET /api/settings).
    • A blank / missing field means "keep whatever is already saved".
    • After saving, both API clients are hot-reloaded in-memory so the new
      keys take effect immediately without a container restart.
    """
    global tpdb, stashdb

    keys_before = {provider: _effective_key(*_PROVIDER_KEYS[provider])[0] for provider in _PROVIDERS}
    settings = _load_settings()
    changed  = []          # API-key labels saved — surfaced in the UI toast
    removed  = []          # API-key labels cleared (F14) — separate toast
    dirty    = False       # whether anything (keys or prefs) needs persisting

    for field_name, env_var, settings_key, label, clear_field in [
        ("tpdb_api_key",    "TPDB_API_KEY",    "tpdb_api_key",    "TPDB",    "clear_tpdb"),
        ("stashdb_api_key", "STASHDB_API_KEY", "stashdb_api_key", "StashDB", "clear_stashdb"),
    ]:
        new_val = getattr(req, field_name)

        # Env var takes precedence — silently ignore UI attempts to change it.
        if os.getenv(env_var, "").strip():
            continue

        # Explicit clear (F14) wins over any pasted value in the same request —
        # removal is the deliberate action; a stray input must not survive it.
        if getattr(req, clear_field):
            if settings.pop(settings_key, None) is not None:
                removed.append(label)
                dirty = True
            continue

        if new_val:          # non-empty → update saved value
            settings[settings_key] = new_val
            changed.append(label)
            dirty = True
        # blank → leave existing saved value untouched

    # UI preferences (already whitelist-validated above). A blank/None value
    # means "leave unchanged"; only persist when it actually differs.
    for pref in ("locale", "theme", "embed_mode", "performer_order"):
        new_val = getattr(req, pref)
        if new_val and settings.get(pref) != new_val:
            settings[pref] = new_val
            dirty = True

    # F5: explicit tri-state boolean — False is a REAL value (turn the opt-in
    # off), so it can't ride the truthy prefs loop above.
    if (req.contribute_fingerprints is not None
            and settings.get("contribute_fingerprints") != req.contribute_fingerprints):
        settings["contribute_fingerprints"] = req.contribute_fingerprints
        dirty = True

    if req.second_source is not None and settings.get(SECOND_SOURCE) != req.second_source:
        settings[SECOND_SOURCE] = req.second_source
        dirty = True

    # Same tri-state handling for the clear-metadata toggle.
    # An int, so it cannot ride the truthy prefs loop (0 is not a valid value
    # anyway — the clamp floors it at 1). Clamped rather than rejected: a client
    # sending 99 gets the maximum, which is friendlier than a 422 for a knob.
    if req.embed_concurrency is not None:
        wanted = max(_EMBED_CONCURRENCY_MIN,
                     min(_EMBED_CONCURRENCY_MAX, int(req.embed_concurrency)))
        if settings.get("embed_concurrency") != wanted:
            settings["embed_concurrency"] = wanted
            dirty = True

    if req.provider_concurrency is not None:
        wanted = {**_provider_limits(), **{
            provider: max(provider_budget.LIMIT_MIN, min(provider_budget.LIMIT_MAX, limit))
            for provider, limit in req.provider_concurrency.items() if provider in _PROVIDERS}}
        if settings.get("provider_concurrency") != wanted:
            settings["provider_concurrency"] = wanted
            dirty = True

    if (req.clear_metadata is not None
            and settings.get("clear_metadata") != req.clear_metadata):
        settings["clear_metadata"] = req.clear_metadata
        dirty = True

    if dirty:
        _save_settings(settings)

    # A client whose key changed (or that has none yet) is made anew. The others
    # are kept, with their new limit, so a pause a provider asked for still holds;
    # a key they had rejected is tried again, since saving is the user saying so.
    tpdb = await _refreshed_client(tpdb, _effective_key(*_PROVIDER_KEYS["tpdb"])[0] != keys_before["tpdb"],
                                   _init_tpdb, "tpdb")
    stashdb = await _refreshed_client(stashdb, _effective_key(*_PROVIDER_KEYS["stashdb"])[0] != keys_before["stashdb"],
                                      _init_stashdb, "stashdb")

    _, tpdb_src    = _effective_key("TPDB_API_KEY",    "tpdb_api_key")
    _, stashdb_src = _effective_key("STASHDB_API_KEY", "stashdb_api_key")
    return {
        "ok":      True,
        "changed": changed,
        "removed": removed,
        "tpdb":    {"active": tpdb    is not None, "source": tpdb_src},
        "stashdb": {"active": stashdb is not None, "source": stashdb_src},
        "locale":  _effective_locale(),
        "theme":   _effective_theme(),
        "embed_mode": _effective_embed_mode(),
        "performer_order": _effective_performer_order(),
        "clear_metadata": _effective_clear_metadata(),
        "embed_concurrency": _effective_embed_concurrency(),
        "embed_concurrency_source": _embed_concurrency_source(),
        "provider_concurrency": _provider_limits(),
        "contribute_fingerprints": _load_settings().get("contribute_fingerprints") is True,
        # Opt-in, default off: ask the other provider about rows this one cannot resolve.
        SECOND_SOURCE: _load_settings().get(SECOND_SOURCE) is True,
        "second_source_counts": _second_source_counts(),
    }


@app.get("/api/provider-status")
async def provider_status():
    """Each provider's request budget: ready, waiting out a rate limit, or refusing a rejected key (R18)."""
    clients = {"tpdb": tpdb, "stashdb": stashdb}
    return {name: client.budget.status() if client is not None else {"state": provider_budget.STATE_NOT_CONFIGURED, "wait_seconds": 0}
            for name, client in clients.items()}


# ─── History Endpoints ─────────────────────────────────────────────────

@app.get("/api/history")
async def get_history(limit: int = Query(50, ge=1, le=500)):
    """
    Get rename history.
    """
    entries = history.get_recent(limit)
    # Group bookkeeping (F10): per group, how many members and which entry is
    # the primary (the video — first appended). Computed over the FULL history
    # so a group straddling the `limit` window still counts correctly.
    group_counts: dict[str, int] = {}
    group_primary: dict[str, str] = {}
    # Companions fold under the primary row, so after a partial revert that row
    # must keep its button or the rest of the group could never be retried.
    groups_with_work_left: set[str] = set()
    for e in history.entries:
        gid = e.group_id
        if gid and history.is_revertible(e):
            groups_with_work_left.add(gid)
        if gid and e.success and e.action in ("move", "copy", "hardlink", "symlink"):
            group_counts[gid] = group_counts.get(gid, 0) + 1
            group_primary.setdefault(gid, e.id)
    return {
        "entries": [
            {
                "id": e.id,
                "timestamp": e.timestamp,
                # A sidecar's old_path is its internal backup, so the row names the sidecar.
                "old_path": e.new_path if e.action in SIDECAR_ACTIONS else e.old_path,
                "new_path": e.new_path,
                "action": e.action,
                "success": e.success,
                "error": e.error,
                # Whether this row can be reverted (action + success). The actual
                # filesystem state is checked at revert time, so we don't stat
                # every path here (avoids 50 NAS stat calls per history open).
                "revertible": history.is_revertible(e) or e.group_id in groups_with_work_left,
                # Grouped rename info (F10): the UI folds companion rows into a
                # "+N companions" chip on the primary (video) row.
                "group_id": e.group_id,
                "group_primary": bool(e.group_id) and group_primary.get(e.group_id) == e.id,
                "companions": max(0, group_counts.get(e.group_id, 1) - 1) if e.group_id else 0,
            }
            for e in entries
        ]
    }


def _reconcile_catalog_after_revert(entry: HistoryEntry) -> None:
    """Keep the catalog on the file's real path once a revert has succeeded."""
    if entry.action in SIDECAR_ACTIONS:
        return
    if entry.action == "move":
        catalog.move_path(entry.new_path, entry.old_path)
        return
    catalog.forget(entry.new_path)


def _is_partial_group(results: list[tuple]) -> bool:
    outcomes = {ok for _, ok, _ in results}
    return outcomes == {True, False}


@app.post("/api/history/undo")
async def undo_rename():
    """
    Undo the last rename operation (most recent revertible *move*).
    Copies and links are never touched here; per-row Revert handles those.
    Paths are confined to the allowed roots before any filesystem change.
    """
    # to_thread: undoing a cross-filesystem move is a full file copy.
    entry, group_results = await asyncio.to_thread(
        history.undo_last, is_allowed=_is_allowed_path,
        on_reverted=_reconcile_catalog_after_revert, guard=_revert_guard)
    if entry is None and group_results:
        return {"success": False, "code": CODE_BUSY, "error": PATH_BUSY_MESSAGE}
    if entry:
        resp = {
            "success": True,
            "undone": {
                "old_path": entry.old_path,
                "new_path": entry.new_path,
            },
        }
        # Grouped rename (F10): report every member's outcome so the client can
        # say "3 files restored" instead of pretending it was one.
        if group_results is not None:
            resp["group"] = [
                {"new_path": p, "ok": ok, "code": code}
                for p, ok, code in group_results
            ]
            resp["partial"] = _is_partial_group(group_results)
        return resp
    else:
        return {
            "success": False,
            "error": "No operations to undo"
        }


# ── Saved review workspaces (R03) ────────────────────────────────────────────
# The page's review — scan results, matches, alternatives, edits, selection and
# order — saved so a refresh or restart does not throw it away.
_REVIEW_STATE_MAX_BYTES = 64 * 1024 * 1024
_REVIEW_NAME_MAX = 200
_REVIEW_ID_LENGTH = 32
REVIEW_STORE_MESSAGE = "Saved reviews are unavailable: their database could not be opened."
REVIEW_TOO_LARGE_MESSAGE = "This review is too large to save."
REVIEW_NOT_FOUND_MESSAGE = "This saved review no longer exists."
REVIEW_CONFLICT_CODE = "revision_conflict"


class ReviewState(BaseModel):
    scan_path: str = ""
    scan_paths: list[str] = []      # picked paths, each whole (A08)
    scanned_files: list[dict] = []
    selected_scanned: list[int] = []
    matched_results: list[dict] = []
    selected_matches: list[int] = []
    match_filter: str = "all"


class ReviewCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=_REVIEW_NAME_MAX)
    state: ReviewState


class ReviewSaveRequest(BaseModel):
    revision: int
    state: ReviewState


def _reviews() -> ReviewSessionStore:
    if _review_store is None:
        raise HTTPException(status_code=503, detail=REVIEW_STORE_MESSAGE)
    return _review_store


def _review_id(session_id: str) -> str:
    if len(session_id) != _REVIEW_ID_LENGTH or not session_id.isalnum():
        raise HTTPException(status_code=400, detail="Invalid review id")
    return session_id


def _review_state(state: ReviewState) -> dict:
    data = state.model_dump()
    if len(json.dumps(data)) > _REVIEW_STATE_MAX_BYTES:
        raise HTTPException(status_code=413, detail=REVIEW_TOO_LARGE_MESSAGE)
    return data


def _review_stale_paths(state: dict) -> list[str]:
    """Files of a saved review that are gone or no longer the version it was made
    for, so their saved decisions must not carry over. Paths outside the allowed
    folders are reported stale without being looked at."""
    entries = list(state.get("scanned_files") or [])
    entries += [result.get("original") or {} for result in state.get("matched_results") or []]
    stale: list[str] = []
    seen: set[str] = set()
    for entry in entries:
        path = entry.get("path")
        if not isinstance(path, str) or path in seen:
            continue
        seen.add(path)
        file_path = Path(path)
        if not _is_allowed_path(file_path) or not file_path.is_file() or _changed_since_scan(entry, file_path):
            stale.append(path)
    return stale


@app.get("/api/review-sessions")
async def list_review_sessions():
    return {"sessions": await asyncio.to_thread(_reviews().list)}


@app.post("/api/review-sessions")
async def create_review_session(request: ReviewCreateRequest):
    state = _review_state(request.state)
    return await asyncio.to_thread(_reviews().create, request.name.strip(), state)


@app.get("/api/review-sessions/{session_id}")
async def get_review_session(session_id: str):
    saved = await asyncio.to_thread(_reviews().get, _review_id(session_id))
    if saved is None:
        raise HTTPException(status_code=404, detail=REVIEW_NOT_FOUND_MESSAGE)
    saved["stale"] = await asyncio.to_thread(_review_stale_paths, saved["state"])
    return saved


@app.put("/api/review-sessions/{session_id}")
async def save_review_session(session_id: str, request: ReviewSaveRequest):
    state = _review_state(request.state)
    try:
        return await asyncio.to_thread(_reviews().save, _review_id(session_id), request.revision, state)
    except KeyError:
        raise HTTPException(status_code=404, detail=REVIEW_NOT_FOUND_MESSAGE)
    except RevisionConflict as conflict:
        raise HTTPException(status_code=409, detail={"code": REVIEW_CONFLICT_CODE, "current": conflict.current})


@app.delete("/api/review-sessions/{session_id}")
async def delete_review_session(session_id: str):
    if not await asyncio.to_thread(_reviews().delete, _review_id(session_id)):
        raise HTTPException(status_code=404, detail=REVIEW_NOT_FOUND_MESSAGE)
    return {"deleted": True}


# ── Watched folders and the review inbox (R02) ───────────────────────────────
# Arrivals in a watched folder wait in the inbox, once they have stopped
# changing, until the user reviews them. See app/core/watchers.py.
_WATCH_POLL_SECONDS = 30
_WATCH_STABLE_SECONDS = 60      # unchanged this long = finished arriving
_WATCH_MAX_FILES = 50_000       # per folder per poll
WATCH_STORE_MESSAGE = "Watched folders are unavailable: their database could not be opened."
WATCH_NOT_A_FOLDER_MESSAGE = "Not a folder that can be watched."
WATCH_UNKNOWN_MESSAGE = "This folder is not being watched."


class WatchRootRequest(BaseModel):
    path: str


class WatchPauseRequest(BaseModel):
    path: str
    paused: bool


class InboxClaimRequest(BaseModel):
    paths: list[str]


def _watches() -> WatchStore:
    if _watch_store is None:
        raise HTTPException(status_code=503, detail=WATCH_STORE_MESSAGE)
    return _watch_store


def _organized_paths(paths: list[str]) -> set[str]:
    """Files the app has already organized are not new arrivals (including its own renames)."""
    return {path for path, state in catalog.get_states(paths).items() if state["organized"]}


def _is_arrival_candidate(path: Path) -> bool:
    return path.suffix.lower() in VIDEO_EXTENSIONS


def _poll_watched_folders() -> None:
    for root in _watch_store.roots():
        # Folders are checked when added, but a restored archive can carry its own,
        # and walking one outside the allowed folders would list what is there (S3).
        if not _is_allowed_path(Path(root["path"])):
            continue
        try:
            poll_root(_watch_store, root, is_media=_is_arrival_candidate, organized=_organized_paths,
                      now=_time.time(), stable_seconds=_WATCH_STABLE_SECONDS, max_files=_WATCH_MAX_FILES)
        except (OSError, sqlite3.Error) as error:
            print(f"WARNING: could not check a watched folder: {error}")


_watch_task: Optional[asyncio.Task] = None


async def _watch_loop() -> None:
    while True:
        await asyncio.to_thread(_poll_watched_folders)
        await asyncio.sleep(_WATCH_POLL_SECONDS)


def _public_root(root: dict) -> dict:
    return {key: root[key] for key in ("path", "paused", "status", "checked_at", "inbox")}


@app.get("/api/watch")
async def watch_status():
    store = _watches()
    roots = await asyncio.to_thread(store.roots)
    return {"roots": [_public_root(root) for root in roots], "inbox": sum(root["inbox"] for root in roots)}


@app.post("/api/watch/roots")
async def add_watch_root(request: WatchRootRequest):
    store = _watches()
    root = Path(request.path).expanduser()
    if not _is_allowed_path(root):
        raise HTTPException(status_code=403, detail=FORBIDDEN_MESSAGE)
    root = root.resolve()
    device = root_device(root)
    if device is None or not _is_allowed_path(root):
        raise HTTPException(status_code=400, detail=WATCH_NOT_A_FOLDER_MESSAGE)
    await asyncio.to_thread(store.add_root, str(root), device, _time.time())
    await asyncio.to_thread(_poll_watched_folders)
    return await watch_status()


@app.post("/api/watch/roots/remove")
async def remove_watch_root(request: WatchRootRequest):
    if not await asyncio.to_thread(_watches().remove_root, request.path):
        raise HTTPException(status_code=404, detail=WATCH_UNKNOWN_MESSAGE)
    return await watch_status()


@app.post("/api/watch/roots/pause")
async def pause_watch_root(request: WatchPauseRequest):
    if not await asyncio.to_thread(_watches().set_paused, request.path, request.paused):
        raise HTTPException(status_code=404, detail=WATCH_UNKNOWN_MESSAGE)
    return await watch_status()


@app.get("/api/watch/inbox")
async def watch_inbox():
    return {"items": await asyncio.to_thread(_watches().inbox)}


@app.post("/api/watch/inbox/claim")
async def claim_inbox(request: InboxClaimRequest):
    claimed = await asyncio.to_thread(_watches().claim, request.paths, _time.time())
    return {"claimed": claimed}


@app.get("/api/operations/interrupted")
async def interrupted_operations():
    """What the last stop cut short, per file: completed, pending or uncertain."""
    if _operation_store is None:
        return {"operations": []}
    return {"operations": await asyncio.to_thread(_operation_store.interrupted_report)}


@app.post("/api/operations/interrupted/acknowledge", status_code=204)
async def acknowledge_interrupted_operations():
    if _operation_store is not None:
        await asyncio.to_thread(_operation_store.acknowledge_interrupted)


class RevertRequest(BaseModel):
    """Request body for /api/history/revert."""
    id: str


@app.post("/api/history/revert")
async def revert_history_entry(req: RevertRequest):
    """
    Revert a single history entry by id.

    A "move" is undone by moving the file back; "copy"/"hardlink"/"symlink" are
    undone by deleting the created file/link (the original is left untouched).
    Every path is validated against the allowed roots before any change.

    NOTE: embedded container metadata is NOT removed — that step is not reversible.
    NFO and poster writes are, through their own receipts. The UI states this.

    Returns {"success": bool, "code": str, "reverted"?: {...}} so the client can
    localise the outcome (codes: ok, not_revertible, already_reverted,
    source_exists, target_changed, source_missing, legacy_unverified, forbidden,
    busy, error). A group also carries per-file outcomes and `partial`, true when only
    some of its files came back.
    """
    entry = history.get_entry(req.id)
    if entry is None:
        raise HTTPException(status_code=404, detail="History entry not found")

    # Grouped rename (F10): reverting any member restores the WHOLE set —
    # video first, then companions — with per-file outcome codes.
    if entry.group_id:
        results = await asyncio.to_thread(
            history.revert_group, entry.group_id, is_allowed=_is_allowed_path,
            on_reverted=_reconcile_catalog_after_revert, guard=_revert_guard)
        any_ok = any(ok for _, ok, _ in results)
        # Representative code for the toast: ok when anything moved back,
        # otherwise the (common) blocking code, e.g. already_reverted.
        # A member still blocked says more than one already back in place.
        codes = sorted((code for _, ok, code in results if not ok),
                       key=lambda blocked: blocked == "already_reverted")
        code = "ok" if any_ok else (codes[0] if codes else "error")
        return {
            "success": any_ok,
            "code": code,
            "group": [
                {"new_path": p, "ok": ok, "code": c} for p, ok, c in results
            ],
            "partial": _is_partial_group(results),
        }

    ok, code = await asyncio.to_thread(
        history.revert_entry, entry, is_allowed=_is_allowed_path,
        on_reverted=_reconcile_catalog_after_revert, guard=_revert_guard)
    resp: dict = {"success": ok, "code": code}
    if ok:
        resp["reverted"] = {
            "old_path": entry.old_path,
            "new_path": entry.new_path,
            "action":   entry.action,
        }
    return resp


# ─── Browse Endpoint ───────────────────────────────────────────────────

# Default starting directory for the browse modal.
#   • Native (deb/AppImage): the user's home (AMM_HOME, set by Electron).
#   • Docker: "/" — resolved to the *virtual roots view* below (the list of
#     allowed mount points that exist), so users land on a picker of their
#     mounted folders instead of a hard-coded "/media" that may not be mounted.
_BROWSE_DEFAULT = os.getenv("AMM_HOME", os.path.expanduser("~")) if _AMM_NATIVE else "/"


def _existing_allowed_roots() -> list[Path]:
    """Allowed roots that currently exist as directories (Docker roots view).

    Best-effort and never raises — a dead/hung mount among ALLOWED_ROOTS must not
    break the whole picker, so per-root stat errors are swallowed.
    """
    found: list[Path] = []
    for r in ALLOWED_ROOTS:
        try:
            if r.is_dir():
                found.append(r)
        except OSError:
            continue
    return sorted(found, key=lambda p: str(p))


def _read_mount_points() -> Optional[list[Path]]:
    """Return every mount target from the container's mount table.

    Reads /proc/self/mountinfo (Linux/Docker). The mount-point field escapes
    special characters (space→\\040, tab→\\011, newline→\\012, backslash→\\134);
    we unescape them so paths with spaces resolve correctly. Returns None when
    the mount table can't be read (e.g. a non-Linux dev host) so callers can
    fall back to the static allowlist.
    """
    try:
        with open("/proc/self/mountinfo", "r", encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
    except OSError:
        return None

    points: list[Path] = []
    for line in lines:
        # Fields: mount_id parent_id major:minor root MOUNT_POINT options …
        # The mount point is always the 5th field, before the optional fields.
        parts = line.split(" ")
        if len(parts) < 5:
            continue
        mp = (parts[4]
              .replace("\\040", " ")
              .replace("\\011", "\t")
              .replace("\\012", "\n")
              .replace("\\134", "\\"))
        points.append(Path(mp))
    return points


def _browsable_roots() -> list[Path]:
    """Top-level entries for the Docker "/" virtual roots view.

    Lists only the media locations the user actually mounted into the container
    — derived from the real mount table and confined to ALLOWED_ROOTS — instead
    of every built-in root that merely exists as an (often empty) directory in
    the base image. So a user who mounts a single ``/mnt/NAS`` share sees just
    that, not a noisy /data /home /media /mnt /root /srv list.

    Falls back to the existing-allowed-roots behaviour when the mount table is
    unavailable or no media mount is detected, so the picker is never an empty
    dead-end (the user can still type a path or set AMM_EXTRA_ROOTS).
    """
    mounts = _read_mount_points()
    if mounts is None:
        return _existing_allowed_roots()

    data_dir = DATA_DIR.resolve()
    roots: set[Path] = set()
    for mp in mounts:
        try:
            rp = mp.resolve()
        except OSError:
            continue
        # Skip the filesystem root and the app's own persistent data volume —
        # neither is a media location the user wants to browse.
        if rp == Path("/") or rp == data_dir:
            continue
        # Confine to the allowlist (built-in roots + AMM_EXTRA_ROOTS); this also
        # drops system bind-mounts like /etc/hosts, /etc/resolv.conf, /proc, …
        if not _is_allowed_path(rp):
            continue
        try:
            if not rp.is_dir():
                continue
        except OSError:
            continue
        roots.add(rp)

    if not roots:
        return _existing_allowed_roots()
    return sorted(roots, key=lambda p: str(p))


@app.get("/api/browse")
def browse_directory(path: str = Query(None), show_hidden: bool = Query(False)):
    """
    Browse directories on the server.
    Returns list of subdirectories and files.

    Hidden entries (dot-files like .ssh, .cache, .config) are omitted unless
    ``show_hidden=true`` — this matches the scanner's dot-file policy and keeps
    the picker focused on real media instead of home-directory clutter. The
    ".." parent link is always shown.

    Plain ``def`` (see scan_directory): the iterdir()/stat() calls are blocking
    filesystem I/O with no awaits, so FastAPI runs this in its worker threadpool
    to keep the event loop responsive on slow mounts.
    """
    if path is None:
        path = _BROWSE_DEFAULT
    try:
        p = Path(path).resolve()

        # ── Virtual roots view (Docker) ─────────────────────────────────────
        # "/" is deliberately NOT an allowed root (we must never expose the whole
        # host filesystem), but the user still needs a top level to pick their
        # mounted folders from — otherwise browsing dead-ends at a 403 on "/" and
        # mounts like /mnt are only reachable by typing the path. So browsing "/"
        # returns ONLY the allowed roots that exist (the configured mounts). This
        # exposes nothing beyond what the allowlist already permits.
        # Native mode (AMM_NATIVE=1) skips this and lists "/" for real.
        if p == Path("/") and not _AMM_NATIVE:
            return {
                "path": "/",
                "is_root": True,
                "items": [
                    {"name": str(r), "path": str(r), "type": "directory", "size": 0}
                    for r in _browsable_roots()
                ],
            }

        # Security: reject anything outside the explicitly allowed mount points.
        # Native mode (AMM_NATIVE=1) allows any absolute path.
        if not _is_allowed_path(p):
            raise HTTPException(status_code=403, detail="Access denied to this path")

        if not p.exists():
            raise HTTPException(status_code=404, detail="Path does not exist")

        if not p.is_dir():
            raise HTTPException(status_code=400, detail="Path is not a directory")

        items = []

        # Parent (".." ) link. When the literal parent isn't browsable in Docker
        # (e.g. the parent of an allowed root, or a non-allowed ancestor like
        # /run for /run/media), point ".." at the virtual roots view ("/") so the
        # user can hop between mounts instead of hitting a 403.
        parent = p.parent
        if p == parent:
            parent_link = None                       # already at filesystem root
        elif _AMM_NATIVE or _is_allowed_path(parent):
            parent_link = str(parent)
        else:
            parent_link = "/"                        # → virtual roots view
        if parent_link is not None:
            items.append({
                "name": "..",
                "path": parent_link,
                "type": "directory",
                "size": 0,
            })

        # List directory contents. iterdir() on the directory itself can raise
        # PermissionError/OSError (e.g. /root is in the allowlist but mode 700
        # and the process isn't root, or a dead NAS mount) — surface that as a
        # clean 403/503 instead of a generic 500 from the catch-all below.
        try:
            entries = sorted(p.iterdir(), key=lambda x: (not x.is_dir(), _natural_key(x.name)))
        except PermissionError:
            raise HTTPException(status_code=403, detail="Permission denied for this directory")
        except OSError as e:
            raise HTTPException(status_code=503, detail=f"Cannot read directory: {e}")

        for item in entries:
            # Skip dot-files/dirs unless explicitly requested (UI "Show hidden").
            if not show_hidden and item.name.startswith('.'):
                continue
            try:
                items.append({
                    "name": item.name,
                    "path": str(item),
                    "type": "directory" if item.is_dir() else "file",
                    "size": item.stat().st_size if item.is_file() else 0,
                })
            except (PermissionError, OSError):
                continue

        return {
            "path": str(p),
            "items": items,
            "show_hidden": show_hidden,
        }

    except HTTPException:
        raise  # pass 403/404/400 through unchanged
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ─── Templates Endpoint ────────────────────────────────────────────────

@app.get("/api/templates")
async def get_templates():
    """
    Get available naming templates and the list of valid {placeholder} variables
    (so the UI can validate custom templates against the same canonical set the
    formatter uses).
    """
    return {"templates": TEMPLATES, "variables": sorted(TEMPLATE_VARS)}


# ─── Manual Editing & Thumbnails ───────────────────────────────────────

# Curated list of common adult content tags/genres
CURATED_TAGS = sorted([
    "69", "Amateur", "Anal", "Asian", "Ass Licking", "BDSM", "Big Ass",
    "Big Dick", "Big Tits", "Bikini", "Blonde", "Blowjob", "Bondage",
    "Brunette", "Casting", "Cheating", "Chubby", "Compilation", "Cougar",
    "Creampie", "Cumshot", "Curvy", "Deep Throat", "Dildo", "Dominant",
    "Double Penetration", "Ebony", "European", "Facesitting", "Facial",
    "Femdom", "Fetish", "Fingering", "Footjob", "Gangbang", "Glasses",
    "Granny", "Group Sex", "Handjob", "Hardcore", "High Heels", "Interracial",
    "Kissing", "Latex", "Latina", "Lesbian", "Lingerie", "Masturbation",
    "Mature", "MILF", "Natural Tits", "Nurse", "Office", "Oral",
    "Orgasm", "Orgy", "Outdoor", "Petite", "Piercing", "POV",
    "Public", "Redhead", "Rimjob", "Roleplay", "Secretary", "Sensual",
    "Skinny", "Small Tits", "Solo", "Softcore", "Squirting", "Step Fantasy",
    "Stockings", "Strapon", "Strip", "Submissive", "Taboo", "Tattoo",
    "Teen (18+)", "Threesome (FFM)", "Threesome (MMF)", "Titjob", "Toy",
    "Uniform", "Vibrator",
])


def _json_in_pieces(value, lock=None) -> str:
    """``json.dumps(value, ensure_ascii=False)``, character for character, made
    one top-level entry at a time.

    The serializer does not let any other thread run while it works, the event
    loop's included: one call over a 10,000-entry match cache stops every
    request for about 200 ms even when it runs in a worker thread. Entry by
    entry, the longest any thread waits is one entry.

    `lock` guards a value other threads change. It is held to list the entries
    and again for each one, never across them, so nothing waits for the whole
    text either. The text holds every entry there was at the start, under the
    name it had then, each as it is when its turn comes.
    """
    held = lock if lock is not None else nullcontext()

    def dumped(item) -> str:
        with held:
            return json.dumps(item, ensure_ascii=False)

    with held:
        keyed = isinstance(value, dict) and all(isinstance(key, str) for key in value)
        listed = isinstance(value, list)
        pairs = list(value.items()) if keyed else []
        items = list(value) if listed else []
    if keyed:
        return "{" + ", ".join([f"{dumped(key)}: {dumped(item)}" for key, item in pairs]) + "}"
    if listed:
        return "[" + ", ".join([dumped(item) for item in items]) + "]"
    return dumped(value)


class _JsonStore:
    """Thread-safe, in-memory-cached JSON file store with atomic writes.

    Replaces the old per-call ``_load_*``/``_save_*`` helpers that re-read and
    re-parsed the file on every request and rewrote the whole file on every
    change (the latter called from inside the concurrent match ``gather``).

    Properties:
      • The value is loaded once and cached, so request paths and match tasks
        no longer do blocking file reads on the event loop.
      • A single lock serialises every read-modify-write, so neither FastAPI's
        worker threadpool (sync endpoints) nor a future multi-thread setup can
        interleave an update or observe a half-written file.
      • Writes go through a temp file + ``os.replace`` so a crash can never
        leave a truncated/corrupt JSON file.
    Identical behaviour on every build target — pure stdlib, no platform code.
    """

    def __init__(self, path: Path, default_factory, private: bool = False):
        self._path = path
        self._default_factory = default_factory   # callable -> fresh default
        self._private = private                    # owner-only file (A10)
        self._lock = threading.RLock()             # guards the value in memory
        # One write of the file at a time. Taken before _lock, never while holding
        # it, and _lock is let go between entries: a reader waits for one entry of
        # a write, not for the write.
        self._write_lock = threading.Lock()
        self._cache = None                         # lazy-loaded
        # Set by mutate(defer=True): the in-memory value has moved ahead of the
        # file and someone must call flush(). See mutate() for why that exists.
        self._dirty = False
        # False when the file couldn't be read and no copy of it could be kept:
        # then nothing is ever written over it (A11).
        self._writable = True

    def _ensure_loaded_locked(self):
        """Load the file once. One that can't be used is copied aside before the
        store starts empty, so no write can erase what it held (A11)."""
        if self._cache is not None:
            return
        default = self._default_factory()
        self._cache = default
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError) as error:
            self._start_empty(f"it could not be read ({error})")
            return
        if not isinstance(data, type(default)):
            self._start_empty(f"it holds a {type(data).__name__}")
            return
        self._cache = data

    def _start_empty(self, reason: str) -> None:
        """Keep a copy of the unusable file, then save the empty store over it, so the
        next start finds a good file. Without a copy, the file is never written over."""
        self._writable = keep_unreadable_copy(self._path, f"{reason}, so the app starts it empty") is not None
        if self._writable:
            self._write_locked()

    def get(self):
        """Return a deep copy of the value (callers may freely mutate it)."""
        with self._lock:
            self._ensure_loaded_locked()
            return copy.deepcopy(self._cache)

    def get_key(self, key):
        """Return a deep copy of a single dict entry, or None.

        For dict-backed stores only. Avoids deep-copying the whole store on every
        lookup (important for a large match cache queried once per file).
        """
        with self._lock:
            self._ensure_loaded_locked()
            if isinstance(self._cache, dict):
                val = self._cache.get(key)
                return copy.deepcopy(val) if val is not None else None
            return None

    def mutate(self, fn, *, defer: bool = False) -> bool:
        """
        Run ``fn(cache)`` under the lock, mutating the cached object in place.
        If ``fn`` returns True the cache is persisted atomically.  ``fn`` may
        raise to reject the change.  Returns whether the value changed.

        ``defer=True`` records the change in memory and marks the store dirty
        WITHOUT writing, leaving the file to a later ``flush()``. This exists
        for one caller: the post-embed fingerprint rekey runs once per embedded
        file and rewrites the WHOLE match cache each time — measured at 109 ms
        with a full 50,000-entry cache (11.7 MB of JSON), i.e. ~22 s of pure
        serialisation across a 200-file batch. Readers are unaffected either
        way: get()/get_key() serve the in-memory value, so a deferred change is
        visible immediately and only the on-disk copy lags.

        ``fn`` must not save this store itself: the write would wait for a writer
        that is waiting for the lock ``fn`` runs under.
        """
        with self._lock:
            self._ensure_loaded_locked()
            changed = bool(fn(self._cache))
            self._dirty = self._dirty or changed
        if changed and not defer:
            self.flush()
        return changed

    def flush(self) -> bool:
        """Write the file if the value has moved ahead of it. No-op (and cheap)
        when it has not: a write by any caller saves everything pending, so two
        saves at once cost one write between them."""
        with self._write_lock:
            with self._lock:
                if not self._dirty:
                    return False
                # Cleared before the entries are listed: a change made from here on
                # sets it again, whether or not this write still catches it.
                self._dirty = False
            try:
                self._write_file(_json_in_pieces(self._cache, self._lock))
            except BaseException:
                self._dirty = True
                raise
            return True

    def _write_locked(self):
        """The write made while loading, when no other thread can have the value yet."""
        self._write_file(_json_in_pieces(self._cache))

    def _write_file(self, text: str) -> None:
        if not self._writable:
            print(f"WARNING: {self._path.name} is not saved: it could not be read and no copy of it could be kept.")
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = Path(str(self._path) + ".tmp")
        self._write_temporary(tmp, text)
        flush_to_disk(tmp)
        os.replace(tmp, self._path)

    def _write_temporary(self, tmp: Path, text: str) -> None:
        if not self._private:
            tmp.write_text(text, encoding="utf-8")
            return
        tmp.unlink(missing_ok=True)
        with create_private_file(tmp) as stream:
            stream.write(text.encode("utf-8"))


# Browser sessions (A16): kept in the data folder so they outlive a restart. The
# store holds hashes of the session ids, never the ids themselves. Each session
# also keeps a fingerprint of the token, which would let anyone who can read the
# file test guesses at a weak token, so it is owner-only.
_SESSIONS_FILE = DATA_DIR / "sessions.json"
_api_guard.sessions = _JsonStore(_SESSIONS_FILE, dict, private=True)

# Every browser signs in with the app's own password. The desktop
# app has its per-launch token instead, and a deployment that authenticates in front
# of the app (a reverse proxy with its own login) can turn the password off.
_PASSWORD_FILE = DATA_DIR / "password.json"
_login = login.PasswordLogin(_PASSWORD_FILE)
_api_guard.password_login = not _AMM_NATIVE and os.getenv("AMM_ALLOW_UNAUTHENTICATED", "0") != "1"
_api_guard.password_stamp = _login.stamp

# Copies of state files the app could not read, that the page has already reported (A11).
_unreadable_seen_store = _JsonStore(DATA_DIR / "unreadable_seen.json", list)


def _unreported_unreadable_copies() -> list[str]:
    seen = set(_unreadable_seen_store.get())
    return sorted(path.name for path in DATA_DIR.glob(f"*{UNREADABLE_COPY_MARK}*") if path.name not in seen)


@app.get("/api/state/unreadable")
async def unreadable_state_files():
    """State files that could not be read and were copied aside, not yet reported (A11)."""
    return {"copies": _unreported_unreadable_copies(), "folder": str(DATA_DIR)}


@app.post("/api/state/unreadable/acknowledge", status_code=204)
async def acknowledge_unreadable_state_files():
    reported = _unreported_unreadable_copies()

    def remember(seen: list) -> bool:
        seen.extend(reported)
        return bool(reported)
    _unreadable_seen_store.mutate(remember)


@app.on_event("startup")
async def _read_every_store():
    """Read each store now, so a damaged one is found before the page asks (A11)."""
    for store in (*_BACKUP_JSON_STORES.values(), _api_guard.sessions, _unreadable_seen_store):
        store.get()

USER_TAGS_FILE = DATA_DIR / "user_tags.json"
_user_tags_store = _JsonStore(USER_TAGS_FILE, list)

def _load_user_tags() -> list[str]:
    return _user_tags_store.get()

@app.get("/api/tags")
async def get_tags():
    """Return curated + user-created tags/genres, merged and sorted."""
    user_tags = _load_user_tags()
    merged = sorted(set(CURATED_TAGS) | set(user_tags))
    return {"tags": merged, "user_tags": user_tags}

_MAX_USER_TAGS = 500
_MAX_TAG_LEN   = 100


class AddTagRequest(BaseModel):
    tag: str

    @field_validator("tag")
    @classmethod
    def _validate_tag(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("Tag cannot be empty")
        if len(v) > _MAX_TAG_LEN:
            raise ValueError(f"Tag exceeds {_MAX_TAG_LEN} character limit")
        return v


@app.post("/api/tags")
async def add_user_tag(req: AddTagRequest):
    """Save a new user-created tag persistently."""
    class _LimitReached(Exception):
        pass

    def _add(tags: list) -> bool:
        if req.tag in tags:
            return False
        if len(tags) >= _MAX_USER_TAGS:
            raise _LimitReached()
        tags.append(req.tag)
        tags.sort()
        return True

    try:
        _user_tags_store.mutate(_add)
    except _LimitReached:
        raise HTTPException(status_code=400, detail=f"Tag limit ({_MAX_USER_TAGS}) reached")
    return {"ok": True, "tag": req.tag}

@app.delete("/api/tags/{tag}")
async def delete_user_tag(tag: str):
    """Remove a user-created tag."""
    def _delete(tags: list) -> bool:
        if tag not in tags:
            return False
        tags[:] = [t for t in tags if t != tag]   # mutate in place
        return True

    _user_tags_store.mutate(_delete)
    return {"ok": True}

KNOWN_SITES_FILE = DATA_DIR / "known_sites.json"
_known_sites_store = _JsonStore(KNOWN_SITES_FILE, list)

def _load_known_sites() -> list[dict]:
    return _known_sites_store.get()

def _add_known_site(name: str, network: str = "") -> None:
    """Register a single site if not already known (cached + atomic write).

    Safe to call from inside the concurrent match gather: the cached read means
    no per-call file I/O, and the lock + atomic write make the update safe.
    """
    if not name:
        return

    def _add(sites: list) -> bool:
        if any(s.get("name") == name for s in sites):
            return False
        sites.append({"name": name, "network": network})
        sites.sort(key=lambda s: s["name"].lower())
        _invalidate_site_index()   # F17: resolver index rebuilds lazily
        return True

    _known_sites_store.mutate(_add)

@app.get("/api/search-sites")
async def search_sites(q: str = Query(default="", min_length=0)):
    """Search TPDB for site/studio names. Empty q returns cached known sites."""
    q = q.strip()
    if not q:
        # Return locally known sites when field is first focused
        known = _load_known_sites()
        return {"sites": known}
    if not tpdb:
        raise HTTPException(status_code=503, detail="TPDB not configured")
    results = await tpdb.search_sites(q)
    sites = [{"id": s.id, "name": s.name, "network": s.network} for s in results]

    # Cache any new ones found in a SINGLE locked, atomic write (was one full
    # read-modify-write per result).  s.network is str|None from _parse_site().
    def _add_all(known: list) -> bool:
        existing = {s.get("name") for s in known}
        added = False
        for s in results:
            if s.name and s.name not in existing:
                known.append({"name": s.name, "network": s.network or ""})
                existing.add(s.name)
                added = True
        if added:
            known.sort(key=lambda x: x["name"].lower())
            _invalidate_site_index()   # F17
        return added

    _known_sites_store.mutate(_add_all)
    return {"sites": sites}


# ─── Persistent match cache / canonical-ID catalog (review item D3) ───────────
# Maps a file's content fingerprint (oshash, computed at scan) to its matched
# scene, so a re-scan/re-match reuses the result instead of recomputing pHash and
# re-querying the API (saving the most expensive work and API rate limit). Keyed
# by oshash, the entry survives renames/moves (content-stable). Entries:
#   { "<oshash>": {scene, source, confidence, match_method, user_confirmed,
#                  updated_at} }
# Stored as plain JSON in the already-secured DATA_DIR (same place as history),
# bounded so it can't grow without limit. No secrets, no platform code — behaves
# identically on Docker/deb/AppImage.
_MATCH_CACHE_FILE = DATA_DIR / "match_cache.json"
_match_cache_store = _JsonStore(_MATCH_CACHE_FILE, dict)
# Last-resort flush for exits that skip the FastAPI shutdown event (a plain
# interpreter exit, a CLI/script import). Never fires on SIGKILL — that window
# is the accepted risk of deferring: the rekey is lost and the file re-matches
# on the next scan.
atexit.register(_match_cache_store.flush)
# Per-field choices and locks (R05), keyed like the cache by content so they
# follow a file through renames; re-keyed with it after an embed. A user's
# choices, so never evicted. See app/core/metadata_merge.py.
_FIELD_CHOICES_FILE = DATA_DIR / "field_choices.json"
_field_store = _JsonStore(_FIELD_CHOICES_FILE, dict)
atexit.register(_field_store.flush)
try:
    _MATCH_CACHE_MAX = int(os.getenv("AMM_MATCH_CACHE_MAX", "50000"))
except ValueError:
    _MATCH_CACHE_MAX = 50000
if _MATCH_CACHE_MAX < 0:
    _MATCH_CACHE_MAX = 0   # 0 = unbounded


# ── A second source for rows the chosen one could not resolve ───────────────
# Off unless the user turns it on in Settings, and only when the other provider
# is configured. The counts say whether it earns its extra requests: how many
# files were asked about, how many it matched, and how many of those matches a
# person went on to confirm.
SECOND_SOURCE = "second_source"
SECOND_SOURCE_ASKED = "asked"
SECOND_SOURCE_MATCHED = "matched"
SECOND_SOURCE_CONFIRMED = "confirmed"
_SECOND_SOURCE_COUNTS = (SECOND_SOURCE_ASKED, SECOND_SOURCE_MATCHED, SECOND_SOURCE_CONFIRMED)
_second_source_stats = _JsonStore(DATA_DIR / "second_source.json", dict)
atexit.register(_second_source_stats.flush)


def _second_source_counts() -> dict:
    stored = _second_source_stats.get()
    return {name: int(stored.get(name) or 0) for name in _SECOND_SOURCE_COUNTS}


def _count_second_source(*names: str) -> None:
    """Add one to each named count. Written with the match cache, not per file."""
    def _apply(counts: dict) -> bool:
        for name in names:
            counts[name] = int(counts.get(name) or 0) + 1
        return True

    _second_source_stats.mutate(_apply, defer=True)


def _count_confirmed_second_source(existing: Optional[dict], confirmed: dict) -> None:
    """Count a confirmation of the very scene the second source suggested, once."""
    if not existing or not existing.get(SECOND_SOURCE) or existing.get("user_confirmed"):
        return
    if not confirmed.get("user_confirmed"):
        return
    suggested = _scene_identity(existing.get("scene"), existing.get("source"))
    if suggested == _scene_identity(confirmed.get("scene"), confirmed.get("source")):
        _count_second_source(SECOND_SOURCE_CONFIRMED)


def _scene_identity(scene: dict, source: str) -> dict:
    """Which scene a decision is about: its provider and that provider's id."""
    return {"source": str(source or ""), "scene_id": str((scene or {}).get("id") or "")}


# Bump when the parser, the scorer or the ranking changes what would be suggested:
# automatic entries made under other rules are then matched again. A person's
# confirmation is never an automatic entry, so it is kept.
MATCH_RULES_VERSION = 3
_EVIDENCE_FIELDS = ("filename", "performers", "site", "release_date", "scene_title",
                    "normalized_name", "clean_name", "duration_seconds", "search_text", "readings")


def _match_evidence(file_data: dict) -> str:
    """A digest of the file details a suggestion was ranked on, to tell when they change."""
    details = [file_data.get(name) for name in _EVIDENCE_FIELDS]
    details += [_recorded_scene_id(file_data, provider) for provider in _PROVIDERS]
    return hashlib.sha256(json.dumps(details, default=str).encode()).hexdigest()


def _make_cache_entry(scene: dict, source: str, confidence, match_method=None,
                      confirmed: bool = False, coverage=None,
                      match_fields=None, alternatives=None, fingerprint=None,
                      review_reasons=None, ranking=None, evidence=None,
                      second_source: bool = False) -> dict:
    entry = {
        "scene": scene,
        "source": source,
        "confidence": confidence,
        "match_method": match_method,
        "user_confirmed": confirmed,
        # Evidence coverage + fields (D7) so a cache hit shows the same "based on
        # …" note as a fresh match. Absent on legacy entries → handled on read.
        "coverage": coverage,
        "match_fields": match_fields or [],
        # The other candidates, so a cache hit offers the same choices.
        "alternatives": alternatives or [],
        # What a fingerprint hit rested on (F15). Absent on older entries, which
        # then show no more provenance than they recorded.
        "fingerprint": fingerprint,
        # Why a person should decide, and what the choice was ranked from.
        "review_reasons": review_reasons or [],
        "ranking": ranking,
        "rules": MATCH_RULES_VERSION,
        "evidence": evidence,
        # Found by the second source, after the chosen one found nothing.
        "second_source": second_source,
        "updated_at": _time.time(),
    }
    if confirmed:
        # A confirmation is about one scene. Keyed by content (the oshash), it
        # names the scene too, so it can never pass to a different one (F13).
        entry["decision"] = _scene_identity(scene, source)
    return entry


def _confirmed_decision(entry: Optional[dict]) -> Optional[dict]:
    """The scene this entry's user confirmed, when that is known and still its scene."""
    if not entry or not entry.get("user_confirmed") or not entry.get("decision"):
        return None
    if entry["decision"] != _scene_identity(entry.get("scene"), entry.get("source")):
        return None
    return entry["decision"]


def _bound_match_cache(cache: dict) -> None:
    """Evict the oldest NON-confirmed entries until within the cap (in place)."""
    cap = _MATCH_CACHE_MAX
    if not cap or len(cache) <= cap:
        return
    evictable = sorted(
        (k for k, v in cache.items() if not v.get("user_confirmed")),
        key=lambda k: cache[k].get("updated_at", 0),
    )
    i = 0
    while len(cache) > cap and i < len(evictable):
        del cache[evictable[i]]
        i += 1


def _match_cache_lookup(oshash: str, file_data: dict, source: str) -> Optional[dict]:
    """Return a match-result dict from the cache for this oshash, or None.

    A user's decision is the answer whichever provider was asked. An automatic
    result answers only for the provider that produced it, so a cached TPDB guess
    never stands in for a StashDB lookup, and one ranked under older rules or
    on other file details is not an answer at all: the file is matched again.
    """
    if not oshash:
        return None
    entry = _match_cache_store.get_key(oshash)
    if not entry or not entry.get("scene"):
        return None
    confirmed = _confirmed_decision(entry) is not None
    # Confirmed before decisions recorded their scene: it may have been carried
    # over from another scene by a re-match, so it is shown for checking.
    unverified = bool(entry.get("user_confirmed")) and not confirmed
    is_decision = confirmed or unverified
    if not is_decision and entry.get("source") != source:
        return None
    ranked_as_now = (entry.get("rules") == MATCH_RULES_VERSION
                     and entry.get("evidence") == _match_evidence(file_data))
    if not is_decision and not ranked_as_now:
        return None
    result = {
        "original": file_data,
        "match": entry["scene"],
        "confidence": entry.get("confidence", 0),
        "alternatives": entry.get("alternatives") or [],
        "match_method": "cache",
        "cached": True,
        "match_source": entry.get("source"),
        "fingerprint": entry.get("fingerprint"),
        "review_reasons": [] if confirmed else entry.get("review_reasons") or [],
        "ranking": entry.get("ranking"),
        "user_confirmed": confirmed,
        "coverage": entry.get("coverage"),
        "match_fields": entry.get("match_fields", []),
    }
    if unverified:
        result["confirmation_unverified"] = True
    if entry.get("second_source") and not is_decision:
        result[SECOND_SOURCE] = {"asked": entry.get("source"), "found": True}
    return result


def _match_cache_flush(updates: dict) -> None:
    """Persist a batch of match results in a SINGLE atomic write.

    A new confirmation always wins. An automatic result never touches a user's
    decision: for the same scene it only refreshes the stored copy and the
    decision stays; for a different scene the decision stays exactly as it was
    and the new scene is just this run's proposal. Called once per match run.
    """
    _field_store.flush()   # snapshots refreshed during this run (R05)
    _second_source_stats.flush()
    if not updates:
        return

    def _apply(cache: dict) -> bool:
        for oshash, entry in updates.items():
            existing = cache.get(oshash)
            decided = existing and existing.get("user_confirmed")
            if entry.get("user_confirmed") or not decided:
                _count_confirmed_second_source(existing, entry)
                cache[oshash] = entry
                continue
            same_scene = (_scene_identity(entry["scene"], entry["source"])
                          == _scene_identity(existing.get("scene"), existing.get("source")))
            if same_scene:
                cache[oshash] = {**entry, "user_confirmed": True,
                                 **({"decision": existing["decision"]} if existing.get("decision") else {})}
        _bound_match_cache(cache)
        return True

    _match_cache_store.mutate(_apply)


def _match_cache_confirm(oshash: str, scene: dict, source: str, confidence=100.0) -> None:
    """Mark a file's match as user-confirmed (manual edit / accepted rename).

    Best-effort: confirmed entries are trusted on the next scan and are never
    evicted by the size cap.
    """
    if not oshash or not scene:
        return

    def _apply(cache: dict) -> bool:
        existing = cache.get(oshash) or {}
        confirmed = _make_cache_entry(scene, source, confidence, confirmed=True,
                                      alternatives=existing.get("alternatives"))
        _count_confirmed_second_source(existing, confirmed)
        cache[oshash] = confirmed
        _bound_match_cache(cache)
        return True

    _match_cache_store.mutate(_apply)


def _match_cache_rekey(old_oshash: Optional[str], new_oshash: str, *,
                       delete_old: bool) -> None:
    """Duplicate a cache entry under a new content hash after an embed rewrote
    the file's bytes (F6), so fingerprint-keyed trust survives embedding.

    ``delete_old`` drops the old key when nothing can still carry the old bytes
    (rename action "move"); copy/hardlink sources and manual in-place saves
    keep it — a stale-but-unreachable entry is harmless, a wrongly deleted
    confirmation is not. No-op when the hashes match (e.g. an mkvpropedit edit
    that stayed outside the oshash head/tail windows) or the old key is absent.
    """
    if not old_oshash or not new_oshash or old_oshash == new_oshash:
        return

    def _apply(cache: dict) -> bool:
        entry = cache.get(old_oshash)
        if not entry:
            return False
        cache[new_oshash] = {**entry, "updated_at": _time.time()}
        if delete_old:
            del cache[old_oshash]
        _bound_match_cache(cache)
        return True

    def _move_choices(store: dict) -> bool:
        if old_oshash not in store:
            return False
        store[new_oshash] = store[old_oshash]
        if delete_old:
            del store[old_oshash]
        return True

    _field_store.mutate(_move_choices, defer=True)

    # Deferred: this runs once per embedded file and the whole cache is rewritten
    # on every write. _run_embed_phase / _run_manual_embed_job flush once the
    # batch finishes, and any confirm-match write flushes it as a side effect.
    # Accepted risk: a hard crash between here and that flush loses the rekey,
    # and the file simply re-matches on the next scan.
    _match_cache_store.mutate(_apply, defer=True)


# ── Learned performer aliases (F12) ──────────────────────────────────────────
# {normalized alias -> canonical API name}, learned from user-confirmed renames
# whose filename credited a performer under a name TPDB knows only as an alias.
# Same _JsonStore pattern as the other DATA_DIR stores; injected into the pure
# matcher as a resolver callable, so scoring stays unit-testable and None-safe.
_PERFORMER_ALIASES_FILE = DATA_DIR / "performer_aliases.json"
_performer_aliases_store = _JsonStore(_PERFORMER_ALIASES_FILE, dict)

# Learned site aliases (F17): {normalized filename token: canonical site}.
# Taught by user-confirmed renames whose filename site fuzzy-missed the scene
# site — the confirmed pair IS the evidence, no API calls. Seeded once with
# the four abbreviations that used to be hardcoded in matcher.py, so behavior
# is a strict superset of the old dict.
_SITE_ALIASES_FILE = DATA_DIR / "site_aliases.json"
_site_aliases_store = _JsonStore(_SITE_ALIASES_FILE, dict)

_LEGACY_SITE_ABBREVIATIONS = {
    "bg": "Brazzers", "rk": "Reality Kings", "ts": "TeamSkeet", "bang": "BangBros",
}


def _seed_site_aliases() -> None:
    """Migrate the retired matcher.py abbreviation dict into the store (once)."""
    def _apply(cache: dict) -> bool:
        changed = False
        for k, v in _LEGACY_SITE_ABBREVIATIONS.items():
            if k not in cache:
                cache[k] = v
                changed = True
        return changed
    _site_aliases_store.mutate(_apply)


_seed_site_aliases()

# Lazily-built lookup over known_sites.json: normalize(name) AND
# normalize(network) → canonical spelling. Invalidated whenever the known-sites
# store changes (_add_known_site / bulk add) so new matches teach immediately.
_site_index_cache: dict = {"index": None}


def _invalidate_site_index() -> None:
    _site_index_cache["index"] = None


def _site_lookup(name: str) -> Optional[str]:
    """Resolve a filename site token to a canonical site name (or None).

    Learned aliases win over the known-sites index — a user correction is
    stronger evidence than a spelling merely seen in past matches.
    """
    if not name:
        return None
    key = _perf_normalize(str(name))
    if not key:
        return None
    learned = _site_aliases_store.get_key(key)
    if learned:
        return learned
    idx = _site_index_cache["index"]
    if idx is None:
        idx = {}
        for s in _load_known_sites():
            n = str(s.get("name") or "")
            net = str(s.get("network") or "")
            if n:
                idx.setdefault(_perf_normalize(n), n)
            if net:
                idx.setdefault(_perf_normalize(net), net)
        _site_index_cache["index"] = idx
    return idx.get(key)


def _site_alias_learn(alias: str, canonical: str) -> None:
    """Persist one site alias→canonical mapping (validated, idempotent)."""
    key = _perf_normalize(str(alias or ""))
    canonical = str(canonical or "").strip()
    if (not key or not canonical or len(key) > 120 or len(canonical) > 200
            or key == _perf_normalize(canonical)):
        return

    def _apply(cache: dict) -> bool:
        if cache.get(key) == canonical:
            return False
        cache[key] = canonical
        return True

    _site_aliases_store.mutate(_apply)


# Performer portrait URLs (F7): {normalized name: image_url}, filled
# OPPORTUNISTICALLY from the search_performer results the alias learner
# already paid for — never a dedicated API call. Consumed by write_nfo as
# <actor><thumb>. Same DATA_DIR JSON-store pattern as the alias table.
_PERFORMER_IMAGES_FILE = DATA_DIR / "performer_images.json"
_performer_images_store = _JsonStore(_PERFORMER_IMAGES_FILE, dict)
_PERFORMER_IMAGES_MAX = 10000   # sanity cap — ~1 URL per performer ever seen
_PERFORMER_IMAGE_URL_MAX = 500
_PERFORMER_IMAGE_SCHEMES = ("http://", "https://")


def _usable_image_url(value) -> Optional[str]:
    """A portrait URL fit for an NFO: web text of sane length. Checked when stored and
    again when read, since a restored or hand-edited store can hold anything (S3)."""
    url = value.strip() if isinstance(value, str) else ""
    if not url or len(url) > _PERFORMER_IMAGE_URL_MAX or not url.lower().startswith(_PERFORMER_IMAGE_SCHEMES):
        return None
    return url


def _performer_image_lookup(name: str) -> Optional[str]:
    """Resolve a performer name to a stored portrait URL (or None)."""
    if not name:
        return None
    return _usable_image_url(_performer_images_store.get_key(_perf_normalize(str(name))))


def _performer_image_learn(name: str, image_url) -> None:
    """Persist one performer→portrait mapping (validated, capped, idempotent)."""
    key = _perf_normalize(str(name or ""))
    url = _usable_image_url(image_url)
    if not key or not url:
        return

    def _apply(cache: dict) -> bool:
        if cache.get(key) == url:
            return False
        if key not in cache and len(cache) >= _PERFORMER_IMAGES_MAX:
            return False
        cache[key] = url
        return True

    _performer_images_store.mutate(_apply)

# Per-run cap on TPDB performer lookups while learning — a 300-file confirmed
# batch must not fan out into hundreds of API calls.
_ALIAS_LEARN_MAX_LOOKUPS = 5


def _alias_lookup(name: str) -> Optional[str]:
    """Resolve a (filename) performer name to its learned canonical name."""
    if not name:
        return None
    return _performer_aliases_store.get_key(_perf_normalize(str(name)))


def _alias_learn(alias: str, canonical: str) -> None:
    """Persist one alias→canonical mapping (no-op for empty/identity pairs)."""
    key = _perf_normalize(str(alias or ""))
    canonical = str(canonical or "").strip()
    if not key or not canonical or key == _perf_normalize(canonical):
        return

    def _apply(cache: dict) -> bool:
        if cache.get(key) == canonical:
            return False
        cache[key] = canonical
        return True

    _performer_aliases_store.mutate(_apply)


def _maybe_submit_fingerprints(scene: dict, file_data: dict) -> int:
    """F5: schedule an OPT-IN fingerprint contribution for a user-confirmed
    StashDB match. Returns 1 when a background submission was scheduled, else 0
    (callers enforce a per-request cap with the sum).

    Hard gates, all must hold:
      • the "contribute_fingerprints" setting is EXPLICITLY True (default off —
        with the toggle off this function is a guaranteed no-op, zero traffic);
      • the scene is StashDB-sourced with a real UUID id;
      • the file has a validated 16-hex oshash;
      • a positive duration exists (the stash-box schema requires it).
    Only content hashes + duration ever leave the machine — never names/paths.
    """
    if _load_settings().get("contribute_fingerprints") is not True:
        return 0
    if stashdb is None or not isinstance(scene, dict):
        return 0
    if (scene.get("source") or "") != "stashdb":
        return 0
    scene_id = str(scene.get("id") or "")
    if not _UUID_RE.fullmatch(scene_id):
        return 0
    oshash = file_data.get("oshash")
    if not (isinstance(oshash, str) and re.fullmatch(r"[0-9a-f]{16}", oshash)):
        return 0
    duration = file_data.get("duration_seconds") or scene.get("duration")
    try:
        if not duration or float(duration) <= 0:
            return 0
    except (TypeError, ValueError):
        return 0
    phash = file_data.get("phash")
    if not (isinstance(phash, str) and _PHASH_FORMAT.fullmatch(phash)):
        phash = None
    asyncio.create_task(stashdb.submit_fingerprint(
        scene_id, oshash=oshash, phash=phash, duration=duration))
    return 1


def _seed_credit_aliases(scene: dict) -> None:
    """F6: learn alias→canonical pairs from StashDB per-scene credits — free.

    A credit's ``as`` is the alias the performer was credited under in THIS
    scene, so the pair needs no TPDB lookup. Only runs on confirmed matches
    (rename / confirm endpoints) — never on raw auto-matches — so a wrong
    auto-match can't poison the table. Values are length- and count-capped
    because /api/confirm-match scenes cross the API boundary.
    """
    credits = scene.get("performer_credits")
    if not isinstance(credits, list):
        return
    for credit in credits[:30]:
        if not isinstance(credit, dict):
            continue
        alias = credit.get("as")
        name = credit.get("name")
        if (isinstance(alias, str) and isinstance(name, str)
                and 0 < len(alias) <= 120 and 0 < len(name) <= 120):
            _alias_learn(alias, name)   # idempotent; identity pairs no-op


async def _learn_aliases(pairs: list) -> None:
    """Background task: learn alias→canonical mappings from confirmed matches.

    For each (filename_performers, api_performers) pair of a user-confirmed
    rename, take the filename names that scored <0.5 against EVERY API name and
    ask TPDB once whether that name is a known alias of one of the scene's
    performers — a strict bidirectional check (searched name in result aliases
    AND result canonical among the scene's performers) so junk can't be
    learned. Capped, best-effort, and silently disabled without a TPDB key.
    """
    if tpdb is None or not pairs:
        return
    lookups = 0
    try:
        for file_performers, api_performers in pairs:
            if lookups >= _ALIAS_LEARN_MAX_LOOKUPS:
                break
            if not file_performers or not api_performers:
                continue
            api_norm = {_perf_normalize(str(a)) for a in api_performers}
            for f_perf in file_performers:
                if lookups >= _ALIAS_LEARN_MAX_LOOKUPS:
                    break
                f_norm = _perf_normalize(str(f_perf))
                if not f_norm or _alias_lookup(f_perf):
                    continue  # empty or already learned
                best = max((_performer_pair_score(f_norm, a) for a in api_norm),
                           default=0.0)
                # Skip only CONFIDENT fuzzy matches. An exact-0.5 partial hit
                # (single shared name token, PARTIAL_NAME_SCORE) is precisely
                # the ambiguity a learned alias resolves, so it stays eligible.
                if best > _PARTIAL_NAME_SCORE:
                    continue
                lookups += 1
                results = await tpdb.search_performer(str(f_perf))
                for perf in results or []:
                    # F7: bank every portrait this already-paid-for lookup
                    # returned — write_nfo turns them into <actor><thumb>.
                    _performer_image_learn(perf.name, getattr(perf, "image_url", None))
                for perf in results or []:
                    name_norm = _perf_normalize(perf.name or "")
                    alias_hit = any(_perf_normalize(al) == f_norm
                                    for al in (perf.aliases or []))
                    if alias_hit and name_norm in api_norm:
                        _alias_learn(str(f_perf), perf.name)
                        print(f"INFO: learned performer alias: {f_perf!r} -> {perf.name!r}")
                        break
    except Exception as e:  # learning must never break a rename
        print(f"WARNING: alias learning failed: {e}")


class ConfirmMatchRequest(BaseModel):
    """Request body for /api/confirm-match (F3 — user picked an alternative)."""
    oshash: str
    scene: dict

    @field_validator("oshash")
    @classmethod
    def validate_oshash(cls, v: str) -> str:
        v = (v or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{16}", v):
            raise ValueError("oshash must be 16 hex characters")
        return v


@app.post("/api/confirm-match")
async def confirm_match(req: ConfirmMatchRequest):
    """Persist a user-picked scene as the confirmed match for a content hash (F3).

    Same trust level and store as the manual-save confirm: the entry is keyed by
    the file's oshash, flagged user_confirmed (never evicted, trusted by the
    next scan/match), and carries the scene's own provider source.
    """
    if not str(req.scene.get("title") or "").strip():
        raise HTTPException(status_code=400, detail="Scene must have a title")
    source = str(req.scene.get("source") or "manual").strip() or "manual"
    await asyncio.to_thread(_match_cache_confirm, req.oshash, req.scene, source)
    # F6: a user-picked scene is ground truth — seed its credit aliases too
    # (capped + validated inside; scene dicts here cross the API boundary).
    _seed_credit_aliases(req.scene)
    # F5 (OPT-IN, default off): a picked StashDB scene is a confirm — the
    # oshash comes from the validated request; duration from the scene.
    _maybe_submit_fingerprints(req.scene, {"oshash": req.oshash})
    return {"success": True}


class AddKnownSiteRequest(BaseModel):
    name: str
    network: str = ""

    @field_validator("name")
    @classmethod
    def _validate_name(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("Site name cannot be empty")
        if len(v) > 200:
            raise ValueError("Site name too long")
        return v

    @field_validator("network")
    @classmethod
    def _validate_network(cls, v: str) -> str:
        return v.strip()[:200]


@app.post("/api/known-sites")
async def add_known_site_manual(req: AddKnownSiteRequest):
    """Manually register a site name (called when user picks a site in manual edit)."""
    _add_known_site(req.name, req.network)
    return {"ok": True}


class ThumbnailRequest(BaseModel):
    file_path: str

    @field_validator("file_path")
    @classmethod
    def validate_file_path(cls, v: str) -> str:
        p = Path(v).resolve()
        if not _is_allowed_path(p):
            raise ValueError("Path is not in an allowed media directory")
        if p.suffix.lower() not in VIDEO_EXTENSIONS:
            raise ValueError("Not a video file")
        return str(p)


# The editor's picker shows small previews; the frame saved as a poster keeps the
# video's own resolution, cut from the middle to the 2:3 shape players show
# posters in. Both sides stay even, which JPEG chroma subsampling needs.
_THUMBNAIL_PREVIEW_WIDTH = 320
_THUMBNAIL_PREVIEW_NAME = "thumb_{index}.jpg"
_THUMBNAIL_POSTER_NAME = "poster_{index}.jpg"
_POSTER_CROP = "crop='min(iw,trunc(ih*2/3/2)*2)':'min(ih,trunc(iw*3/2/2)*2)'"


def _thumbnail_dir_for(file_path: Path) -> Path:
    """Collision-free thumbnail directory for one video (roadmap-2 F1).

    Keyed by stem PLUS an 8-char sha1 of the full path — two `scene.mp4` files
    in different folders previously shared (and overwrote) one directory. The
    hash is a path-bucketing key, not a security primitive. Shared by the
    extract endpoint and the manual-save selected-poster flow so the two can
    never diverge; the serve route needs no change (the client echoes whatever
    directory name the server handed out in `thumbnail_url`).
    """
    suffix = hashlib.sha1(str(file_path).encode("utf-8")).hexdigest()[:8]
    return DATA_DIR / "thumbnails" / f"{file_path.stem}-{suffix}"


@app.post("/api/extract-thumbnails")
def extract_thumbnails(request: ThumbnailRequest):
    """
    Extract multiple thumbnails from a video file using ffmpeg.
    Returns base64-encoded images for preview.

    Plain ``def`` on purpose: the body is one blocking ffprobe plus six
    blocking ffmpeg frame extractions (up to ~3 min worst-case on a huge file
    over NAS). As ``async def`` this ran ON the event loop and starved every
    other request — including /api/health, which is how Docker's HEALTHCHECK
    (10s timeout) flagged the container unhealthy during thumbnail extraction.
    FastAPI runs plain-def endpoints in its anyio worker threadpool instead.
    """
    file_path = Path(request.file_path)

    # Defense-in-depth (roadmap-2 F1): ThumbnailRequest.validate_file_path
    # already rejects non-allowed paths at the model layer (422), so this is
    # normally unreachable — it exists so a future model refactor can't silently
    # drop the allowlist for this endpoint.
    if not _is_allowed_path(file_path):
        raise HTTPException(status_code=403, detail="Path not in an allowed media directory")

    if not file_path.exists() or not file_path.is_file():
        raise HTTPException(status_code=404, detail="Video file not found")
    
    try:
        # Get video duration first
        probe_cmd = [
            ffprobe_path(), *LOCAL_INPUT_ONLY, "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            str(file_path)
        ]
        result = subprocess.run(probe_cmd, capture_output=True, text=True, timeout=10)
        duration = float(result.stdout.strip())
        
        # Generate 6 thumbnails at different timestamps
        thumbnail_dir = _thumbnail_dir_for(file_path)
        thumbnail_dir.mkdir(parents=True, exist_ok=True)
        
        # Extract thumbnails at 10%, 25%, 40%, 55%, 70%, 85% of duration
        percentages = [0.10, 0.25, 0.40, 0.55, 0.70, 0.85]
        
        def _extract_frame(job):
            """One ffmpeg seek+encode. Returns the thumbnail dict, or None if the
            frame could not be written (e.g. a timestamp past a truncated file)."""
            idx, pct = job
            timestamp = duration * pct
            thumb_path = thumbnail_dir / _THUMBNAIL_PREVIEW_NAME.format(index=idx)
            poster_path = thumbnail_dir / _THUMBNAIL_POSTER_NAME.format(index=idx)

            # One decode, two files: the preview and the full-size poster.
            ffmpeg_cmd = [
                ffmpeg_path(), *LOCAL_INPUT_ONLY, "-hide_banner", "-loglevel", "error", "-y",
                "-ss", str(timestamp),
                "-i", str(file_path),
                "-filter_complex",
                (f"[0:v:0]split=2[full][small];[small]scale={_THUMBNAIL_PREVIEW_WIDTH}:-1[preview];"
                 f"[full]{_POSTER_CROP}[poster]"),
                "-map", "[poster]", "-frames:v", "1", "-q:v", "2", str(poster_path),
                "-map", "[preview]", "-frames:v", "1", "-q:v", "2", str(thumb_path),
            ]

            subprocess.run(ffmpeg_cmd, capture_output=True, timeout=30, check=True)

            # Read and encode to base64
            if not thumb_path.exists():
                return None
            with open(thumb_path, "rb") as f:
                img_data = base64.b64encode(f.read()).decode('utf-8')
            return {
                "index": idx,
                "timestamp": round(timestamp, 2),
                "data": f"data:image/jpeg;base64,{img_data}",
                "path": str(thumb_path)
            }

        # Six independent seeks into the same file — each ffmpeg reads only the
        # region around its timestamp, so they overlap instead of queueing. The
        # user is watching this one (it runs when the manual editor opens), and
        # serially it cost six full seek+decode round trips.
        #
        # Executor.map preserves INPUT order, which the UI depends on (the
        # thumbnail grid renders the array as-is), and re-raises a worker's
        # exception on iteration — so a TimeoutExpired or CalledProcessError
        # still reaches the handlers below exactly as it did serially.
        with ThreadPoolExecutor(max_workers=len(percentages)) as pool:
            thumbnails = [t for t in pool.map(_extract_frame, enumerate(percentages))
                          if t is not None]
        
        return {
            "success": True,
            "file_path": str(file_path),
            "duration": round(duration, 2),
            "thumbnails": thumbnails
        }
        
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=500, detail="Thumbnail extraction timed out")
    except subprocess.CalledProcessError as e:
        raise HTTPException(status_code=500, detail=f"FFmpeg error: {e.stderr}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to extract thumbnails: {str(e)}")


# ─── Write-NFO endpoint ────────────────────────────────────────────────

class WriteNfoRequest(BaseModel):
    file_path: str
    scene_data: dict
    # Scan-entry fields for the file (duration_seconds/quality/video_format) so
    # a per-row "Write NFO" carries the same enrichment as a Phase-2 NFO (F5).
    # Optional — older clients simply produce an NFO without stream details.
    file_data: dict = {}

    @field_validator("file_path")
    @classmethod
    def validate_file_path(cls, v: str) -> str:
        p = Path(v).resolve()
        if not _is_allowed_path(p):
            raise ValueError("Path not in an allowed media directory")
        return str(p)


@app.post("/api/write-nfo")
async def write_nfo_endpoint(req: WriteNfoRequest):
    """
    Write (or overwrite) a Jellyfin/Plex-compatible NFO sidecar for a video
    that has already been matched but does not need renaming.

    The NFO is placed next to the video file with the same stem:
      /mnt/NAS/Folder/MyVideo.mp4  →  /mnt/NAS/Folder/MyVideo.nfo
    """
    file_path = Path(req.file_path)
    if not file_path.exists():
        raise HTTPException(status_code=404, detail=f"File not found: {file_path}")

    meta = {
        "title":        req.scene_data.get("title", ""),
        "site":         req.scene_data.get("site", ""),
        "performers":   req.scene_data.get("performers", []),
        "release_date": req.scene_data.get("release_date", ""),
        "tags":         req.scene_data.get("tags", []),
        "description":  req.scene_data.get("description", ""),
        # Provider id/source → <uniqueid> (F4). The scene dict carries "source".
        "id":           req.scene_data.get("id", ""),
        "source":       req.scene_data.get("source") or "tpdb",
        # NFO enrichment (F5) — mirrors the Phase-2 meta build in rename_files.
        "duration_seconds": req.file_data.get("duration_seconds") or req.scene_data.get("duration"),
        "network":      req.scene_data.get("network", ""),
        "quality":      req.file_data.get("quality", ""),
        "video_format": req.file_data.get("video_format", ""),
        # NFO round three (F7): provider page link + fanart backdrop.
        "url":          req.scene_data.get("url", ""),
        "fanart_url":   req.scene_data.get("fanart_url", ""),
    }
    nfo_path = file_path.with_suffix(".nfo")
    owner = uuid.uuid4().hex
    if not _path_claims.claim(owner, [file_path]):
        raise HTTPException(status_code=409, detail=PATH_BUSY_MESSAGE)
    try:
        identities_before = _read_identities((nfo_path,))
        try:
            write_nfo(file_path, meta)
        except ForeignSidecarLink as refused:
            raise HTTPException(status_code=409, detail=str(refused))
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"NFO write failed: {e}")
        history.record_rewrites(_rewrites_since(identities_before))
    finally:
        _path_claims.release(owner)

    return {"success": True, "nfo_path": str(nfo_path)}


# ─── Metadata embedding helper ──────────────────────────────────────────

# Detected quality label → video height for <streamdetails> (F5). Keys are
# lowercased detector tokens (QUALITY_PATTERN: 720p|1080p|2160p|4K|UHD).
# Unknown/unparseable labels are simply omitted from the NFO.
_NFO_QUALITY_HEIGHTS: dict[str, int] = {
    "720p": 720, "1080p": 1080, "2160p": 2160, "4k": 2160, "uhd": 2160,
}


def write_nfo(file_path: Path, metadata: dict) -> None:
    """
    Write a Jellyfin-compatible <video>.nfo sidecar next to the video file.
    Always overwrites, so there is exactly one NFO per video — never more.
    """
    import xml.etree.ElementTree as ET

    title        = metadata.get("title", "")
    site         = metadata.get("site", "")
    performers   = metadata.get("performers", [])
    release_date = metadata.get("release_date", "")
    tags         = metadata.get("tags", [])
    description  = metadata.get("description", "")
    # Provider linkage (F4): a scene id + its source ("tpdb"/"stashdb") become a
    # <uniqueid> so Jellyfin/Kodi can link back to the metadata provider. Skipped
    # for manual entries (id == "manual") and when no id is present.
    scene_id     = str(metadata.get("id") or "").strip()
    source       = (str(metadata.get("source") or "").strip() or "tpdb")
    # Relative filename of a poster image sitting next to the video (e.g.
    # "MyScene-poster.jpg"). When present, referenced from the NFO so
    # Jellyfin/Plex/Kodi display the chosen still. Empty → no poster refs.
    poster_path  = (metadata.get("poster_path") or "").strip()
    year         = release_date[:4] if release_date else ""
    # NFO enrichment (F5) — data AMM already had in memory at write time:
    # probed/API duration → <runtime> (whole minutes), parsed network → second
    # <studio> (Jellyfin merges multiple studio elements), detector quality/
    # video_format → <fileinfo><streamdetails><video>. All optional: files
    # without them omit the elements entirely (never a zero/empty tag).
    network      = (metadata.get("network") or "").strip()
    runtime_min  = 0
    try:
        runtime_min = int(float(metadata.get("duration_seconds") or 0) // 60)
    except (TypeError, ValueError):
        pass
    # Codec token normalised to player conventions: lowercase, dots stripped
    # ("H.264" → "h264"; "x265" stays "x265").
    codec        = (metadata.get("video_format") or "").strip().lower().replace(".", "")
    height       = _NFO_QUALITY_HEIGHTS.get((metadata.get("quality") or "").strip().lower())
    # NFO round three (F7): provider page link + fanart backdrop. Both are
    # plain REFERENCES — AMM never downloads fanart itself, players fetch it
    # (so AMM_FETCH_POSTERS=0 zero-egress deployments stay zero-egress).
    scene_url    = (metadata.get("url") or "").strip()
    fanart_url   = (metadata.get("fanart_url") or "").strip()

    root = ET.Element("movie")
    ET.SubElement(root, "title").text         = title
    ET.SubElement(root, "originaltitle").text  = title
    ET.SubElement(root, "sorttitle").text      = title
    if year:
        ET.SubElement(root, "year").text       = year
    if release_date:
        ET.SubElement(root, "releasedate").text = release_date
        ET.SubElement(root, "premiered").text   = release_date
    if site:
        ET.SubElement(root, "studio").text     = site
    # Network as a second <studio> — case-insensitive compare so "VIXEN" vs
    # "Vixen" never produces a duplicate entry.
    if network and network.lower() != site.lower():
        ET.SubElement(root, "studio").text     = network
    if runtime_min > 0:
        ET.SubElement(root, "runtime").text    = str(runtime_min)
    if description:
        ET.SubElement(root, "plot").text       = description
        ET.SubElement(root, "outline").text    = description
    # Provider id → <uniqueid type="tpdb|stashdb" default="true">. Skip the
    # sentinel "manual" id (not a real provider reference).
    if scene_id and scene_id.lower() != "manual":
        ET.SubElement(root, "uniqueid",
                      {"type": source, "default": "true"}).text = scene_id
    ET.SubElement(root, "genre").text          = "Adult"
    # One <genre> per scene tag (in addition to the base "Adult"), so players can
    # browse by genre. Tags still also appear as <tag> below.
    for tag in tags:
        ET.SubElement(root, "genre").text      = tag
    # Poster references. <thumb> is Kodi's classic form; <art><poster> is the
    # Jellyfin/Kodi-v17+ form — writing both maximises player compatibility. The
    # value is a plain relative filename, resolved by the player next to the NFO.
    if poster_path:
        ET.SubElement(root, "thumb", {"aspect": "poster"}).text = poster_path
        art = ET.SubElement(root, "art")
        ET.SubElement(art, "poster").text = poster_path
    # Provider page link (F7) — Kodi/Jellyfin's standard <url> element.
    if scene_url:
        ET.SubElement(root, "url").text = scene_url
    # Fanart backdrop (F7) — remote-URL form; the player fetches it, AMM never
    # does. Omitted entirely when the scene has no distinct backdrop image.
    if fanart_url:
        fanart_el = ET.SubElement(root, "fanart")
        ET.SubElement(fanart_el, "thumb").text = fanart_url
    for tag in tags:
        ET.SubElement(root, "tag").text        = tag
    for performer in performers:
        actor_el = ET.SubElement(root, "actor")
        ET.SubElement(actor_el, "name").text   = performer
        # Actor portrait (F7) — only when the alias learner already banked one;
        # name-only actors stay exactly as before.
        actor_thumb = _performer_image_lookup(performer)
        if actor_thumb:
            ET.SubElement(actor_el, "thumb").text = actor_thumb

    # Stream details (F5) — what Jellyfin/Kodi use for resolution/codec badges
    # and filtering. Only written when at least one field is known.
    if codec or height:
        fileinfo = ET.SubElement(root, "fileinfo")
        stream   = ET.SubElement(fileinfo, "streamdetails")
        video    = ET.SubElement(stream, "video")
        if codec:
            ET.SubElement(video, "codec").text  = codec
        if height:
            ET.SubElement(video, "height").text = str(height)

    metadata_patch.drop_invalid_xml_characters(root)
    tree = ET.ElementTree(root)
    ET.indent(tree, space="  ")
    nfo_path = file_path.with_suffix(".nfo")
    document = io.StringIO()
    document.write('<?xml version="1.0" encoding="UTF-8"?>\n')
    tree.write(document, encoding="unicode", xml_declaration=False)
    _write_sidecar(nfo_path, document.getvalue().encode("utf-8"))


# Stall watchdog for the FFmpeg remux. FFmpeg writes a ``-progress`` block as it
# muxes, so silence means the process is WEDGED (hung mount, dead pipe) — not
# slow. The wall-clock cap this replaced (300 s + 180 s/GB) could not tell those
# apart: it implied a sustained ~5.7 MB/s per job, while a NAS shared by several
# parallel remuxes delivers a fraction of that, so healthy multi-GB files that
# were streaming the whole time got killed minutes from the finish line.
_SECONDS_PER_HOUR = 3600.0
_FFMPEG_STALL_LIMIT = 300.0                    # no progress for 5 min → dead
_FFMPEG_STALL_POLL = 5.0                       # watchdog tick
_FFMPEG_MAX_RUNTIME = 6 * _SECONDS_PER_HOUR    # backstop for a runaway inchworm


async def _run_ffmpeg_with_progress(cmd: list,
                                    on_pct=None, duration: Optional[float] = None,
                                    total_bytes: Optional[int] = None
                                    ) -> tuple[Optional[int], str]:
    """Run an ffmpeg command, streaming its ``-progress pipe:1`` feed.

    Returns (returncode, stderr_text). A ``returncode`` of None means the
    watchdog killed the process, and the second element carries the reason —
    the process is killed only when it STALLS or blows the absolute ceiling,
    never for being slow, since "slow" is the normal state of a multi-GB remux
    over a contended NAS.

    ``on_pct`` receives 0..1 fractions — REAL progress reported by the
    muxer itself, never a timer. Two measured sources, in preference order:

      • ``duration`` (seconds): fraction = live ``out_time_us`` / duration.
        Preferred — presentation time is linear regardless of bitrate, so a
        VBR file's bar advances evenly.
      • ``total_bytes``: fraction = live ``total_size`` / total_bytes. Used
        only when the duration probe came back empty (F3) — ffprobe timing out
        on a sleeping NAS mount, a missing binary, or a header without a
        duration. For ``-codec copy`` the output tracks the input closely
        (measured: 69,132,082 → 69,129,362 bytes, 0.004%), but "closely" is not
        "exactly", so this branch is capped below 1.0: the bar must never claim
        a completion the process has not reported.

    stdout (progress lines) and stderr (errors) are read concurrently so
    neither pipe can fill up and deadlock the process.
    """
    proc = await child_processes.spawn(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    # Byte ratio is the fallback only — if a duration is known it wins outright.
    _use_bytes = bool(on_pct) and not duration and bool(total_bytes)
    started = _time.monotonic()
    last_activity = started

    async def _read_progress():
        nonlocal last_activity
        while True:
            line = await proc.stdout.readline()
            if not line:
                return
            # ANY progress line is proof of life — including the ones the bar
            # ignores, and the ones nobody reads when on_pct is None.
            last_activity = _time.monotonic()
            if on_pct and duration and line.startswith(b"out_time_us="):
                try:
                    us = int(line.split(b"=", 1)[1])
                    on_pct(max(0.0, min(1.0, (us / 1_000_000) / duration)))
                except ValueError:
                    pass
            elif _use_bytes and line.startswith(b"total_size="):
                # ffmpeg prints "N/A" before the first packet is muxed; int()
                # raises and the sample is skipped, exactly like the branch above.
                try:
                    written = int(line.split(b"=", 1)[1])
                    on_pct(max(0.0, min(0.99, written / total_bytes)))
                except ValueError:
                    pass

    async def _read_stderr():
        return await proc.stderr.read()

    def _kill_reason(now: float) -> Optional[str]:
        stalled_for = now - last_activity
        if stalled_for >= _FFMPEG_STALL_LIMIT:
            return f"no progress for {int(stalled_for)}s"
        if now - started >= _FFMPEG_MAX_RUNTIME:
            return f"still running after {int((now - started) / _SECONDS_PER_HOUR)}h"
        return None

    work = asyncio.gather(_read_progress(), _read_stderr(), proc.wait())
    while True:
        finished, _pending = await asyncio.wait({work}, timeout=_FFMPEG_STALL_POLL)
        if finished:
            break
        reason = _kill_reason(_time.monotonic())
        if not reason:
            continue
        proc.kill()
        # Cancel the readers rather than waiting for EOF: a killed process can
        # leave the pipes open in a forked child, and the reason for stopping is
        # already known — nothing downstream wants this process's stderr. Not
        # even proc.wait() is awaited here: asyncio resolves it only once the
        # pipes close too, which is the very thing that may never happen. The
        # child watcher reaps the process either way.
        work.cancel()
        await asyncio.gather(work, return_exceptions=True)
        return None, reason

    _, stderr_data, _ = work.result()
    return proc.returncode, stderr_data.decode(errors="replace").strip()


# Copy-back progress sampling interval. The loop below WAITS ON THE COPY and
# uses this only as the sampling timeout, so a finished copy returns instantly;
# sleeping the interval instead put a hard floor under every embed — measured at
# 501 ms for a 448 KB file whose copy takes ~0 ms, and 502 ms for a 161 MB one
# that takes ~30 ms, which is 500 ms × every file in a batch. The client polls
# embed status at 1 Hz, so sampling at 5 Hz is already finer than anything the
# UI can show; it exists to keep the bar smooth on multi-GB NAS copies.
_COPY_PROGRESS_POLL_S = 0.2


async def _copy_with_progress(src: Path, dst: Path, on_pct=None) -> None:
    """DATA copy (shutil.copyfile) in a worker thread while the async side
    polls the destination's byte count — REAL copy-back progress. Data only:
    shutil.copy2's copystat step routinely fails on SMB/CIFS mounts — after the
    bytes had already landed — which used to throw the whole copy into a
    progress-less re-copy fallback (bars frozen at ~50%, double I/O). Attributes
    are also wrong to take from ``src`` here: it is a private staging file, and
    the commit copies them from the original instead. Raises on copy failure."""
    total = await asyncio.to_thread(lambda: src.stat().st_size)
    task = asyncio.create_task(asyncio.to_thread(shutil.copyfile, str(src), str(dst)))
    try:
        while True:
            # Waits on the COPY, not on a timer: returns the moment the copy
            # lands, and only falls through to a progress sample when it is
            # still running. Same discipline as _run_ffmpeg_with_progress.
            finished, _pending = await asyncio.wait({task},
                                                    timeout=_COPY_PROGRESS_POLL_S)
            if finished:
                break
            if on_pct and total:
                try:
                    done_b = await asyncio.to_thread(lambda: dst.stat().st_size)
                except OSError:
                    done_b = 0
                on_pct(max(0.0, min(1.0, done_b / total)))
    finally:
        await task   # propagate DATA copy errors to the caller
    if on_pct:
        on_pct(1.0)


# ── Staging admission control ────────────────────────────────────────────────
# A remux holds a source-sized work file in _EMBED_STAGING_DIR for the whole
# pass AND the copy-back, so N parallel jobs need N × filesize of staging. When
# staging is a fixed-size tmpfs (the AMM_EMBED_STAGING RAM-disk setup) an
# oversubscribed batch used to die MID-REMUX with a raw muxer ENOSPC, after the
# NAS reads had already been spent. Jobs now claim their bytes before starting
# and wait for a slot, so oversubscription costs time instead of work.
_BYTES_PER_GB = 1024 ** 3
_STAGING_MARGIN = 1.05        # -codec copy output ≈ input; 5 % covers muxer overhead
_STAGING_WAIT_POLL = 15.0     # seconds between re-checks while waiting for room
_STAGING_WAIT_MAX = 600.0     # stop waiting after 10 min and report it
_staging_claimed_bytes = 0    # bytes promised to remuxes that are running now


def _staging_claim_for(size_bytes: int) -> int:
    """Bytes one remux of ``size_bytes`` reserves in staging (claim == release)."""
    return int(size_bytes * _STAGING_MARGIN)


def _staging_free_bytes() -> Optional[int]:
    """Free bytes in the staging dir, or None if it can't be measured (blocking)."""
    try:
        stat = os.statvfs(_EMBED_STAGING_DIR)
        return stat.f_bavail * stat.f_frsize
    except OSError:
        return None


async def _claim_staging_space(needed_bytes: Optional[int],
                               stage_cb=None) -> Optional[str]:
    """Reserve staging room for one remux. Returns None once claimed, else why not.

    Waits while other in-flight remuxes drain, because a full staging dir is
    normally transient — the jobs ahead only have to finish their copy-back. A
    file that cannot fit even in an *idle* staging dir is a configuration
    problem, not congestion, so that case fails immediately with the numbers.

    An unknown source size (stat failed) or an unreadable staging dir is
    admitted unclaimed: a size we can't read is a size we can't budget, and
    refusing the job would be a regression over the previous behaviour.
    """
    global _staging_claimed_bytes
    if not needed_bytes:
        return None
    claim = _staging_claim_for(needed_bytes)
    waited = 0.0
    while True:
        free = await asyncio.to_thread(_staging_free_bytes)
        if free is None:
            return None
        # ponytail: free already excludes what running jobs have written so far,
        # so adding their full claims double-counts — deliberately conservative
        # (waits a little early, never overcommits). Track written-vs-claimed
        # per job only if staging ever sits idle while jobs queue.
        if claim + _staging_claimed_bytes <= free:
            _staging_claimed_bytes += claim
            return None
        if _staging_claimed_bytes == 0:
            return (f"staging too small: this file needs "
                    f"{claim / _BYTES_PER_GB:.1f} GB and {_EMBED_STAGING_DIR} has "
                    f"{free / _BYTES_PER_GB:.1f} GB free — enlarge it "
                    f"(AMM_EMBED_STAGING) or lower AMM_EMBED_CONCURRENCY")
        if waited >= _STAGING_WAIT_MAX:
            return (f"staging still full after {int(waited)}s: this file needs "
                    f"{claim / _BYTES_PER_GB:.1f} GB, {_EMBED_STAGING_DIR} has "
                    f"{free / _BYTES_PER_GB:.1f} GB free — lower "
                    f"AMM_EMBED_CONCURRENCY or enlarge staging")
        # Only now is this a WAIT. Reported here rather than on entry because
        # the common case claims on the first pass and never queues at all —
        # flagging "waiting" up front would show a queue that does not exist.
        if stage_cb:
            stage_cb(_STAGE_WAITING)
        await asyncio.sleep(_STAGING_WAIT_POLL)
        waited += _STAGING_WAIT_POLL


def _release_staging_space(needed_bytes: Optional[int]) -> None:
    """Hand back the claim taken by _claim_staging_space (never below zero)."""
    global _staging_claimed_bytes
    if not needed_bytes:
        return
    _staging_claimed_bytes = max(
        0, _staging_claimed_bytes - _staging_claim_for(needed_bytes))


async def embed_metadata(file_path: Path, metadata: dict,
                         progress_cb=None, stage_cb=None) -> tuple[bool, str]:
    """
    Embed metadata into a video file using FFmpeg -codec copy (fast, no re-encode).
    Uses a temp file to avoid corrupting the original on failure.

    Only reached for a container _container_write_problem accepted.

    This half owns STAGING ADMISSION — the remux needs room for a full copy of
    the source, so the job claims those bytes up front and waits for a slot
    rather than discovering a full staging dir halfway through the rewrite.
    _embed_metadata_staged does the work once the claim is granted.

    Mapping:
        title       → title tag
        performers  → artist tag  (comma-separated)
        site        → album tag
        release_date→ date tag
        tags        → comment tag (comma-separated)
        description → description + synopsis tags
    """
    ext = file_path.suffix.lower()

    # Source size, stat'ed ONCE and off the loop (a stat on a sleeping NAS mount
    # must not block the event loop — F1 discipline). Feeds the staging claim
    # here and the F3 byte-ratio progress fallback further down.
    def _src_size() -> Optional[int]:
        try:
            return file_path.stat().st_size
        except OSError:
            return None
    src_bytes = await asyncio.to_thread(_src_size)

    admission_error = await _claim_staging_space(src_bytes, stage_cb)
    if admission_error:
        return False, admission_error
    try:
        return await _embed_metadata_staged(file_path, metadata, ext,
                                            src_bytes, progress_cb, stage_cb)
    finally:
        _release_staging_space(src_bytes)


async def _embed_metadata_staged(file_path: Path, metadata: dict, ext: str,
                                 src_bytes: Optional[int],
                                 progress_cb=None,
                                 stage_cb=None) -> tuple[bool, str]:
    """The remux itself, with staging space already claimed for ``src_bytes``.

    Three-phase commit: remux into local staging → copy to a NAS-side temp in
    the destination directory → atomic replace. The original is untouched until
    that final step, so every failure path above leaves it exactly as it was.
    """
    # Resolve the output suffix (same container where safe; remapped otherwise).
    out_suffix = FFMPEG_OUT_SUFFIX.get(ext, ext)

    # Phase 1 — FFmpeg writes to the local staging dir (_EMBED_STAGING_DIR),
    # which lives on the Docker named volume (/data), NOT on the NAS/FUSE mount.
    # Benefits:
    #   • FFmpeg I/O is local-disk speed; NAS bandwidth is only used for the
    #     final verified copy-back, not for the entire re-mux pass.
    #   • No work files ever appear in the user's media library.
    #   • The original file is not touched until the final atomic replace.
    #   • A crash leaves stale files in staging, reclaimed on next start.
    tmp_path: Optional[Path] = None
    tmp_fd, tmp_str = tempfile.mkstemp(
        prefix=WORK_FILE_PREFIX, suffix=out_suffix, dir=_EMBED_STAGING_DIR)
    os.close(tmp_fd)
    tmp_path = Path(tmp_str)

    # Two-phase accurate progress (queue-panel underline bar): remux 0–50%,
    # NAS copy-back 50–100%. Both halves report MEASURED numbers only.
    #
    # F3 — the remux half has two possible measurements, in preference order:
    # presentation time (out_time / duration) when the duration probes, byte
    # ratio (total_size / source size) when it does not. The probe returns None
    # for real, routine reasons — ffprobe hitting its 8 s timeout on a sleeping
    # NAS mount, a header without a duration — and the remux is the LONG phase,
    # so "no duration" used to mean a spinner and nothing else for the entire
    # rewrite. Only when neither measurement exists does the remux stay silent
    # and the copy-back take the whole 0–100 range, rather than lying at 50%.
    # The scan already probed this file and the value rode along in `metadata`;
    # only fall back to a fresh probe when nothing upstream knew it (manual
    # rename with no scan entry, or AMM_SCAN_PROBE_DURATION=0 with no API match).
    duration = _known_duration(metadata)
    if duration is None and progress_cb:
        duration = await asyncio.to_thread(_probe_duration_seconds, file_path)
    _w_remux = 0.5 if (duration or src_bytes) else 0.0
    def _remux_pct(p):
        if progress_cb and _w_remux:
            progress_cb(p * _w_remux)
    def _copy_pct(p):
        if progress_cb:
            progress_cb(_w_remux + p * (1.0 - _w_remux))

    try:
        # The commit must only ever replace the file this remux read.
        source_identity = FileIdentity.of(await asyncio.to_thread(os.lstat, file_path))
        inventory = await asyncio.to_thread(_read_stream_inventory, file_path)
        if inventory is None:
            tmp_path.unlink(missing_ok=True)
            return False, _STREAMS_UNREADABLE_MESSAGE
        # Staging is claimed and the probe is done — the remux starts here. This
        # also ends any _STAGE_WAITING the admission step reported.
        if stage_cb:
            stage_cb(_STAGE_MUXING)
        cmd = [
            ffmpeg_path(), *LOCAL_INPUT_ONLY, "-hide_banner", "-loglevel", "error", "-y",
            "-progress", "pipe:1", "-nostats",
            "-i", str(file_path),
            *remux_stream_arguments(inventory, out_suffix),
            "-codec", "copy",
        ]
        # "clear metadata" (Settings, default off): start from a blank slate
        # instead of merging over the file's existing tags — for files that
        # arrived with wrong/dated embedded metadata.
        if _effective_clear_metadata():
            cmd.extend(await asyncio.to_thread(_clear_global_tags_args, file_path))
        else:
            cmd.extend(["-map_metadata", "0"])

        # Shared field→tag mapping (also used by the mkvpropedit / AtomicParsley
        # writers) so embedded metadata is identical whichever strategy runs.
        cmd.extend(ffmpeg_metadata_args(metadata))

        cmd.append(str(tmp_path))

        returncode, stderr_text = await _run_ffmpeg_with_progress(
            cmd, on_pct=_remux_pct, duration=duration, total_bytes=src_bytes)
        if returncode is None:
            tmp_path.unlink(missing_ok=True)
            return False, f"FFmpeg aborted during metadata embedding: {stderr_text}"

        if returncode != 0:
            tmp_path.unlink(missing_ok=True)
            if any(error in stderr_text for error in _UNSUPPORTED_STREAM_ERRORS):
                return False, _STREAMS_UNSUPPORTED_MESSAGE.format(container=out_suffix.lstrip("."))
            return False, stderr_text

        # ── Three-phase commit ────────────────────────────────────────────────
        # Guard: empty output = silent FFmpeg failure (e.g. staging disk full).
        try:
            if tmp_path.stat().st_size == 0:
                tmp_path.unlink(missing_ok=True)
                return False, "FFmpeg produced an empty output file"
        except OSError:
            pass

        output_inventory = await asyncio.to_thread(_read_stream_inventory, tmp_path)
        if output_inventory is None:
            tmp_path.unlink(missing_ok=True)
            return False, _STREAMS_UNREADABLE_MESSAGE
        problems = streams_not_kept(inventory, output_inventory)
        if problems:
            tmp_path.unlink(missing_ok=True)
            return False, _STREAMS_NOT_KEPT_MESSAGE.format(details="; ".join(problems))

        # Phase 2: copy local staging temp → NAS staging temp.
        # The .amm_ prefix means the scan filter already ignores it.
        # Same-dir placement ensures Phase 3 is an intra-filesystem rename.
        if stage_cb:
            stage_cb(_STAGE_COPYING)
        nas_tmp: Optional[Path] = None
        try:
            nas_tmp = await asyncio.to_thread(create_sibling_temp, file_path, out_suffix)
            # Threaded copy with live byte-count progress (50–100% of the
            # underline bar).
            await _copy_with_progress(tmp_path, nas_tmp, on_pct=_copy_pct)
            staged_size = tmp_path.stat().st_size

            def _seal_replacement() -> None:
                verify_size(nas_tmp, staged_size)
                copy_attributes(file_path, nas_tmp, replacing_source=True)
                flush_to_disk(nas_tmp)
            await asyncio.to_thread(_seal_replacement)

            if not identity_matches(file_path, source_identity):
                return False, ("The file changed while metadata was being written, "
                               "so the newer version was left unchanged")

            # Phase 3: atomic replace — original only changes at this instant.
            os.replace(str(nas_tmp), str(file_path))
            nas_tmp = None  # consumed; nothing to clean up
            return True, ""
        except OSError as commit_error:
            # Never fall back to writing over the original: an interrupted copy
            # would destroy the only good copy. NFO sidecars carry the metadata,
            # and re-running the embed completes the job.
            return False, f"Could not save the updated file; the original is unchanged: {commit_error}"
        finally:
            # Also runs on cancellation, which `except OSError` does not see.
            if nas_tmp:
                nas_tmp.unlink(missing_ok=True)
            tmp_path.unlink(missing_ok=True)

    except asyncio.CancelledError:
        tmp_path.unlink(missing_ok=True)
        raise
    except Exception as e:
        if tmp_path:
            tmp_path.unlink(missing_ok=True)
        return False, str(e)


async def _read_mkv_tags(file_path: Path) -> Optional[str]:
    """The file's current tags as XML, or None if it has none. Raises on failure,
    because writing without having read would destroy what could not be read."""
    descriptor, name = tempfile.mkstemp(
        prefix=WORK_FILE_PREFIX, suffix=".xml", dir=_EMBED_STAGING_DIR)
    os.close(descriptor)
    output = Path(name)
    try:
        proc = await child_processes.spawn(
            _mkvextract_path(), str(file_path), "tags", str(output),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout_data, _ = await asyncio.wait_for(proc.communicate(),
                                                    timeout=_MKV_TOOL_TIMEOUT_S)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise OSError("mkvextract timed out") from None
        if proc.returncode not in _MKVTOOLNIX_OK_EXIT_CODES:
            raise OSError(stdout_data.decode(errors="replace").strip() or "mkvextract failed")
        return output.read_text(encoding="utf-8-sig") or None
    finally:
        output.unlink(missing_ok=True)


async def embed_metadata_mkv(file_path: Path, metadata: dict) -> tuple[bool, str]:
    """
    Embed metadata into a Matroska file IN PLACE using mkvpropedit.

    Only the segment title and global tags are rewritten — the media data is
    never re-muxed, so this is near-instant even on multi-GB files and uses
    negligible NAS bandwidth (the key win over the FFmpeg remux).

    Returns (True, "") on success (including the no-op case), or (False, err);
    the caller falls back to the FFmpeg remux on failure.
    """
    binary = _mkvpropedit_path()
    if not binary:
        return False, "mkvpropedit not available"

    title = (metadata.get("title") or "").strip()

    # Nothing to write → success no-op.
    if not title and build_mkv_tags_xml(metadata) is None:
        return True, ""

    cmd = [binary, str(file_path)]
    if title:
        # Passed as a single argv element (no shell) — value may contain '=' or
        # spaces safely; mkvpropedit splits on the first '='.
        cmd += ["--edit", "info", "--set", f"title={title}"]

    tags_tmp: Optional[Path] = None
    try:
        tags_xml = merge_mkv_tags_xml(await _read_mkv_tags(file_path), metadata)
        if tags_xml is not None:
            fd, tmp_str = tempfile.mkstemp(
                prefix=WORK_FILE_PREFIX, suffix=".xml", dir=_EMBED_STAGING_DIR)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write('<?xml version="1.0" encoding="UTF-8"?>\n')
                fh.write('<!DOCTYPE Tags SYSTEM "matroskatags.dtd">\n')
                fh.write(tags_xml)
            tags_tmp = Path(tmp_str)
            cmd += ["--tags", f"global:{tags_tmp}"]

        proc = await child_processes.spawn(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, stderr_data = await asyncio.wait_for(proc.communicate(),
                                                    timeout=_MKV_TOOL_TIMEOUT_S)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            return False, "mkvpropedit timed out"

        # mkvtoolnix exit codes: 0 = ok, 1 = warning(s) but changes were applied,
        # 2 = error/aborted.  Treat 0 and 1 as success so we don't trigger a
        # needless remux when the edit actually happened.
        if proc.returncode not in _MKVTOOLNIX_OK_EXIT_CODES:
            return False, stderr_data.decode(errors="replace").strip() or "mkvpropedit failed"
        return True, ""
    except Exception as e:
        return False, str(e)
    finally:
        if tags_tmp is not None:
            tags_tmp.unlink(missing_ok=True)


async def embed_metadata_mp4(file_path: Path, metadata: dict) -> tuple[bool, str]:
    """
    Tag an MP4/M4V/MOV file IN PLACE using AtomicParsley (``--overWrite``).

    Avoids the FFmpeg stream-remux quirks (data/subtitle stream rejections) and
    keeps the media untouched. Field mapping mirrors the FFmpeg/mkv writers:
        title → --title, performers → --artist, site → --album,
        release_date → --year, tags → --comment,
        description → --description (--longdesc carries the full text when it
        exceeds AtomicParsley's 255-char description limit).

    Returns (True, "") on success (including the no-op case), or (False, err);
    the caller falls back to the FFmpeg remux on failure.
    """
    binary = _atomicparsley_path()
    if not binary:
        return False, "AtomicParsley not available"

    cmd = [binary, str(file_path)]
    desc = (metadata.get("description") or "").strip()
    mapping = [
        ("--title",   (metadata.get("title") or "").strip()),
        ("--artist",  ", ".join(metadata.get("performers", []) or [])),
        ("--album",   (metadata.get("site") or "")),
        ("--year",    (metadata.get("release_date") or "")),
        ("--comment", ", ".join(metadata.get("tags", []) or [])),
        ("--description", desc[:255]),
        ("--longdesc",    desc if len(desc) > 255 else ""),
    ]
    for flag, value in mapping:
        if value:
            cmd += [flag, value]

    # Nothing to write → success no-op (don't rewrite the file for nothing).
    if len(cmd) == 2:
        return True, ""

    cmd.append("--overWrite")

    # AtomicParsley may rewrite the moov atom, so scale the cap with size. It
    # emits no progress feed to watchdog (unlike the remux) and writes in place
    # without staging, so a wall-clock cap is all this path can do.
    try:
        timeout = min(3600, 300 + int(file_path.stat().st_size / _BYTES_PER_GB * 180))
    except OSError:
        timeout = 600

    try:
        proc = await child_processes.spawn(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, stderr_data = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            return False, f"AtomicParsley timed out after {timeout}s"
        if proc.returncode != 0:
            return False, stderr_data.decode(errors="replace").strip() or "AtomicParsley failed"
        return True, ""
    except Exception as e:
        return False, str(e)


# Strategy registry (review item R4): name → async executor. The planner
# (embedder.plan_embed) returns an ordered list of these names; _embed_for_mode
# tries each until one succeeds, with "remux" always last as the universal
# fallback. Adding a new strategy = one executor + one registry entry + one
# branch in plan_embed.
_EMBED_EXECUTORS = {
    # Only the remux reports progress — the in-place editors finish in
    # milliseconds and keep the spinner-only treatment in the queue panel.
    "mkvpropedit":   lambda fp, md, cb=None, scb=None: embed_metadata_mkv(fp, md),
    "atomicparsley": lambda fp, md, cb=None, scb=None: embed_metadata_mp4(fp, md),
    "remux":         lambda fp, md, cb=None, scb=None: embed_metadata(
        fp, md, progress_cb=cb, stage_cb=scb),
}

# Strategies that report their own stages as they go. Everything else is a fast
# in-place tag edit with no internal phases worth naming, so the dispatcher
# reports one _STAGE_TAGGING on its behalf rather than leaving the row blank.
_SELF_STAGING_STRATEGIES = frozenset({"remux"})


def _link_status(path: Path) -> os.stat_result:
    return os.lstat(path)


def _has_shared_data(path: Path) -> bool:
    """Whether writing to ``path`` would reach or sever another path's data."""
    try:
        status = _link_status(path)
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(status.st_mode) or status.st_nlink > 1


async def _embed_for_mode(file_path: Path, metadata: dict, embed_mode: str,
                          progress_cb=None, stage_cb=None,
                          known_linked: bool = False) -> tuple[bool, str]:
    """
    Write embedded metadata according to embed_mode (never called for a sidecar-only mode).

    Delegates the per-container decision to the pure planner
    (embedder.plan_embed), then runs the resulting strategy chain in order until
    one succeeds. "smart" prefers a fast in-place edit (mkvpropedit for Matroska,
    AtomicParsley for MP4) and falls back to the FFmpeg remux; "embed" is remux
    only. The end state always matches "embed" because "remux" is the last step.

    ``known_linked`` is for callers that just created a link: some network mounts
    report a link count of 1 for a hardlink. A linked file is not written to, and
    the result is ``(True, LINKED_FILE_NOTE)`` so the caller can show why.

    Every check, probe, tool and write reaches the file through its folder, pinned,
    so a folder swapped for a symlink meanwhile can't redirect the embed (S2).
    """
    with ExitStack() as pins:
        try:
            reachable = pins.enter_context(pinned_entry(file_path, _is_allowed_path))
        except OSError as refusal:
            return False, str(refusal)
        ok, message = await _embed_reachable(reachable, metadata, embed_mode, progress_cb, stage_cb,
                                             known_linked)
    # Tools and errors name the pinned path; the user knows the folder by its real one.
    return ok, message.replace(f"{reachable.parent}{os.sep}", f"{file_path.parent}{os.sep}")


async def _embed_reachable(file_path: Path, metadata: dict, embed_mode: str, progress_cb, stage_cb,
                           known_linked: bool) -> tuple[bool, str]:
    is_linked = known_linked or await asyncio.to_thread(_has_shared_data, file_path)
    plan = plan_embed(
        file_path.suffix.lower(),
        embed_mode,
        # Reading tags first is what makes the edit safe, so both are required.
        has_mkvpropedit=bool(_mkvpropedit_path() and _mkvextract_path()),
        has_atomicparsley=bool(_atomicparsley_path()),
        # In-place editors can't strip stale tags they don't know about, so
        # the clear-metadata setting routes every embedding mode to the remux.
        clear_metadata=_effective_clear_metadata(),
        is_linked=is_linked,
    )
    if not plan:
        # A sidecar-only mode asked for no container write, so there is nothing to explain.
        return True, ("" if not writes_container(embed_mode) else LINKED_FILE_NOTE)

    # The remux is the universal fallback only for containers it can really write.
    unsupported = await asyncio.to_thread(_container_write_problem, file_path)
    if unsupported:
        plan = [strategy for strategy in plan if strategy != "remux"]

    errors: list[str] = []
    for strategy in plan:
        if stage_cb and strategy not in _SELF_STAGING_STRATEGIES:
            stage_cb(_STAGE_TAGGING)
        ok, err = await _EMBED_EXECUTORS[strategy](file_path, metadata,
                                                   progress_cb, stage_cb)
        if ok:
            return True, ""
        errors.append(f"{strategy}: {err}")
    if not unsupported:
        return False, "; ".join(errors)
    # Nothing was written. With an NFO that is a note on a finished file;
    # without one the file got nothing, which is a failure.
    if embed_mode in CONTAINER_ONLY_MODES:
        return False, _CONTAINER_TAGS_FAILED_MESSAGE.format(reason=unsupported)
    return True, _CONTAINER_TAGS_SKIPPED_NOTE.format(reason=unsupported)


def _interrupted_manual_response(_items: list[dict]) -> dict:
    raise HTTPException(status_code=409, detail=OPERATION_INTERRUPTED_MESSAGE)


_OSHASH_PATTERN = re.compile(r"^[0-9a-f]{1,32}$")


# ── Metadata-only batch updates (R08) ────────────────────────────────────────
# Selected fields of selected files, without moving them: the preview and the
# run come from the same plan, so what was shown is what is written.
_PATCH_MAX_FILES = 500
_PATCH_PROBE_TIMEOUT_S = 30
PATCH_NFO_UNREADABLE = "Its NFO is not valid XML, so it was not changed."
PATCH_NO_TAGS = "This file's container cannot be tagged"


class PatchItem(BaseModel):
    file_path: str
    scene: dict


class MetadataPatchRequest(BaseModel):
    operation_id: Optional[str] = Field(default=None, pattern=OPERATION_ID_PATTERN)
    items: list[PatchItem] = Field(..., min_length=1, max_length=_PATCH_MAX_FILES)
    fields: list[str] = Field(..., min_length=1)
    embed_mode: str

    @field_validator("fields")
    @classmethod
    def patchable(cls, value: list[str]) -> list[str]:
        unknown = set(value) - set(metadata_patch.PATCH_FIELDS)
        if unknown:
            raise ValueError(f"fields that cannot be patched: {', '.join(sorted(unknown))}")
        return list(dict.fromkeys(value))

    @field_validator("embed_mode")
    @classmethod
    def known_mode(cls, value: str) -> str:
        return _validate_embed_mode(value)


def _read_container_tags(path: Path) -> dict:
    """What the file's container tags say about each patchable field."""
    try:
        probe = subprocess.run(
            [ffprobe_path(), *LOCAL_INPUT_ONLY, "-v", "error", "-show_entries", "format_tags", "-of", "json", str(path)],
            capture_output=True, text=True, timeout=_PATCH_PROBE_TIMEOUT_S, stdin=subprocess.DEVNULL)
        tags = json.loads(probe.stdout or "{}").get("format", {}).get("tags", {})
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        tags = {}
    return metadata_patch.tags_to_metadata(tags)


def _locked_values(path: Path) -> dict:
    """R05: fields locked for this file keep their value in any patch."""
    record = _field_store.get_key(compute_oshash(path)) or {}
    return {field: choice.get("value") for field, choice in record.get("choices", {}).items() if choice.get("locked")}


def _container_strategy(path: Path, mode: str) -> str:
    plan = plan_embed(path.suffix.lower(), mode,
                      has_mkvpropedit=bool(_mkvpropedit_path() and _mkvextract_path()),
                      has_atomicparsley=bool(_atomicparsley_path()),
                      clear_metadata=_effective_clear_metadata(), is_linked=_has_shared_data(path))
    return plan[0] if plan else "none"


def _patch_plan_file(item: PatchItem, fields: list[str], mode: str) -> dict:
    path = Path(item.file_path)
    if not _is_allowed_path(path):
        return {"path": str(path), "error": FORBIDDEN_MESSAGE}
    if not path.is_file():
        return {"path": str(path), "error": "File not found"}
    proposed = {field: item.scene.get(field) for field in metadata_patch.PATCH_FIELDS}
    locked = {field: value for field, value in _locked_values(path).items() if field in fields}
    proposed.update(locked)
    targets = {}
    if writes_nfo(mode):
        nfo_path = path.with_suffix(".nfo")
        parsed = _parse_nfo(nfo_path) if nfo_path.exists() else {}
        before = {field: (parsed or {}).get(field) for field in metadata_patch.PATCH_FIELDS}
        after, changes = metadata_patch.patched(before, proposed, fields)
        targets["nfo"] = {"exists": nfo_path.exists(), "unreadable": parsed is None,
                          "before": before, "after": after, "changes": changes}
    if writes_container(mode):
        before = _read_container_tags(path)
        after, changes = metadata_patch.patched(before, proposed, fields)
        problem = _container_write_problem(path)
        strategy = "none" if problem else _container_strategy(path, mode)
        size = path.stat().st_size
        writes = metadata_patch.remux_bytes_written(size) if changes and strategy == "remux" else 0
        targets["tags"] = {"before": before, "after": after, "changes": changes, "strategy": strategy,
                           "problem": problem, "size": size, "bytes_written": writes}
    return {"path": str(path), "targets": targets, "locked": sorted(locked)}


def _target_writes(target: dict) -> bool:
    """Whether applying the plan writes this target: it changes, and it can be written."""
    blocked = target.get("unreadable") or target.get("strategy") == "none"
    return bool(target["changes"]) and not blocked


def _patch_plan(req: MetadataPatchRequest) -> dict:
    files = [_patch_plan_file(item, req.fields, req.embed_mode) for item in req.items]
    changing = [f for f in files if any(_target_writes(target) for target in f.get("targets", {}).values())]
    return {"files": files, "changing": len(changing),
            "bytes_written": sum(f["targets"].get("tags", {}).get("bytes_written", 0) for f in changing)}


def _patch_nfo_file(path: Path, target: dict, scene: dict) -> None:
    """Rewrite only the selected fields of the file's NFO, recorded for undo."""
    nfo_path = path.with_suffix(".nfo")
    sidecars_before = _read_identities([nfo_path])
    if target["exists"]:
        document = metadata_patch.patch_nfo(nfo_path.read_text(encoding="utf-8"), target["after"], target["changes"])
        _write_sidecar(nfo_path, document.encode("utf-8"))
    else:
        values = {field: target["after"][field] or ([] if field in ("performers", "tags") else "")
                  for field in metadata_patch.PATCH_FIELDS}
        write_nfo(path, {**values, "id": scene.get("id"), "source": scene.get("source")})
    history.record_rewrites(_rewrites_since(sidecars_before))


@app.post("/api/metadata-patch/plan")
async def plan_metadata_patch(req: MetadataPatchRequest):
    """The before/after of each selected field per file, and a remux's writes. Changes nothing."""
    return await asyncio.to_thread(_patch_plan, req)


@app.post("/api/metadata-patch/apply")
async def apply_metadata_patch(req: MetadataPatchRequest):
    """Write the plan: only changed fields, never a path. Container writes run as one embed job."""
    if not all(_is_allowed_path(Path(item.file_path)) for item in req.items):
        raise HTTPException(status_code=403, detail=FORBIDDEN_MESSAGE)
    items = [{"source": item.file_path, "target": item.file_path, "action": ACTION_METADATA,
              "state": STATE_INTENDED} for item in req.items]

    async def work(operation_id: str, item_ids: list[int]) -> dict:
        store = _operations()
        plan = await asyncio.to_thread(_patch_plan, req)
        results, embeds = [], []
        for item, entry, item_id in zip(req.items, plan["files"], item_ids):
            path = Path(entry["path"])
            nfo = entry.get("targets", {}).get("nfo") or {}
            tags = entry.get("targets", {}).get("tags") or {}
            writes_tags = bool(tags) and _target_writes(tags)
            if entry.get("error") or not (nfo.get("changes") or writes_tags):
                state = STATE_FAILED if entry.get("error") else STATE_FINISHED
                await asyncio.to_thread(store.set_state, [item_id], state, entry.get("error"))
                results.append({"path": str(path), "changed": [], "error": entry.get("error"),
                                "note": tags.get("problem") and f"{PATCH_NO_TAGS}: {tags['problem']}"})
                continue
            owner = f"{operation_id}:{item_id}"
            if not _path_claims.claim(owner, [path]):
                await asyncio.to_thread(store.set_state, [item_id], STATE_FAILED, PATH_BUSY_MESSAGE)
                results.append({"path": str(path), "changed": [], "error": PATH_BUSY_MESSAGE})
                continue
            if nfo.get("changes"):
                try:
                    await asyncio.to_thread(_patch_nfo_file, path, nfo, item.scene)
                except (ForeignSidecarLink, ET.ParseError, OSError) as error:
                    message = PATCH_NFO_UNREADABLE if isinstance(error, ET.ParseError) else str(error)
                    _path_claims.release(owner)
                    await asyncio.to_thread(store.set_state, [item_id], STATE_FAILED, message)
                    results.append({"path": str(path), "changed": [], "error": message})
                    continue
            results.append({"path": str(path), "changed": sorted(set(nfo.get("changes", [])) |
                                                                 set(tags.get("changes", []) if writes_tags else []))})
            if writes_tags:
                embeds.append((path, tags["after"], owner, item_id))
            else:
                _path_claims.release(owner)
                await asyncio.to_thread(store.set_state, [item_id], STATE_FINISHED)
        embed_job_id = None
        if embeds:
            embed_job_id = uuid.uuid4().hex
            _job_create(embed_job_id, len(embeds), kind="manual_embed")
            for path, values, owner, item_id in embeds:
                await asyncio.to_thread(store.set_state, [item_id], STATE_EMBEDDING)
                old_oshash = await asyncio.to_thread(compute_oshash, path)
                _start_tracked(_run_manual_embed_job(embed_job_id, path, values, req.embed_mode, old_oshash,
                                                     {str(path): (owner, item_id)}))
        return {"results": results, "embed_job_id": embed_job_id, "embedding": len(embeds)}

    return await _run_once(req.operation_id, OPERATION_KIND_MANUAL, req, items, work,
                           _interrupted_manual_response)


# ─── Backup and restore (R11) ────────────────────────────────────────────

_BACKUP_DATABASES = {"catalog.db": Catalog, "jobs.db": JobStore, "operations.db": OperationStore,
                     "review_sessions.db": ReviewSessionStore, "watch.db": WatchStore}
_BACKUP_JSON_STORES = {"user_tags.json": _user_tags_store, "known_sites.json": _known_sites_store,
                       "match_cache.json": _match_cache_store, "field_choices.json": _field_store,
                       "performer_aliases.json": _performer_aliases_store, "site_aliases.json": _site_aliases_store,
                       "performer_images.json": _performer_images_store}
_BACKUP_HISTORY = "history.json"
_BACKUP_SETTINGS = "settings.json"
_BACKUP_STORE_NAMES = frozenset({*_BACKUP_DATABASES, *_BACKUP_JSON_STORES, _BACKUP_HISTORY, _BACKUP_SETTINGS})
_BACKUP_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\.zip$")
_BACKUP_KIND_MANUAL = "backup"
_BACKUP_KIND_UPLOADED = "uploaded"
_BACKUP_KIND_BEFORE_RESTORE = "before-restore"
_BACKUP_UPLOAD_MAX_BYTES = 4 * 1024 ** 3
_BACKUP_UPLOAD_PATH = "/api/backups/upload"
# The upload is streamed to disk under the cap above, not under the guard's.
_api_guard.self_limiting_paths = frozenset({_BACKUP_UPLOAD_PATH})
_NATIVE_ROOT_DEPTH = 3          # "/", "home", "<user>": a native install groups paths by home folder
BACKUP_BUSY_MESSAGE = "Files are being changed right now. Wait until that has finished, then try again."
BACKUP_NOT_FOUND_MESSAGE = "No backup with that name."
BACKUP_TOO_LARGE_MESSAGE = "The file is larger than any backup this app makes."
BACKUP_NEWER_SCHEMA_MESSAGE = "{store} was saved by a newer version of the app. Update the app first."
BACKUP_STORE_DAMAGED_MESSAGE = "{store} in the backup is damaged."
BACKUP_RESTORE_FAILED_MESSAGE = "The restore failed, so the state from before it was put back: {reason}"
BACKUP_FOREIGN_UNDO_MESSAGE = ("The backup's history points at files outside its own undo copies, "
                               "which a backup this app made never does.")
BACKUP_UNSIGNED_MESSAGE = ("This backup was not made by this app here, or it was changed after it was made. "
                           "Confirm that you trust it to restore it.")
# Signs this installation's backups (A18). It stays in the data folder and is never backed up.
_BACKUP_SIGNING_KEY_FILE = DATA_DIR / "backup-signing.key"


def _state_is_busy() -> bool:
    """Whether any file change, embed or tracked work is in flight."""
    running_jobs = any(not job.get("complete") for job in _embed_jobs.values())
    return bool(_active_operations or _tracked_tasks or _path_claims.held() or running_jobs)


def _backup_file(name: str) -> Path:
    path = _STATE_BACKUP_DIR / name
    if not _BACKUP_NAME.match(name) or not path.is_file():
        raise HTTPException(status_code=404, detail=BACKUP_NOT_FOUND_MESSAGE)
    return path


def _new_backup_path(kind: str) -> Path:
    _STATE_BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    return _STATE_BACKUP_DIR / f"{kind}-{_time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}{_BACKUP_ARCHIVE_SUFFIX}"


def _create_backup(kind: str, include_secrets: bool) -> dict:
    """Write a consistent copy of every state store to a new archive. A store that
    was never saved goes in empty, so restoring the archive empties it too."""
    destination = _new_backup_path(kind)
    with tempfile.TemporaryDirectory(dir=_STATE_BACKUP_DIR) as work_folder:
        work = Path(work_folder)
        members = {}
        for name in _BACKUP_DATABASES:
            if (DATA_DIR / name).is_file():
                backup.snapshot_database(DATA_DIR / name, work / name)
                members[name] = work / name
        for name, store in _BACKUP_JSON_STORES.items():
            (work / name).write_text(json.dumps(store.get(), ensure_ascii=False), encoding="utf-8")
            members[name] = work / name
        if (DATA_DIR / _BACKUP_HISTORY).is_file():
            shutil.copyfile(DATA_DIR / _BACKUP_HISTORY, work / _BACKUP_HISTORY)
        else:
            (work / _BACKUP_HISTORY).write_text("[]", encoding="utf-8")
        members[_BACKUP_HISTORY] = work / _BACKUP_HISTORY
        settings = _load_settings() if include_secrets else backup.without_secrets(_load_settings())
        (work / _BACKUP_SETTINGS).write_text(json.dumps(settings, indent=2), encoding="utf-8")
        members[_BACKUP_SETTINGS] = work / _BACKUP_SETTINGS
        if _SIDECAR_BACKUP_DIR.is_dir():
            for copy_file in sorted(_SIDECAR_BACKUP_DIR.iterdir()):
                if copy_file.is_file() and backup.SIDECAR_NAME.match(copy_file.name):
                    members[f"{backup.SIDECAR_FOLDER}/{copy_file.name}"] = copy_file
        manifest = backup.write_archive(destination, members, {
            "app_version": APP_VERSION, "created_at": _time.time(), "secrets_included": include_secrets,
            "data_dir": str(DATA_DIR.resolve())}, key=backup.signing_key(_BACKUP_SIGNING_KEY_FILE))
    return {"name": destination.name, **_backup_summary(manifest, destination)}


def _backup_summary(manifest: dict, path: Path) -> dict:
    return {"size": path.stat().st_size, "app_version": manifest.get("app_version"),
            "created_at": manifest.get("created_at"), "secrets_included": bool(manifest.get("secrets_included"))}


def _list_backups() -> list[dict]:
    if not _STATE_BACKUP_DIR.is_dir():
        return []
    listed = []
    for path in sorted(_STATE_BACKUP_DIR.glob(f"*{_BACKUP_ARCHIVE_SUFFIX}"),
                       key=lambda found: found.stat().st_mtime, reverse=True):
        try:
            listed.append({"name": path.name, **_backup_summary(backup.read_manifest(path, _BACKUP_STORE_NAMES), path)})
        except backup.ArchiveRefused as refused:
            listed.append({"name": path.name, "size": path.stat().st_size, "problem": str(refused)})
    return listed


def _library_root(path: Path) -> Path:
    containing = [root for root in ALLOWED_ROOTS if root in path.parents]
    if containing and not _AMM_NATIVE:
        return max(containing, key=lambda root: len(root.parts))
    return Path(*path.parts[:_NATIVE_ROOT_DEPTH])


def _recorded_paths(work: Path) -> list[str]:
    """The media paths an archive's catalog and watched folders refer to."""
    queries = {"catalog.db": "SELECT path FROM files", "watch.db": "SELECT path FROM roots"}
    paths = []
    for name, query in queries.items():
        if (work / name).is_file():
            with closing(sqlite3.connect(str(work / name))) as connection:
                paths += [row[0] for row in connection.execute(query)]
    return paths


def _root_review(paths: list[str]) -> list[dict]:
    counts = Counter(_library_root(Path(path)) for path in paths if path.startswith("/"))
    return [{"path": str(root), "records": records, "present": root.is_dir(), "allowed": _is_allowed_path(root)}
            for root, records in sorted(counts.items())]


def _json_records(path: Path) -> Optional[int]:
    if not path.is_file():
        return None
    try:
        return len(json.loads(path.read_text(encoding="utf-8")))
    except (json.JSONDecodeError, UnicodeDecodeError, TypeError):
        return None


def _restored_history_rows(work: Path, manifest: dict):
    """The archive's history rows, with replaced sidecars' undo copies moved to this data folder."""
    rows = _read_json(work / _BACKUP_HISTORY) if (work / _BACKUP_HISTORY).is_file() else []
    if not isinstance(rows, list):
        return None
    return backup.remap_sidecar_backups(rows, str(Path(manifest.get("data_dir", "")) / backup.SIDECAR_FOLDER),
                                        _SIDECAR_BACKUP_DIR)


def _points_outside_undo_copies(row: dict) -> bool:
    """A restored row whose revert would copy over a sidecar from anywhere but the undo copies (A18)."""
    return row.get("action") == ACTION_SIDECAR_REPLACED and not is_sidecar_backup(
        Path(str(row.get("old_path") or "")), _SIDECAR_BACKUP_DIR)


def _check_extracted(work: Path, manifest: dict) -> list[str]:
    """Why the extracted archive cannot be restored here; empty when it can."""
    problems = []
    for name in _BACKUP_DATABASES:
        archived = work / name
        if not archived.is_file() or not (DATA_DIR / name).is_file():
            continue
        try:
            newer = backup.schema_version(archived) > backup.schema_version(DATA_DIR / name)
        except sqlite3.DatabaseError:
            problems.append(BACKUP_STORE_DAMAGED_MESSAGE.format(store=name))
            continue
        if newer:
            problems.append(BACKUP_NEWER_SCHEMA_MESSAGE.format(store=name))
    for name, store in _BACKUP_JSON_STORES.items():
        archived = work / name
        if archived.is_file() and not isinstance(_read_json(archived), type(store.get())):
            problems.append(BACKUP_STORE_DAMAGED_MESSAGE.format(store=name))
    history_rows = _restored_history_rows(work, manifest)
    if history_rows is None or any(entry_from_row(row) is None for row in history_rows):
        problems.append(BACKUP_STORE_DAMAGED_MESSAGE.format(store=_BACKUP_HISTORY))
    elif any(_points_outside_undo_copies(row) for row in history_rows):
        problems.append(BACKUP_FOREIGN_UNDO_MESSAGE)
    if not isinstance(_read_json(work / _BACKUP_SETTINGS), dict):
        problems.append(BACKUP_STORE_DAMAGED_MESSAGE.format(store=_BACKUP_SETTINGS))
    return problems


def _read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None


def _preview_backup(path: Path) -> dict:
    """What restoring the archive would change. Changes nothing."""
    with tempfile.TemporaryDirectory(dir=_STATE_BACKUP_DIR) as work_folder:
        work = Path(work_folder)
        manifest = backup.extract_archive(path, work, _BACKUP_STORE_NAMES)
        problems = _check_extracted(work, manifest)
        stores = []
        for name in _BACKUP_DATABASES:
            archived = backup.table_counts(work / name) if (work / name).is_file() and not problems else {}
            current = backup.table_counts(DATA_DIR / name) if (DATA_DIR / name).is_file() else {}
            stores += [{"store": f"{name} · {table}", "current": current.get(table, 0), "restored": archived.get(table, 0)}
                       for table in sorted(set(archived) | set(current))]
        for name in (*_BACKUP_JSON_STORES, _BACKUP_HISTORY):
            stores.append({"store": name, "current": _json_records(DATA_DIR / name) or 0,
                           "restored": _json_records(work / name) or 0})
        sidecars = sum(1 for name in manifest["files"] if name.startswith(f"{backup.SIDECAR_FOLDER}/"))
        return {"name": path.name, **_backup_summary(manifest, path), "current_version": APP_VERSION,
                "stores": stores, "roots": _root_review(_recorded_paths(work)) if not problems else [],
                "sidecar_copies": sidecars, "problems": problems, "busy": _state_is_busy(),
                "signed": backup.is_signed_by(manifest, backup.signing_key(_BACKUP_SIGNING_KEY_FILE))}


def _replace_contents(cache, data) -> bool:
    if isinstance(cache, dict):
        cache.clear()
        cache.update(data)
    else:
        cache[:] = data
    return True


def _apply_extracted(work: Path, manifest: dict) -> None:
    for name, store_class in _BACKUP_DATABASES.items():
        if (work / name).is_file():
            store_class(work / name).close()    # brings an older copy up to this version's schema
            backup.replace_database(work / name, DATA_DIR / name)
    for name, store in _BACKUP_JSON_STORES.items():
        if (work / name).is_file():
            data = _read_json(work / name)
            store.mutate(lambda cache: _replace_contents(cache, data))
    if (work / _BACKUP_HISTORY).is_file():
        history.replace_all(_restored_history_rows(work, manifest))
    _save_settings(backup.restored_settings(_read_json(work / _BACKUP_SETTINGS), _load_settings()))
    copies = [name for name in manifest["files"] if name.startswith(f"{backup.SIDECAR_FOLDER}/")]
    if copies:
        _SIDECAR_BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    for name in copies:
        target = _SIDECAR_BACKUP_DIR / Path(name).name
        if not target.exists():
            shutil.copyfile(work / name, target)


def _restore_from(path: Path) -> None:
    with tempfile.TemporaryDirectory(dir=_STATE_BACKUP_DIR) as work_folder:
        work = Path(work_folder)
        manifest = backup.extract_archive(path, work, _BACKUP_STORE_NAMES)
        _apply_extracted(work, manifest)


def _restore_backup(path: Path, trust_unsigned: bool = False) -> dict:
    """Restore the archive's state, after saving the current state to roll back to. An
    archive this installation didn't sign is restored only when the user trusts it."""
    global tpdb, stashdb
    if _state_is_busy():
        raise HTTPException(status_code=409, detail=BACKUP_BUSY_MESSAGE)
    with tempfile.TemporaryDirectory(dir=_STATE_BACKUP_DIR) as work_folder:
        work = Path(work_folder)
        manifest = backup.extract_archive(path, work, _BACKUP_STORE_NAMES)
        problems = _check_extracted(work, manifest)
        if problems:
            raise HTTPException(status_code=422, detail=" ".join(problems))
        if not trust_unsigned and not backup.is_signed_by(manifest, backup.signing_key(_BACKUP_SIGNING_KEY_FILE)):
            raise HTTPException(status_code=422, detail=BACKUP_UNSIGNED_MESSAGE)
        settings_before = _load_settings()
        rollback = _create_backup(_BACKUP_KIND_BEFORE_RESTORE, include_secrets=False)
        try:
            _apply_extracted(work, manifest)
        except Exception as error:
            _restore_from(_STATE_BACKUP_DIR / rollback["name"])
            _save_settings(settings_before)
            raise HTTPException(status_code=500,
                                detail=BACKUP_RESTORE_FAILED_MESSAGE.format(reason=error)) from error
    tpdb, stashdb = _init_tpdb(), _init_stashdb()
    return {"restored": path.name, "rollback": rollback["name"]}


class BackupRequest(BaseModel):
    include_secrets: bool = False


class BackupNameRequest(BaseModel):
    name: str
    # Restore an archive this installation didn't sign: from another machine, or edited.
    trust_unsigned: bool = False


# ponytail: backup and restore run on the event loop, so no other request can
# change state halfway through. That holds the server for as long as the copy
# takes — seconds for state-sized data; move to a thread behind a state lock
# if sidecar copies ever make it slow.
@app.get("/api/backups")
async def list_backups():
    return {"backups": _list_backups(), "busy": _state_is_busy()}


@app.post("/api/backups")
async def create_backup(req: BackupRequest):
    """Back up the app's state. API keys only when asked for."""
    if _state_is_busy():
        raise HTTPException(status_code=409, detail=BACKUP_BUSY_MESSAGE)
    return _create_backup(_BACKUP_KIND_MANUAL, req.include_secrets)


@app.get("/api/backups/{name}")
async def download_backup(name: str):
    return FileResponse(str(_backup_file(name)), media_type="application/zip", filename=name)


@app.post(_BACKUP_UPLOAD_PATH)
async def upload_backup(request: Request):
    """Store an uploaded archive beside the others, once it reads as a backup."""
    destination = _new_backup_path(_BACKUP_KIND_UPLOADED)
    partial = destination.with_name(destination.name + ".partial")
    try:
        received = 0
        with create_private_file(partial) as stream:
            async for chunk in request.stream():
                received += len(chunk)
                if received > _BACKUP_UPLOAD_MAX_BYTES:
                    raise HTTPException(status_code=413, detail=BACKUP_TOO_LARGE_MESSAGE)
                stream.write(chunk)
        try:
            manifest = backup.read_manifest(partial, _BACKUP_STORE_NAMES)
        except backup.ArchiveRefused as refused:
            raise HTTPException(status_code=422, detail=str(refused)) from None
        os.replace(partial, destination)
    finally:
        partial.unlink(missing_ok=True)
    return {"name": destination.name, **_backup_summary(manifest, destination)}


@app.post("/api/backups/preview")
async def preview_backup(req: BackupNameRequest):
    try:
        return _preview_backup(_backup_file(req.name))
    except backup.ArchiveRefused as refused:
        raise HTTPException(status_code=422, detail=str(refused)) from None


@app.post("/api/backups/delete")
async def delete_backup(req: BackupNameRequest):
    """Remove one backup the user chose to remove."""
    _backup_file(req.name).unlink()
    return {"deleted": req.name}


@app.post("/api/backups/restore")
async def restore_backup(req: BackupNameRequest):
    try:
        return _restore_backup(_backup_file(req.name), req.trust_unsigned)
    except backup.ArchiveRefused as refused:
        raise HTTPException(status_code=422, detail=str(refused)) from None


@app.get("/api/field-choices/{oshash}")
async def get_field_choices(oshash: str):
    """A file's per-field choices, locks, provider snapshots and history (R05).
    Keyed by content hash, so a renamed file keeps them."""
    if not _OSHASH_PATTERN.match(oshash):
        raise HTTPException(status_code=400, detail="Invalid content hash")
    record = await asyncio.to_thread(_field_store.get_key, oshash) or {}
    return {"choices": record.get("choices", {}), "snapshots": record.get("snapshots", {}),
            "history": record.get("history", {})}


@app.post("/api/save-manual-metadata")
async def save_manual_metadata(req: ManualMetadataRequest):
    """Run one manual save at most once, with its files held until the last write."""
    if not _is_allowed_path(Path(req.file_path)):
        raise HTTPException(status_code=403, detail="Path not in an allowed media directory")
    items = [{"source": req.file_path, "target": req.file_path, "action": ACTION_METADATA,
              "state": STATE_INTENDED}]

    async def work(operation_id: str, item_ids: list[int]) -> dict:
        if not _path_claims.claim(operation_id, [Path(req.file_path)]):
            raise HTTPException(status_code=409, detail=PATH_BUSY_MESSAGE)
        if req.embed_mode in CONTAINER_ONLY_MODES and Path(req.file_path).exists():
            unsupported = await asyncio.to_thread(_container_write_problem, Path(req.file_path))
            if unsupported:
                _path_claims.release(operation_id)
                raise HTTPException(status_code=422,
                                    detail=_CONTAINER_REFUSED_MESSAGE.format(reason=unsupported))
        try:
            response = await _save_manual_claimed(req, operation_id, item_ids[0])
        except BaseException:
            _path_claims.release(operation_id)
            raise
        if not response["embed_job_id"]:
            await asyncio.to_thread(_operations().set_state, item_ids, STATE_FINISHED)
            _path_claims.release(operation_id)
        return response

    return await _run_once(req.operation_id, OPERATION_KIND_MANUAL, req, items, work,
                           _interrupted_manual_response)


async def _save_manual_claimed(req: ManualMetadataRequest, operation_id: str, item_id: int) -> dict:
    """
    Persist manually entered metadata.

    Fast path (returns immediately): write the Jellyfin/Plex-compatible NFO
    sidecar and select the preferred thumbnail.  Players read the sidecar, so the
    edit is durable the moment this returns — the request is no longer gated on a
    multi-GB container rewrite (review item X3).

    Heavy path (background): for embed_mode "embed"/"smart" the in-container
    FFmpeg remux is dispatched as a BackgroundTask and tracked in _embed_jobs,
    exactly like Phase 2 of /api/rename.  The client polls
    /api/embed-status/{job_id}.  Sidecar-only modes skip embedding entirely (no job).
    """
    file_path = Path(req.file_path)

    # Security: confine writes to the configured media roots — native mode
    # (AMM_NATIVE=1) allows any absolute path, Docker restricts to the mounted
    # allowlist.  Mirrors the guard already enforced by /api/preview-paths and
    # /api/browse so this write endpoint isn't a softer target.
    if not _is_allowed_path(file_path):
        raise HTTPException(status_code=403, detail="Path not in an allowed media directory")

    if not file_path.exists():
        raise HTTPException(status_code=404, detail="File not found")

    # Thumbnails were generated for the ORIGINAL path — resolve their folder
    # before any rename below changes file_path.
    orig_thumb_dir = _thumbnail_dir_for(file_path)

    # ── Honor the naming template (optional in-place MOVE rename) ───────────
    # Runs FIRST so the NFO, poster and container embed all land next to the
    # final name — identical semantics to the batch pipeline (same collision
    # policy, same companion handling, same history entry for undo).
    renamed = False
    rename_note = None
    companion_outcomes: list[dict] = []
    if req.rename and req.template:
        scene_for_tmpl = {
            "title": req.title, "site": req.site or "", "performers": req.performers,
            "release_date": req.release_date or "", "tags": req.tags,
            "quality": req.quality or "",
        }
        bindings = extract_template_vars(
            scene_for_tmpl, {"path": str(file_path), "filename": file_path.name}, req.performer_limit)
        try:
            target = build_new_path(file_path, req.template, bindings)
        except UnusableName as unusable:
            target = file_path            # nothing to rename to; the metadata is still saved
            rename_note = str(unusable)
        if req.flat:
            target = file_path.parent / target.name
        if not _is_allowed_path(target):
            raise HTTPException(status_code=403,
                                detail="Rename target not in an allowed media directory")
        if target != file_path:
            resolved, skip_code, _coll = resolve_collision(
                file_path, target, req.on_conflict, _path_claims.held())
            planned_companions = plan_companions(file_path, resolved) if resolved else []
            if resolved is None:
                rename_note = (TARGET_EXISTS_MESSAGE.format(path=target) if skip_code == COLLISION_REFUSED
                               else skip_code or "target exists — rename skipped")
            elif not _path_claims.claim(operation_id, [
                    resolved, *chain.from_iterable(planned_companions)]):
                rename_note = PATH_BUSY_MESSAGE
            else:
                store = _operations()
                source_identity = file_identity(file_path)
                group_id = uuid.uuid4().hex[:12]
                rename_item = await asyncio.to_thread(store.add_item, operation_id, {
                    "primary": False, "source": str(file_path), "action": ACTION_MOVE})
                companion_items = await asyncio.to_thread(
                    store.intend, rename_item, str(resolved), group_id, source_identity,
                    [{"source": str(source), "target": str(destination),
                      "identity": file_identity(source)}
                     for source, destination in planned_companions])
                result = await asyncio.to_thread(
                    execute_rename_with_companions, file_path, resolved, RenameAction.MOVE,
                    _is_allowed_path, source_identity, planned_companions)
                moved_items = [rename_item, *(
                    companion_items[str(companion.old_path)]
                    for companion in result.companions if companion.success)]
                if result.success:
                    await asyncio.to_thread(store.set_state, moved_items, STATE_COMMITTED)
                    try:
                        if not result.no_op:
                            history.add_entries([
                                (file_path, resolved, "move", True, None, group_id,
                                 result.result_identity),
                                *((companion.old_path, companion.new_path, "move", True, None,
                                   group_id, companion.result_identity)
                                  for companion in result.companions if companion.success),
                            ])
                    except Exception:
                        pass
                    companion_outcomes = _companion_outcomes(result)
                    await asyncio.to_thread(store.set_state, moved_items, STATE_FINISHED)
                    file_path = resolved
                    renamed = True
                else:
                    await asyncio.to_thread(store.set_state, moved_items, STATE_FAILED, result.error)
                    rename_note = result.error or "rename failed"

    metadata = {
        "title":        req.title,
        "site":         req.site or "",
        "performers":   req.performers,
        "release_date": req.release_date or "",
        "tags":         req.tags,
        # Manually chosen resolution (e.g. "1080p"). Kept so it isn't discarded on
        # save; it rides along in the confirmed-match cache scene below and feeds
        # the {quality} naming variable at a later rename (see formatter fallback).
        "quality":      req.quality or "",
        # Synopsis + provider identity (F7): write_nfo emits <plot> and — when a
        # real provider id is present — <uniqueid type="tpdb|stashdb">; the
        # container embed carries the description too (F4). Hand-typed saves
        # keep id "manual", which write_nfo deliberately skips.
        "description":  req.description or "",
        "id":           req.scene_id or "manual",
        "source":       req.source or "manual",
        # F7 parity with the batch path: provider page → NFO <url>, fanart →
        # NFO <fanart><thumb>; poster handled below (local frame or URL fetch).
        "url":          req.url or "",
        "poster_url":   req.poster_url or "",
        "fanart_url":   req.fanart_url or "",
    }

    poster_wanted = writes_poster(req.embed_mode)
    nfo_wanted = writes_nfo(req.embed_mode)

    sidecars_before = _read_identities(_embed_written_paths(file_path)[1:])

    # ── Preferred thumbnail → poster (cheap local copies) ───────────────────
    # Done BEFORE the NFO write so the NFO can reference the poster. The
    # DATA_DIR/…/selected.jpg copy is AMM's own UI preview (always kept); the
    # <video-stem>-poster.jpg beside the video is a media SIDECAR, so it is only
    # written when the mode writes a poster. Purely local (ffmpeg frame) — no network.
    thumbnail_url = None
    if req.thumbnail_index is not None:
        thumbnail_dir = orig_thumb_dir   # generated under the PRE-rename path
        source_thumb = thumbnail_dir / _THUMBNAIL_PREVIEW_NAME.format(index=req.thumbnail_index)
        # Frames extracted before the poster existed have only the preview.
        poster_frame = thumbnail_dir / _THUMBNAIL_POSTER_NAME.format(index=req.thumbnail_index)
        poster_source = poster_frame if poster_frame.exists() else source_thumb
        if source_thumb.exists():
            dest_thumb = thumbnail_dir / "selected.jpg"
            shutil.copy2(source_thumb, dest_thumb)
            thumbnail_url = f"/api/thumbnail/{thumbnail_dir.name}/selected.jpg"
            if poster_wanted:
                try:
                    poster_dest = file_path.with_name(file_path.stem + "-poster.jpg")
                    _write_sidecar(poster_dest, poster_source.read_bytes())
                    metadata["poster_path"] = poster_dest.name
                except Exception as poster_err:
                    # Never fail the save because the poster copy failed (e.g. a
                    # read-only media mount) — the NFO/metadata still lands.
                    print(f"WARNING: poster copy failed for {file_path}: {poster_err}")

    # ── Cover art from the provider (F3 parity) ─────────────────────────────
    # When no local frame was chosen, fetch the scene's poster next to the file
    # so the NFO can reference it — the batch rename path has done this since
    # F3; manual saves previously dropped the art on the floor. The fetch only
    # reaches public addresses and caps the size as it reads (F29); when it is
    # skipped the response says why.
    poster_note = None
    if poster_wanted and "poster_path" not in metadata:
        poster_note = await _fetch_scene_poster(file_path, metadata,
                                                required=req.embed_mode == "poster_only")

    # ── Fast path: NFO sidecar (tiny local XML) ─────────────────────────────
    # This is the durable, player-visible result and must not be gated on the
    # heavy container embed, so it is written synchronously and up front. Skipped
    # for the modes that write no NFO.
    if nfo_wanted:
        try:
            write_nfo(file_path, metadata)
        except ForeignSidecarLink as refused:
            raise HTTPException(status_code=409, detail=str(refused))
        except Exception as nfo_err:
            raise HTTPException(status_code=500, detail=f"Failed to write metadata sidecar: {nfo_err}")
    history.record_rewrites(_rewrites_since(sidecars_before))

    # Pre-embed content hash (F6): used for the user-confirm below AND passed to
    # the background embed job so it can re-key the cache entry once the
    # container write changes the file's bytes. The job cannot start before this
    # handler next waits, so the confirm always lands under this hash first.
    try:
        pre_oshash = compute_oshash(file_path)
    except Exception:
        pre_oshash = None

    # ── Heavy path: in-container embed dispatched to the background ──────────
    # Sidecar-only modes stop here; every other mode writes container tags off
    # the request path so the UI returns instantly.
    embed_job_id = None
    if writes_container(req.embed_mode):
        embed_job_id = uuid.uuid4().hex
        _job_create(embed_job_id, 1, kind="manual_embed")
        await asyncio.to_thread(_operations().set_state, [item_id], STATE_EMBEDDING)
        _start_tracked(_run_manual_embed_job(
            embed_job_id, file_path, metadata, req.embed_mode, pre_oshash,
            {str(file_path): (operation_id, item_id)},
        ))

    # R05: the editor's per-field choices, recorded against the values saved.
    if pre_oshash and req.field_choices is not None:
        _record_field_choices(pre_oshash, req, metadata)

    # A manual save is the strongest "this is the right scene" signal — record it
    # as a user-confirmed match so a future re-scan trusts it (D3). Best-effort;
    # the oshash is recomputed from the (existing, already path-validated) file.
    try:
        confirmed_scene = {
            # Provider identity survives the round trip (F7): a fetched scene
            # keeps its real id/source, so a LATER template rename of this file
            # writes the correct <uniqueid> too (rename meta reads scene.source).
            "id": metadata["id"],
            "source": metadata["source"],
            "title": metadata["title"],
            "site": metadata["site"],
            "performers": metadata["performers"],
            "release_date": metadata["release_date"],
            "tags": metadata["tags"],
            "description": metadata["description"],
            # Persist the user's quality so a later rename can use {quality} even
            # when the filename carries no resolution (formatter falls back to the
            # scene's quality). Absent for API matches, which have no quality.
            "quality": metadata["quality"],
            "manual_entry": True,
            "thumbnail_url": thumbnail_url,
            # Art + provider page survive into the confirm cache so a LATER
            # batch rename of this file writes the same NFO art references.
            "poster_url": metadata["poster_url"],
            "fanart_url": metadata["fanart_url"],
            "url": metadata["url"],
        }
        # Hash computed once above (F6) — the same value the background embed
        # job receives, so its rekey provably targets this entry.
        await asyncio.to_thread(_match_cache_confirm, pre_oshash, confirmed_scene, metadata["source"])
        # Catalog (R1): "organised" is the NFO-on-disk signal, so only mark it when
        # a sidecar was written. The match-cache confirm above (oshash-keyed) is
        # kept for every mode — it's match memory, independent of the NFO.
        if nfo_wanted:
            catalog.mark_organized(
                str(file_path), oshash=pre_oshash, scene_id=metadata["id"],
                source=metadata["source"], confidence=100.0, confirmed=True,
            )
    except Exception:
        pass

    return {
        "success":       True,
        "thumbnail_url":  thumbnail_url,
        "metadata":       metadata,
        "embed_job_id":   embed_job_id,   # null for sidecar-only modes — nothing to poll
        # Template-rename outcome: the (possibly new) on-disk path, whether a
        # rename happened, and an honest note when it was skipped/failed.
        "new_path":      str(file_path),
        "renamed":       renamed,
        "rename_note":   rename_note,
        "poster_note":   poster_note,
        "companions":    companion_outcomes,
    }


@app.get("/api/thumbnail/{file_stem}/{filename}")
async def serve_thumbnail(file_stem: str, filename: str):
    """
    Serve a generated thumbnail image.
    Path parameters are sanitised to plain filenames before use (no directory
    components allowed) to prevent path-traversal attacks.
    """
    # Strip any directory components — only the bare filename is accepted.
    safe_stem = Path(file_stem).name
    safe_name = Path(filename).name

    # Reject empty, "." and ".." components.
    # Path("..").name returns ".." (non-empty), so an explicit check is required
    # to prevent stem/name from being used as a relative traversal component
    # once concatenated (e.g. DATA_DIR/"thumbnails"/".."/name → DATA_DIR/name).
    _INVALID = {"", ".", ".."}
    if safe_stem in _INVALID or safe_name in _INVALID:
        raise HTTPException(status_code=400, detail="Invalid thumbnail path")

    thumbnail_path = (DATA_DIR / "thumbnails" / safe_stem / safe_name).resolve()

    # Defence-in-depth: confirm the resolved path is still inside the thumbnails
    # subdirectory.  The startswith check uses a trailing "/" to prevent the
    # prefix /data/thumbnails from matching /data/thumbnails2 etc.
    thumbnails_dir = (DATA_DIR / "thumbnails").resolve()
    if not str(thumbnail_path).startswith(str(thumbnails_dir) + "/"):
        raise HTTPException(status_code=403, detail="Access denied")

    if not thumbnail_path.exists():
        raise HTTPException(status_code=404, detail="Thumbnail not found")

    return FileResponse(str(thumbnail_path), media_type="image/jpeg")


# ─── Version / update notifier (F17) ───────────────────────────────────

@app.get("/api/version")
async def get_version(refresh: int = Query(0, ge=0, le=1)):
    """Running version plus (cached) newer-release info from GitHub.

    ``update`` is null when: up to date, check disabled (AMM_UPDATE_CHECK=0),
    or GitHub unreachable — background failures are silent. Read-only:
    downloading and installing updates live in the desktop shell
    (electron/updater.js), never behind an HTTP endpoint.

    ``?refresh=1`` (Settings "Check for updates" button) forces a fresh GitHub
    query past the daily cache and reports the honest outcome in
    ``refresh_state``: "ok" | "unreachable" | "throttled" (30s floor) |
    "disabled" (AMM_UPDATE_CHECK=0 always wins). Still read-only, so exposing
    it on a LAN Docker port adds no attack surface beyond a rate-floored
    outbound GET to the GitHub API.
    """
    refresh_state = await _force_update_refresh() if refresh else None
    return {
        "version": APP_VERSION,
        "native": _AMM_NATIVE,
        "update_check": _AMM_UPDATE_CHECK,
        "releases_url": _RELEASES_URL,
        "update": await _get_update_info(),
        "refresh_state": refresh_state,
    }


# ─── Health Check ──────────────────────────────────────────────────────

_HEALTHY = "healthy"


@app.get("/api/health")
async def health_check(request: Request):
    """
    Health check endpoint. ``tools`` (F2) reports whether each external A/V
    tool actually resolves (env override or PATH) — the capability "doctor"
    behind the Settings system-check line.

    The route is open so that a container health check needs no credential. A
    caller who is not signed in learns only that the server is up: the version
    and what is configured would tell a stranger what to try.
    """
    if not _api_guard.is_signed_in(request.headers):
        return {"status": _HEALTHY}
    return {
        "status": _HEALTHY,
        "version": APP_VERSION,
        "tpdb_configured": tpdb is not None,
        "stashdb_configured": stashdb is not None,
        "tools": _tool_health(),
    }


# Tool availability, cached (health is polled; which() hits the filesystem).
_tool_health_cache: dict = {"at": 0.0, "data": None}


def _tool_health() -> dict:
    now = _time.time()
    if _tool_health_cache["data"] is not None and now - _tool_health_cache["at"] < 60:
        return _tool_health_cache["data"]
    data = {
        # ffmpeg/ffprobe resolve via AMM_FFMPEG/AMM_FFPROBE (bundled) or PATH.
        "ffmpeg":        shutil.which(ffmpeg_path()) is not None,
        "ffprobe":       shutil.which(ffprobe_path()) is not None,
        "mkvpropedit":   _mkvpropedit_path() is not None,
        "atomicparsley": _atomicparsley_path() is not None,
    }
    _tool_health_cache.update(at=now, data=data)
    return data


# Support report (F24): which tool copies run, and whether they are the ones the
# build shipped. Kept off /api/health, which answers without a token.
_BUILD_MANIFEST_NAME = "build-manifest.json"
_BUNDLED_TOOL_VARIABLES = ("AMM_FFMPEG", "AMM_FFPROBE", "AMM_MKVPROPEDIT", "AMM_MKVEXTRACT", "AMM_ATOMICPARSLEY")
_TOOL_RESOLVERS = {
    "ffmpeg": lambda: shutil.which(ffmpeg_path()),
    "ffprobe": lambda: shutil.which(ffprobe_path()),
    "mkvpropedit": _mkvpropedit_path,
    "mkvextract": _mkvextract_path,
    "atomicparsley": _atomicparsley_path,
}
_BUILD_FIELDS = ("target", "arch", "app_version", "python", "requirements_lock_sha256")
ORIGIN_SHIPPED = "shipped"            # the exact binary the build recorded
ORIGIN_NOT_SHIPPED = "not-shipped"    # another copy: a system fallback or a replaced file
ORIGIN_UNRECORDED = "unrecorded"      # no build manifest to compare with
ORIGIN_MISSING = "missing"


def _read_build_manifest() -> Optional[dict]:
    """The manifest the build wrote: next to the app in Docker, beside the bundled
    tools in the desktop packages. None when this copy was not built that way."""
    candidates = [Path(__file__).resolve().parent.parent / _BUILD_MANIFEST_NAME]
    candidates += [Path(os.environ[name]).parent.parent / _BUILD_MANIFEST_NAME
                   for name in _BUNDLED_TOOL_VARIABLES if os.environ.get(name)]
    for candidate in candidates:
        if candidate.is_file():
            return json.loads(candidate.read_text(encoding="utf-8"))
    return None


@functools.lru_cache(maxsize=32)
def _tool_fingerprint(binary: str, tool: str, size: int, modified_ns: int) -> tuple:
    """Version and checksum of one binary; size and mtime key the cache."""
    return tool_version(binary, tool), file_sha256(real_binary(binary))


def _tool_origin(checksum: Optional[str], record: Optional[dict]) -> str:
    if checksum is None:
        return ORIGIN_MISSING
    if record is None:
        return ORIGIN_UNRECORDED
    return ORIGIN_SHIPPED if checksum == record.get("sha256") else ORIGIN_NOT_SHIPPED


def _tool_report() -> dict:
    manifest = _read_build_manifest()
    shipped = manifest.get("tools", {}) if manifest else None
    tools = {}
    for tool, resolve in _TOOL_RESOLVERS.items():
        binary = resolve()
        version, checksum = None, None
        if binary:
            status = os.stat(real_binary(binary))
            version, checksum = _tool_fingerprint(binary, tool, status.st_size, status.st_mtime_ns)
        record = shipped.get(tool, {}) if shipped is not None else None
        tools[tool] = {
            "available": binary is not None,
            "version": version,
            "shipped_as": record.get("source") if record is not None else None,
            "origin": _tool_origin(checksum, record),
        }
    build = {field: manifest.get(field) for field in _BUILD_FIELDS} if manifest else None
    return {"build": build, "tools": tools}


@app.get("/api/tools")
async def tool_report():
    """Each external tool's version and whether it is the copy the build shipped."""
    return await asyncio.to_thread(_tool_report)
