"""One throwaway app instance for the backup round-trip test (R11).

Run as ``python -m tests.backup_instance <command> ...`` with its own DATA_DIR;
prints one JSON document. Each instance is a separate process because the app
binds every store to DATA_DIR when it is imported.
"""

import hashlib
import json
import os
import sqlite3
import sys
import time
import zipfile
from contextlib import closing
from pathlib import Path
from unittest import mock

os.environ.setdefault("AMM_UPDATE_CHECK", "0")

import app.main as main
from app.core import backup
from tests.settled_client import SettledClient

client = SettledClient(main.app)
DATA_DIR = main.DATA_DIR


def dump() -> dict:
    """Every record the app keeps, in a comparable form."""
    state = {}
    for name in main._BACKUP_DATABASES:
        with closing(sqlite3.connect(str(DATA_DIR / name))) as connection:
            tables = [row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
            state[name] = {table: sorted(map(list, connection.execute(f'SELECT * FROM "{table}"')))
                           for table in sorted(tables)}
    for name in main._BACKUP_JSON_STORES:
        state[name] = main._BACKUP_JSON_STORES[name].get()
    history_file = DATA_DIR / "history.json"
    rows = json.loads(history_file.read_text()) if history_file.exists() else []
    state["history"] = [{**row, "old_path": Path(row["old_path"]).name if row["action"] == "sidecar_replaced"
                         else row["old_path"]} for row in rows]
    state["settings"] = main._load_settings()
    copies = DATA_DIR / backup.SIDECAR_FOLDER
    state["sidecar_copies"] = {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                               for path in sorted(copies.iterdir())} if copies.is_dir() else {}
    return state


def save(video: Path, title: str) -> None:
    response = client.post("/api/save-manual-metadata", json={
        "file_path": str(video), "title": title, "performers": ["Ann"], "embed_mode": "nfo_only",
        "scene_id": "t-1", "source": "tpdb", "field_choices": {"title": {"source": "tpdb", "locked": True}},
        "sources": {"tpdb": {"id": "t-1", "title": title}}})
    assert response.status_code == 200, response.text


def seed(media: Path) -> None:
    video = media / "clip.mp4"
    video.write_bytes(os.urandom(64 * 1024))
    save(video, "First title")
    save(video, "Second title")          # replaces the NFO: a sidecar copy and an undoable history row
    main.catalog.upsert_scanned([{"path": str(video), "oshash": main.compute_oshash(video), "size": 65536}])
    main.catalog.mark_organized(str(video), scene_id="t-1", source="tpdb", confidence=0.9, confirmed=True)
    main._review_store.create("Weekend batch", {"files": [str(video)], "checked": [0]})
    main._watch_store.add_root(str(media), media.stat().st_dev, time.time())
    main._match_cache_store.mutate(lambda cache: cache.__setitem__("0123456789abcdef", {"scene": {"id": "t-1"}}) or True)
    main._performer_aliases_store.mutate(lambda aliases: aliases.__setitem__("ann b", "Ann") or True)
    main._save_settings({**main._load_settings(), "tpdb_api_key": "key-from-A", "locale": "de"})


def make_backup(include_secrets: bool) -> dict:
    response = client.post("/api/backups", json={"include_secrets": include_secrets})
    assert response.status_code == 200, response.text
    return {**response.json(), "path": str(DATA_DIR / "backups" / response.json()["name"])}


def restore(archive: Path) -> dict:
    main._save_settings({"tpdb_api_key": "key-from-B", "locale": "fr"})
    uploaded = client.post("/api/backups/upload", content=archive.read_bytes())
    assert uploaded.status_code == 200, uploaded.text
    preview = client.post("/api/backups/preview", json={"name": uploaded.json()["name"]}).json()
    refused = client.post("/api/backups/restore", json={"name": uploaded.json()["name"]})
    # Another installation's archive is unsigned here, so it restores once trusted (A18).
    restored = client.post("/api/backups/restore", json={"name": uploaded.json()["name"], "trust_unsigned": True})
    return {"preview": preview, "untrusted_status": refused.status_code,
            "status": restored.status_code, "response": restored.json()}


def revert_sidecar(media: Path) -> dict:
    entry = next(row for row in main.history.entries if row.action == "sidecar_replaced")
    response = client.post("/api/history/revert", json={"id": entry.id})
    return {"status": response.status_code, "body": response.json(),
            "nfo": (media / "clip.nfo").read_text(encoding="utf-8")}


def main_command(command: str, arguments: list[str]) -> dict:
    if command == "seed":
        media = Path(arguments[0])
        seed(media)
        plain, with_secrets = make_backup(False), make_backup(True)
        with zipfile.ZipFile(plain["path"]) as archive:
            plain_settings = json.loads(archive.read("settings.json"))
        with zipfile.ZipFile(with_secrets["path"]) as archive:
            secret_settings = json.loads(archive.read("settings.json"))
        return {"dump": dump(), "plain": plain, "with_secrets": with_secrets,
                "plain_settings": plain_settings, "secret_settings": secret_settings}
    if command == "restore":
        outcome = restore(Path(arguments[0]))
        copies_here = all(Path(row.old_path).parent == DATA_DIR / backup.SIDECAR_FOLDER
                          for row in main.history.entries if row.action == "sidecar_replaced")
        return {**outcome, "dump": dump(), "copies_here": copies_here, "revert": revert_sidecar(Path(arguments[1]))}
    if command == "restore-failing":
        before = dump()
        real_replace, calls = main.history.replace_all, []

        def fail_the_restore_only(rows):
            calls.append(rows)
            if len(calls) == 1:
                raise OSError("disk full")
            return real_replace(rows)

        with mock.patch.object(main.history, "replace_all", side_effect=fail_the_restore_only):
            outcome = restore(Path(arguments[0]))
        after = dump()
        return {**outcome, "unchanged": before["catalog.db"] == after["catalog.db"]
                and before["history"] == after["history"] and before["match_cache.json"] == after["match_cache.json"],
                "settings": after["settings"]}
    raise SystemExit(f"unknown command {command}")


if __name__ == "__main__":
    print(json.dumps(main_command(sys.argv[1], sys.argv[2:])))
