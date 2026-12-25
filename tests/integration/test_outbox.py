"""The outbox drain: ``cache.db.outbox`` to ``state.db.review_events`` (LLD-cache-v2 3.5)."""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest

from research_mcp.app import OUTBOX_DRAIN_S, build_app
from research_mcp.platform import stores
from research_mcp.platform.secrets import FakeProvider
from research_mcp.platform.stores import (
    CACHE_MIGRATIONS,
    STATE_MIGRATIONS,
    CacheStore,
    Database,
    Migrator,
    OutboxDrain,
    ReviewEventRow,
    StateStore,
)
from research_mcp.services.cache import OutboxRepo
from research_mcp.settings import Settings
from research_mcp.testing.clock import FakeClock, FakeSleeper
from research_mcp.testing.notifier import FakeNotifier

T0 = datetime(2026, 10, 24, 12, tzinfo=UTC)
WAIT = 5.0  # seconds; missing progress becomes a failure, not a hang


@pytest.fixture
async def state(tmp_path: Path) -> AsyncIterator[StateStore]:
    db = Database(tmp_path / "state.db")
    await db.open(Migrator(STATE_MIGRATIONS))
    yield StateStore(db)
    await db.close()


@pytest.fixture
async def cache(tmp_path: Path) -> AsyncIterator[CacheStore]:
    db = Database(tmp_path / "cache.db")
    await db.open(Migrator(CACHE_MIGRATIONS))
    yield CacheStore(db)
    await db.close()


async def add_transition(cache: CacheStore, doc_id: str, ts: datetime = T0) -> None:
    async with cache.db.write() as conn:
        await OutboxRepo().add_transition(
            conn,
            doc_id=doc_id,
            batch_id="b1",
            from_state="cached",
            to_state="expiring",
            decided_by="system",
            channel="system",
            ts=ts,
        )


async def add_raw(cache: CacheStore, kind: str, payload: str, ts: str = T0.isoformat()) -> None:
    async with cache.db.write() as conn:
        await conn.execute(
            "INSERT INTO outbox (ts, kind, payload_json) VALUES (?, ?, ?)", (ts, kind, payload)
        )


async def outbox_ids(cache: CacheStore) -> list[int]:
    return [outbox_id for outbox_id, _ in await cache.outbox_page(0, 1000)]


def event(doc_id: str, ts: datetime = T0) -> ReviewEventRow:
    return ReviewEventRow(
        ts=ts,
        doc_id=doc_id,
        batch_id="b1",
        from_state="cached",
        to_state="expiring",
        decided_by="system",
        channel="system",
    )


async def test_drain_is_idempotent(
    state: StateStore, cache: CacheStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """@spec CACHE-30: a crash between the copy and the delete leaves the outbox rows, and the
    next drain deletes them without a second event."""
    await add_transition(cache, "d1")
    await add_transition(cache, "d2")

    async def crash(ids: Any) -> None:
        raise RuntimeError("crash before the delete")

    with monkeypatch.context() as patch:
        patch.setattr(cache, "outbox_delete", crash)
        with pytest.raises(RuntimeError, match="crash"):
            await OutboxDrain(cache, state).drain()
    assert await state.review_event_list("d1") == [event("d1")]
    assert len(await outbox_ids(cache)) == 2

    await OutboxDrain(cache, state).drain()  # the restarted daemon
    assert await outbox_ids(cache) == []
    assert await state.review_event_list("d1") == [event("d1")]
    assert await state.review_event_list("d2") == [event("d2")]


async def test_decision_and_later_transition_are_both_kept(
    state: StateStore, cache: CacheStore
) -> None:
    """@spec CACHE-30: an archive decision keeps who decided, where and when; the transition
    that follows once the archive is verified is a second event."""
    decided = {
        "doc_id": "d1",
        "batch_id": "b1",
        "from_state": "expiring",
        "to_state": "archived",
        "decided_by": "owner",
        "channel": "ui",
        "ts": T0,
    }
    verified = {**decided, "ts": T0 + timedelta(minutes=2)}
    async with cache.db.write() as conn:
        await OutboxRepo().add_decision(conn, **decided)
        await OutboxRepo().add_transition(conn, **verified)

    await OutboxDrain(cache, state).drain()
    assert await state.review_event_list("d1") == [
        ReviewEventRow.model_validate(decided),
        ReviewEventRow.model_validate(verified),
    ]


async def test_malformed_rows_are_logged_by_id_and_do_not_block(
    state: StateStore,
    cache: CacheStore,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """@spec CACHE-30: malformed rows, even more than one page of them, stay in the outbox, are
    logged once by id without their payload, and the rows behind them are copied."""
    monkeypatch.setattr(stores, "OUTBOX_PAGE", 2)
    good = event("good").model_dump_json()
    await add_raw(cache, "transition", "not json PRIVATE")
    await add_raw(cache, "transition", '{"doc_id": "PRIVATE"}')
    await add_raw(cache, "surprise", good)
    await add_raw(cache, "transition", good, ts="yesterday")
    await add_raw(cache, "transition", good.replace("2026-10-24T12:00:00Z", "2026-10-24T12:00:00"))
    await add_transition(cache, "d1")

    drain = OutboxDrain(cache, state)
    with caplog.at_level(logging.WARNING, logger="research_mcp"):
        await drain.drain()
        await add_transition(cache, "d2")
        await drain.drain()
    assert await outbox_ids(cache) == [1, 2, 3, 4, 5]
    assert await state.review_event_list("good") == []
    assert await state.review_event_list("d1") == [event("d1")]
    assert await state.review_event_list("d2") == [event("d2")]
    assert [r.getMessage() for r in caplog.records] == [
        f"outbox.malformed_row: {n}" for n in range(1, 6)
    ]


@pytest.mark.parametrize("column", ["ts", "kind", "payload_json"])
async def test_invalid_utf8_does_not_block_the_rows_behind_it(
    state: StateStore, cache: CacheStore, caplog: pytest.LogCaptureFixture, column: str
) -> None:
    """@spec CACHE-30: text that SQLite cannot decode makes one malformed row, logged by id."""
    await add_transition(cache, "bad")
    async with cache.db.write() as conn:
        await conn.execute(f"UPDATE outbox SET {column} = CAST(X'FF' AS TEXT)")  # noqa: S608
    await add_transition(cache, "d1")

    with caplog.at_level(logging.WARNING, logger="research_mcp"):
        await OutboxDrain(cache, state).drain()
    assert [r.getMessage() for r in caplog.records] == ["outbox.malformed_row: 1"]
    assert await outbox_ids(cache) == [1]
    assert await state.review_event_list("bad") == []
    assert await state.review_event_list("d1") == [event("d1")]


@pytest.mark.parametrize("actor", [{}, {"decided_by": None}, {"decided_by": " "}])
async def test_decision_without_an_actor_is_malformed(
    state: StateStore,
    cache: CacheStore,
    caplog: pytest.LogCaptureFixture,
    actor: dict[str, str | None],
) -> None:
    """@spec CACHE-30: a decision that does not say who decided is kept and logged by id, so a
    corrected decision with the same key can still be stored."""
    decision = {
        "ts": T0.isoformat(),
        "doc_id": "d1",
        "from_state": "expiring",
        "to_state": "archived",
    }
    corrected = {**decision, "decided_by": "owner"}
    await add_raw(cache, "decision", json.dumps({**decision, **actor}))
    await add_raw(cache, "decision", json.dumps(corrected))

    with caplog.at_level(logging.WARNING, logger="research_mcp"):
        await OutboxDrain(cache, state).drain()
    assert [r.getMessage() for r in caplog.records] == ["outbox.malformed_row: 1"]
    assert await outbox_ids(cache) == [1]
    assert await state.review_event_list("d1") == [ReviewEventRow.model_validate(corrected)]


class OfflineSettings(Settings):
    @classmethod
    def settings_customise_sources(
        cls, settings_cls: Any, init_settings: Any, **rest: Any
    ) -> tuple[Any, ...]:
        return (init_settings,)


class StepSleeper:
    """Each ``step`` ends one sleep and returns when the loop sleeps again."""

    def __init__(self) -> None:
        self.sleeps: list[float] = []
        self._asleep = anyio.Semaphore(0)
        self._wake = anyio.Semaphore(0)

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self._asleep.release()
        await self._wake.acquire()

    async def step(self) -> None:
        with anyio.fail_after(WAIT):
            await self._asleep.acquire()
            self._wake.release()
            await self._asleep.acquire()
            self._asleep.release()


async def test_app_drains_every_five_seconds_and_survives_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """@spec CACHE-30: the daemon drains on its injected sleeper every 5 s, a failed drain is a
    warning, the next one copies the rows, and a malformed row does not fail /readyz. The loop
    leaves the HTTP client's sleeper alone, whose fake would race the shared clock forward."""
    settings = OfflineSettings(
        paths={
            "state_dir": tmp_path / "state",
            "data_dir": tmp_path / "state" / "cache",
            "model_cache_dir": tmp_path / "models",
            "log_dir": tmp_path / "logs",
        }
    )
    settings.paths.create_directories()
    clock, sleeper = FakeClock(T0), StepSleeper()
    app = build_app(
        settings,
        secrets=FakeProvider({"DAEMON_TOKEN": "t" * 43}),
        adapters=[],
        clock=clock,
        sleeper=FakeSleeper(clock),
        drain_sleeper=sleeper,
        notifier=FakeNotifier(),
    )
    async with app.router.lifespan_context(app):
        runtime = app.state.runtime
        await add_raw(runtime.cache, "transition", "{}", ts="yesterday")
        async with runtime.cache.db.write() as conn:
            await conn.execute("UPDATE outbox SET payload_json = CAST(X'FF' AS TEXT)")
        await add_transition(runtime.cache, "d1")

        async def broken(rows: Any) -> None:
            raise RuntimeError("disk full")

        with monkeypatch.context() as patch:
            patch.setattr(runtime.state, "review_events_add", broken)
            with caplog.at_level(logging.WARNING, logger="research_mcp"):
                await sleeper.step()
        assert "outbox.drain_failed" in caplog.text
        assert await runtime.state.review_event_list("d1") == []

        await sleeper.step()
        assert await runtime.state.review_event_list("d1") == [event("d1")]
        assert await outbox_ids(runtime.cache) == [1]
        assert OUTBOX_DRAIN_S == 5
        assert set(sleeper.sleeps) == {5}
        assert clock.now() == T0

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:7319"
        ) as client:
            assert (await client.get("/readyz")).status_code == 200
