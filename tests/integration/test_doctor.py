"""``doctor --notify`` over a real ``state.db`` with a fake notifier, a fake clock and
temporary folders (LLD-health-v3 5.9)."""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from research_mcp.platform.secrets import FakeProvider
from research_mcp.platform.stores import STATE_MIGRATIONS, Database, Migrator
from research_mcp.services import doctor
from research_mcp.settings import Settings
from research_mcp.testing.clock import FakeClock
from research_mcp.testing.launchctl import FakeLaunchctl
from research_mcp.testing.notifier import FakeNotifier

NOON = datetime(2026, 12, 1, 12, tzinfo=UTC)


class OfflineSettings(Settings):
    """Settings built only from keyword arguments: no real config.toml or environment."""

    @classmethod
    def settings_customise_sources(
        cls, settings_cls: Any, init_settings: Any, **_rest: Any
    ) -> tuple[Any, ...]:
        return (init_settings,)


def offline_settings(tmp_path: Path, **notify: Any) -> Settings:
    settings = OfflineSettings(
        paths={
            "state_dir": tmp_path / "state",
            "data_dir": tmp_path / "state" / "cache",
            "model_cache_dir": tmp_path / "models",
            "log_dir": tmp_path / "logs",
        },
        notify=notify,
    )
    settings.paths.create_directories()
    return settings


async def create_state_db(settings: Settings) -> Path:
    path = Path(settings.paths.state_dir) / "state.db"
    database = Database(path)
    await database.open(Migrator(STATE_MIGRATIONS))
    await database.close()
    return path


class Daemon:
    """The ``/healthz`` answer of a daemon that can be killed."""

    def __init__(self) -> None:
        self.alive = True

    def handle(self, request: httpx.Request) -> httpx.Response:
        if not self.alive:
            raise httpx.ConnectError("connection refused", request=request)
        return httpx.Response(200)


def report(mode: doctor.Mode, *failing: tuple[str, str]) -> doctor.DoctorReport:
    checks = [doctor.CheckResult("daemon_alive", "ok", None, "fine")]
    checks += [
        doctor.CheckResult(name, "warning", code, "/private/path sk-detail")
        for name, code in failing
    ]
    return doctor.DoctorReport(checks, mode)


def runner(
    settings: Settings, notifier: FakeNotifier, clock: FakeClock, daemon: Daemon
) -> doctor.DoctorRunner:
    return doctor.DoctorRunner(
        settings,
        provider=FakeProvider({}),
        transport=httpx.MockTransport(daemon.handle),
        notifier=notifier,
        clock=clock,
    )


def rows(path: Path, sql: str) -> list[tuple[Any, ...]]:
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute(sql).fetchall()


MEMORY = "SELECT check_name, ok, detail FROM maintenance_runs ORDER BY rowid"
NOTICES = "SELECT kind, dedupe_key, channels_json FROM notifications ORDER BY ts, rowid"


async def test_notify_only_when_result_changes(tmp_path: Path) -> None:
    """@spec HLTH-41: doctor sends one summary when the failing names, statuses and codes
    change, nothing for the same result or a recovery, and remembers each mode apart."""
    settings = offline_settings(tmp_path, quiet_hours="00:00-00:00")  # none, in any zone
    state_db = await create_state_db(settings)
    notifier, clock = FakeNotifier(), FakeClock(NOON)
    doc = runner(settings, notifier, clock, Daemon())

    async def notify(value: doctor.DoctorReport) -> None:
        clock.advance(60)
        assert await doc.notify(value) == value  # no warning added

    await notify(report("full"))
    assert notifier.runs == []
    assert [r[:2] for r in rows(state_db, MEMORY)] == [("doctor_notify:full", 1)]

    broken = report("full", ("credential:X", "missing"))
    await notify(broken)
    await notify(broken)
    assert len(notifier.runs) == 1
    [(kind, key, _)] = rows(state_db, NOTICES)
    assert kind == "doctor_summary"
    detail = rows(state_db, MEMORY)[-1][2]
    assert key == f"doctor:full:{detail}"
    assert len(detail) == 12
    assert int(detail, 16) >= 0
    assert [r[1] for r in rows(state_db, MEMORY)] == [1, 0]
    [(body,)] = rows(state_db, "SELECT body FROM notifications")
    assert body == "credential:X (missing)"  # the name and the code, nothing else
    argv = " ".join(notifier.runs[0])
    assert "credential:X" in argv
    assert "missing" in argv
    assert "/private/path" not in argv
    assert "sk-detail" not in argv

    await notify(report("full", ("credential:X", "missing"), ("probe:y", "timeout")))
    assert len(notifier.runs) == 2

    await notify(report("full"))
    assert len(notifier.runs) == 2
    assert rows(state_db, MEMORY)[-1][1] == 1

    await notify(report("liveness", ("keychain_readable", "keychain_locked")))
    assert len(notifier.runs) == 3
    assert rows(state_db, MEMORY)[-1][0] == "doctor_notify:liveness"
    assert rows(state_db, NOTICES)[-1][1].startswith("doctor:liveness:")


async def test_daemon_down_install_critical_bypasses_quiet_hours(tmp_path: Path) -> None:
    """@spec HLTH-41: a dead daemon is one ``daemon_down`` notice that is delivered inside
    quiet hours, while a warning-only summary is held for the digest."""
    settings = offline_settings(tmp_path, quiet_hours="00:00-23:59")
    state_db = await create_state_db(settings)
    # Noon UTC is inside 00:00-23:59 in every local zone but one minute of the day.
    notifier, clock, daemon = FakeNotifier(), FakeClock(NOON), Daemon()
    doc = runner(settings, notifier, clock, daemon)

    await doc.notify(report("full", ("credential:X", "missing")))
    assert notifier.runs == []
    assert '"held": true' in rows(state_db, NOTICES)[0][2]

    daemon.alive = False
    for _ in range(2):
        dead = await doc.run(liveness=True)
        assert dead.exit_code == 1
        assert await doc.notify(dead) == dead

    assert len(notifier.runs) == 1
    kind, key, channels = rows(state_db, NOTICES)[-1]
    assert kind == "daemon_down"
    assert key.startswith("doctor:liveness:")
    assert '"held": false' in channels


@pytest.mark.parametrize("damage", ["missing", "corrupt", "old_schema", "no_table"])
async def test_notify_with_unusable_state_db_adds_a_warning(tmp_path: Path, damage: str) -> None:
    """@spec HLTH-41: a missing or unreadable state.db is a warning in the report, never a
    crash, and doctor neither creates nor migrates the database."""
    settings = offline_settings(tmp_path)
    path = Path(settings.paths.state_dir) / "state.db"
    if damage == "corrupt":
        path.write_bytes(b"not a database" * 100)
    elif damage == "old_schema":
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("CREATE TABLE marker (x)")
    elif damage == "no_table":
        await create_state_db(settings)
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("DROP TABLE maintenance_runs")
    before = path.read_bytes() if path.exists() else None
    notifier = FakeNotifier()
    doc = runner(settings, notifier, FakeClock(NOON), Daemon())

    result = await doc.notify(report("full", ("credential:X", "missing")))

    warning = result.checks[-1]
    assert (warning.name, warning.status, warning.code) == (
        "doctor_notify",
        "warning",
        "notify_failed",
    )
    assert result.exit_code == 0
    assert notifier.runs == []
    if damage != "no_table":
        assert (path.read_bytes() if path.exists() else None) == before


async def test_notify_sends_the_summary_to_the_webhook(tmp_path: Path) -> None:
    """@spec HLTH-41: the notice goes through NotifyService, so a configured webhook gets
    it too."""
    settings = offline_settings(
        tmp_path,
        macos=False,
        quiet_hours="00:00-00:00",
        webhook_url="https://hooks.example.net/notify",
    )
    await create_state_db(settings)
    posted: list[httpx.Request] = []

    def receive(request: httpx.Request) -> httpx.Response:
        posted.append(request)
        return httpx.Response(200, json={})

    doc = doctor.DoctorRunner(
        settings,
        provider=FakeProvider({}),
        probe_transport=httpx.MockTransport(receive),
        notifier=FakeNotifier(),
        clock=FakeClock(NOON),
    )

    await doc.notify(report("full", ("credential:X", "missing")))

    assert [str(r.url) for r in posted] == ["https://hooks.example.net/notify"]
    assert json.loads(posted[0].content)["type"] == "doctor_summary"


async def test_plain_run_writes_nothing(tmp_path: Path) -> None:
    """@spec HLTH-41: without --notify doctor writes no row and sends nothing."""
    settings = offline_settings(tmp_path)
    state_db = await create_state_db(settings)
    notifier, daemon = FakeNotifier(), Daemon()
    daemon.alive = False

    await runner(settings, notifier, FakeClock(NOON), daemon).run(liveness=True)

    assert notifier.runs == []
    assert rows(state_db, MEMORY) == []
    assert rows(state_db, NOTICES) == []


async def test_backup_recent_warns_when_missing_or_older_than_48_hours(tmp_path: Path) -> None:
    """@spec HLTH-41: backup_recent looks at the newest nightly folder only; none, or one
    48 hours old, is a warning and never install_critical."""
    settings = offline_settings(tmp_path)
    root = Path(settings.paths.state_dir) / "backups"

    async def check() -> tuple[str, str | None]:
        doc = doctor.DoctorRunner(
            settings,
            provider=FakeProvider({}),
            transport=httpx.MockTransport(Daemon().handle),
            adapters=[],
            launchctl=FakeLaunchctl(),
            clock=FakeClock(NOON),
        )
        [found] = [c for c in (await doc.run()).checks if c.name == "backup_recent"]
        return found.status, found.code

    def folder(name: str, age_hours: float) -> None:
        (root / name).mkdir(parents=True, exist_ok=True)
        made = NOON.timestamp() - age_hours * 3600
        os.utime(root / name, (made, made))

    assert await check() == ("warning", "backup_missing")
    not_nightly = ("pre-upgrade-20261201T000000Z", ".failed-2026-12-01", ".tmp-2026-12-01")
    for other in (*not_nightly, "9999-99-99"):  # the last has the shape but is no date
        folder(other, 1)
    assert await check() == ("warning", "backup_missing")
    folder("2026-11-28", 80)
    folder("2026-11-29", 48)
    assert await check() == ("warning", "backup_old")
    folder("2026-11-29", 47.9)
    assert await check() == ("ok", None)
