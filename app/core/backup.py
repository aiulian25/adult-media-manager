"""Backup and restore of the app's own state (R11).

A backup is one zip: a manifest plus a consistent copy of every state store —
the SQLite databases through SQLite's backup API, the JSON stores as they are on
disk once flushed, and the sidecar copies that make NFO and image rewrites
undoable. Media files, thumbnails and staging are not state, so they are never
in it. The API keys in settings.json are left out unless the user includes them.

The manifest lists each member's size and SHA-256. An archive with a member that
is missing, extra, unlisted or changed since it was written is refused before
anything is restored. The manifest is also signed with a key that never leaves
this installation's data folder (A18): an archive edited elsewhere, even with its
checksums rewritten to match, no longer carries a valid signature. An archive from
another installation is unsigned here too, so a restore asks before trusting it.
"""

import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import sqlite3
import zipfile
from contextlib import closing
from pathlib import Path, PurePosixPath
from typing import Optional

from app.core.file_commit import create_private_file
from app.core.sidecars import ACTION_SIDECAR_REPLACED, SIDECAR_BACKUP_FOLDER

FORMAT = "adult-media-manager-state"
FORMAT_VERSION = 1
MANIFEST = "manifest.json"
SIDECAR_FOLDER = SIDECAR_BACKUP_FOLDER
SECRET_SETTINGS = ("tpdb_api_key", "stashdb_api_key")
SIDECAR_NAME = re.compile(r"^[0-9a-f]{32}-[^/\\]+$")
SIGNATURE_FIELD = "signature"
_SIGNING_KEY_BYTES = 32


class ArchiveRefused(Exception):
    """The archive is not a backup this app can restore; the message says why."""


def file_digest(path: Path) -> str:
    with open(path, "rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def snapshot_database(source: Path, destination: Path) -> None:
    """A consistent copy of a live SQLite database, taken while it stays in use."""
    with closing(sqlite3.connect(str(source))) as live, closing(sqlite3.connect(str(destination))) as copy:
        live.backup(copy)


def replace_database(source: Path, destination: Path) -> None:
    """Replace a live database's content with `source`'s, in one SQLite transaction.

    Open connections to `destination` see the new content on their next query."""
    with closing(sqlite3.connect(str(source))) as restored, closing(sqlite3.connect(str(destination))) as live:
        restored.backup(live)


def schema_version(path: Path) -> int:
    with closing(sqlite3.connect(str(path))) as connection:
        return connection.execute("PRAGMA user_version").fetchone()[0]


def table_counts(path: Path) -> dict[str, int]:
    with closing(sqlite3.connect(str(path))) as connection:
        tables = [row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        return {table: connection.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0] for table in tables}


def without_secrets(settings: dict) -> dict:
    return {key: value for key, value in settings.items() if key not in SECRET_SETTINGS}


def restored_settings(archived: dict, current: dict) -> dict:
    """The archive's settings; keys the archive does not carry keep their current value."""
    kept = {key: current[key] for key in SECRET_SETTINGS if key in current and key not in archived}
    return {**archived, **kept}


def remap_sidecar_backups(entries: list[dict], old_folder: str, new_folder: Path) -> list[dict]:
    """History rows point at their sidecar copies by absolute path; follow them to this data folder."""
    prefix = old_folder.rstrip("/") + "/"
    remapped = []
    for entry in entries:
        if not isinstance(entry, dict):
            remapped.append(entry)      # left for the restore's check to report as damaged
            continue
        old_path = entry.get("old_path") or ""
        if entry.get("action") == ACTION_SIDECAR_REPLACED and old_path.startswith(prefix):
            entry = {**entry, "old_path": str(new_folder / old_path[len(prefix):])}
        remapped.append(entry)
    return remapped


def signing_key(path: Path) -> bytes:
    """This installation's key for signing its backups, made on first use. It is never
    put into a backup, so an archive can't carry what would sign an edited copy."""
    try:
        return path.read_bytes()
    except FileNotFoundError:
        pass
    key = secrets.token_bytes(_SIGNING_KEY_BYTES)
    try:
        with create_private_file(path) as stream:
            stream.write(key)
    except FileExistsError:
        return path.read_bytes()
    return key


def _manifest_signature(manifest: dict, key: bytes) -> str:
    unsigned = {name: value for name, value in manifest.items() if name != SIGNATURE_FIELD}
    canonical = json.dumps(unsigned, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hmac.new(key, canonical, hashlib.sha256).hexdigest()


def is_signed_by(manifest: dict, key: bytes) -> bool:
    """Whether this installation made the archive and nothing in it changed since."""
    signature = manifest.get(SIGNATURE_FIELD)
    return isinstance(signature, str) and hmac.compare_digest(signature, _manifest_signature(manifest, key))


def write_archive(destination: Path, members: dict[str, Path], manifest: dict,
                  key: Optional[bytes] = None) -> dict:
    """Write `members` (archive name → file) and a manifest of their checksums, signed with `key`."""
    manifest = {**manifest, "format": FORMAT, "format_version": FORMAT_VERSION,
                "files": {name: {"size": path.stat().st_size, "sha256": file_digest(path)}
                          for name, path in members.items()}}
    if key is not None:
        manifest[SIGNATURE_FIELD] = _manifest_signature(manifest, key)
    partial = destination.with_name(destination.name + ".partial")
    try:
        with create_private_file(partial) as stream, zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(MANIFEST, json.dumps(manifest, indent=2))
            for name, path in members.items():
                archive.write(path, name)
        os.replace(partial, destination)
    finally:
        partial.unlink(missing_ok=True)
    return manifest


def _allowed_member(name: str, store_names) -> bool:
    if name in store_names:
        return True
    parts = PurePosixPath(name).parts
    return len(parts) == 2 and parts[0] == SIDECAR_FOLDER and bool(SIDECAR_NAME.match(parts[1]))


def _checked_manifest(archive: zipfile.ZipFile, store_names) -> dict:
    names = archive.namelist()
    if len(names) != len(set(names)):
        raise ArchiveRefused("The archive lists a file twice.")
    try:
        manifest = json.loads(archive.read(MANIFEST))
    except KeyError:
        raise ArchiveRefused("This is not a backup made by this app: it has no manifest.") from None
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise ArchiveRefused("The backup's manifest is damaged.") from None
    if not isinstance(manifest, dict) or manifest.get("format") != FORMAT:
        raise ArchiveRefused("This is not a backup made by this app.")
    version = manifest.get("format_version")
    if not isinstance(version, int) or version > FORMAT_VERSION:
        raise ArchiveRefused("This backup was made by a newer version of the app. Update the app first.")
    files = manifest.get("files")
    well_formed = isinstance(files, dict) and all(
        isinstance(meta, dict) and isinstance(meta.get("size"), int) and isinstance(meta.get("sha256"), str)
        for meta in files.values())
    if not well_formed:
        raise ArchiveRefused("The backup's manifest is damaged.")
    if set(names) - {MANIFEST} != set(files):
        raise ArchiveRefused("The backup's files do not match its manifest: something was added or removed.")
    unexpected = [name for name in files if not _allowed_member(name, store_names)]
    if unexpected:
        raise ArchiveRefused("The backup contains a file the app does not restore.")
    for name, meta in files.items():
        if archive.getinfo(name).file_size != meta["size"]:
            raise ArchiveRefused("A file in the backup changed after the backup was made.")
    return manifest


def read_manifest(path: Path, store_names) -> dict:
    """The archive's checked manifest, without extracting anything."""
    try:
        with zipfile.ZipFile(path) as archive:
            return _checked_manifest(archive, store_names)
    except (zipfile.BadZipFile, OSError):
        raise ArchiveRefused("The file is not a readable zip archive.") from None


def extract_archive(path: Path, folder: Path, store_names) -> dict:
    """Extract a verified archive into `folder`; refuse it if any member is not as listed."""
    try:
        with zipfile.ZipFile(path) as archive:
            manifest = _checked_manifest(archive, store_names)
            needed = sum(meta["size"] for meta in manifest["files"].values())
            if needed > shutil.disk_usage(folder).free:
                raise ArchiveRefused("There is not enough free space to check this backup.")
            for name, meta in manifest["files"].items():
                target = folder / name
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(name) as stream, open(target, "xb") as out:
                    shutil.copyfileobj(stream, out)
                if file_digest(target) != meta["sha256"]:
                    raise ArchiveRefused("A file in the backup changed after the backup was made.")
    except zipfile.BadZipFile:
        raise ArchiveRefused("The file is not a readable zip archive, or part of it is damaged.") from None
    return manifest
