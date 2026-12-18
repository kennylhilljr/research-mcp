"""The notify service over a real ``state.db``: once-only notices across restarts and the
daily digest of held and unresolved items (LLD-health-v3 5.7, 5.8)."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from research_mcp.platform.redact import Redactor
from research_mcp.platform.stores import (
    STATE_MIGRATIONS,
    CredentialRow,
    Database,
    Migrator,
    SourceHealthRow,
    StateStore,
)
from research_mcp.services.credentials import days_left, milestone
from research_mcp.services.health_eval import HealthEvent
from research_mcp.services.notify import DIGEST_MAX_LINES, NotifyService
from research_mcp.testing.clock import FakeClock
from research_mcp.testing.notifier import FakeNotifier

NOON = datetime(2026, 12, 1, 12, tzinfo=UTC)  # outside quiet hours (zone UTC)
NIGHT = datetime(2026, 12, 1, 23, tzinfo=UTC)  # inside the default 21:00-08:00


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[Database]:
    database = Database(tmp_path / "state.db")
    await database.open(Migrator(STATE_MIGRATIONS))
    yield database
    await database.close()


def notify(db: Database, clock: FakeClock, notifier: FakeNotifier) -> NotifyService:
    return NotifyService(StateStore(db), clock, Redactor(), notifier=notifier, zone=UTC)


def down(source: str, since: str) -> HealthEvent:
    return HealthEvent(
        "source_down",
        f"{source} is down",
        "critical",
        f"/ui/sources/{source}",
        f"source_down:{source}:{since}",
    )


async def test_state_change_and_expiry_milestones_fire_once(db: Database) -> None:
    """@spec HLTH-30: a state change and each expiry milestone (14, 7, 3, 1 days) notify
    exactly once, even when the event is raised again after a restart; a recurrence of the
    state (a new ``since``) notifies again."""
    clock = FakeClock(NOON)
    notifier = FakeNotifier()
    svc = notify(db, clock, notifier)
    first = await svc.emit(down("crossref", "20261201T110000Z"))
    assert first is not None
    assert await svc.emit(down("crossref", "20261201T110000Z")) is None
    restarted = notify(db, clock, notifier)  # a new process over the same state.db
    assert await restarted.emit(down("crossref", "20261201T110000Z")) is None
    assert await restarted.emit(down("crossref", "20261201T180000Z")) is not None
    assert len(notifier.runs) == 2

    # The credential service raises its expiry event on every sync; the key carries the
    # milestone (5.7), so 20 days of hourly syncs give one notice per milestone.
    expiry = NOON + timedelta(days=20)
    stored: list[str] = []
    while clock.now() < expiry:
        left = days_left(expiry, clock.now())
        mark = milestone(left)
        if mark is not None:
            row = await restarted.emit(
                HealthEvent(
                    "credential_expiring",
                    f"Credential GITHUB_TOKEN expires in {left} days",
                    "critical" if left <= 3 else "warning",
                    "/ui/credentials",
                    f"credential_expiring:GITHUB_TOKEN:{expiry.date().isoformat()}:{mark}",
                )
            )
            if row is not None:
                stored.append(row.dedupe_key.rsplit(":", 1)[1])
        clock.advance(3600)
    assert stored == ["14", "7", "3", "1"]
    keys = [r.dedupe_key for r in await StateStore(db).notification_list()]
    assert len(keys) == len(set(keys)) == 6


async def test_unresolved_items_roll_into_one_digest(db: Database) -> None:
    """@spec HLTH-31: the 08:00 digest is one notice listing held notices and unresolved
    sources, credentials and local targets, minus acknowledged and snoozed ones; it is sent
    inside quiet hours, once per local day, at most 20 lines, and not at all when nothing
    is held or unresolved."""
    store = StateStore(db)
    clock = FakeClock(NIGHT)
    notifier = FakeNotifier()
    svc = notify(db, clock, notifier)
    assert await svc.digest() is None  # nothing held, nothing unresolved
    assert notifier.runs == []

    early = NIGHT - timedelta(hours=2)
    for source, state in (
        ("crossref", "down"),
        ("arxiv", "degraded"),
        ("openalex", "ok"),
        ("lens", "unconfigured"),
        ("dblp", "disabled"),
        ("local_disk", "degraded"),
    ):
        await store.source_health_put(
            SourceHealthRow(source=source, state=state, reason=None, updated_at=early)
        )
    for name, state in (("SERPAPI_API_KEY", "invalid"), ("GITHUB_TOKEN", "unknown_expiry")):
        await store.credential_put(
            CredentialRow(
                name=name,
                service=f"research-mcp/{name}",
                required_by="[]",
                state=state,
                updated_at=early,
            )
        )
    held = await svc.emit(down("crossref", "20261201T210000Z"))  # held: quiet hours
    acked = await svc.emit(
        HealthEvent(
            "credential_invalid",
            "Credential SERPAPI_API_KEY is invalid",
            "critical",
            "/ui/credentials",
            "credential_invalid:SERPAPI_API_KEY:20261201T210000Z",
        )
    )
    assert held is not None and acked is not None
    await svc.acknowledge(acked.notification_id)
    assert notifier.runs == []

    clock.advance(6 * 3600)  # 05:00 local: still quiet, the digest goes anyway
    digest = await svc.digest()
    assert digest is not None
    assert digest.kind == "digest" and digest.severity == "info"
    assert digest.subject == "Daily digest: 3 unresolved items"
    assert digest.body.splitlines() == [
        "[critical] crossref is down",  # the held notice, once (it covers the source row)
        "[degraded] arxiv",
        "[degraded] local_disk",
    ]
    assert len(notifier.runs) == 1
    assert json.loads(digest.channels_json)["held"] is False
    assert digest.dedupe_key == "digest:2026-12-02"
    assert await svc.digest() is None  # once per local day
    after = await store.notification_get(held.notification_id)
    assert after is not None and json.loads(after.channels_json)["held"] is False

    # At most 20 lines: 30 new rows plus crossref, arxiv and local_disk, still unresolved.
    clock.advance(86400)
    for i in range(30):
        await store.source_health_put(
            SourceHealthRow(source=f"src{i:02d}", state="down", updated_at=clock.now())
        )
    big = await svc.digest()
    assert big is not None
    lines = big.body.splitlines()
    assert len(lines) == DIGEST_MAX_LINES
    assert lines[-1] == "and 14 more"
    assert big.subject == "Daily digest: 33 unresolved items"
