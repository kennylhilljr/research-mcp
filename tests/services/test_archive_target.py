"""Archive target detection and health, on a temporary folder shaped like CloudStorage."""

import asyncio
import os
import shutil
import subprocess
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from research_mcp.services.archive import (
    PROBE_NAME,
    ArchiveFolderError,
    ArchiveService,
    PgrepProcessProbe,
)
from research_mcp.settings import ArchiveSettings
from research_mcp.testing.archive import FakeFileProvider, FakeProcessProbe


@pytest.fixture
def cloud(tmp_path: Path) -> Path:
    return tmp_path / "CloudStorage"


@pytest.fixture
def drive(cloud: Path) -> Path:
    folder = cloud / "GoogleDrive-test" / "My Drive"
    folder.mkdir(parents=True)
    return folder


@pytest.fixture
def locked(drive: Path) -> Iterator[Path]:
    drive.chmod(0o500)
    yield drive
    drive.chmod(0o700)


def service(
    cloud: Path, processes: FakeProcessProbe | None = None, **settings: Any
) -> ArchiveService:
    return ArchiveService(
        ArchiveSettings(**settings),
        cloud_storage=cloud,
        processes=processes or FakeProcessProbe({"Google Drive"}),
    )


def entries(folder: Path) -> list[Path]:
    return list(folder.iterdir())


def real(folder: Path) -> Path:
    return folder.resolve()


async def test_detect_returns_every_drive_candidate(cloud: Path, drive: Path) -> None:
    """@spec CACHE-40: detection finds each GoogleDrive-*/My Drive folder, and only those."""
    other = cloud / "GoogleDrive-other" / "My Drive"
    other.mkdir(parents=True)
    (cloud / "Dropbox" / "My Drive").mkdir(parents=True)
    (cloud / "GoogleDrive-empty").mkdir()
    (cloud / "GoogleDrive-file").mkdir()
    (cloud / "GoogleDrive-file" / "My Drive").write_text("not a folder")

    assert await service(cloud).detect() == [other, drive]


async def test_detect_without_a_cloud_storage_folder_finds_nothing(cloud: Path) -> None:
    """@spec CACHE-40: a Mac without CloudStorage has no candidate."""
    assert await service(cloud).detect() == []


async def test_a_detected_folder_is_never_confirmed(cloud: Path, drive: Path) -> None:
    """@spec CACHE-40: with target auto, one candidate still waits for confirmed_path."""
    archive = service(cloud)

    assert await archive.detect() == [drive]
    assert archive.confirmed_folder() is None
    health = await archive.check_target()
    assert (health.exists, health.writable, health.access) == (False, False, "unknown")
    assert health.free_bytes is None
    with pytest.raises(ArchiveFolderError):
        await archive.destination(2026)
    assert entries(drive) == []


def test_confirmed_path_wins_over_an_explicit_target(tmp_path: Path, cloud: Path) -> None:
    """@spec CACHE-40: an explicit target needs no confirmation; a confirmed path wins."""
    explicit = tmp_path / "explicit"
    confirmed = tmp_path / "confirmed"

    assert service(cloud, target=str(explicit)).confirmed_folder() == explicit
    both = service(cloud, target=str(explicit), confirmed_path=confirmed)
    assert both.confirmed_folder() == confirmed
    assert service(cloud, confirmed_path=Path("relative")).confirmed_folder() is None


async def test_healthy_target(cloud: Path, drive: Path) -> None:
    """@spec CACHE-44: exists, writable, access, Drive app and free space; no probe remains."""
    processes = FakeProcessProbe({"Google Drive"})

    health = await service(cloud, processes, confirmed_path=drive).check_target()

    assert health.exists and health.writable and health.drive_app_running
    assert health.access == "granted"
    assert health.free_bytes is not None and health.free_bytes > 0
    assert processes.calls == ["Google Drive"]
    assert PROBE_NAME == ".research-mcp-probe"
    assert entries(drive) == []


async def test_drive_app_not_running(cloud: Path, drive: Path) -> None:
    """@spec CACHE-44: a stopped Drive app is reported."""
    health = await service(cloud, FakeProcessProbe(), confirmed_path=drive).check_target()

    assert health.writable
    assert not health.drive_app_running


async def test_missing_folder(cloud: Path, drive: Path) -> None:
    """@spec CACHE-44: a missing folder is neither there nor writable, and is not created."""
    missing = drive / "gone"

    health = await service(cloud, confirmed_path=missing).check_target()

    assert (health.exists, health.writable, health.access) == (False, False, "unknown")
    assert health.free_bytes is None
    assert not missing.exists()


async def test_permission_error_is_tcc_denied(cloud: Path, locked: Path) -> None:
    """@spec CACHE-44: a refused probe write reports tcc_denied."""
    health = await service(cloud, confirmed_path=locked).check_target()

    assert (health.exists, health.writable, health.access) == (True, False, "tcc_denied")


async def test_probe_never_writes_through_a_link(tmp_path: Path, cloud: Path, drive: Path) -> None:
    """@spec CACHE-44: a link at the probe name leaves the linked file unchanged."""
    victim = tmp_path / "victim"
    victim.write_text("keep")
    (drive / PROBE_NAME).symlink_to(victim)

    health = await service(cloud, confirmed_path=drive).check_target()

    assert (health.writable, health.access) == (False, "unknown")
    assert victim.read_text() == "keep"


async def test_file_checks_run_off_the_event_loop(
    cloud: Path, drive: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """@spec CACHE-44: a Drive folder that blocks does not block the event loop."""
    release = threading.Event()
    real_is_dir = Path.is_dir

    def blocking_is_dir(path: Path) -> bool:
        if path == drive:
            assert release.wait(5), "the event loop was blocked"
        return real_is_dir(path)

    monkeypatch.setattr(Path, "is_dir", blocking_is_dir)
    check = asyncio.create_task(service(cloud, confirmed_path=drive).check_target())
    await asyncio.sleep(0.01)
    release.set()

    assert (await check).writable


async def test_destination_fills_the_year(cloud: Path, drive: Path) -> None:
    """@spec CACHE-40: the subfolder is resolved inside the confirmed folder."""
    archive = service(cloud, confirmed_path=drive)
    expected = real(drive) / "Research Archive" / "2026"

    assert await archive.destination(2026) == expected
    assert entries(drive) == []


@pytest.mark.parametrize("subfolder", ["../{year}", "a/../../{year}", "/elsewhere/{year}"])
async def test_destination_outside_the_confirmed_folder_is_refused(
    cloud: Path, drive: Path, subfolder: str
) -> None:
    """@spec CACHE-40: a subfolder that leaves the confirmed folder is refused."""
    archive = service(cloud, confirmed_path=drive, subfolder=subfolder)

    with pytest.raises(ArchiveFolderError):
        await archive.destination(2026)


async def test_destination_through_a_link_out_is_refused(
    tmp_path: Path, cloud: Path, drive: Path
) -> None:
    """@spec CACHE-40: a linked subfolder cannot lead out of the confirmed folder."""
    (drive / "Research Archive").symlink_to(tmp_path)

    with pytest.raises(ArchiveFolderError):
        await service(cloud, confirmed_path=drive).destination(2026)


@pytest.mark.parametrize(("code", "running"), [(0, True), (1, False)])
def test_process_probe_runs_pgrep_without_a_shell(code: int, running: bool) -> None:
    """@spec CACHE-44: the real probe runs pgrep -x with an argument list."""
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def run(argv: list[str], **options: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append((argv, options))
        return subprocess.CompletedProcess(argv, code)

    assert PgrepProcessProbe(run).running("Google Drive") is running
    [(argv, options)] = calls
    assert argv == ["/usr/bin/pgrep", "-x", "Google Drive"]
    assert not options.get("shell")
    assert options["timeout"] > 0


@pytest.mark.parametrize("error", [OSError("no pgrep"), subprocess.TimeoutExpired("pgrep", 5)])
def test_process_probe_failure_reads_as_not_running(error: Exception) -> None:
    """@spec CACHE-44: a probe that cannot run does not report the app as running."""

    def run(argv: list[str], **options: Any) -> subprocess.CompletedProcess[bytes]:
        raise error

    assert not PgrepProcessProbe(run).running("Google Drive")


def test_fake_file_provider(tmp_path: Path) -> None:
    """@spec CACHE-44: the fake answers uploaded, pending or unknown for each path."""
    files = FakeFileProvider({tmp_path / "a": True, tmp_path / "b": False})

    assert [files.is_uploaded(tmp_path / name) for name in "abc"] == [True, False, None]
    assert files.calls == [tmp_path / name for name in "abc"]


@pytest.mark.parametrize("hard_link", [False, True])
async def test_probe_leaves_an_existing_file_alone(
    tmp_path: Path, cloud: Path, drive: Path, hard_link: bool
) -> None:
    """@spec CACHE-44: a file already at the probe name is not truncated or removed."""
    existing = tmp_path / "valuable" if hard_link else drive / PROBE_NAME
    existing.write_text("keep")
    if hard_link:
        (drive / PROBE_NAME).hardlink_to(existing)

    health = await service(cloud, confirmed_path=drive).check_target()

    assert (health.writable, health.access) == (False, "unknown")
    assert (drive / PROBE_NAME).read_text() == "keep"
    assert existing.read_text() == "keep"


async def test_checks_at_the_same_time_do_not_collide(
    cloud: Path, drive: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """@spec CACHE-44: one check's probe does not make another report an unwritable folder."""
    real_write = os.write

    def slow_write(descriptor: int, data: bytes) -> int:
        time.sleep(0.05)
        return real_write(descriptor, data)

    monkeypatch.setattr(os, "write", slow_write)
    archive = service(cloud, confirmed_path=drive)

    results = await asyncio.gather(*(archive.check_target() for _ in range(3)))

    assert [health.writable for health in results] == [True, True, True]
    assert entries(drive) == []


@pytest.mark.parametrize(
    ("error", "writable", "access"),
    [(OSError, True, "granted"), (PermissionError, False, "tcc_denied")],
)
async def test_free_space_failure(
    cloud: Path,
    drive: Path,
    monkeypatch: pytest.MonkeyPatch,
    error: type[OSError],
    writable: bool,
    access: str,
) -> None:
    """@spec CACHE-44: unmeasured free space does not decide whether the folder is writable."""

    def fail(path: Path) -> None:
        raise error("no statistics")

    monkeypatch.setattr(shutil, "disk_usage", fail)

    health = await service(cloud, confirmed_path=drive).check_target()

    assert (health.writable, health.access) == (writable, access)
    assert health.free_bytes is None


async def test_a_blocked_folder_does_not_hold_up_another(
    tmp_path: Path, cloud: Path, drive: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """@spec CACHE-44: a probe stuck in one folder does not delay the check of another."""
    other = tmp_path / "other"
    other.mkdir()
    blocked, release = threading.Event(), threading.Event()
    real_write = os.write

    def first_write_blocks(descriptor: int, data: bytes) -> int:
        if not blocked.is_set():
            blocked.set()
            release.wait(5)
        return real_write(descriptor, data)

    monkeypatch.setattr(os, "write", first_write_blocks)
    stuck = asyncio.create_task(service(cloud, confirmed_path=drive).check_target())
    try:
        assert await asyncio.to_thread(blocked.wait, 5)
        stuck.cancel()  # the caller gives up; its thread is still inside the probe

        health = await asyncio.wait_for(
            service(cloud, confirmed_path=other).check_target(), timeout=2
        )

        assert health.writable
        assert not release.is_set()
        assert entries(drive) == [drive / PROBE_NAME]
    finally:
        release.set()
