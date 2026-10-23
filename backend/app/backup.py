"""Consistent SQLite backups and verified restores.

Backups use SQLite's online backup API, so they are consistent even while the app is running and
include data still held in the -wal file. Every backup is integrity-checked after writing.
Restores are OFFLINE operations: stop the app first (see docs/DEPLOYMENT.md).
"""

from __future__ import annotations

import logging
import shutil
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

log = logging.getLogger("fba.backup")


class BackupError(RuntimeError):
    pass


def sqlite_path(database_url: str) -> Path | None:
    """File path of a sqlite:/// URL, or None for other databases / in-memory."""
    if not database_url.startswith("sqlite:///") or ":memory:" in database_url:
        return None
    return Path(database_url[len("sqlite:///"):])


def _ro(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)


def inspect(path: Path) -> dict:
    """Integrity, data mode, schema version and row counts of a database file (read-only)."""
    con = _ro(path)
    try:
        integrity = con.execute("pragma integrity_check").fetchone()[0]
        meta = dict(con.execute("select key, value from app_meta").fetchall())
        tables = [t for (t,) in con.execute(
            "select name from sqlite_master where type='table' and name not like 'sqlite_%'")]
        counts = {t: con.execute(f'select count(*) from "{t}"').fetchone()[0] for t in tables}
    finally:
        con.close()
    return {"integrity": integrity, "data_mode": meta.get("data_mode"),
            "schema_version": meta.get("schema_version"), "counts": counts}


def backup_database(db_path: Path, dest_dir: Path, label: str = "manual",
                    keep: int | None = None) -> Path:
    """Write a verified, self-contained copy of db_path into dest_dir. Never overwrites."""
    if not db_path.exists():
        raise BackupError(f"Database file not found: {db_path}")
    dest_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    target = dest_dir / f"{db_path.stem}-{label}-{stamp}.db"
    if target.exists():
        raise BackupError(f"Refusing to overwrite existing backup {target}")
    src = _ro(db_path)
    dst = sqlite3.connect(target)
    try:
        src.backup(dst)
        dst.execute("pragma journal_mode=DELETE")  # single file, no -wal/-shm needed
    finally:
        dst.close()
        src.close()
    info = inspect(target)
    if info["integrity"] != "ok":
        target.unlink(missing_ok=True)
        raise BackupError(f"Backup failed its integrity check: {info['integrity']}")
    log.info("backup written: %s (%d tables)", target.name, len(info["counts"]))
    if keep:
        prune(dest_dir, db_path.stem, label, keep)
    return target


def prune(dest_dir: Path, stem: str, label: str, keep: int) -> list[Path]:
    """Keep only the newest `keep` backups with this label (other labels are untouched)."""
    files = sorted(dest_dir.glob(f"{stem}-{label}-*.db"), key=lambda p: p.name, reverse=True)
    removed = files[keep:]
    for f in removed:
        f.unlink()
    return removed


def restore_database(backup_path: Path, db_path: Path, expected_mode: str,
                     safety_dir: Path) -> Path | None:
    """Replace db_path with a verified backup. The current database is backed up first.

    OFFLINE ONLY: the app must be stopped. Returns the safety copy of the replaced database.
    """
    info = inspect(backup_path)
    if info["integrity"] != "ok":
        raise BackupError(f"Backup failed its integrity check: {info['integrity']}")
    if info["data_mode"] != expected_mode:
        raise BackupError(f"Backup is a '{info['data_mode']}' database; this installation is "
                          f"'{expected_mode}'. Refusing to restore.")
    safety = None
    if db_path.exists():
        safety = backup_database(db_path, safety_dir, label="pre-restore")
    for suffix in ("-wal", "-shm"):
        Path(str(db_path) + suffix).unlink(missing_ok=True)
    tmp = db_path.with_suffix(".restoring")
    shutil.copyfile(backup_path, tmp)
    tmp.replace(db_path)
    if inspect(db_path)["integrity"] != "ok":
        raise BackupError("Restored database failed its integrity check; the pre-restore copy "
                          f"is at {safety}")
    return safety
