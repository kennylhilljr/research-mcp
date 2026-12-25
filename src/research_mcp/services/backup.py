"""The nightly backup of ``state.db``, ``cache.db`` and ``config.toml`` (LLD-cache-v2 5.11).

``BackupService.backup_state`` builds the copy in ``backups/.tmp-<date>``, verifies it and
only then renames it to ``backups/<date>`` and prunes. A failed backup is kept under
``.failed-<date>`` and prunes nothing. Stored files and the trash are not backed up. The
optional Drive copy (step 6) is not built yet.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import sqlite3
from collections.abc import Callable
from contextlib import closing
from datetime import date, tzinfo
from pathlib import Path
from urllib.parse import quote

import anyio
import anyio.from_thread
import anyio.to_thread

from research_mcp.core.models import Clock
from research_mcp.platform.stores import BUSY_TIMEOUT_MS, MaintenanceRunRow, StateStore
from research_mcp.settings import Settings

_log = logging.getLogger(__name__)

BACKUP_CHECK = "backup_state"  # maintenance_runs.check_name
STEP_PAGES = 1024  # pages copied per step of the online backup
VERIFY_OPS = 100_000  # SQLite operations between two cancel checks of an integrity check
_NIGHTLY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


class BackupError(RuntimeError):
    """A backup failed. The message is a code: never a path or a file's content."""


def backups_dir(settings: Settings) -> Path:
    return Path(settings.paths.state_dir) / "backups"


def _is_nightly(name: str) -> bool:
    if _NIGHTLY.fullmatch(name) is None:  # fromisoformat also takes other ISO forms
        return False
    try:
        date.fromisoformat(name)
    except ValueError:
        return False
    return True


def nightly_folders(root: Path) -> list[Path]:
    """The folders named with a real ``YYYY-MM-DD`` date, oldest first; everything else is
    not a nightly backup (``pre-upgrade-*`` belongs to ``research-mcp upgrade``)."""
    if not root.is_dir():
        return []
    found = (p for p in root.iterdir() if _is_nightly(p.name) and p.is_dir() and not p.is_symlink())
    return sorted(found, key=lambda p: p.name)


class BackupService:
    """Makes, verifies and prunes the nightly folders. One backup runs at a time.

    ``config_path`` defaults to the ``config.toml`` that ``Settings`` reads; ``tz`` is the
    zone of the folder's date, ``None`` for the system's.
    """

    def __init__(
        self,
        state: StateStore,
        settings: Settings,
        clock: Clock,
        *,
        config_path: Path | None = None,
        tz: tzinfo | None = None,
    ) -> None:
        self._state = state
        self._clock = clock
        self._tz = tz
        self._root = backups_dir(settings)
        self._keep = settings.backup.keep
        self._databases = (
            Path(settings.paths.state_dir) / "state.db",
            Path(settings.paths.data_dir) / "cache.db",
        )
        self._config = config_path or Path.home() / ".config/research-mcp/config.toml"
        self._lock = anyio.Lock()

    # @spec CACHE-49
    async def backup_state(self) -> Path:
        """Back up now and return the day's folder; raise ``BackupError`` when it fails.

        A cancel before the new folder is renamed into place leaves everything as it was;
        after that the row is still written, so a published folder always has one."""
        async with self._lock:
            day = self._clock.now().astimezone(self._tz).date().isoformat()
            try:
                folder = await anyio.to_thread.run_sync(self._build, day)
            except BackupError as exc:
                _log.warning("backup.failed", extra={"code": str(exc)})
                await self._record(ok=False, detail=str(exc))
                raise
            await self._record(ok=True, detail=day)
            await anyio.to_thread.run_sync(self._prune)
            return folder

    async def _record(self, *, ok: bool, detail: str) -> None:
        row = MaintenanceRunRow(ts=self._clock.now(), check_name=BACKUP_CHECK, ok=ok, detail=detail)
        with anyio.CancelScope(shield=True):
            await self._state.maintenance_run_put(row)

    # The methods and functions below run in a worker thread.

    def _build(self, day: str) -> Path:
        """Copy, verify and rename into place."""
        check_cancelled = anyio.from_thread.check_cancelled
        tmp, final = self._root / f".tmp-{day}", self._root / day
        try:
            _private_dir(self._root)
            _remove(tmp)  # left by a run that was killed
            _private_dir(tmp)
            versions = {
                source.name: _copy_database(source, tmp / source.name, check_cancelled)
                for source in self._databases
            }
            if self._config.exists():
                _create_private(tmp / "config.toml", self._config.read_bytes())
            for name, version in versions.items():
                _verify(tmp / name, version, check_cancelled)
            check_cancelled()  # the last chance: from here the publication completes
            _publish(tmp, final, self._root / f".old-{day}")
        except (BackupError, sqlite3.Error, OSError) as exc:
            self._keep_failed(tmp, self._root / f".failed-{day}")
            if isinstance(exc, BackupError):
                raise
            raise BackupError(type(exc).__name__) from exc
        except BaseException:  # cancelled: the daemon is stopping, nothing to inspect
            shutil.rmtree(tmp, ignore_errors=True)
            raise
        return final

    @staticmethod
    def _keep_failed(tmp: Path, failed: Path) -> None:
        """Keep the newest failed copy of the day for inspection."""
        try:
            if tmp.exists():
                _remove(failed)
                os.rename(tmp, failed)
        except OSError as exc:
            _log.warning("backup.keep_failed", extra={"error": type(exc).__name__})

    def _prune(self) -> None:
        """Delete the oldest nightly folders beyond ``backup.keep``. The backup already
        succeeded, so a folder that cannot be deleted is a warning; the next run retries."""
        try:
            for folder in nightly_folders(self._root)[: -self._keep]:
                shutil.rmtree(folder)
        except OSError as exc:
            _log.warning("backup.prune_failed", extra={"error": type(exc).__name__})


def _private_dir(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.chmod(0o700)


def _create_private(path: Path, data: bytes = b"") -> None:
    """A new file that is mode 0600 from the start, whatever the umask."""
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as out:
        out.write(data)
        out.flush()
        os.fsync(out.fileno())


def _remove(folder: Path) -> None:
    if folder.exists():
        shutil.rmtree(folder)


def _copy_database(source: Path, target: Path, on_step: Callable[[], None]) -> int:
    """Copy with the online backup API and return the schema version of the source;
    ``on_step`` runs between steps and may raise.

    The open read transaction pins one WAL snapshot. Without it every commit of the daemon
    would restart the copy, and a large ``cache.db`` might never finish.
    """
    _create_private(target)
    uri = f"file:{quote(str(source))}?mode=ro"
    timeout = BUSY_TIMEOUT_MS / 1000
    with (
        closing(sqlite3.connect(uri, uri=True, timeout=timeout, isolation_level=None)) as src,
        closing(sqlite3.connect(target)) as dst,
    ):
        src.execute("BEGIN")
        version = int(src.execute("PRAGMA user_version").fetchone()[0])  # starts the snapshot
        src.backup(dst, pages=STEP_PAGES, progress=lambda *_: on_step())
    return version


def _verify(path: Path, version: int, on_progress: Callable[[], None]) -> None:
    """Run ``PRAGMA integrity_check`` on the copy and compare its schema version with the
    source's. SQLite calls an empty file sound, and version 0 has no schema, so both fail.

    The copy is opened read-only, so a missing file is an error and is not recreated;
    ``immutable`` also keeps SQLite from adding ``-wal`` and ``-shm`` files beside it.
    ``on_progress`` runs during the check and may raise to stop it.
    """

    def interrupt() -> int:
        try:
            on_progress()
        except BaseException:  # noqa: BLE001 - SQLite drops it; raised again below
            return 1
        return 0

    uri = f"file:{quote(str(path))}?mode=ro&immutable=1"
    try:
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            conn.set_progress_handler(interrupt, VERIFY_OPS)
            rows = conn.execute("PRAGMA integrity_check").fetchall()
            conn.set_progress_handler(None, 0)
            found = int(conn.execute("PRAGMA user_version").fetchone()[0])
    except sqlite3.Error as exc:
        on_progress()  # an interrupted check is a cancel, not a failed copy
        raise BackupError(f"integrity_check_failed:{path.name}") from exc
    if rows != [("ok",)]:
        raise BackupError(f"integrity_check_failed:{path.name}")
    if version < 1 or found != version:
        raise BackupError(f"schema_mismatch:{path.name}")


def _publish(tmp: Path, final: Path, old: Path) -> None:
    """Rename ``tmp`` to ``final``. An earlier folder of that date is set aside as ``old``
    first, because a rename cannot replace a full folder, and put back if the rename fails."""
    if final.exists():
        _remove(old)
        os.rename(final, old)
    try:
        os.rename(tmp, final)
    except OSError:
        if old.exists():
            os.rename(old, final)
        raise
    shutil.rmtree(old, ignore_errors=True)
