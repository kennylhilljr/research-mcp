"""The Drive archive folder: detection and target health (LLD-cache-v2 5.1, 5.7).

Detection only proposes folders. With ``archive.target = auto`` nothing is used until the
owner sets ``archive.confirmed_path``. File calls run in threads because a Drive folder
can block; a caller that sets a deadline can abandon them.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal, Protocol

import anyio.to_thread
from pydantic import BaseModel, ConfigDict

from research_mcp.settings import ArchiveSettings

PROBE_NAME = ".research-mcp-probe"
DRIVE_PROCESS = "Google Drive"
_PGREP = "/usr/bin/pgrep"
_PGREP_TIMEOUT_SECONDS = 5
# Checks run in threads; without a lock, one would find the probe another is still using.
# One lock for each folder, so a folder that blocks does not hold up the others.
_PROBE_LOCKS: dict[str, threading.Lock] = {}


class TargetHealth(BaseModel):
    model_config = ConfigDict(defer_build=True)

    exists: bool
    writable: bool
    access: Literal["granted", "tcc_denied", "unknown"]
    drive_app_running: bool
    free_bytes: int | None  # None when the folder cannot be measured


class FileProviderPort(Protocol):
    def is_uploaded(self, path: Path) -> bool | None: ...  # None means unknown


class ProcessProbePort(Protocol):
    def running(self, name: str) -> bool: ...


class PgrepProcessProbe:
    """``pgrep -x <name>``, with no shell."""

    def __init__(self, runner: Callable[..., subprocess.CompletedProcess[Any]] = subprocess.run):
        self._runner = runner

    def running(self, name: str) -> bool:
        try:
            done = self._runner(
                [_PGREP, "-x", name], capture_output=True, timeout=_PGREP_TIMEOUT_SECONDS
            )
        except (OSError, subprocess.TimeoutExpired):
            return False
        return done.returncode == 0


class ArchiveFolderError(ValueError):
    """No folder is confirmed, or ``archive.subfolder`` leads outside it."""


class ArchiveService:
    def __init__(
        self, settings: ArchiveSettings, *, cloud_storage: Path, processes: ProcessProbePort
    ) -> None:
        self._settings = settings
        self._cloud_storage = cloud_storage
        self._processes = processes

    # @spec CACHE-40
    async def detect(self) -> list[Path]:
        """Candidate Drive folders for the owner to confirm; none of them is used here."""
        return await anyio.to_thread.run_sync(
            _candidates, self._cloud_storage, abandon_on_cancel=True
        )

    def confirmed_folder(self) -> Path | None:
        """``archive.confirmed_path``, else an explicit ``archive.target``; None when neither."""
        folder = self._settings.confirmed_path
        if folder is None:
            if self._settings.target == "auto":
                return None
            folder = Path(self._settings.target)
        folder = folder.expanduser()
        return folder if folder.is_absolute() else None

    async def destination(self, year: int) -> Path:
        """The folder for one year's files. It is not created here."""
        folder = self.confirmed_folder()
        if folder is None:
            raise ArchiveFolderError("no archive folder is confirmed")
        subfolder = self._settings.subfolder.replace("{year}", str(year))
        return await anyio.to_thread.run_sync(_inside, folder, subfolder, abandon_on_cancel=True)

    # @spec CACHE-44
    async def check_target(self) -> TargetHealth:
        """Health of the confirmed folder; the year folders in it may not exist yet."""
        running = await anyio.to_thread.run_sync(
            self._processes.running, DRIVE_PROCESS, abandon_on_cancel=True
        )
        folder = self.confirmed_folder()
        if folder is None:
            return TargetHealth(
                exists=False,
                writable=False,
                access="unknown",
                drive_app_running=running,
                free_bytes=None,
            )
        return await anyio.to_thread.run_sync(_inspect, folder, running, abandon_on_cancel=True)


def _candidates(cloud_storage: Path) -> list[Path]:
    return sorted(path for path in cloud_storage.glob("GoogleDrive-*/My Drive") if path.is_dir())


def _inside(folder: Path, subfolder: str) -> Path:
    root = folder.resolve()
    # resolve() follows links and "..", so the check is on where a write would really land.
    result = (root / subfolder).resolve()
    if not result.is_relative_to(root):
        raise ArchiveFolderError("archive.subfolder leads outside the confirmed folder")
    return result


def _inspect(folder: Path, drive_app_running: bool) -> TargetHealth:
    health = TargetHealth(
        exists=False,
        writable=False,
        access="unknown",
        drive_app_running=drive_app_running,
        free_bytes=None,
    )
    try:
        health.exists = folder.is_dir()
        if health.exists:
            health.free_bytes = _free_bytes(folder)
            _write_probe(folder / PROBE_NAME)
            health.writable = True
            health.access = "granted"
    except PermissionError:
        health.access = "tcc_denied"
    except OSError:
        pass  # not writable for another reason, such as a full or read-only volume
    return health


def _free_bytes(folder: Path) -> int | None:
    try:
        return shutil.disk_usage(folder).free
    except PermissionError:
        raise
    except OSError:
        return None  # the volume cannot say; the probe still tells whether it is writable


def _write_probe(probe: Path) -> None:
    with _PROBE_LOCKS.setdefault(os.path.realpath(probe.parent), threading.Lock()):
        # O_EXCL fails on anything already at this name, links included, so the check
        # never overwrites or removes a file that it did not create.
        descriptor = os.open(probe, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(descriptor, b"probe\n")
        finally:
            os.close(descriptor)
            probe.unlink(missing_ok=True)
